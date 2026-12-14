"""XLSX pre-sanitizer: removes hidden sheets/rows/cols, comments, invisible formats, and low-contrast cells."""

import io
from typing import Optional

import openpyxl
from openpyxl.utils import column_index_from_string

from .common import ParseOptions, RGB, SanitizeReport, WHITE, hex_to_rgb, is_low_contrast


def _color_to_rgb(color_obj) -> Optional[RGB]:
    if color_obj is None:
        return None
    if getattr(color_obj, "type", None) == "rgb":
        rgb_str = getattr(color_obj, "rgb", None)
        if not rgb_str or rgb_str == "00000000":
            return None
        return hex_to_rgb(rgb_str)
    return None


def _cell_bg_rgb(cell) -> RGB:
    fill = cell.fill
    if fill is not None and fill.fill_type == "solid":
        bg = _color_to_rgb(fill.fgColor)
        if bg is not None:
            return bg
    return WHITE


def _is_invisible_number_format(fmt: Optional[str]) -> bool:
    if not fmt:
        return False
    cleaned = fmt.replace(" ", "")
    return cleaned == ";;;"


def sanitize_xlsx(data: bytes, options: ParseOptions, report: SanitizeReport) -> bytes:
    """Return a clean in-memory XLSX with hidden sheets, rows, columns, comments, and invisible cells removed."""
    wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True)

    # 1. Remove non-visible sheets (hidden / veryHidden)
    visible_sheets = [ws for ws in wb.worksheets if ws.sheet_state == "visible"]
    hidden_sheets = [ws for ws in wb.worksheets if ws.sheet_state != "visible"]
    report.hidden_sheets += len(hidden_sheets)

    if not visible_sheets:
        # Keep one clean empty sheet so the workbook remains valid for downstream parsers
        placeholder = wb.create_sheet(title="__empty__")
        for ws in hidden_sheets:
            wb.remove(ws)
        out = io.BytesIO()
        wb.save(out)
        return out.getvalue()

    for ws in hidden_sheets:
        wb.remove(ws)

    # 2. Sanitize each visible sheet
    for ws in wb.worksheets:
        # Collect hidden column indices (handling grouped ranges min..max)
        hidden_cols: set[int] = set()
        for col_key, dim in ws.column_dimensions.items():
            is_zero_w = dim.width is not None and dim.width <= 0.05
            if dim.hidden or is_zero_w:
                if dim.min is not None and dim.max is not None:
                    for c_idx in range(dim.min, dim.max + 1):
                        hidden_cols.add(c_idx)
                else:
                    try:
                        hidden_cols.add(column_index_from_string(col_key))
                    except ValueError:
                        pass

        # Collect hidden row indices
        hidden_rows: set[int] = set()
        for r_idx, dim in ws.row_dimensions.items():
            is_zero_h = dim.height is not None and dim.height <= 0.1
            if dim.hidden or is_zero_h:
                hidden_rows.add(r_idx)

        # Delete hidden columns right-to-left
        for c_idx in sorted(hidden_cols, reverse=True):
            if c_idx <= ws.max_column:
                ws.delete_cols(c_idx, 1)
                report.hidden_cols += 1

        # Delete hidden rows bottom-to-top
        for r_idx in sorted(hidden_rows, reverse=True):
            if r_idx <= ws.max_row:
                ws.delete_rows(r_idx, 1)
                report.hidden_rows += 1

        # Inspect remaining cells for comments, invisible format, tiny font, or low contrast
        for row in ws.iter_rows():
            for cell in row:
                if cell.comment is not None:
                    cell.comment = None
                    report.hidden_comments += 1

                if cell.value is None:
                    continue

                if _is_invisible_number_format(cell.number_format):
                    cell.value = None
                    report.hidden_cells += 1
                    continue

                font = cell.font
                if font is not None:
                    if font.size is not None and font.size < options.min_font_pt:
                        cell.value = None
                        report.tiny_font_elements += 1
                        continue

                    fg_rgb = _color_to_rgb(font.color)
                    bg_rgb = _cell_bg_rgb(cell)
                    if is_low_contrast(fg_rgb, bg_rgb, options.min_contrast_ratio):
                        cell.value = None
                        report.low_contrast_elements += 1
                        continue

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
