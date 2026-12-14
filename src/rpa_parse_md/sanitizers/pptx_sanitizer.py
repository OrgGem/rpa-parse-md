"""PPTX pre-sanitizer: removes hidden slides, speaker notes, off-slide shapes, and invisible text."""

import io
from typing import Optional

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.dml import MSO_FILL
from pptx.enum.shapes import MSO_SHAPE_TYPE

from .common import ParseOptions, RGB, SanitizeReport, WHITE, is_low_contrast


def _rgbcolor_to_tuple(c: Optional[RGBColor]) -> Optional[RGB]:
    if c is None:
        return None
    return (c[0], c[1], c[2])


def _get_fill_rgb(fill) -> Optional[RGB]:
    try:
        if fill.type == MSO_FILL.SOLID and fill.fore_color and fill.fore_color.rgb is not None:
            return _rgbcolor_to_tuple(fill.fore_color.rgb)
    except Exception:
        pass
    return None


def _slide_bg_rgb(slide) -> RGB:
    try:
        bg = _get_fill_rgb(slide.background.fill)
        if bg is not None:
            return bg
    except Exception:
        pass
    return WHITE


def _shape_bg_rgb(shape, slide_bg: RGB) -> RGB:
    try:
        bg = _get_fill_rgb(shape.fill)
        if bg is not None:
            return bg
    except Exception:
        pass
    return slide_bg


def _sanitize_text_frame(tf, bg_rgb: RGB, options: ParseOptions, report: SanitizeReport) -> None:
    for para in tf.paragraphs:
        for run in para.runs:
            if not run.text or not run.text.strip():
                continue

            font = run.font
            if font.size is not None and font.size.pt < options.min_font_pt:
                run.text = ""
                report.tiny_font_elements += 1
                continue

            fg_rgb = None
            try:
                if font.color and font.color.rgb is not None:
                    fg_rgb = _rgbcolor_to_tuple(font.color.rgb)
            except Exception:
                fg_rgb = None

            if is_low_contrast(fg_rgb, bg_rgb, options.min_contrast_ratio):
                run.text = ""
                report.low_contrast_elements += 1
                continue


def _is_off_slide(shape, slide_w: int, slide_h: int) -> bool:
    try:
        left = int(shape.left)
        top = int(shape.top)
        width = int(shape.width)
        height = int(shape.height)
    except Exception:
        return False

    if width <= 0 or height <= 0:
        return True
    if left >= slide_w or top >= slide_h:
        return True
    if left + width <= 0 or top + height <= 0:
        return True
    return False


def _sanitize_shapes(shapes, slide_w: int, slide_h: int, slide_bg: RGB, options: ParseOptions, report: SanitizeReport) -> None:
    for shape in list(shapes):
        if _is_off_slide(shape, slide_w, slide_h):
            el = shape._element
            parent = el.getparent()
            if parent is not None:
                parent.remove(el)
                report.off_page_elements += 1
            continue

        if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
            _sanitize_shapes(shape.shapes, slide_w, slide_h, slide_bg, options, report)
            continue

        bg_rgb = _shape_bg_rgb(shape, slide_bg)

        if shape.has_text_frame:
            _sanitize_text_frame(shape.text_frame, bg_rgb, options, report)

        if shape.has_table:
            for row in shape.table.rows:
                for cell in row.cells:
                    cell_bg = _shape_bg_rgb(cell, bg_rgb)
                    _sanitize_text_frame(cell.text_frame, cell_bg, options, report)


def sanitize_pptx(data: bytes, options: ParseOptions, report: SanitizeReport) -> bytes:
    """Return a clean in-memory PPTX with hidden slides, speaker notes, off-slide shapes, and invisible text removed."""
    prs = Presentation(io.BytesIO(data))
    slide_w = int(prs.slide_width)
    slide_h = int(prs.slide_height)

    # 1. Remove hidden slides (show="0")
    sld_id_lst = prs.slides._sldIdLst
    to_remove = []
    for idx, slide in enumerate(prs.slides):
        if slide._element.get("show") == "0":
            to_remove.append(idx)

    for idx in reversed(to_remove):
        sld_id = sld_id_lst[idx]
        r_id = sld_id.rId
        prs.part.drop_rel(r_id)
        sld_id_lst.remove(sld_id)
        report.hidden_slides += 1

    # 2. Clear speaker notes and sanitize shapes on remaining visible slides
    for slide in prs.slides:
        if slide.has_notes_slide:
            try:
                notes_tf = slide.notes_slide.notes_text_frame
                if notes_tf is not None and notes_tf.text and notes_tf.text.strip():
                    notes_tf.clear()
                    report.hidden_notes += 1
            except Exception:
                pass

        slide_bg = _slide_bg_rgb(slide)
        _sanitize_shapes(slide.shapes, slide_w, slide_h, slide_bg, options, report)

    out = io.BytesIO()
    prs.save(out)
    return out.getvalue()
