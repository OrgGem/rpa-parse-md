"""PDF pixel-verified safe Markdown extractor using PyMuPDF.

Detects and drops invisible/hidden PDF text spans via:
  1. Geometry / cropbox bounds (off-page text)
  2. Micro-font size (< min_font_pt)
  3. Alpha transparency / PDF render_mode == 3 (invisible text)
  4. Double-render pixel visibility verification at 72 DPI (catches white-on-white,
     same-color-on-box, clipping paths, and z-order occlusion behind shapes/images)
"""

import pymupdf

from .common import PageDetail, ParseOptions, RGB, SanitizeReport, is_low_contrast

_RENDER_DPI = 72
_SCALE = _RENDER_DPI / 72.0


def _int_to_rgb(color_int: int) -> RGB:
    return ((color_int >> 16) & 0xFF, (color_int >> 8) & 0xFF, color_int & 0xFF)


def _collect_invisible_trace_bboxes(page: pymupdf.Page) -> list[pymupdf.Rect]:
    """Use PyMuPDF texttrace to detect PDF render_mode==3 (invisible) or opacity~0 text."""
    hidden_rects: list[pymupdf.Rect] = []
    try:
        for tr in page.get_texttrace():
            if tr.get("type") == 3 or float(tr.get("opacity", 1.0)) < 0.15:
                hidden_rects.append(pymupdf.Rect(tr["bbox"]))
    except Exception:
        pass
    return hidden_rects


def _overlaps_any(bbox: tuple[float, float, float, float], rects: list[pymupdf.Rect]) -> bool:
    if not rects:
        return False
    r = pymupdf.Rect(bbox)
    area = r.get_area()
    if area <= 0:
        return False
    for hr in rects:
        inter = r & hr
        if not inter.is_empty and (inter.get_area() / area) >= 0.5:
            return True
    return False


def _sample_bg_rgb(pix_no_text: pymupdf.Pixmap, bbox: tuple[float, float, float, float], crop: pymupdf.Rect) -> RGB | None:
    """Estimate background RGB behind a span from the text-free bitmap."""
    cx = int(((bbox[0] + bbox[2]) * 0.5 - crop.x0) * _SCALE)
    cy = int(((bbox[1] + bbox[3]) * 0.5 - crop.y0) * _SCALE)
    if cx < 0 or cy < 0 or cx >= pix_no_text.width or cy >= pix_no_text.height:
        return None
    offset = cy * pix_no_text.stride + cx * pix_no_text.n
    s = pix_no_text.samples
    return (s[offset], s[offset + 1], s[offset + 2])


def _render_without_text(doc: pymupdf.Document, page_index: int) -> pymupdf.Pixmap:
    """Create a 1-page in-memory copy with ONLY text removed while keeping all graphics & images."""
    tmp = pymupdf.open()
    try:
        tmp.insert_pdf(doc, from_page=page_index, to_page=page_index)
        p = tmp[0]
        p.add_redact_annot(p.rect, fill=False)
        p.apply_redactions(
            images=pymupdf.PDF_REDACT_IMAGE_NONE,
            graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
        )
        return p.get_pixmap(dpi=_RENDER_DPI, alpha=False)
    finally:
        tmp.close()


def _max_pixel_diff_in_bbox(
    pix_a: pymupdf.Pixmap,
    pix_b: pymupdf.Pixmap,
    bbox: tuple[float, float, float, float],
    crop: pymupdf.Rect,
) -> int:
    """Return the maximum RGB channel difference between two 72-DPI RGB pixmaps inside bbox."""
    x0 = max(0, int((bbox[0] - crop.x0) * _SCALE) - 1)
    y0 = max(0, int((bbox[1] - crop.y0) * _SCALE) - 1)
    x1 = min(pix_a.width, int((bbox[2] - crop.x0) * _SCALE) + 2)
    y1 = min(pix_a.height, int((bbox[3] - crop.y0) * _SCALE) + 2)
    if x1 <= x0 or y1 <= y0:
        return 0

    sa = pix_a.samples
    sb = pix_b.samples
    stride = pix_a.stride
    n = pix_a.n  # 3 for RGB
    max_diff = 0

    for y in range(y0, y1):
        row_start = y * stride + x0 * n
        row_end = y * stride + x1 * n
        slice_a = sa[row_start:row_end]
        slice_b = sb[row_start:row_end]
        if slice_a == slice_b:
            continue
        for ba, bb in zip(slice_a, slice_b):
            d = ba - bb if ba >= bb else bb - ba
            if d > max_diff:
                max_diff = d
                if max_diff >= 64:
                    return max_diff
    return max_diff


def _is_bbox_outside(bbox: tuple[float, float, float, float], rect: pymupdf.Rect) -> bool:
    return bbox[2] <= rect.x0 or bbox[0] >= rect.x1 or bbox[3] <= rect.y0 or bbox[1] >= rect.y1


