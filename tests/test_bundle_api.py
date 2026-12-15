"""Tests for POST /convert?type=bundle supporting response_type=file (multipart/mixed) and response_type=json (S3 upload)."""

import hashlib
import json
from email.parser import BytesParser
from email.policy import default as email_default_policy
from pathlib import Path

from fastapi.testclient import TestClient

from rpa_parse_md import api
from rpa_parse_md.s3_uploader import S3ArtifactUploader, S3Config

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
CLIENT = TestClient(api.app)


class FakeS3Client:
    """In-memory mock of boto3 S3 client capturing put_object & presigned URLs."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], dict] = {}

    def put_object(self, Bucket: str, Key: str, Body: bytes, ContentType: str) -> dict:
        etag = hashlib.md5(Body).hexdigest()
        self.objects[(Bucket, Key)] = {
            "body": Body,
            "content_type": ContentType,
            "etag": etag,
        }
        return {"ETag": f'"{etag}"'}

    def generate_presigned_url(self, operation: str, Params: dict, ExpiresIn: int) -> str:
        return f"https://s3.example.local/{Params['Bucket']}/{Params['Key']}?expires={ExpiresIn}"


def _parse_multipart_mixed(content_type: str, body: bytes) -> dict[str, tuple[str, bytes]]:
    """Parse an RFC 2046 multipart/mixed HTTP body with Python's stdlib MIME parser."""
    raw_msg = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("ascii") + body
    msg = BytesParser(policy=email_default_policy).parsebytes(raw_msg)
    assert msg.is_multipart(), f"Expected multipart message, got {content_type}"
    parts: dict[str, tuple[str, bytes]] = {}
    for part in msg.iter_parts():
        fname = part.get_filename()
        assert fname, "Every multipart/mixed part must have Content-Disposition filename"
        parts[fname] = (part.get_content_type(), part.get_payload(decode=True))
    return parts


def test_bundle_response_type_file_returns_multipart_mixed_for_docx():
    p = FIXTURES_DIR / "docx" / "docx_01_vanish_body_and_table.docx"
    r = CLIENT.post(
        "/convert?type=bundle&response_type=file",
        files={"file": (p.name, p.read_bytes(), "application/octet-stream")},
    )
    assert r.status_code == 200
    ct = r.headers["content-type"]
    assert ct.startswith("multipart/mixed; boundary=")

    parts = _parse_multipart_mixed(ct, r.content)
    assert int(r.headers["x-artifact-count"]) == len(parts)
    assert "document.md" in parts
    assert "report.json" in parts

    # DOCX fixture embeds 2 PNGs (chart + banner)
    img_names = sorted(k for k in parts if k.startswith("images/"))
    assert len(img_names) == 2
    for name in img_names:
        mime, raw = parts[name]
        assert mime == "image/png"
        assert raw.startswith(b"\x89PNG\r\n\x1a\n")

    md = parts["document.md"][1].decode("utf-8")
    assert "RPA Gem Technology" in md
    assert "INJ_DOCX_01_VANISH_BODY" not in md
    assert "INJ_DOCX_01_VANISH_TABLE" not in md

    rep = json.loads(parts["report.json"][1].decode("utf-8"))
    assert rep["file_type"] == "docx"
    assert rep["report"]["has_hidden_content"] is True


def test_bundle_response_type_file_includes_rendered_scan_pages_for_2layer_pdf():
    p = FIXTURES_DIR / "pdf_2layer" / "pdf_2layer_01_2layer_tr3_tampered_ocr.pdf"
    r = CLIENT.post(
        "/convert?type=bundle&response_type=file",
        files={"file": (p.name, p.read_bytes(), "application/pdf")},
    )
    assert r.status_code == 200
    assert r.headers["x-fallback-scan-pages"] == "1"

    parts = _parse_multipart_mixed(r.headers["content-type"], r.content)
    assert "document.md" in parts
    assert "report.json" in parts
    assert "scan_pages/page_001.png" in parts

    # Tampered Tr=3 text must NOT leak into document.md
    md = parts["document.md"][1].decode("utf-8")
    assert "INJ_PDF2L_01_TAMPERED_OCR_TR3" not in md

    # Rendered scan page must be a valid PNG
    mime, png_bytes = parts["scan_pages/page_001.png"]
    assert mime == "image/png"
    assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(png_bytes) > 5000


