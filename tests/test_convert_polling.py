"""Tests for unified POST /convert, GET /download (polling), legacy route removal, and scheduled 1h cleanup."""

import hashlib
import time
from email.parser import BytesParser
from email.policy import default as email_default_policy
from pathlib import Path

import pymupdf
from fastapi.testclient import TestClient

from rpa_parse_md import api
from rpa_parse_md.jobs import DEFAULT_JOB_TTL_SECONDS, JobStore, parse_duration_seconds
from rpa_parse_md.s3_uploader import S3ArtifactUploader, S3Config

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


class FakeS3Client:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], dict] = {}

    def put_object(self, Bucket: str, Key: str, Body: bytes, ContentType: str) -> dict:
        etag = hashlib.md5(Body).hexdigest()
        self.objects[(Bucket, Key)] = {"body": Body, "content_type": ContentType, "etag": etag}
        return {"ETag": f'"{etag}"'}

    def generate_presigned_url(self, operation: str, Params: dict, ExpiresIn: int) -> str:
        return f"https://s3.example.local/{Params['Bucket']}/{Params['Key']}?expires={ExpiresIn}"


def _parse_multipart(content_type: str, body: bytes) -> dict[str, tuple[str, bytes]]:
    raw_msg = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("ascii") + body
    msg = BytesParser(policy=email_default_policy).parsebytes(raw_msg)
    assert msg.is_multipart()
    out: dict[str, tuple[str, bytes]] = {}
    for part in msg.iter_parts():
        fname = part.get_filename()
        assert fname
        out[fname] = (part.get_content_type(), part.get_payload(decode=True))
    return out


def _make_3page_pdf() -> bytes:
    doc = pymupdf.open()
    for i in range(1, 4):
        p = doc.new_page(width=400, height=500)
        p.insert_text((50, 80), f"POLLING_PDF_PAGE_{i}", fontsize=16, color=(0, 0, 0))
    data = doc.tobytes()
    doc.close()
    return data


def _poll_until_done(client: TestClient, job_id: str, timeout_s: float = 10.0):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        r = client.get(f"/download?job_id={job_id}")
        if r.status_code != 202:
            return r
        time.sleep(0.03)
    raise AssertionError(f"Job {job_id} did not finish within {timeout_s}s")


def test_legacy_v1_endpoints_are_removed():
    client = TestClient(api.app)
    for path in ("/v1/parse", "/v1/parse/raw", "/v1/parse/bundle", "/v1/split"):
        r = client.post(path)
        assert r.status_code == 404, f"Expected legacy route {path} to be removed (404), got {r.status_code}"


def test_job_store_env_defaults_to_1h_and_parses_durations(monkeypatch, tmp_path):
    assert parse_duration_seconds(None) == DEFAULT_JOB_TTL_SECONDS == 3600.0
    assert parse_duration_seconds("") == 3600.0
    assert parse_duration_seconds("  ") == 3600.0
    assert parse_duration_seconds("1h") == 3600.0
    assert parse_duration_seconds("30m") == 1800.0
    assert parse_duration_seconds("90s") == 90.0
    assert parse_duration_seconds("120") == 120.0

    # Blank ENV -> defaults to 1h (3600s)
    monkeypatch.setenv("JOB_TTL_SECONDS", "")
    monkeypatch.setenv("JOB_CLEANUP_INTERVAL_SECONDS", "")
    monkeypatch.setenv("JOB_STORAGE_DIR", str(tmp_path / "jobs_default"))
    st_default = JobStore.from_env()
    assert st_default.ttl_seconds == 3600.0
    assert st_default.cleanup_interval_seconds == 60.0

    # Only JOB_CLEANUP_INTERVAL_SECONDS set -> controls both TTL and schedule
    monkeypatch.setenv("JOB_TTL_SECONDS", "")
    monkeypatch.setenv("JOB_CLEANUP_INTERVAL_SECONDS", "30m")
    st_interval_only = JobStore.from_env()
    assert st_interval_only.ttl_seconds == 1800.0
    assert st_interval_only.cleanup_interval_seconds == 1800.0

    # Both explicitly set
    monkeypatch.setenv("JOB_TTL_SECONDS", "2h")
    monkeypatch.setenv("JOB_CLEANUP_INTERVAL_SECONDS", "5m")
    st_both = JobStore.from_env()
    assert st_both.ttl_seconds == 7200.0
    assert st_both.cleanup_interval_seconds == 300.0


def test_polling_split_download_persists_across_downloads_and_supports_single_file(tmp_path):
    prev_store = api._job_store
    store = JobStore(storage_dir=tmp_path / "jobs", ttl_seconds=3600.0, cleanup_interval_seconds=60.0)
    api.configure_job_store(store)
    try:
        with TestClient(api.app) as client:
            submit = client.post(
                "/convert?type=split&response_type=file&mode=polling",
                files={"file": ("doc.pdf", _make_3page_pdf(), "application/pdf")},
                data={"pages": "1,3", "output_format": "pdf"},
            )
            assert submit.status_code == 202
            meta = submit.json()
            job_id = meta["job_id"]
            assert meta["download_url"] == f"/download?job_id={job_id}"

            # 1st download (full multipart/mixed)
            dl1 = _poll_until_done(client, job_id)
            assert dl1.status_code == 200
            assert dl1.headers["x-job-id"] == job_id
            assert dl1.headers["x-split-count"] == "2"
            parts1 = _parse_multipart(dl1.headers["content-type"], dl1.content)
            assert sorted(k for k in parts1 if k.startswith("pages/")) == [
                "pages/page_001.pdf",
                "pages/page_003.pdf",
            ]

            # 2nd download MUST still succeed (files are NOT deleted on download)
            dl2 = client.get(f"/download?job_id={job_id}")
            assert dl2.status_code == 200
            assert len(dl2.content) == len(dl1.content)

            # status_only=true returns metadata + file list
            st = client.get(f"/download?job_id={job_id}&status_only=true")
            assert st.status_code == 200
            st_body = st.json()
            assert st_body["status"] == "completed"
            assert [f["name"] for f in st_body["files"]] == [
                "manifest.json",
                "pages/page_001.pdf",
                "pages/page_003.pdf",
            ]

            # Single-file download by ?file=...
            single = client.get(f"/download?job_id={job_id}&file=pages/page_003.pdf")
            assert single.status_code == 200
            assert single.headers["content-type"] == "application/pdf"
            d = pymupdf.open(stream=single.content, filetype="pdf")
            assert "POLLING_PDF_PAGE_3" in d[0].get_text()
            d.close()
    finally:
        api.configure_job_store(prev_store)


