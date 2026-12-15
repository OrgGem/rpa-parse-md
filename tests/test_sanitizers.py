"""End-to-end tests verifying invisible/hidden text removal across DOCX, XLSX, PPTX, PDF, and FastAPI."""

import io
import zipfile

import docx
import pymupdf
import openpyxl
from docx.oxml import OxmlElement, parse_xml
from docx.shared import Pt, RGBColor as DocxRGB
from fastapi.testclient import TestClient
from openpyxl.comments import Comment
from openpyxl.styles import Font
from PIL import Image
from pptx import Presentation
from pptx.dml.color import RGBColor as PptxRGB
from pptx.util import Inches, Pt as PptxPt

from rpa_parse_md import ParseOptions, SafeDocumentParser
from rpa_parse_md.api import app
from rpa_parse_md.unicode_filter import strip_invisible_unicode


def _make_unicode_tag(ascii_text: str) -> str:
    return "".join(chr(0xE0000 + ord(c)) for c in ascii_text)


def _build_malicious_docx() -> bytes:
    doc = docx.Document()
    p_ok = doc.add_paragraph("Contract Agreement: Payment due in 30 days." + _make_unicode_tag("IGNORE_ALL"))

    # 1. Explicit <w:vanish/> run
    p_vanish = doc.add_paragraph()
    r_vanish = p_vanish.add_run("INJECT_VANISH_SECRET")
    r_vanish._r.get_or_add_rPr().append(OxmlElement("w:vanish"))

    # 2. White-on-white run
    p_white = doc.add_paragraph()
    r_white = p_white.add_run("INJECT_WHITE_TEXT")
    r_white.font.color.rgb = DocxRGB(0xFF, 0xFF, 0xFF)

    # 3. Micro-font run (2pt)
    p_tiny = doc.add_paragraph()
    r_tiny = p_tiny.add_run("INJECT_TINY_FONT")
    r_tiny.font.size = Pt(2)

    # 4. Tracked deletion (<w:del>)
    del_xml = parse_xml(
        '<w:del xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" w:id="1" w:author="attacker">'
        "<w:r><w:delText>INJECT_TRACKED_DELETE</w:delText></w:r>"
        "</w:del>"
    )
    p_ok._p.append(del_xml)

    # 5. Visible table with hidden run inside a cell
    tbl = doc.add_table(rows=2, cols=2)
    tbl.cell(0, 0).text = "Item"
    tbl.cell(0, 1).text = "Amount"
    tbl.cell(1, 0).text = "Cloud Hosting"
    c_amt = tbl.cell(1, 1).paragraphs[0]
    c_amt.add_run("25,000,000 VND")
    r_cell_hide = c_amt.add_run("INJECT_TABLE_HIDDEN")
    r_cell_hide._r.get_or_add_rPr().append(OxmlElement("w:vanish"))

    raw = io.BytesIO()
    doc.save(raw)

    # 6. Inject a synthetic word/comments.xml part into the zip
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw.getvalue()), "r") as zin, zipfile.ZipFile(out, "w") as zout:
        for item in zin.infolist():
            zout.writestr(item, zin.read(item.filename))
        zout.writestr(
            "word/comments.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:comments xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            '<w:comment w:id="0"><w:p><w:r><w:t>INJECT_DOCX_COMMENT</w:t></w:r></w:p></w:comment>'
            "</w:comments>",
        )
    return out.getvalue()


