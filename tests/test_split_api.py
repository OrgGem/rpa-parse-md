"""Tests for POST /convert?type=split (split all, page ranges, chunking, PDF/PNG/MD/PPTX/XLSX, multipart/mixed & S3 JSON)."""

import hashlib
import io
import json
from email.parser import BytesParser
from email.policy import default as email_default_policy
from pathlib import Path

import openpyxl
import pymupdf
import pytest
from fastapi.testclient import TestClient
from pptx import Presentation

from rpa_parse_md import api
from rpa_parse_md.s3_uploader import S3ArtifactUploader, S3Config
from rpa_parse_md.splitter import parse_page_spec

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
CLIENT = TestClient(api.app)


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


def _make_5page_pdf() -> bytes:
    doc = pymupdf.open()
    for i in range(1, 6):
        p = doc.new_page(width=400, height=500)
        p.insert_text((50, 80), f"PDF_PAGE_CONTENT_{i}", fontsize=16, color=(0, 0, 0))
    data = doc.tobytes()
    doc.close()
    return data


def _make_multisheet_xlsx() -> bytes:
    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "Summary"
    ws1["A1"] = "VISIBLE_SHEET_1"
    ws2 = wb.create_sheet("Details")
    ws2["A1"] = "VISIBLE_SHEET_2"
    ws_hide = wb.create_sheet("SecretHidden")
    ws_hide["A1"] = "INJECT_HIDDEN_SHEET"
    ws_hide.sheet_state = "hidden"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_parse_page_spec_variants():
    assert parse_page_spec(None, 5) == [1, 2, 3, 4, 5]
    assert parse_page_spec("", 5) == [1, 2, 3, 4, 5]
    assert parse_page_spec("all", 5) == [1, 2, 3, 4, 5]
    assert parse_page_spec("2", 5) == [2]
    assert parse_page_spec("1, 3-4, 1", 5) == [1, 3, 4]
    assert parse_page_spec("-2", 5) == [1, 2]
    assert parse_page_spec("4-", 5) == [4, 5]

    with pytest.raises(ValueError):
        parse_page_spec("0", 5)
    with pytest.raises(ValueError):
        parse_page_spec("6", 5)
    with pytest.raises(ValueError):
        parse_page_spec("4-2", 5)
    with pytest.raises(ValueError):
        parse_page_spec("abc", 5)


def test_split_pdf_all_default_multipart():
    pdf_bytes = _make_5page_pdf()
    r = CLIENT.post(
        "/convert?type=split&response_type=file",
        files={"file": ("report.pdf", pdf_bytes, "application/pdf")},
    )
    assert r.status_code == 200
    assert r.headers["x-total-pages"] == "5"
    assert r.headers["x-split-count"] == "5"
    assert r.headers["x-output-format"] == "pdf"

    parts = _parse_multipart(r.headers["content-type"], r.content)
    assert "manifest.json" in parts
    for i in range(1, 6):
        key = f"pages/page_{i:03d}.pdf"
        assert key in parts
        mime, sub_pdf = parts[key]
        assert mime == "application/pdf"
        d = pymupdf.open(stream=sub_pdf, filetype="pdf")
        assert len(d) == 1
        assert f"PDF_PAGE_CONTENT_{i}" in d[0].get_text()
        d.close()


def test_split_pdf_selected_pages_and_chunking():
    pdf_bytes = _make_5page_pdf()

    # Specific pages "1,3-4"
    r1 = CLIENT.post(
        "/convert?type=split&response_type=file",
        files={"file": ("report.pdf", pdf_bytes, "application/pdf")},
        data={"pages": "1,3-4"},
    )
    assert r1.status_code == 200
    parts1 = _parse_multipart(r1.headers["content-type"], r1.content)
    assert sorted(k for k in parts1 if k.startswith("pages/")) == [
        "pages/page_001.pdf",
        "pages/page_003.pdf",
        "pages/page_004.pdf",
    ]

    # Chunking: 5 pages with pages_per_chunk=2 -> 3 files (2 + 2 + 1)
    r2 = CLIENT.post(
        "/convert?type=split&response_type=file",
        files={"file": ("report.pdf", pdf_bytes, "application/pdf")},
        data={"pages_per_chunk": "2"},
    )
    assert r2.status_code == 200
    parts2 = _parse_multipart(r2.headers["content-type"], r2.content)
    assert sorted(k for k in parts2 if k.startswith("pages/")) == [
        "pages/page_005.pdf",
        "pages/pages_001-002.pdf",
        "pages/pages_003-004.pdf",
    ]
    d = pymupdf.open(stream=parts2["pages/pages_001-002.pdf"][1], filetype="pdf")
    assert len(d) == 2
    d.close()


