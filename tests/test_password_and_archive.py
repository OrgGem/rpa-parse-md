"""Tests for shared-ENV encrypted_password unlocking (PDF/DOCX/XLSX) and type=archive (ZIP/7Z)."""

import base64
import hashlib
import io
import json
import os
import time
from email.parser import BytesParser
from email.policy import default as email_default_policy
from pathlib import Path

import openpyxl
import py7zr
import pymupdf
import pyzipper
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi.testclient import TestClient
from msoffcrypto.format.ooxml import OOXMLFile

from rpa_parse_md import api
from rpa_parse_md.crypto_utils import (
    ENV_PASSWORD_KEY,
    PasswordConfigError,
    PasswordDecryptError,
    decrypt_password,
    derive_aes256_key,
    encrypt_password,
)
from rpa_parse_md.jobs import JobStore
from rpa_parse_md.s3_uploader import S3ArtifactUploader, S3Config

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
SHARED_SECRET = "shared-env-secret-between-two-services-2026"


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


def _make_locked_pdf(password: str) -> bytes:
    doc = pymupdf.open()
    for i in range(1, 4):
        p = doc.new_page(width=400, height=500)
        p.insert_text((50, 80), f"LOCKED_PDF_PAGE_{i}", fontsize=16, color=(0, 0, 0))
    data = doc.tobytes(
        encryption=pymupdf.PDF_ENCRYPT_AES_256,
        user_pw=password,
        owner_pw=f"owner-{password}",
    )
    doc.close()
    return data


def _encrypt_ooxml(plain_bytes: bytes, password: str) -> bytes:
    out = io.BytesIO()
    f = OOXMLFile(io.BytesIO(plain_bytes))
    f.encrypt(password, out)
    return out.getvalue()


def _make_zip(files: dict[str, bytes], password: str | None = None, aes: bool = True) -> bytes:
    buf = io.BytesIO()
    if password is not None:
        enc = pyzipper.WZ_AES if aes else None
        if enc:
            with pyzipper.AESZipFile(buf, "w", compression=pyzipper.ZIP_DEFLATED, encryption=enc) as z:
                z.setpassword(password.encode("utf-8"))
                for name, data in files.items():
                    z.writestr(name, data)
        else:
            with pyzipper.ZipFile(buf, "w", compression=pyzipper.ZIP_DEFLATED) as z:
                z.setpassword(password.encode("utf-8"))
                for name, data in files.items():
                    z.writestr(name, data)
    else:
        with pyzipper.ZipFile(buf, "w", compression=pyzipper.ZIP_DEFLATED) as z:
            for name, data in files.items():
                z.writestr(name, data)
    return buf.getvalue()


def _make_7z(files: dict[str, bytes], password: str | None = None, encrypt_header: bool = False) -> bytes:
    buf = io.BytesIO()
    with py7zr.SevenZipFile(buf, "w", password=password) as z:
        if encrypt_header and password is not None:
            z.set_encrypted_header(True)
        for name, data in files.items():
            z.writestr(data, name)
    return buf.getvalue()


def _poll_until_done(client: TestClient, job_id: str, timeout_s: float = 10.0):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        r = client.get(f"/download?job_id={job_id}")
        if r.status_code != 202:
            return r
        time.sleep(0.03)
    raise AssertionError(f"Job {job_id} timed out")


def test_password_crypto_formats_and_errors(monkeypatch):
    # 1) Packed AES-256-GCM with passphrase
    token = encrypt_password("P@ssw0rd!TiếngViệt", SHARED_SECRET)
    assert decrypt_password(token, SHARED_SECRET) == "P@ssw0rd!TiếngViệt"

    # 2) Packed AES-256-GCM with 64-hex key
    hex_key = hashlib.sha256(b"raw-32-byte-key").hexdigest()
    tok_hex = encrypt_password("abc-123", hex_key)
    assert decrypt_password(tok_hex, hex_key) == "abc-123"

    # 3) Dot-separated AES-256-GCM (Node.js crypto.createCipheriv layout: iv.ct.tag)
    nonce = os.urandom(12)
    ct_tag = AESGCM(derive_aes256_key(SHARED_SECRET)).encrypt(nonce, b"node-secret-pw", None)
    ct, tag = ct_tag[:-16], ct_tag[-16:]
    dot_token = ".".join(base64.urlsafe_b64encode(p).decode("ascii").rstrip("=") for p in (nonce, ct, tag))
    assert decrypt_password(dot_token, SHARED_SECRET) == "node-secret-pw"
    assert decrypt_password(f"aes256gcm:{dot_token}", SHARED_SECRET) == "node-secret-pw"

    # 4) Fernet token with derived key & raw Fernet key
    fernet_key = Fernet.generate_key().decode("ascii")
    ftok = Fernet(fernet_key.encode("ascii")).encrypt(b"fernet-pw").decode("ascii")
    assert decrypt_password(ftok, fernet_key) == "fernet-pw"

    # 5) Wrong shared secret fails with PasswordDecryptError
    try:
        decrypt_password(token, "wrong-shared-key")
        raise AssertionError("Expected PasswordDecryptError")
    except PasswordDecryptError:
        pass

    # 6) Missing ENV fails with PasswordConfigError (HTTP 503 on API)
    monkeypatch.delenv(ENV_PASSWORD_KEY, raising=False)
    try:
        decrypt_password(token)
        raise AssertionError("Expected PasswordConfigError")
    except PasswordConfigError:
        pass

    client = TestClient(api.app)
    r503 = client.post(
        "/convert?type=parse",
        files={"file": ("locked.pdf", _make_locked_pdf("pw"), "application/pdf")},
        data={"encrypted_password": token},
    )
    assert r503.status_code == 503
    assert ENV_PASSWORD_KEY in r503.json()["detail"]


