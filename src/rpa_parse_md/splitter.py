"""Simple pure-Python document splitter (1 file -> N pages/slides/sheets).

Supports:
  - PDF  : output_format = pdf (lossless 1-page or chunk PDFs), png (rendered pages), or md (safe per-page Markdown)
  - PPTX : output_format = pptx (1 visible slide per PPTX, hidden slides stripped) or md
  - XLSX : output_format = xlsx (1 visible sheet per XLSX, hidden sheets stripped) or md
  - DOCX / DOC / PPT / XLS : output_format = md (split by page/section/slide/sheet)
"""

import io
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import openpyxl
import pymupdf
from pptx import Presentation

from .assets import OutputArtifact
from .parser import SafeDocumentParser
from .sanitizers import (
    ParseOptions,
    SanitizeReport,
    extract_safe_pdf_markdown,
    sanitize_pptx,
    sanitize_xlsx,
)
from .unicode_filter import strip_invisible_unicode


@dataclass
class SplitResult:
    filename: str
    file_type: str
    output_format: str
    total_pages: int
    selected_pages: list[int]
    pages_per_chunk: int
    elapsed_ms: float
    artifacts: list[OutputArtifact]


def parse_page_spec(spec: Optional[str], total_pages: int) -> list[int]:
    """Parse 1-based page specification like 'all', '1,3,5', '2-4', '-3', '3-' into unique page numbers."""
    if total_pages <= 0:
        return []
    if spec is None or not spec.strip() or spec.strip().lower() in ("all", "*"):
        return list(range(1, total_pages + 1))

    selected: list[int] = []
    seen: set[int] = set()

    for raw_token in spec.split(","):
        tok = raw_token.strip()
        if not tok:
            continue
        if "-" in tok:
            parts = tok.split("-", 1)
            if len(parts) != 2:
                raise ValueError(f"Invalid page range: {tok!r}")
            left, right = parts[0].strip(), parts[1].strip()
            if not left and not right:
                raise ValueError(f"Invalid empty page range: {tok!r}")
            try:
                start = int(left) if left else 1
                end = int(right) if right else total_pages
            except ValueError as exc:
                raise ValueError(f"Invalid page range: {tok!r}") from exc
            if start < 1 or end < 1 or start > end or end > total_pages:
                raise ValueError(f"Page range {tok!r} out of bounds (1..{total_pages})")
            rng = range(start, end + 1)
        else:
            try:
                p = int(tok)
            except ValueError as exc:
                raise ValueError(f"Invalid page number: {tok!r}") from exc
            if p < 1 or p > total_pages:
                raise ValueError(f"Page {p} out of bounds (1..{total_pages})")
            rng = (p,)

        for p in rng:
            if p not in seen:
                seen.add(p)
                selected.append(p)

    if not selected:
        raise ValueError("Page specification matched zero pages")
    return selected


def _chunk_pages(pages: list[int], chunk_size: int) -> list[list[int]]:
    size = max(1, chunk_size)
    return [pages[i : i + size] for i in range(0, len(pages), size)]


def _chunk_label(chunk: list[int], prefix: str = "page") -> str:
    if len(chunk) == 1:
        return f"{prefix}_{chunk[0]:03d}"
    return f"{prefix}s_{chunk[0]:03d}-{chunk[-1]:03d}"


def _safe_slug(name: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9_-]+", "_", name).strip("_")
    return slug[:40] or "item"


def _split_pdf(
    data: bytes,
    pages_spec: Optional[str],
    pages_per_chunk: int,
    output_format: str,
    dpi: int,
    opts: ParseOptions,
) -> tuple[int, list[int], str, list[OutputArtifact]]:
    fmt = "pdf" if output_format == "auto" else output_format
    if fmt not in ("pdf", "png", "md"):
        raise ValueError(f"Unsupported output_format={fmt!r} for PDF (allowed: auto, pdf, png, md)")

    doc = pymupdf.open(stream=data, filetype="pdf")
    try:
        total = len(doc)
        selected = parse_page_spec(pages_spec, total)
        chunks = _chunk_pages(selected, pages_per_chunk)
        artifacts: list[OutputArtifact] = []

        if fmt == "pdf":
            for ch in chunks:
                sub = pymupdf.open()
                try:
                    for p_num in ch:
                        sub.insert_pdf(doc, from_page=p_num - 1, to_page=p_num - 1)
                    out_bytes = sub.tobytes(garbage=3, deflate=True)
                finally:
                    sub.close()
                artifacts.append(
                    OutputArtifact(
                        name=f"pages/{_chunk_label(ch, 'page')}.pdf",
                        content_type="application/pdf",
                        data=out_bytes,
                    )
                )
        elif fmt == "png":
            clamped_dpi = max(72, min(dpi, 300))
            for p_num in selected:
                pix = doc[p_num - 1].get_pixmap(dpi=clamped_dpi, alpha=False)
                artifacts.append(
                    OutputArtifact(
                        name=f"pages/page_{p_num:03d}.png",
                        content_type="image/png",
                        data=pix.tobytes("png"),
                    )
                )
        else:  # fmt == "md"
            for ch in chunks:
                sub = pymupdf.open()
                try:
                    for p_num in ch:
                        sub.insert_pdf(doc, from_page=p_num - 1, to_page=p_num - 1)
                    sub_bytes = sub.tobytes()
                finally:
                    sub.close()
                rep = SanitizeReport()
                md = extract_safe_pdf_markdown(sub_bytes, opts, rep)
                if opts.strip_unicode:
                    md, _ = strip_invisible_unicode(md)
                artifacts.append(
                    OutputArtifact(
                        name=f"pages/{_chunk_label(ch, 'page')}.md",
                        content_type="text/markdown; charset=utf-8",
                        data=md.strip().encode("utf-8"),
                    )
                )

        return total, selected, fmt, artifacts
    finally:
        doc.close()