def test_split_pdf_as_png_and_safe_md():
    pdf_bytes = _make_5page_pdf()
    r_png = CLIENT.post(
        "/convert?type=split&response_type=file",
        files={"file": ("report.pdf", pdf_bytes, "application/pdf")},
        data={"pages": "2,5", "output_format": "png", "dpi": "96"},
    )
    assert r_png.status_code == 200
    parts = _parse_multipart(r_png.headers["content-type"], r_png.content)
    assert parts["pages/page_002.png"][0] == "image/png"
    assert parts["pages/page_002.png"][1].startswith(b"\x89PNG\r\n\x1a\n")
    assert parts["pages/page_005.png"][1].startswith(b"\x89PNG\r\n\x1a\n")

    # Safe per-page MD on malicious hybrid 2-layer PDF
    mal_pdf = FIXTURES_DIR / "pdf_2layer" / "pdf_2layer_03_hybrid_white_margin_plus_2layer_scan.pdf"
    r_md = CLIENT.post(
        "/convert?type=split&response_type=file",
        files={"file": (mal_pdf.name, mal_pdf.read_bytes(), "application/pdf")},
        data={"output_format": "md"},
    )
    assert r_md.status_code == 200
    md_parts = _parse_multipart(r_md.headers["content-type"], r_md.content)
    p1_md = md_parts["pages/page_001.md"][1].decode("utf-8")
    p2_md = md_parts["pages/page_002.md"][1].decode("utf-8")
    assert "RPA Gem Technology" in p1_md
    assert "INJ_PDF2L_03_WHITE_MARGIN" not in p1_md
    assert "INJ_PDF2L_03_PAGE2_TR3" not in p2_md


def test_split_pptx_and_xlsx_strip_hidden_and_split_cleanly():
    # PPTX fixture has 2 visible slides + 1 hidden slide (show="0") -> split produces 2 clean 1-slide PPTXs
    pptx_path = FIXTURES_DIR / "pptx" / "pptx_01_hidden_slide.pptx"
    r_ppt = CLIENT.post(
        "/convert?type=split&response_type=file",
        files={"file": (pptx_path.name, pptx_path.read_bytes(), "application/octet-stream")},
    )
    assert r_ppt.status_code == 200
    assert r_ppt.headers["x-total-pages"] == "2"
    parts = _parse_multipart(r_ppt.headers["content-type"], r_ppt.content)
    assert "pages/slide_001.pptx" in parts
    assert "pages/slide_002.pptx" in parts
    prs1 = Presentation(io.BytesIO(parts["pages/slide_001.pptx"][1]))
    assert len(prs1.slides) == 1

    # XLSX multi-sheet with 1 hidden sheet -> split produces 2 clean 1-sheet XLSXs
    xlsx_bytes = _make_multisheet_xlsx()
    r_xls = CLIENT.post(
        "/convert?type=split&response_type=file",
        files={"file": ("book.xlsx", xlsx_bytes, "application/octet-stream")},
    )
    assert r_xls.status_code == 200
    assert r_xls.headers["x-total-pages"] == "2"
    xparts = _parse_multipart(r_xls.headers["content-type"], r_xls.content)
    assert "pages/sheet_001_Summary.xlsx" in xparts
    assert "pages/sheet_002_Details.xlsx" in xparts
    wb1 = openpyxl.load_workbook(io.BytesIO(xparts["pages/sheet_001_Summary.xlsx"][1]))
    assert wb1.sheetnames == ["Summary"]
    assert wb1["Summary"]["A1"].value == "VISIBLE_SHEET_1"


def test_split_response_type_json_uploads_to_s3():
    fake_s3 = FakeS3Client()
    api.configure_s3_uploader(S3ArtifactUploader(S3Config(bucket="split-bucket", prefix="splits"), client=fake_s3))
    try:
        r = CLIENT.post(
            "/convert?type=split&response_type=json",
            files={"file": ("five.pdf", _make_5page_pdf(), "application/pdf")},
            data={"pages": "1-3", "output_format": "pdf"},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["total_pages"] == 5
        assert body["selected_pages"] == [1, 2, 3]
        assert body["split_count"] == 3
        names = [f["name"] for f in body["files"]]
        assert names == ["manifest.json", "pages/page_001.pdf", "pages/page_002.pdf", "pages/page_003.pdf"]
        for f in body["files"]:
            assert ("split-bucket", f["key"]) in fake_s3.objects
            assert f["url"].startswith("https://s3.example.local/split-bucket/")
    finally:
        api.configure_s3_uploader(None)


def test_split_invalid_page_spec_returns_400():
    r = CLIENT.post(
        "/convert?type=split&response_type=file",
        files={"file": ("five.pdf", _make_5page_pdf(), "application/pdf")},
        data={"pages": "99"},
    )
    assert r.status_code == 400