def test_locked_pdf_parse_bundle_and_split_with_encrypted_password(monkeypatch):
    monkeypatch.setenv(ENV_PASSWORD_KEY, SHARED_SECRET)
    client = TestClient(api.app)

    h = client.get("/health")
    assert h.status_code == 200
    assert h.json()["password_key_configured"] is True

    locked_pdf = _make_locked_pdf("pdf-secret-42")
    good_tok = encrypt_password("pdf-secret-42", SHARED_SECRET)
    wrong_tok = encrypt_password("wrong-pw", SHARED_SECRET)

    # Missing password -> 400
    r_missing = client.post(
        "/convert?type=parse",
        files={"file": ("secret.pdf", locked_pdf, "application/pdf")},
    )
    assert r_missing.status_code == 400
    assert "password-protected" in r_missing.json()["detail"]

    # Wrong encrypted_password -> 400
    r_wrong = client.post(
        "/convert?type=parse",
        files={"file": ("secret.pdf", locked_pdf, "application/pdf")},
        data={"encrypted_password": wrong_tok},
    )
    assert r_wrong.status_code == 400
    assert "Incorrect password" in r_wrong.json()["detail"]

    # Correct encrypted_password -> parse works!
    r_parse = client.post(
        "/convert?type=parse",
        files={"file": ("secret.pdf", locked_pdf, "application/pdf")},
        data={"encrypted_password": good_tok},
    )
    assert r_parse.status_code == 200
    body = r_parse.json()
    assert body["password_used"] is True
    assert "LOCKED_PDF_PAGE_1" in body["markdown"]
    assert "LOCKED_PDF_PAGE_3" in body["markdown"]

    # Correct encrypted_password -> split works and produces unlocked pages!
    r_split = client.post(
        "/convert?type=split&response_type=file",
        files={"file": ("secret.pdf", locked_pdf, "application/pdf")},
        data={"encrypted_password": good_tok, "pages": "1,3"},
    )
    assert r_split.status_code == 200
    assert r_split.headers["x-password-used"] == "true"
    parts = _parse_multipart(r_split.headers["content-type"], r_split.content)
    d = pymupdf.open(stream=parts["pages/page_003.pdf"][1], filetype="pdf")
    assert not d.needs_pass
    assert "LOCKED_PDF_PAGE_3" in d[0].get_text()
    d.close()

    # Correct encrypted_password -> bundle works!
    r_bundle = client.post(
        "/convert?type=bundle&response_type=file",
        files={"file": ("secret.pdf", locked_pdf, "application/pdf")},
        data={"encrypted_password": good_tok},
    )
    assert r_bundle.status_code == 200
    assert r_bundle.headers["x-password-used"] == "true"
    bparts = _parse_multipart(r_bundle.headers["content-type"], r_bundle.content)
    assert "LOCKED_PDF_PAGE_2" in bparts["document.md"][1].decode("utf-8")


