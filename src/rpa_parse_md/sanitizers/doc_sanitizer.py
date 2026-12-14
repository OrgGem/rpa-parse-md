"""Pure-Python legacy .doc (MS-DOC OLE2) sanitizer & Markdown extractor using olefile.

Parses Microsoft Word 97-2003 binary structures directly without LibreOffice:
  - FIB (File Information Block): limits extraction to main body ccpText (excludes comments ccpAtn)
  - CLX Piece Table (PlcPcd): decodes ANSI/CP1252 and UTF-16LE character runs + exact FC offsets
  - CHPX FKP pages (PlcfbteChpx): evaluates MS-DOC SPRM character formatting opcodes per FC range:
      * 0x083C (sprmCFVanish)   -> hidden text
      * 0x0800 (sprmCFRMarkDel) -> tracked deletions
      * 0x0875 (sprmCFWebHidden)-> web-hidden text
      * 0x4A43 (sprmCHps)       -> micro-font (< min_font_pt, in half-points)
      * 0x6870 (sprmCCv)        -> 24-bit COLORREF foreground color (white / low-contrast)
      * 0x2A42 (sprmCIco)       -> legacy 16-color index (8 = white)
"""

import io
import struct
from dataclasses import dataclass
from typing import Optional

import olefile

from .common import ParseOptions, RGB, SanitizeReport, WHITE, is_low_contrast

# Legacy MS-DOC 16-color palette (ico index -> RGB)
_ICO_PALETTE: dict[int, RGB] = {
    1: (0, 0, 0),
    2: (0, 0, 255),
    3: (0, 255, 255),
    4: (0, 255, 0),
    5: (255, 0, 255),
    6: (255, 0, 0),
    7: (255, 255, 0),
    8: (255, 255, 255),
    9: (0, 0, 128),
    10: (0, 128, 128),
    11: (0, 128, 0),
    12: (128, 0, 128),
    13: (128, 0, 0),
    14: (128, 128, 0),
    15: (128, 128, 128),
    16: (192, 192, 192),
}


@dataclass
class _ChpProps:
    vanish: bool = False
    deleted: bool = False
    web_hidden: bool = False
    font_pt: Optional[float] = None
    fg_rgb: Optional[RGB] = None
    bg_rgb: RGB = WHITE


def _sprm_operand_size(sprm: int, grpprl: bytes, pos: int) -> int:
    spra = (sprm >> 13) & 0x7
    if spra in (0, 1):
        return 1
    if spra in (2, 4, 5):
        return 2
    if spra == 3:
        return 4
    if spra == 7:
        return 3
    # spra == 6: variable length (1-byte length prefix at grpprl[pos])
    if pos >= len(grpprl):
        return 0
    if sprm == 0xC615:  # sprmPChgTabs uses 1-byte length
        return 1 + grpprl[pos]
    return 1 + grpprl[pos]


def _parse_chpx_grpprl(grpprl: bytes) -> _ChpProps:
    props = _ChpProps()
    pos = 0
    n = len(grpprl)
    while pos + 2 <= n:
        sprm = struct.unpack_from("<H", grpprl, pos)[0]
        pos += 2
        op_len = _sprm_operand_size(sprm, grpprl, pos)
        if pos + op_len > n:
            break
        operand = grpprl[pos : pos + op_len]
        pos += op_len

        if sprm == 0x083C and op_len >= 1:  # sprmCFVanish
            props.vanish = (operand[0] & 0x01) != 0
        elif sprm == 0x0800 and op_len >= 1:  # sprmCFRMarkDel
            props.deleted = (operand[0] & 0x01) != 0
        elif sprm == 0x0875 and op_len >= 1:  # sprmCFWebHidden
            props.web_hidden = (operand[0] & 0x01) != 0
        elif sprm == 0x4A43 and op_len >= 2:  # sprmCHps (half-points)
            props.font_pt = struct.unpack_from("<H", operand, 0)[0] / 2.0
        elif sprm == 0x6870 and op_len >= 4:  # sprmCCv (COLORREF 0x00BBGGRR)
            r, g, b, flag = operand[0], operand[1], operand[2], operand[3]
            if flag != 0xFF:  # 0xFF000000 = cvAuto
                props.fg_rgb = (r, g, b)
        elif sprm == 0x2A42 and op_len >= 1:  # sprmCIco
            if operand[0] in _ICO_PALETTE:
                props.fg_rgb = _ICO_PALETTE[operand[0]]
        elif sprm == 0xCA71 and op_len >= 10:  # sprmCShd (Shd with cvBack at offset +5..+8)
            # Variable len: byte 0 = size (10), bytes 1..4 = cvFore, bytes 5..8 = cvBack
            br, bg, bb, bflag = operand[5], operand[6], operand[7], operand[8]
            if bflag != 0xFF:
                props.bg_rgb = (br, bg, bb)
    return props


