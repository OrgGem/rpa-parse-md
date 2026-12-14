"""DOCX XML pre-sanitizer: removes hidden/invisible runs, comments, and tracked deletions."""

import io
import zipfile
from typing import Optional

from lxml import etree

from .common import ParseOptions, RGB, SanitizeReport, WHITE, hex_to_rgb, is_low_contrast

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
W = f"{{{W_NS}}}"

_TARGET_PREFIXES = ("word/document.xml", "word/header", "word/footer", "word/footnotes.xml", "word/endnotes.xml")


def _is_toggle_on(el: Optional[etree._Element]) -> bool:
    if el is None:
        return False
    val = el.get(f"{W}val")
    if val is None:
        return True
    return val.lower() not in ("0", "false", "off")


def _get_shading_bg(el: Optional[etree._Element]) -> Optional[RGB]:
    if el is None:
        return None
    shd = el.find(f"{W}shd")
    if shd is None:
        return None
    fill = shd.get(f"{W}fill")
    if not fill or fill.lower() == "auto":
        return None
    return hex_to_rgb(fill)


def _find_effective_bg(run: etree._Element) -> RGB:
    rpr = run.find(f"{W}rPr")
    bg = _get_shading_bg(rpr)
    if bg is not None:
        return bg

    parent = run.getparent()
    while parent is not None:
        tag = parent.tag
        if tag == f"{W}p":
            bg = _get_shading_bg(parent.find(f"{W}pPr"))
            if bg is not None:
                return bg
        elif tag == f"{W}tc":
            bg = _get_shading_bg(parent.find(f"{W}tcPr"))
            if bg is not None:
                return bg
        parent = parent.getparent()
    return WHITE


def _get_font_pt(rpr: Optional[etree._Element]) -> Optional[float]:
    if rpr is None:
        return None
    for tag in (f"{W}sz", f"{W}szCs"):
        el = rpr.find(tag)
        if el is not None:
            val = el.get(f"{W}val")
            if val:
                try:
                    return float(val) / 2.0  # Word stores font size in half-points
                except ValueError:
                    pass
    return None


def _get_font_rgb(rpr: Optional[etree._Element]) -> Optional[RGB]:
    if rpr is None:
        return None
    color = rpr.find(f"{W}color")
    if color is None:
        return None
    val = color.get(f"{W}val")
    if not val or val.lower() == "auto":
        return None
    return hex_to_rgb(val)


def _has_text(run: etree._Element) -> bool:
    for t in run.findall(f".//{W}t"):
        if t.text and t.text.strip():
            return True
    return False


def _sanitize_xml_part(xml_bytes: bytes, options: ParseOptions, report: SanitizeReport) -> bytes:
    root = etree.fromstring(xml_bytes)

    # 1. Remove tracked deletions, moved-from content, and comment markers
    for tag in (f"{W}del", f"{W}moveFrom"):
        for el in list(root.findall(f".//{tag}")):
            parent = el.getparent()
            if parent is not None:
                parent.remove(el)
                report.hidden_runs += 1

    for tag in (f"{W}commentReference", f"{W}commentRangeStart", f"{W}commentRangeEnd"):
        for el in list(root.findall(f".//{tag}")):
            parent = el.getparent()
            if parent is not None:
                parent.remove(el)

    # 2. Inspect every run (<w:r>) anywhere in body, tables, headers, footers, and textboxes
    for run in list(root.findall(f".//{W}r")):
        if not _has_text(run):
            continue

        rpr = run.find(f"{W}rPr")
        # Also inherit paragraph-level <w:pPr>/<w:rPr>
        p_rpr = None
        parent = run.getparent()
        if parent is not None and parent.tag == f"{W}p":
            ppr = parent.find(f"{W}pPr")
            if ppr is not None:
                p_rpr = ppr.find(f"{W}rPr")

        # Check explicit vanish / webHidden
        is_vanish = (
            _is_toggle_on(rpr.find(f"{W}vanish") if rpr is not None else None)
            or _is_toggle_on(rpr.find(f"{W}webHidden") if rpr is not None else None)
            or _is_toggle_on(p_rpr.find(f"{W}vanish") if p_rpr is not None else None)
            or _is_toggle_on(p_rpr.find(f"{W}webHidden") if p_rpr is not None else None)
        )
        if is_vanish:
            if parent is not None:
                parent.remove(run)
                report.hidden_runs += 1
            continue

        # Check micro-font size
        size_pt = _get_font_pt(rpr)
        if size_pt is None:
            size_pt = _get_font_pt(p_rpr)
        if size_pt is not None and size_pt < options.min_font_pt:
            if parent is not None:
                parent.remove(run)
                report.tiny_font_elements += 1
            continue

        # Check white-on-white / low-contrast color against shading background
        fg_rgb = _get_font_rgb(rpr) or _get_font_rgb(p_rpr)
        bg_rgb = _find_effective_bg(run)
        if is_low_contrast(fg_rgb, bg_rgb, options.min_contrast_ratio):
            if parent is not None:
                parent.remove(run)
                report.low_contrast_elements += 1
            continue

    return etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)


def sanitize_docx(data: bytes, options: ParseOptions, report: SanitizeReport) -> bytes:
    """Return a clean in-memory DOCX with all hidden/invisible runs, deletions, and comments removed."""
    in_buf = io.BytesIO(data)
    out_buf = io.BytesIO()

    with zipfile.ZipFile(in_buf, "r") as zin, zipfile.ZipFile(out_buf, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            name = item.filename
            raw = zin.read(name)

            # Strip comment payloads entirely
            if name.startswith("word/comments") and name.endswith(".xml"):
                try:
                    c_root = etree.fromstring(raw)
                    count = len(c_root.findall(f".//{W}comment"))
                    report.hidden_comments += max(count, 1)
                except Exception:
                    report.hidden_comments += 1
                continue

            if name.endswith(".xml") and name.startswith(_TARGET_PREFIXES):
                raw = _sanitize_xml_part(raw, options, report)

            zout.writestr(item, raw)

    return out_buf.getvalue()