def test_locked_docx_and_xlsx_unlocked_and_sanitized(monkeypatch):
    monkeypatch.setenv(ENV_PASSWORD_KEY, SHARED_SECRET)
    client = TestClient(api.app)

    # 1) Password-locked malicious DOCX fixture -> unlocked AND hidden text still stripped!
    docx_raw = (FIXTURES_DIR / "docx" / "docx_01_vanish_body_and_table.docx").read_bytes()
    locked_docx = _encrypt_ooxml(docx_raw, "office-pass!")

    r_no_pw = client.post(
        "/convert?type=parse",
        files={"file": ("locked.docx", locked_docx, "application/octet-stream")},
    )
    assert r_no_pw.status_code == 400

    r_ok = client.post(
        "/convert?type=parse",
        files={"file": ("locked.docx", locked_docx, "application/octet-stream")},
        data={"encrypted_password": encrypt_password("office-pass!", SHARED_SECRET)},
    )
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert body["password_used"] is True
    assert "RPA Gem Technology" in body["markdown"]
    assert "INJ_DOCX_01_VANISH_BODY" not in body["markdown"]
    assert body["report"]["has_hidden_content"] is True

    # 2) Password-locked XLSX -> unlocked AND split into clean visible sheets
    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "Public"
    ws1["A1"] = "SAFE_CELL"
    ws2 = wb.create_sheet("Hidden")
    ws2["A1"] = "HIDDEN_INJ"
    ws2.sheet_state = "hidden"
    xbuf = io.BytesIO()
    wb.save(xbuf)
    locked_xlsx = _encrypt_ooxml(xbuf.getvalue(), "xls-pass")

    r_x = client.post(
        "/convert?type=split&response_type=file",
        files={"file": ("locked.xlsx", locked_xlsx, "application/octet-stream")},
        data={"encrypted_password": encrypt_password("xls-pass", SHARED_SECRET)},
    )
    assert r_x.status_code == 200
    assert r_x.headers["x-password-used"] == "true"
    assert r_x.headers["x-total-pages"] == "1"
    xparts = _parse_multipart(r_x.headers["content-type"], r_x.content)
    assert "pages/sheet_001_Public.xlsx" in xparts


def test_archive_zip_plain_aes256_and_zip_slip_guard(monkeypatch):
    monkeypatch.setenv(ENV_PASSWORD_KEY, SHARED_SECRET)
    client = TestClient(api.app)

    # 1) Plain ZIP with traversal attempt '../../evil.txt' normalized safely
    plain_zip = _make_zip(
        {
            "docs/readme.md": b"# Hello Zip",
            "../../evil.txt": b"safe-payload",
        }
    )
    r_plain = client.post(
        "/convert?type=archive&response_type=file",
        files={"file": ("pack.zip", plain_zip, "application/zip")},
    )
    assert r_plain.status_code == 200
    assert r_plain.headers["x-file-type"] == "zip"
    assert r_plain.headers["x-password-used"] == "false"
    assert r_plain.headers["x-file-count"] == "2"
    parts = _parse_multipart(r_plain.headers["content-type"], r_plain.content)
    assert "manifest.json" in parts
    assert parts["files/docs/readme.md"][1] == b"# Hello Zip"
    assert parts["files/evil.txt"][1] == b"safe-payload"

    # 2) AES-256 encrypted ZIP
    aes_zip = _make_zip(
        {"a/one.txt": b"file-1", "b/two.json": b'{"ok":true}'},
        password="zip-aes-password",
        aes=True,
    )
    assert (
        client.post(
            "/convert?type=archive",
            files={"file": ("sec.zip", aes_zip, "application/zip")},
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/convert?type=archive",
            files={"file": ("sec.zip", aes_zip, "application/zip")},
            data={"encrypted_password": encrypt_password("bad-pw", SHARED_SECRET)},
        ).status_code
        == 400
    )

    r_aes = client.post(
        "/convert?type=archive&response_type=file",
        files={"file": ("sec.zip", aes_zip, "application/zip")},
        data={"encrypted_password": encrypt_password("zip-aes-password", SHARED_SECRET)},
    )
    assert r_aes.status_code == 200
    assert r_aes.headers["x-password-used"] == "true"
    aparts = _parse_multipart(r_aes.headers["content-type"], r_aes.content)
    assert aparts["files/a/one.txt"][1] == b"file-1"
    assert aparts["files/b/two.json"][1] == b'{"ok":true}'
    manifest = json.loads(aparts["manifest.json"][1].decode("utf-8"))
    assert manifest["archive_type"] == "zip"
    assert manifest["password_used"] is True
    assert manifest["file_count"] == 2