def _parse_chpx_fkps(word_stream: bytes, table_stream: bytes, fc_plcf: int, lcb_plcf: int) -> list[tuple[int, int, _ChpProps]]:
    """Parse PlcfbteChpx + 512-byte ChpxFkp pages into [(fc_start, fc_end, _ChpProps), ...]."""
    runs: list[tuple[int, int, _ChpProps]] = []
    if lcb_plcf < 8 or fc_plcf + lcb_plcf > len(table_stream):
        return runs

    # PlcfbteChpx: (n+1) uint32 FC entries followed by n uint32 page numbers (pn)
    n = (lcb_plcf - 4) // 8
    if n <= 0:
        return runs

    pn_offset = fc_plcf + (n + 1) * 4
    for i in range(n):
        pn = struct.unpack_from("<I", table_stream, pn_offset + i * 4)[0] & 0x003FFFFF
        page_off = pn * 512
        if page_off + 512 > len(word_stream):
            continue
        fkp = word_stream[page_off : page_off + 512]
        crun = fkp[511]
        if crun == 0 or (crun + 1) * 4 + crun > 511:
            continue

        rgfc = struct.unpack_from(f"<{crun + 1}I", fkp, 0)
        rgb_off = (crun + 1) * 4
        for r in range(crun):
            chpx_word_off = fkp[rgb_off + r]
            if chpx_word_off == 0:
                continue
            byte_off = chpx_word_off * 2
            if byte_off >= 511:
                continue
            cb = fkp[byte_off]
            grpprl = fkp[byte_off + 1 : byte_off + 1 + cb]
            runs.append((rgfc[r], rgfc[r + 1], _parse_chpx_grpprl(grpprl)))
    return runs


def _parse_pieces(table_stream: bytes, fc_clx: int, lcb_clx: int) -> list[tuple[int, int, int, bool]]:
    """Parse CLX PlcPcd into [(cp_start, cp_end, fc_byte_offset, is_ansi), ...]."""
    pieces: list[tuple[int, int, int, bool]] = []
    if lcb_clx <= 0 or fc_clx + lcb_clx > len(table_stream):
        return pieces

    clx = table_stream[fc_clx : fc_clx + lcb_clx]
    pos = 0
    while pos < len(clx):
        clxt = clx[pos]
        pos += 1
        if clxt == 0x01:  # Prc (skip)
            if pos + 2 > len(clx):
                break
            cb = struct.unpack_from("<h", clx, pos)[0]
            pos += 2 + max(cb, 0)
        elif clxt == 0x02:  # Pcdt (Piece Table)
            if pos + 4 > len(clx):
                break
            lcb = struct.unpack_from("<I", clx, pos)[0]
            pos += 4
            pcdt = clx[pos : pos + lcb]
            n = (lcb - 4) // 12
            if n <= 0:
                break
            cps = struct.unpack_from(f"<{n + 1}I", pcdt, 0)
            pcd_base = (n + 1) * 4
            for i in range(n):
                fc_compressed = struct.unpack_from("<I", pcdt, pcd_base + i * 8 + 2)[0]
                is_ansi = bool(fc_compressed & 0x40000000)
                fc = (fc_compressed & 0x3FFFFFFF) // 2 if is_ansi else (fc_compressed & 0x3FFFFFFF)
                pieces.append((cps[i], cps[i + 1], fc, is_ansi))
            break
        else:
            break
    return pieces


def _lookup_chp(fc: int, chpx_runs: list[tuple[int, int, _ChpProps]]) -> Optional[_ChpProps]:
    for s, e, props in chpx_runs:
        if s <= fc < e:
            return props
    return None


def _format_doc_text_as_markdown(raw_text: str) -> str:
    """Convert Word control markers (table cell \x07, paragraph \r) into clean Markdown."""
    # Word uses \x07 to mark table cells and double \x07\x07 for row ends
    lines_out: list[str] = []
    table_rows: list[list[str]] = []

    def flush_table() -> None:
        if not table_rows:
            return
        max_cols = max(len(r) for r in table_rows)
        norm = [r + [""] * (max_cols - len(r)) for r in table_rows]
        lines_out.append("| " + " | ".join(norm[0]) + " |")
        lines_out.append("| " + " | ".join(["---"] * max_cols) + " |")
        for row in norm[1:]:
            lines_out.append("| " + " | ".join(row) + " |")
        lines_out.append("")
        table_rows.clear()

    # Split into table rows vs normal paragraphs
    # In MS-DOC, a table row is a sequence of cells each ending in \x07, terminated by an extra \x07
    cur_row: list[str] = []
    cur_buf: list[str] = []
    i = 0
    n = len(raw_text)
    while i < n:
        ch = raw_text[i]
        if ch == "\x07":
            cell_txt = "".join(cur_buf).replace("\r", " ").replace("|", "\\|").strip()
            cur_buf.clear()
            if i + 1 < n and raw_text[i + 1] == "\x07":
                if cell_txt or cur_row:
                    if cell_txt:
                        cur_row.append(cell_txt)
                    table_rows.append(cur_row)
                    cur_row = []
                i += 2
                continue
            cur_row.append(cell_txt)
        elif ch in ("\r", "\n"):
            if cur_row:
                cell_txt = "".join(cur_buf).replace("|", "\\|").strip()
                cur_buf.clear()
                if cell_txt:
                    cur_row.append(cell_txt)
                table_rows.append(cur_row)
                cur_row = []
            else:
                flush_table()
                para = "".join(cur_buf).strip()
                cur_buf.clear()
                if para:
                    lines_out.append(para)
                    lines_out.append("")
        elif ch in ("\x01", "\x08", "\x0c", "\x13", "\x14", "\x15"):
            # Word inline object / field control codes
            pass
        else:
            cur_buf.append(ch)
        i += 1

    if cur_buf:
        flush_table()
        tail = "".join(cur_buf).strip()
        if tail:
            lines_out.append(tail)
    else:
        flush_table()

    return "\n".join(lines_out).strip()


