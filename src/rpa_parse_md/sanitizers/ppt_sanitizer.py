"""Pure-Python legacy .ppt (MS-PPT OLE2) sanitizer & Markdown extractor using olefile.

Parses Microsoft PowerPoint 97-2003 binary record trees directly without LibreOffice:
  - RT_DocumentAtom (0x03E9)         : slide dimensions in master coordinates (5760x4320 default)
  - RT_Slide (0x03EE)                : slide container; checks RT_SlideShowSlideInfoAtom (0x03F9)
                                       hidden flag (0x0004) to skip hidden slides completely
  - RT_Notes (0x03F0)                : skips speaker notes completely
  - OfficeArtSpContainer (0xF004)    : checks OfficeArtClientAnchor (0xF010) bounds to drop off-slide shapes,
                                       reads OfficeArtFOPT (0xF00B) fillColor (0x0181) for shape background
  - RT_TextCharsAtom (0x0FA0) / RT_TextBytesAtom (0x0FA8) + RT_StyleTextPropAtom (0x0FA1):
                                       evaluates character formatting runs (fontSize < min_font_pt,
                                       ColorIndexStruct RGB vs shape/slide background)
"""

import io
import struct
from typing import Iterator, Optional

import olefile

from .common import ParseOptions, RGB, SanitizeReport, WHITE, is_low_contrast

# MS-PPT Record Types
RT_DOCUMENT = 0x03E8
RT_DOCUMENT_ATOM = 0x03E9
RT_SLIDE = 0x03EE
RT_NOTES = 0x03F0
RT_SLIDESHOW_INFO_ATOM = 0x03F9
RT_PPDRAWING = 0x040C
RT_TEXT_CHARS_ATOM = 0x0FA0
RT_STYLE_TEXT_PROP_ATOM = 0x0FA1
RT_TEXT_BYTES_ATOM = 0x0FA8

# OfficeArt Record Types
OA_DG_CONTAINER = 0xF002
OA_SPGR_CONTAINER = 0xF003
OA_SP_CONTAINER = 0xF004
OA_FOPT = 0xF00B
OA_CLIENT_TEXTBOX = 0xF00D
OA_CLIENT_ANCHOR = 0xF010


def _iter_records(buf: bytes, start: int = 0, end: Optional[int] = None) -> Iterator[tuple[int, int, int, int, int]]:
    """Yield (rec_ver, rec_inst, rec_type, payload_start, payload_end) for sequential MS-PPT records."""
    pos = start
    limit = len(buf) if end is None else min(end, len(buf))
    while pos + 8 <= limit:
        ver_inst, rec_type, rec_len = struct.unpack_from("<HHI", buf, pos)
        if ver_inst == 0 and rec_type == 0 and rec_len == 0:
            break
        rec_ver = ver_inst & 0x000F
        rec_inst = (ver_inst >> 4) & 0x0FFF
        p_start = pos + 8
        p_end = p_start + rec_len
        if p_end > limit:
            break
        yield rec_ver, rec_inst, rec_type, p_start, p_end
        pos = p_end


def _parse_fopt_fill_rgb(buf: bytes, start: int, end: int, prop_count: int) -> Optional[RGB]:
    """Read OfficeArtFOPT property 0x0181 (fillColor) when solid fill is enabled."""
    pos = start
    fill_rgb: Optional[RGB] = None
    no_fill = False
    for _ in range(prop_count):
        if pos + 6 > end:
            break
        prop_id, prop_val = struct.unpack_from("<HI", buf, pos)
        pos += 6
        pid = prop_id & 0x3FFF
        if pid == 0x0181:  # fillColor (COLORREF 0x00BBGGRR, high byte 0x00 or 0x02 for RGB)
            flag = (prop_val >> 24) & 0xFF
            if flag in (0x00, 0x02):
                fill_rgb = (prop_val & 0xFF, (prop_val >> 8) & 0xFF, (prop_val >> 16) & 0xFF)
        elif pid == 0x01BF:  # fNoFillHitTest / fFilled (bit 4 = fFilled, bit 20 = fUsefFilled)
            if (prop_val & 0x00100000) and not (prop_val & 0x00000010):
                no_fill = True
    return None if no_fill else fill_rgb


def _parse_client_anchor(buf: bytes, start: int, end: int) -> Optional[tuple[int, int, int, int]]:
    """Parse OfficeArtClientAnchor -> (left, top, right, bottom) in master coordinates."""
    length = end - start
    if length == 8:
        # SmallClientAnchor: 4x int16 (top, left, right, bottom)
        top, left, right, bottom = struct.unpack_from("<hhhh", buf, start)
        return (left, top, right, bottom)
    if length >= 16:
        # LargeClientAnchor: 4x int32 (top, left, right, bottom)
        top, left, right, bottom = struct.unpack_from("<iiii", buf, start)
        return (left, top, right, bottom)
    return None


def _is_off_slide(anchor: Optional[tuple[int, int, int, int]], slide_w: int, slide_h: int) -> bool:
    if anchor is None:
        return False
    left, top, right, bottom = anchor
    if right <= left or bottom <= top:
        return True
    if left >= slide_w or top >= slide_h or right <= 0 or bottom <= 0:
        return True
    return False