def test_archive_7z_plain_encrypted_body_and_encrypted_header(monkeypatch):
    monkeypatch.setenv(ENV_PASSWORD_KEY, SHARED_SECRET)
    client = TestClient(api.app)

    files = {"nested/hello.txt": b"Hello 7Z!", "data.csv": b"k,v\na,1\n"}

    # 1) Plain 7z
    r0 = client.post(
        "/convert?type=archive",
        files={"file": ("plain.7z", _make_7z(files), "application/x-7z-compressed")},
    )
    assert r0.status_code == 200
    assert r0.headers["x-file-type"] == "7z"
    assert r0.headers["x-password-used"] == "false"
    p0 = _parse_multipart(r0.headers["content-type"], r0.content)
    assert p0["files/nested/hello.txt"][1] == b"Hello 7Z!"
    assert p0["files/data.csv"][1] == b"k,v\na,1\n"

    # 2) Encrypted body AND encrypted header 7z
    for enc_hdr in (False, True):
        raw_7z = _make_7z(files, password="7z-secret-pw", encrypt_header=enc_hdr)

        # No password -> 400
        r_none = client.post(
            "/convert?type=archive",
            files={"file": ("locked.7z", raw_7z, "application/x-7z-compressed")},
        )
        assert r_none.status_code == 400

        # Wrong password -> 400
        r_wrong = client.post(
            "/convert?type=archive",
            files={"file": ("locked.7z", raw_7z, "application/x-7z-compressed")},
            data={"encrypted_password": encrypt_password("wrong-7z", SHARED_SECRET)},
        )
        assert r_wrong.status_code == 400

        # Valid password -> 200
        r_ok = client.post(
            "/convert?type=archive",
            files={"file": ("locked.7z", raw_7z, "application/x-7z-compressed")},
            data={"encrypted_password": encrypt_password("7z-secret-pw", SHARED_SECRET)},
        )
        assert r_ok.status_code == 200
        assert r_ok.headers["x-file-type"] == "7z"
        assert r_ok.headers["x-password-used"] == "true"
        pok = _parse_multipart(r_ok.headers["content-type"], r_ok.content)
        assert pok["files/nested/hello.txt"][1] == b"Hello 7Z!"


def test_archive_polling_single_file_download_and_s3_json(monkeypatch, tmp_path):
    monkeypatch.setenv(ENV_PASSWORD_KEY, SHARED_SECRET)
    prev_store = api._job_store
    api.configure_job_store(JobStore(storage_dir=tmp_path / "arc_jobs", ttl_seconds=3600.0))
    fake_s3 = FakeS3Client()
    api.configure_s3_uploader(S3ArtifactUploader(S3Config(bucket="arc-bucket", prefix="extracted"), client=fake_s3))

    raw_7z = _make_7z({"nested/note.txt": b"polling-7z-note", "root.bin": b"\x00\x01\x02"}, password="pw7", encrypt_header=True)
    raw_zip = _make_zip({"f1.txt": b"zip-s3-1", "f2.txt": b"zip-s3-2"}, password="pwz", aes=True)

    try:
        with TestClient(api.app) as client:
            # 1) Polling 7z -> download full multipart AND individual file
            sub = client.post(
                "/convert?type=archive&response_type=file&mode=polling",
                files={"file": ("bundle.7z", raw_7z, "application/x-7z-compressed")},
                data={"encrypted_password": encrypt_password("pw7", SHARED_SECRET)},
            )
            assert sub.status_code == 202
            jid = sub.json()["job_id"]

            dl = _poll_until_done(client, jid)
            assert dl.status_code == 200
            assert dl.headers["x-file-type"] == "7z"
            assert dl.headers["x-password-used"] == "true"

            single = client.get(f"/download?job_id={jid}&file=files/nested/note.txt")
            assert single.status_code == 200
            assert single.content == b"polling-7z-note"

            # 2) Archive with response_type=json uploads all extracted files to S3
            r_s3 = client.post(
                "/convert?type=archive&response_type=json",
                files={"file": ("bundle.zip", raw_zip, "application/zip")},
                data={"encrypted_password": encrypt_password("pwz", SHARED_SECRET)},
            )
            assert r_s3.status_code == 200
            body = r_s3.json()
            assert body["file_type"] == "zip"
            assert body["password_used"] is True
            assert body["file_count"] == 2
            names = [f["name"] for f in body["files"]]
            assert names == ["manifest.json", "files/f1.txt", "files/f2.txt"]
            for f in body["files"]:
                assert ("arc-bucket", f["key"]) in fake_s3.objects
    finally:
        api.configure_s3_uploader(None)
        api.configure_job_store(prev_store)


def test_archive_zip_bomb_total_size_limit(monkeypatch):
    monkeypatch.setenv("ARCHIVE_MAX_TOTAL_BYTES", "50")
    client = TestClient(api.app)
    big_zip = _make_zip({"big.txt": b"A" * 500})
    r = client.post(
        "/convert?type=archive",
        files={"file": ("bomb.zip", big_zip, "application/zip")},
    )
    assert r.status_code == 400
    assert "ARCHIVE_MAX_TOTAL_BYTES" in r.json()["detail"]