def _keep_only_slides(pptx_bytes: bytes, keep_1based: set[int]) -> bytes:
    """Return a clean PPTX containing only the 1-based slide indices in keep_1based."""
    prs = Presentation(io.BytesIO(pptx_bytes))
    sld_id_lst = prs.slides._sldIdLst
    total = len(prs.slides)
    for idx in range(total - 1, -1, -1):
        if (idx + 1) not in keep_1based:
            sld_id = sld_id_lst[idx]
            prs.part.drop_rel(sld_id.rId)
            sld_id_lst.remove(sld_id)
    out = io.BytesIO()
    prs.save(out)
    return out.getvalue()


def _split_pptx(
    data: bytes,
    pages_spec: Optional[str],
    pages_per_chunk: int,
    output_format: str,
    sanitize: bool,
    opts: ParseOptions,
    parser: SafeDocumentParser,
) -> tuple[int, list[int], str, list[OutputArtifact]]:
    fmt = "pptx" if output_format == "auto" else output_format
    if fmt not in ("pptx", "md"):
        raise ValueError(f"Unsupported output_format={fmt!r} for PPTX (allowed: auto, pptx, md)")

    base_bytes = sanitize_pptx(data, opts, SanitizeReport()) if sanitize else data
    prs = Presentation(io.BytesIO(base_bytes))
    total = len(prs.slides)
    selected = parse_page_spec(pages_spec, total)
    chunks = _chunk_pages(selected, pages_per_chunk)
    artifacts: list[OutputArtifact] = []

    for ch in chunks:
        sub_bytes = _keep_only_slides(base_bytes, set(ch))
        label = _chunk_label(ch, "slide")
        if fmt == "pptx":
            artifacts.append(
                OutputArtifact(
                    name=f"pages/{label}.pptx",
                    content_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
                    data=sub_bytes,
                )
            )
        else:
            res = parser.parse_bytes(sub_bytes, f"{label}.pptx", options=opts)
            artifacts.append(
                OutputArtifact(
                    name=f"pages/{label}.md",
                    content_type="text/markdown; charset=utf-8",
                    data=res.markdown.encode("utf-8"),
                )
            )

    return total, selected, fmt, artifacts


def _keep_only_sheets(xlsx_bytes: bytes, keep_1based: set[int]) -> bytes:
    """Return a clean XLSX containing only the 1-based sheet indices in keep_1based."""
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=True)
    for idx, ws in enumerate(list(wb.worksheets), start=1):
        if idx not in keep_1based:
            wb.remove(ws)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _split_xlsx(
    data: bytes,
    pages_spec: Optional[str],
    pages_per_chunk: int,
    output_format: str,
    sanitize: bool,
    opts: ParseOptions,
    parser: SafeDocumentParser,
) -> tuple[int, list[int], str, list[OutputArtifact]]:
    fmt = "xlsx" if output_format == "auto" else output_format
    if fmt not in ("xlsx", "md"):
        raise ValueError(f"Unsupported output_format={fmt!r} for XLSX (allowed: auto, xlsx, md)")

    base_bytes = sanitize_xlsx(data, opts, SanitizeReport()) if sanitize else data
    wb = openpyxl.load_workbook(io.BytesIO(base_bytes), data_only=True)
    sheet_names = [ws.title for ws in wb.worksheets]
    total = len(sheet_names)
    selected = parse_page_spec(pages_spec, total)
    chunks = _chunk_pages(selected, pages_per_chunk)
    artifacts: list[OutputArtifact] = []

    for ch in chunks:
        sub_bytes = _keep_only_sheets(base_bytes, set(ch))
        if len(ch) == 1:
            label = f"sheet_{ch[0]:03d}_{_safe_slug(sheet_names[ch[0] - 1])}"
        else:
            label = _chunk_label(ch, "sheet")

        if fmt == "xlsx":
            artifacts.append(
                OutputArtifact(
                    name=f"pages/{label}.xlsx",
                    content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    data=sub_bytes,
                )
            )
        else:
            res = parser.parse_bytes(sub_bytes, f"{label}.xlsx", options=opts)
            artifacts.append(
                OutputArtifact(
                    name=f"pages/{label}.md",
                    content_type="text/markdown; charset=utf-8",
                    data=res.markdown.encode("utf-8"),
                )
            )

    return total, selected, fmt, artifacts