def _parse_style_cf_runs(
    style_buf: bytes,
    text_len: int,
) -> list[tuple[int, Optional[float], Optional[RGB]]]:
    """Parse RT_StyleTextPropAtom paragraph runs (skip) + CFRun list -> [(count, font_pt, fg_rgb), ...]."""
    pos = 0
    n = len(style_buf)
    # 1. Skip TextPFRun entries covering text_len + 1 characters
    covered = 0
    while covered < text_len + 1 and pos + 6 <= n:
        count = struct.unpack_from("<I", style_buf, pos)[0]
        pos += 4
        # indentLevel (uint16) + pfMasks (uint32)
        if pos + 6 > n:
            break
        _indent = struct.unpack_from("<H", style_buf, pos)[0]
        masks = struct.unpack_from("<I", style_buf, pos + 2)[0]
        pos += 6
        # Skip optional PF fields according to MS-PPT TextPFException bitmask
        if masks & 0x0000000F:  # bulletFlags
            pos += 2
        if masks & 0x00000080:  # bulletChar
            pos += 2
        if masks & 0x00000010:  # bulletFontRef
            pos += 2
        if masks & 0x00000040:  # bulletSize
            pos += 2
        if masks & 0x00000020:  # bulletColor
            pos += 4
        if masks & 0x00000800:  # textAlignment
            pos += 2
        if masks & 0x00001000:  # lineSpacing
            pos += 2
        if masks & 0x00002000:  # spaceBefore
            pos += 2
        if masks & 0x00004000:  # spaceAfter
            pos += 2
        if masks & 0x00000100:  # leftMargin
            pos += 2
        if masks & 0x00000400:  # indent
            pos += 2
        if masks & 0x00008000:  # defaultTabSize
            pos += 2
        if masks & 0x00100000:  # tabStops (2-byte count + count*4 bytes)
            if pos + 2 <= n:
                tcnt = struct.unpack_from("<H", style_buf, pos)[0]
                pos += 2 + tcnt * 4
        if masks & 0x00010000:  # fontAlign
            pos += 2
        if masks & 0x000E0000:  # wrapFlags
            pos += 2
        if masks & 0x00200000:  # textDirection
            pos += 2
        covered += max(count, 1)

    # 2. Parse TextCFRun entries covering text_len characters
    cf_runs: list[tuple[int, Optional[float], Optional[RGB]]] = []
    covered = 0
    while covered < text_len and pos + 8 <= n:
        count = struct.unpack_from("<I", style_buf, pos)[0]
        masks = struct.unpack_from("<I", style_buf, pos + 4)[0]
        pos += 8

        font_pt: Optional[float] = None
        fg_rgb: Optional[RGB] = None

        if masks & 0x0000FFFF:  # cfStyle flags (2 bytes)
            pos += 2
        if masks & 0x00010000:  # fontRef (2 bytes)
            pos += 2
        if masks & 0x00200000:  # oldEAFontRef (2 bytes)
            pos += 2
        if masks & 0x00400000:  # ansiFontRef (2 bytes)
            pos += 2
        if masks & 0x00800000:  # symbolFontRef (2 bytes)
            pos += 2
        if masks & 0x00020000:  # fontSize (2 bytes, integer points)
            if pos + 2 <= n:
                font_pt = float(struct.unpack_from("<H", style_buf, pos)[0])
            pos += 2
        if masks & 0x00040000:  # color (ColorIndexStruct: r, g, b, index)
            if pos + 4 <= n:
                r, g, b, idx = style_buf[pos], style_buf[pos + 1], style_buf[pos + 2], style_buf[pos + 3]
                if idx == 0xFE:  # 0xFE = explicit sRGB color
                    fg_rgb = (r, g, b)
            pos += 4
        if masks & 0x00080000:  # position (2 bytes)
            pos += 2

        cf_runs.append((count, font_pt, fg_rgb))
        covered += max(count, 1)

    return cf_runs


def _extract_textbox_text(
    buf: bytes,
    start: int,
    end: int,
    bg_rgb: RGB,
    options: ParseOptions,
    report: SanitizeReport,
) -> list[str]:
    texts: list[str] = []
    pending_text: Optional[str] = None
    pending_style: Optional[bytes] = None

    def flush() -> None:
        nonlocal pending_text, pending_style
        if pending_text is None:
            return
        text = pending_text
        style = pending_style
        pending_text = None
        pending_style = None

        if not style:
            cleaned = text.replace("\r", "\n").strip()
            if cleaned:
                texts.append(cleaned)
            return

        cf_runs = _parse_style_cf_runs(style, len(text))
        if not cf_runs:
            cleaned = text.replace("\r", "\n").strip()
            if cleaned:
                texts.append(cleaned)
            return

        kept: list[str] = []
        cursor = 0
        for count, font_pt, fg_rgb in cf_runs:
            seg = text[cursor : cursor + count]
            cursor += count
            if not seg or not seg.strip():
                kept.append(seg)
                continue
            if font_pt is not None and font_pt < options.min_font_pt:
                report.tiny_font_elements += 1
                continue
            if is_low_contrast(fg_rgb, bg_rgb, options.min_contrast_ratio):
                report.low_contrast_elements += 1
                continue
            kept.append(seg)

        if cursor < len(text):
            kept.append(text[cursor:])

        joined = "".join(kept).replace("\r", "\n").strip()
        if joined:
            texts.append(joined)

    for _ver, _inst, rtype, ps, pe in _iter_records(buf, start, end):
        if rtype == RT_TEXT_CHARS_ATOM:
            flush()
            pending_text = buf[ps:pe].decode("utf-16le", errors="replace")
        elif rtype == RT_TEXT_BYTES_ATOM:
            flush()
            pending_text = buf[ps:pe].decode("cp1252", errors="replace")
        elif rtype == RT_STYLE_TEXT_PROP_ATOM:
            pending_style = buf[ps:pe]
            flush()

    flush()
    return texts