def extract_safe_pdf_markdown(data: bytes, options: ParseOptions, report: SanitizeReport) -> str:
    """Extract only visibly rendered text from PDF pages into clean Markdown."""
    doc = pymupdf.open(stream=data, filetype="pdf")
    page_outputs: list[str] = []

    try:
        for idx, page in enumerate(doc):
            page_num = idx + 1
            crop = page.cropbox
            text_dict = page.get_text("dict", flags=pymupdf.TEXTFLAGS_DICT)
            blocks = text_dict.get("blocks", [])

            raw_spans = []
            for b in blocks:
                if b.get("type") != 0:
                    continue
                for line in b.get("lines", []):
                    for span in line.get("spans", []):
                        txt = span.get("text", "")
                        if txt and txt.strip():
                            raw_spans.append(span)

            # Pure scanned/image page (no digital text at all)
            if not raw_spans:
                has_images = len(page.get_images()) > 0
                status = "needs_ocr_scan" if has_images else "digital_clean"
                if has_images:
                    report.fallback_scan_pages.append(page_num)
                report.pages.append(PageDetail(page=page_num, status=status, hidden_spans=0, visible_chars=0))
                continue

            pix_with = None
            pix_without = None
            if options.pdf_pixel_check:
                pix_with = page.get_pixmap(dpi=_RENDER_DPI, alpha=False)
                pix_without = _render_without_text(doc, idx)

            invisible_traces = _collect_invisible_trace_bboxes(page)

            page_hidden = 0
            page_lines: list[str] = []
            visible_chars = 0

            for b in blocks:
                if b.get("type") != 0:
                    continue
                block_lines: list[str] = []
                for line in b.get("lines", []):
                    line_parts: list[str] = []
                    for span in line.get("spans", []):
                        txt = span.get("text", "")
                        if not txt:
                            continue
                        if not txt.strip():
                            line_parts.append(txt)
                            continue

                        bbox = tuple(span.get("bbox", (0, 0, 0, 0)))
                        size = float(span.get("size", 0.0))
                        alpha = int(span.get("alpha", 255))

                        # 1. Off-page / clipped outside cropbox
                        if _is_bbox_outside(bbox, crop):
                            report.off_page_elements += 1
                            page_hidden += 1
                            continue

                        # 2. Micro-font
                        if size < options.min_font_pt:
                            report.tiny_font_elements += 1
                            page_hidden += 1
                            continue

                        # 3. Transparent alpha or PDF render_mode == 3 (invisible text)
                        if alpha < 35 or _overlaps_any(bbox, invisible_traces):
                            report.invisible_pdf_spans += 1
                            page_hidden += 1
                            continue

                        # 4. Foreground vs text-free background contrast check (catches white-on-white even if overlapping!)
                        if pix_without is not None and "color" in span:
                            fg_rgb = _int_to_rgb(int(span["color"]))
                            bg_rgb = _sample_bg_rgb(pix_without, bbox, crop)
                            if bg_rgb is not None and is_low_contrast(fg_rgb, bg_rgb, options.min_contrast_ratio):
                                report.low_contrast_elements += 1
                                page_hidden += 1
                                continue

                        # 5. Double-render pixel visibility verification
                        # Catches z-order occlusion behind opaque shapes/images and clipping paths!
                        if pix_with is not None and pix_without is not None:
                            diff = _max_pixel_diff_in_bbox(pix_with, pix_without, bbox, crop)
                            if diff < options.pdf_pixel_delta_threshold:
                                report.pixel_occluded_spans += 1
                                page_hidden += 1
                                continue

                        line_parts.append(txt)
                        visible_chars += len(txt.strip())

                    joined = "".join(line_parts).strip()
                    if joined:
                        block_lines.append(joined)

                if block_lines:
                    page_lines.append(" ".join(block_lines))

            if page_hidden > 0 and options.pdf_strict_fallback:
                report.fallback_scan_pages.append(page_num)
                report.pages.append(
                    PageDetail(page=page_num, status="needs_ocr_scan", hidden_spans=page_hidden, visible_chars=0)
                )
                continue

            if visible_chars == 0 and len(page.get_images()) > 0:
                report.fallback_scan_pages.append(page_num)
                report.pages.append(
                    PageDetail(page=page_num, status="needs_ocr_scan", hidden_spans=page_hidden, visible_chars=0)
                )
                continue

            status = "digital_sanitized" if page_hidden > 0 else "digital_clean"
            report.pages.append(
                PageDetail(page=page_num, status=status, hidden_spans=page_hidden, visible_chars=visible_chars)
            )
            if page_lines:
                page_outputs.append("\n\n".join(page_lines))
    finally:
        doc.close()

    return "\n\n---\n\n".join(page_outputs)