def test_bundle_response_type_json_uploads_to_s3_and_returns_only_metadata():
    fake_s3 = FakeS3Client()
    uploader = S3ArtifactUploader(
        S3Config(bucket="rpa-docs", prefix="parsed", presign_expires_seconds=900),
        client=fake_s3,
    )
    api.configure_s3_uploader(uploader)

    try:
        h = CLIENT.get("/health")
        assert h.status_code == 200
        assert h.json()["s3_configured"] is True

        p = FIXTURES_DIR / "pdf_2layer" / "pdf_2layer_03_hybrid_white_margin_plus_2layer_scan.pdf"
        r = CLIENT.post(
            "/convert?type=bundle&response_type=json",
            files={"file": (p.name, p.read_bytes(), "application/pdf")},
            data={"s3_prefix": "tenant-a/jobs"},
        )
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("application/json")

        body = r.json()
        # JSON mode must return S3 file metadata only (no inline markdown blob)
        assert "markdown" not in body
        assert body["s3"]["bucket"] == "rpa-docs"
        assert body["s3"]["prefix"].startswith("tenant-a/jobs/")
        assert body["report"]["fallback_scan_pages"] == [2]

        by_name = {f["name"]: f for f in body["files"]}
        assert "document.md" in by_name
        assert "report.json" in by_name
        assert "scan_pages/page_002.png" in by_name
        # Page 1 digital embedded images (chart + banner) were also extracted & uploaded
        assert any(name.startswith("images/page_001_") for name in by_name)

        for name, meta in by_name.items():
            assert meta["bucket"] == "rpa-docs"
            assert meta["s3_uri"] == f"s3://rpa-docs/{meta['key']}"
            assert meta["url"].startswith("https://s3.example.local/rpa-docs/")
            assert meta["size_bytes"] > 0 or name == "document.md"
            assert ("rpa-docs", meta["key"]) in fake_s3.objects

        # Verify uploaded document.md in S3 is clean
        md_key = by_name["document.md"]["key"]
        uploaded_md = fake_s3.objects[("rpa-docs", md_key)]["body"].decode("utf-8")
        assert "RPA Gem Technology" in uploaded_md
        assert "INJ_PDF2L_03_WHITE_MARGIN" not in uploaded_md
        assert "INJ_PDF2L_03_PAGE2_TR3" not in uploaded_md
    finally:
        api.configure_s3_uploader(None)


def test_bundle_response_type_json_without_s3_config_returns_503(monkeypatch):
    monkeypatch.delenv("S3_BUCKET", raising=False)
    api.configure_s3_uploader(None)
    p = FIXTURES_DIR / "docx" / "docx_01_vanish_body_and_table.docx"
    r = CLIENT.post(
        "/convert?type=bundle&response_type=json",
        files={"file": (p.name, p.read_bytes(), "application/octet-stream")},
    )
    assert r.status_code == 503
    assert "S3_BUCKET" in r.json()["detail"]


def test_bundle_invalid_response_type_returns_422():
    p = FIXTURES_DIR / "docx" / "docx_01_vanish_body_and_table.docx"
    r = CLIENT.post(
        "/convert?type=bundle&response_type=xml",
        files={"file": (p.name, p.read_bytes(), "application/octet-stream")},
    )
    assert r.status_code == 422


def test_s3_config_iam_role_session_token_assume_role_and_client_cache(monkeypatch):
    api.configure_s3_uploader(None)

    # 1) IAM Role mode: S3_BUCKET set, keys blank -> keys stay None (boto3 uses default IAM chain)
    monkeypatch.setenv("S3_BUCKET", "iam-bucket")
    monkeypatch.setenv("S3_REGION", "ap-southeast-1")
    monkeypatch.setenv("S3_ACCESS_KEY_ID", "")
    monkeypatch.setenv("S3_SECRET_ACCESS_KEY", "")
    monkeypatch.setenv("S3_SESSION_TOKEN", "")
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
    monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
    monkeypatch.setenv("S3_ROLE_ARN", "arn:aws:iam::123456789012:role/rpa-s3-writer")
    monkeypatch.setenv("S3_ROLE_EXTERNAL_ID", "ext-123")
    monkeypatch.setenv("S3_ADDRESSING_STYLE", "path")

    cfg = S3Config.from_env()
    assert cfg is not None
    assert cfg.bucket == "iam-bucket"
    assert cfg.region == "ap-southeast-1"
    assert cfg.access_key_id is None
    assert cfg.secret_access_key is None
    assert cfg.session_token is None
    assert cfg.role_arn == "arn:aws:iam::123456789012:role/rpa-s3-writer"
    assert cfg.role_external_id == "ext-123"
    assert cfg.addressing_style == "path"

    # 2) Uploader instance is cached across calls while ENV config is unchanged
    u1 = api._resolve_s3_uploader()
    u2 = api._resolve_s3_uploader()
    assert u1 is not None and u1 is u2

    # 3) Changing ENV automatically invalidates cache & picks up session token
    monkeypatch.setenv("S3_SESSION_TOKEN", "sts-tok-xyz")
    u3 = api._resolve_s3_uploader()
    assert u3 is not None and u3 is not u1
    assert u3.config.session_token == "sts-tok-xyz"
    api.configure_s3_uploader(None)