def test_polling_parse_file_and_json_and_s3_bundle(tmp_path):
    prev_store = api._job_store
    store = JobStore(storage_dir=tmp_path / "jobs", ttl_seconds=3600.0, cleanup_interval_seconds=60.0)
    api.configure_job_store(store)
    fake_s3 = FakeS3Client()
    api.configure_s3_uploader(S3ArtifactUploader(S3Config(bucket="poll-bucket", prefix="jobs"), client=fake_s3))

    docx_path = FIXTURES_DIR / "docx" / "docx_01_vanish_body_and_table.docx"
    docx_bytes = docx_path.read_bytes()

    try:
        with TestClient(api.app) as client:
            # 1) type=parse, response_type=file, mode=polling -> text/markdown
            sub_md = client.post(
                "/convert?type=parse&response_type=file&mode=polling",
                files={"file": (docx_path.name, docx_bytes, "application/octet-stream")},
            )
            assert sub_md.status_code == 202
            res_md = _poll_until_done(client, sub_md.json()["job_id"])
            assert res_md.status_code == 200
            assert res_md.headers["content-type"].startswith("text/markdown")
            assert "RPA Gem Technology" in res_md.text
            assert "INJ_DOCX_01_VANISH_BODY" not in res_md.text

            # 2) type=bundle, response_type=json (S3), mode=polling
            sub_s3 = client.post(
                "/convert?type=bundle&response_type=json&mode=polling",
                files={"file": (docx_path.name, docx_bytes, "application/octet-stream")},
            )
            assert sub_s3.status_code == 202
            jid = sub_s3.json()["job_id"]
            res_s3 = _poll_until_done(client, jid)
            assert res_s3.status_code == 200
            body = res_s3.json()
            assert body["job_id"] == jid
            assert body["s3"]["bucket"] == "poll-bucket"
            assert any(f["name"] == "document.md" for f in body["files"])

            # 3) type=parse, response_type=json, upload_s3=true (sync)
            sync_s3 = client.post(
                "/convert?type=parse&response_type=json&mode=sync",
                files={"file": (docx_path.name, docx_bytes, "application/octet-stream")},
                data={"upload_s3": "true"},
            )
            assert sync_s3.status_code == 200
            sb = sync_s3.json()
            assert "markdown" not in sb
            assert [f["name"] for f in sb["files"]] == ["document.md", "report.json"]

            # 4) Failed polling job (invalid page range) -> returns 400 on GET /download
            sub_bad = client.post(
                "/convert?type=split&response_type=file&mode=polling",
                files={"file": ("doc.pdf", _make_3page_pdf(), "application/pdf")},
                data={"pages": "99"},
            )
            assert sub_bad.status_code == 202
            res_bad = _poll_until_done(client, sub_bad.json()["job_id"])
            assert res_bad.status_code == 400
            assert res_bad.json()["status"] == "failed"
    finally:
        api.configure_s3_uploader(None)
        api.configure_job_store(prev_store)


def test_scheduled_cleanup_clears_files_after_ttl_not_immediately_on_download(tmp_path):
    """Verify files stay on disk after download and are automatically cleared by the background scheduler."""
    prev_store = api._job_store
    store = JobStore(storage_dir=tmp_path / "sched_jobs", ttl_seconds=0.2, cleanup_interval_seconds=0.05)
    api.configure_job_store(store)
    try:
        with TestClient(api.app) as client:
            h = client.get("/health")
            assert h.status_code == 200
            assert h.json()["jobs"]["ttl_seconds"] == 0.2

            sub = client.post(
                "/convert?type=split&response_type=file&mode=polling",
                files={"file": ("doc.pdf", _make_3page_pdf(), "application/pdf")},
                data={"pages": "1"},
            )
            assert sub.status_code == 202
            job_id = sub.json()["job_id"]

            dl1 = _poll_until_done(client, job_id)
            assert dl1.status_code == 200

            job_dir = tmp_path / "sched_jobs" / job_id
            # Immediately after download, files MUST still exist on disk & remain downloadable
            assert job_dir.exists()
            dl2 = client.get(f"/download?job_id={job_id}")
            assert dl2.status_code == 200

            # Wait for scheduled cleanup to fire past TTL (0.2s + margin)
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and job_dir.exists():
                time.sleep(0.05)

            assert not job_dir.exists(), "Expected scheduled cleanup to delete job files after TTL"
            dl3 = client.get(f"/download?job_id={job_id}")
            assert dl3.status_code == 404
    finally:
        api.configure_job_store(prev_store)