def extract_safe_doc_markdown(data: bytes, options: ParseOptions, report: SanitizeReport) -> str:
    """Safely extract visible text and tables from legacy binary .doc without LibreOffice."""
    with olefile.OleFileIO(io.BytesIO(data)) as ole:
        if not ole.exists("WordDocument"):
            raise ValueError("Invalid .doc file: missing WordDocument stream")

        word_stream = ole.openstream("WordDocument").read()
        if len(word_stream) < 0x1A6:
            raise ValueError("Truncated MS-DOC File Information Block (FIB)")

        # FibBase flags at offset 0x0A: bit 9 (0x0200) selects 1Table vs 0Table
        flags_a = struct.unpack_from("<H", word_stream, 0x0A)[0]
        table_name = "1Table" if (flags_a & 0x0200) else "0Table"
        if not ole.exists(table_name):
            table_name = "0Table" if ole.exists("0Table") else "1Table"
        table_stream = ole.openstream(table_name).read()

        # FibRgLw97 starts at offset 0x40 (after 32-byte FibBase + 2-byte csw + 28-byte FibRgW97 + 2-byte cslw)
        # ccpText at 0x4C, ccpFtn at 0x50, ccpHdd at 0x54, ccpAtn (comments) at 0x5C
        ccp_text = struct.unpack_from("<I", word_stream, 0x4C)[0]
        ccp_atn = struct.unpack_from("<I", word_stream, 0x5C)[0]
        if ccp_atn > 0:
            report.hidden_comments += 1

        # FibRgFcLcb97 starts after FibRgLw97 (offset 0x9A)
        # fcPlcfbteChpx is entry index 12 -> 0x9A + 12*8 = 0xFA (fc at 0xFA, lcb at 0xFE)
        # fcClx         is entry index 33 -> 0x9A + 33*8 = 0x1A2 (fc at 0x1A2, lcb at 0x1A6)
        fc_chpx, lcb_chpx = struct.unpack_from("<II", word_stream, 0xFA)
        fc_clx, lcb_clx = struct.unpack_from("<II", word_stream, 0x1A2)

        chpx_runs = _parse_chpx_fkps(word_stream, table_stream, fc_chpx, lcb_chpx)
        pieces = _parse_pieces(table_stream, fc_clx, lcb_clx)

        out_chars: list[str] = []
        counted_hidden_runs: set[int] = set()

        for cp_start, cp_end, fc_base, is_ansi in pieces:
            if cp_start >= ccp_text:
                break
            eff_end = min(cp_end, ccp_text)
            stride = 1 if is_ansi else 2

            for idx in range(eff_end - cp_start):
                fc = fc_base + idx * stride
                if fc + stride > len(word_stream):
                    break

                ch = (
                    word_stream[fc : fc + 1].decode("cp1252", errors="replace")
                    if is_ansi
                    else word_stream[fc : fc + 2].decode("utf-16le", errors="replace")
                )

                if ch in ("\r", "\n", "\x07"):
                    out_chars.append(ch)
                    continue

                props = _lookup_chp(fc, chpx_runs)
                if props is not None:
                    run_key = id(props)
                    if props.vanish or props.deleted or props.web_hidden:
                        if run_key not in counted_hidden_runs:
                            counted_hidden_runs.add(run_key)
                            report.hidden_runs += 1
                        continue
                    if props.font_pt is not None and props.font_pt < options.min_font_pt:
                        if run_key not in counted_hidden_runs:
                            counted_hidden_runs.add(run_key)
                            report.tiny_font_elements += 1
                        continue
                    if is_low_contrast(props.fg_rgb, props.bg_rgb, options.min_contrast_ratio):
                        if run_key not in counted_hidden_runs:
                            counted_hidden_runs.add(run_key)
                            report.low_contrast_elements += 1
                        continue

                out_chars.append(ch)

    return _format_doc_text_as_markdown("".join(out_chars))