def _split_markdown_fallback(
    data: bytes,
    filename: str,
    pages_spec: Optional[str],
    pages_per_chunk: int,
    output_format: str,
    opts: ParseOptions,
    parser: SafeDocumentParser,
) -> tuple[int, list[int], str, list[OutputArtifact]]:
    """Split DOCX / DOC / PPT / XLS into logical pages/slides/sheets as sanitized Markdown."""
    fmt = "md" if output_format == "auto" else output_format
    if fmt != "md":
        raise ValueError(f"Format {Path(filename).suffix.lower()} supports output_format='md' (or 'auto') only")

    res = parser.parse_bytes(data, filename, options=opts)
    ext = Path(filename).suffix.lower()

    if ext == ".ppt":
        parts = [p.strip() for p in re.split(r"\n\s*---\s*\n", res.markdown) if p.strip()]
    elif ext == ".xls":
        parts = [p.strip() for p in re.split(r"(?m)(?=^## )", res.markdown) if p.strip()]
    else:
        # DOCX / DOC / text: split on explicit form-feed / horizontal page breaks if present
        parts = [p.strip() for p in re.split(r"\f|\n\s*---\s*\n", res.markdown) if p.strip()]

    if not parts:
        parts = [res.markdown]

    total = len(parts)
    selected = parse_page_spec(pages_spec, total)
    chunks = _chunk_pages(selected, pages_per_chunk)
    artifacts: list[OutputArtifact] = []

    for ch in chunks:
        joined = "\n\n---\n\n".join(parts[p - 1] for p in ch)
        artifacts.append(
            OutputArtifact(
                name=f"pages/{_chunk_label(ch, 'page')}.md",
                content_type="text/markdown; charset=utf-8",
                data=joined.encode("utf-8"),
            )
        )

    return total, selected, fmt, artifacts


def split_document_bytes(
    data: bytes,
    filename: str,
    pages: Optional[str] = None,
    pages_per_chunk: int = 1,
    output_format: str = "auto",
    dpi: int = 150,
    sanitize: bool = True,
    options: Optional[ParseOptions] = None,
    parser: Optional[SafeDocumentParser] = None,
) -> SplitResult:
    """Split a single document into per-page (or chunked) OutputArtifacts."""
    opts = options or ParseOptions()
    p = parser or SafeDocumentParser()
    t0 = time.perf_counter()

    ext = Path(filename).suffix.lower()
    file_type = ext.lstrip(".") or "unknown"
    chunk_size = max(1, pages_per_chunk)

    if ext == ".pdf":
        total, selected, resolved_fmt, page_artifacts = _split_pdf(
            data, pages, chunk_size, output_format, dpi, opts
        )
    elif ext == ".pptx":
        total, selected, resolved_fmt, page_artifacts = _split_pptx(
            data, pages, chunk_size, output_format, sanitize, opts, p
        )
    elif ext == ".xlsx":
        total, selected, resolved_fmt, page_artifacts = _split_xlsx(
            data, pages, chunk_size, output_format, sanitize, opts, p
        )
    else:
        total, selected, resolved_fmt, page_artifacts = _split_markdown_fallback(
            data, filename, pages, chunk_size, output_format, opts, p
        )

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    manifest_bytes = json.dumps(
        {
            "filename": Path(filename).name,
            "file_type": file_type,
            "output_format": resolved_fmt,
            "total_pages": total,
            "selected_pages": selected,
            "pages_per_chunk": chunk_size,
            "split_count": len(page_artifacts),
            "elapsed_ms": elapsed_ms,
            "files": [a.name for a in page_artifacts],
        },
        ensure_ascii=False,
        indent=2,
    ).encode("utf-8")

    all_artifacts = [
        OutputArtifact(
            name="manifest.json",
            content_type="application/json; charset=utf-8",
            data=manifest_bytes,
        ),
        *page_artifacts,
    ]

    return SplitResult(
        filename=Path(filename).name,
        file_type=file_type,
        output_format=resolved_fmt,
        total_pages=total,
        selected_pages=selected,
        pages_per_chunk=chunk_size,
        elapsed_ms=elapsed_ms,
        artifacts=all_artifacts,
    )