def _walk_drawing_shapes(
    buf: bytes,
    start: int,
    end: int,
    slide_w: int,
    slide_h: int,
    options: ParseOptions,
    report: SanitizeReport,
    out_blocks: list[str],
) -> None:
    for rec_ver, rec_inst, rtype, ps, pe in _iter_records(buf, start, end):
        if rtype == OA_SP_CONTAINER:
            anchor = None
            bg_rgb = WHITE
            tb_span: Optional[tuple[int, int]] = None

            for _v, c_inst, c_type, cps, cpe in _iter_records(buf, ps, pe):
                if c_type == OA_CLIENT_ANCHOR:
                    anchor = _parse_client_anchor(buf, cps, cpe)
                elif c_type == OA_FOPT:
                    fill = _parse_fopt_fill_rgb(buf, cps, cpe, c_inst)
                    if fill is not None:
                        bg_rgb = fill
                elif c_type == OA_CLIENT_TEXTBOX:
                    tb_span = (cps, cpe)

            if _is_off_slide(anchor, slide_w, slide_h):
                if tb_span is not None:
                    report.off_page_elements += 1
                continue

            if tb_span is not None:
                out_blocks.extend(_extract_textbox_text(buf, tb_span[0], tb_span[1], bg_rgb, options, report))
        elif rec_ver == 0xF:  # Generic container (DgContainer, SpgrContainer, etc.)
            _walk_drawing_shapes(buf, ps, pe, slide_w, slide_h, options, report, out_blocks)


def extract_safe_ppt_markdown(data: bytes, options: ParseOptions, report: SanitizeReport) -> str:
    """Safely extract visible slides and text from legacy binary .ppt without LibreOffice."""
    with olefile.OleFileIO(io.BytesIO(data)) as ole:
        if not ole.exists("PowerPoint Document"):
            raise ValueError("Invalid .ppt file: missing PowerPoint Document stream")
        stream = ole.openstream("PowerPoint Document").read()

    # Default PowerPoint 4:3 master coordinates (5760 x 4320 = 10 x 7.5 in at 576 master units/in)
    slide_w, slide_h = 5760, 4320

    # 1. Read slide dimensions from RT_Document -> RT_DocumentAtom if present
    for _ver, _inst, rtype, ps, pe in _iter_records(stream):
        if rtype == RT_DOCUMENT:
            for _v2, _i2, rtype2, ps2, pe2 in _iter_records(stream, ps, pe):
                if rtype2 == RT_DOCUMENT_ATOM and pe2 - ps2 >= 8:
                    sw, sh = struct.unpack_from("<ii", stream, ps2)
                    if sw > 0 and sh > 0:
                        slide_w, slide_h = sw, sh
                    break

    # 2. Walk top-level Slide and Notes records
    slides_md: list[str] = []
    visible_slide_idx = 0

    for _ver, _inst, rtype, ps, pe in _iter_records(stream):
        if rtype == RT_NOTES:
            # Skip all speaker notes
            report.hidden_notes += 1
            continue

        if rtype != RT_SLIDE:
            continue

        is_hidden = False
        drawing_spans: list[tuple[int, int]] = []
        for _v2, _i2, rtype2, ps2, pe2 in _iter_records(stream, ps, pe):
            if rtype2 == RT_SLIDESHOW_INFO_ATOM and pe2 - ps2 >= 14:
                # effectFlags uint16 is at offset +12; bit 0x0004 = fHidden
                effect_flags = struct.unpack_from("<H", stream, ps2 + 12)[0]
                if effect_flags & 0x0004:
                    is_hidden = True
            elif rtype2 == RT_PPDRAWING:
                drawing_spans.append((ps2, pe2))

        if is_hidden:
            report.hidden_slides += 1
            continue

        blocks: list[str] = []
        for dps, dpe in drawing_spans:
            _walk_drawing_shapes(stream, dps, dpe, slide_w, slide_h, options, report, blocks)

        if blocks:
            visible_slide_idx += 1
            slides_md.append(f"## Slide {visible_slide_idx}\n\n" + "\n\n".join(blocks))

    return "\n\n---\n\n".join(slides_md)