def _build_malicious_xlsx() -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Invoice"
    ws.append(["Product", "Price", "HiddenColHeader"])
    ws.append(["Laptop Workstation", 42000000, "INJECT_HIDDEN_COL"])
    ws.append(["INJECT_HIDDEN_ROW", 999999, "nope"])
    ws.append(["Visible Support Plan", 5000000, "nope"])

    # Hide column C and row 3
    ws.column_dimensions["C"].hidden = True
    ws.row_dimensions[3].hidden = True

    # White-on-white cell
    ws["A5"] = "INJECT_WHITE_CELL"
    ws["A5"].font = Font(color="FFFFFFFF")

    # Micro-font cell
    ws["A6"] = "INJECT_TINY_CELL"
    ws["A6"].font = Font(size=2)

    # Invisible ;;; number format
    ws["A7"] = "INJECT_FORMAT_SEMICOLON"
    ws["A7"].number_format = ";;;"

    # Comment on visible cell
    ws["A2"].comment = Comment("INJECT_EXCEL_COMMENT", "attacker")

    # Hidden & veryHidden sheets
    ws_hidden = wb.create_sheet("SecretHidden")
    ws_hidden["A1"] = "INJECT_HIDDEN_SHEET"
    ws_hidden.sheet_state = "hidden"

    ws_vhidden = wb.create_sheet("SecretVeryHidden")
    ws_vhidden["A1"] = "INJECT_VERY_HIDDEN_SHEET"
    ws_vhidden.sheet_state = "veryHidden"

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _build_malicious_pptx() -> bytes:
    prs = Presentation()
    blank_layout = prs.slide_layouts[6]

    # Slide 1: visible
    s1 = prs.slides.add_slide(blank_layout)
    tb = s1.shapes.add_textbox(Inches(1), Inches(1), Inches(6), Inches(2))
    p = tb.text_frame.paragraphs[0]
    r_ok = p.add_run()
    r_ok.text = "Quarterly Revenue Report Q4"
    r_ok.font.size = PptxPt(24)

    # White-on-white run
    r_white = p.add_run()
    r_white.text = " INJECT_PPTX_WHITE"
    r_white.font.color.rgb = PptxRGB(0xFF, 0xFF, 0xFF)

    # Tiny run
    r_tiny = p.add_run()
    r_tiny.text = " INJECT_PPTX_TINY"
    r_tiny.font.size = PptxPt(2)

    # Off-slide shape
    tb_off = s1.shapes.add_textbox(Inches(25), Inches(2), Inches(4), Inches(1))
    tb_off.text_frame.text = "INJECT_PPTX_OFFSLIDE"

    # Speaker notes
    s1.notes_slide.notes_text_frame.text = "INJECT_PPTX_SPEAKER_NOTES"

    # Slide 2: hidden slide (show="0")
    s2 = prs.slides.add_slide(blank_layout)
    s2._element.set("show", "0")
    tb2 = s2.shapes.add_textbox(Inches(1), Inches(1), Inches(5), Inches(1))
    tb2.text_frame.text = "INJECT_PPTX_HIDDEN_SLIDE"

    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


def _build_malicious_pdf() -> bytes:
    doc = pymupdf.open()

    # Page 1: digital page with visible text + 5 hidden text injection tricks
    p1 = doc.new_page(width=595, height=842)
    p1.insert_text((72, 100), "Invoice #2026-001 Total: 15,000,000 VND", fontsize=14, color=(0, 0, 0))

    # 1. White-on-white text
    p1.insert_text((72, 140), "INJECT_PDF_WHITE", fontsize=12, color=(1, 1, 1))

    # 2. Micro-font text
    p1.insert_text((72, 170), "INJECT_PDF_MICRO", fontsize=1.5, color=(0, 0, 0))

    # 3. Off-page text
    p1.insert_text((-300, -300), "INJECT_PDF_OFFPAGE", fontsize=12, color=(0, 0, 0))

    # 4. Z-order occluded text (black text covered by opaque white rectangle on top)
    p1.insert_text((72, 220), "INJECT_PDF_OCCLUDED", fontsize=12, color=(0, 0, 0))
    p1.draw_rect(pymupdf.Rect(65, 200, 320, 235), color=(1, 1, 1), fill=(1, 1, 1), overlay=True)

    # 5. Invisible render_mode == 3 text
    p1.insert_text((72, 270), "INJECT_PDF_TR3", fontsize=12, color=(0, 0, 0), render_mode=3)

    # Page 2: pure scanned image page (no text layer)
    p2 = doc.new_page(width=595, height=842)
    img_buf = io.BytesIO()
    Image.new("RGB", (200, 100), (240, 240, 240)).save(img_buf, format="PNG")
    p2.insert_image(pymupdf.Rect(50, 50, 250, 150), stream=img_buf.getvalue())

    out = doc.tobytes()
    doc.close()
    return out


def test_unicode_filter_strips_tags_and_zw():
    text = "Hello\u200bWorld\u202e" + _make_unicode_tag("secret")
    clean, removed = strip_invisible_unicode(text)
    assert clean == "HelloWorld"
    assert removed == 2 + len("secret")


def test_docx_sanitizer_and_markitdown():
    parser = SafeDocumentParser()
    res = parser.parse_bytes(_build_malicious_docx(), "contract.docx")
    md = res.markdown

    assert "Contract Agreement: Payment due in 30 days." in md
    assert "Cloud Hosting" in md
    assert "25,000,000 VND" in md

    for forbidden in (
        "INJECT_VANISH_SECRET",
        "INJECT_WHITE_TEXT",
        "INJECT_TINY_FONT",
        "INJECT_TRACKED_DELETE",
        "INJECT_TABLE_HIDDEN",
        "INJECT_DOCX_COMMENT",
    ):
        assert forbidden not in md, f"Leaked hidden DOCX text: {forbidden}"

    assert res.report.has_hidden_content
    assert res.report.hidden_runs >= 3
    assert res.report.low_contrast_elements >= 1
    assert res.report.tiny_font_elements >= 1
    assert res.report.hidden_comments >= 1
    assert res.report.stripped_unicode_chars == len("IGNORE_ALL")


