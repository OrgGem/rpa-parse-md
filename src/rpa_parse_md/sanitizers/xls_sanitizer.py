"""Pure-Python legacy .xls (BIFF8 OLE2) sanitizer & Markdown extractor using xlrd."""

from typing import Optional

import xlrd

from .common import ParseOptions, RGB, SanitizeReport, WHITE, is_low_contrast


def _xlrd_colour_rgb(book: xlrd.Book, colour_index: Optional[int]) -> Optional[RGB]:
    if colour_index is None or colour_index in (64, 65, 0x7FFF):
        return None
    rgb = book.colour_map.get(colour_index)
    if rgb is None:
        return None
    return (int(rgb[0]), int(rgb[1]), int(rgb[2]))


def _escape_md_cell(val: str) -> str:
    return val.replace("|", "\\|").replace("\r\n", " ").replace("\n", " ").strip()


def extract_safe_xls_markdown(data: bytes, options: ParseOptions, report: SanitizeReport) -> str:
    """Safely extract visible content from legacy .xls without LibreOffice.

    Filters out:
      - Hidden and veryHidden sheets (sheet.visibility != 0)
      - Hidden rows and columns (or zero height/width)
      - Invisible ';;;' custom number formats
      - Micro-font cells (< min_font_pt)
      - Low-contrast / white-on-white / same-color-fill cells
      - Cell comments / notes
    """
    book = xlrd.open_workbook(file_contents=data, formatting_info=True)
    sections: list[str] = []

    for sheet in book.sheets():
        if sheet.visibility != 0:
            report.hidden_sheets += 1
            continue

        notes = getattr(sheet, "cell_note_map", None) or {}
        if notes:
            report.hidden_comments += len(notes)

        hidden_rows: set[int] = set()
        for r in range(sheet.nrows):
            rinfo = sheet.rowinfo_map.get(r)
            if rinfo is not None and (rinfo.hidden or rinfo.height == 0):
                hidden_rows.add(r)
                report.hidden_rows += 1

        hidden_cols: set[int] = set()
        for c in range(sheet.ncols):
            cinfo = sheet.colinfo_map.get(c)
            if cinfo is not None and (cinfo.hidden or cinfo.width == 0):
                hidden_cols.add(c)
                report.hidden_cols += 1

        visible_cols = [c for c in range(sheet.ncols) if c not in hidden_cols]
        rows_out: list[list[str]] = []

        for r in range(sheet.nrows):
            if r in hidden_rows:
                continue
            row_vals: list[str] = []
            has_any = False

            for c in visible_cols:
                cell = sheet.cell(r, c)
                if cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
                    row_vals.append("")
                    continue

                xf = book.xf_list[cell.xf_index]
                fmt = book.format_map.get(xf.format_key)
                fmt_str = (fmt.format_str if fmt else "").replace(" ", "")
                if fmt_str == ";;;":
                    report.hidden_cells += 1
                    row_vals.append("")
                    continue

                font = book.font_list[xf.font_index]
                font_pt = font.height / 20.0  # twips -> points
                if font_pt > 0 and font_pt < options.min_font_pt:
                    report.tiny_font_elements += 1
                    row_vals.append("")
                    continue

                fg_rgb = _xlrd_colour_rgb(book, font.colour_index)
                bg_rgb = WHITE
                if xf.background.fill_pattern == 1:  # solid fill
                    solid_bg = _xlrd_colour_rgb(book, xf.background.pattern_colour_index)
                    if solid_bg is not None:
                        bg_rgb = solid_bg

                if is_low_contrast(fg_rgb, bg_rgb, options.min_contrast_ratio):
                    report.low_contrast_elements += 1
                    row_vals.append("")
                    continue

                val = cell.value
                if isinstance(val, float) and val.is_integer():
                    txt = str(int(val))
                else:
                    txt = str(val)
                txt = _escape_md_cell(txt)
                if txt:
                    has_any = True
                row_vals.append(txt)

            if has_any:
                rows_out.append(row_vals)

        if not rows_out:
            continue

        max_col = max((i for row in rows_out for i, v in enumerate(row) if v), default=-1)
        if max_col < 0:
            continue
        rows_out = [row[: max_col + 1] for row in rows_out]

        header = rows_out[0]
        lines = [
            f"## {sheet.name}",
            "| " + " | ".join(header) + " |",
            "| " + " | ".join(["---"] * len(header)) + " |",
        ]
        for body_row in rows_out[1:]:
            lines.append("| " + " | ".join(body_row) + " |")
        sections.append("\n".join(lines))

    return "\n\n".join(sections)