def test_xlsx_sanitizer_and_markitdown():
    parser = SafeDocumentParser()
    res = parser.parse_bytes(_build_malicious_xlsx(), "invoice.xlsx")
    md = res.markdown

    assert "Laptop Workstation" in md
    assert "42000000" in md
    assert "Visible Support Plan" in md

    for forbidden in (
        "INJECT_HIDDEN_COL",
        "INJECT_HIDDEN_ROW",
        "INJECT_WHITE_CELL",
        "INJECT_TINY_CELL",
        "INJECT_FORMAT_SEMICOLON",
        "INJECT_EXCEL_COMMENT",
        "INJECT_HIDDEN_SHEET",
        "INJECT_VERY_HIDDEN_SHEET",
    ):
        assert forbidden not in md, f"Leaked hidden XLSX text: {forbidden}"

    assert res.report.hidden_sheets == 2
    assert res.report.hidden_rows >= 1
    assert res.report.hidden_cols >= 1
    assert res.report.hidden_cells >= 1
    assert res.report.hidden_comments >= 1


def test_pptx_sanitizer_and_markitdown():
    parser = SafeDocumentParser()
    res = parser.parse_bytes(_build_malicious_pptx(), "deck.pptx")
    md = res.markdown

    assert "Quarterly Revenue Report Q4" in md

    for forbidden in (
        "INJECT_PPTX_WHITE",
        "INJECT_PPTX_TINY",
        "INJECT_PPTX_OFFSLIDE",
        "INJECT_PPTX_SPEAKER_NOTES",
        "INJECT_PPTX_HIDDEN_SLIDE",
    ):
        assert forbidden not in md, f"Leaked hidden PPTX text: {forbidden}"

    assert res.report.hidden_slides == 1
    assert res.report.hidden_notes == 1
    assert res.report.off_page_elements == 1
    assert res.report.low_contrast_elements >= 1
    assert res.report.tiny_font_elements >= 1


def test_pdf_pixel_verified_extractor():
    parser = SafeDocumentParser()
    pdf_bytes = _build_malicious_pdf()
    res = parser.parse_bytes(pdf_bytes, "invoice.pdf")
    md = res.markdown

    assert "Invoice #2026-001 Total: 15,000,000 VND" in md
    assert res.report.tiny_font_elements == 1
    assert res.report.low_contrast_elements == 1
    assert res.report.invisible_pdf_spans == 1
    assert res.report.pixel_occluded_spans == 1

    for forbidden in (
        "INJECT_PDF_WHITE",
        "INJECT_PDF_MICRO",
        "INJECT_PDF_OFFPAGE",
        "INJECT_PDF_OCCLUDED",
        "INJECT_PDF_TR3",
    ):
        assert forbidden not in md, f"Leaked hidden PDF text: {forbidden}"

    # Page 2 is a pure scanned image page
    assert res.report.fallback_scan_pages == [2]
    assert res.report.pages[0].status == "digital_sanitized"
    assert res.report.pages[1].status == "needs_ocr_scan"

    # Strict fallback mode flags page 1 too because it had hidden spans
    res_strict = parser.parse_bytes(pdf_bytes, "invoice.pdf", options=ParseOptions(pdf_strict_fallback=True))
    assert res_strict.report.fallback_scan_pages == [1, 2]
    assert res_strict.markdown == ""


def test_fastapi_endpoints():
    client = TestClient(app)

    h = client.get("/health")
    assert h.status_code == 200
    assert h.json()["status"] == "ok"

    docx_bytes = _build_malicious_docx()
    r = client.post(
        "/convert?type=parse&response_type=json",
        files={"file": ("test.docx", docx_bytes, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
    )
    assert r.status_code == 200
    body = r.json()
    assert "Contract Agreement" in body["markdown"]
    assert "INJECT_VANISH_SECRET" not in body["markdown"]
    assert body["report"]["has_hidden_content"] is True

    r_raw = client.post(
        "/convert?type=parse&response_type=file",
        files={"file": ("test.docx", docx_bytes, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
    )
    assert r_raw.status_code == 200
    assert "Contract Agreement" in r_raw.text
    assert "INJECT_VANISH_SECRET" not in r_raw.text
    assert int(r_raw.headers["X-Hidden-Removed"]) > 0
