"""Main orchestrator: Pre-Sanitize -> MarkItDown -> Unicode Post-Sanitize."""

import io
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from markitdown import MarkItDown, StreamInfo

from .sanitizers import (
    ParseOptions,
    SanitizeReport,
    extract_safe_doc_markdown,
    extract_safe_pdf_markdown,
    extract_safe_ppt_markdown,
    extract_safe_xls_markdown,
    sanitize_docx,
    sanitize_pptx,
    sanitize_xlsx,
)
from .unicode_filter import strip_invisible_unicode

_EXT_TO_MIME = {
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".pdf": "application/pdf",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".csv": "text/csv",
    ".json": "application/json",
    ".xml": "application/xml",
    ".html": "text/html",
    ".htm": "text/html",
}

_PLAIN_TEXT_EXTS = {".txt", ".md", ".csv", ".json", ".xml", ".yaml", ".yml", ".log"}


@dataclass
class ParseResult:
    filename: str
    file_type: str
    markdown: str
    elapsed_ms: float
    report: SanitizeReport

    def to_dict(self, include_page_details: bool = True) -> dict:
        rep = self.report.to_dict()
        if not include_page_details:
            rep.pop("pages", None)
        return {
            "filename": self.filename,
            "file_type": self.file_type,
            "markdown": self.markdown,
            "elapsed_ms": self.elapsed_ms,
            "report": rep,
        }


class SafeDocumentParser:
    """Converts documents to clean Markdown while stripping invisible/hidden text."""

    def __init__(self) -> None:
        self._local = threading.local()

    def _get_markitdown(self) -> MarkItDown:
        md = getattr(self._local, "md", None)
        if md is None:
            md = MarkItDown(enable_plugins=False)
            self._local.md = md
        return md

    def _convert_with_markitdown(self, clean_bytes: bytes, ext: str, filename: str) -> str:
        stream_info = StreamInfo(
            extension=ext,
            mimetype=_EXT_TO_MIME.get(ext),
            filename=filename,
        )
        result = self._get_markitdown().convert_stream(io.BytesIO(clean_bytes), stream_info=stream_info)
        return result.text_content or ""

    def parse_bytes_with_sanitized(
        self,
        data: bytes,
        filename: str,
        options: Optional[ParseOptions] = None,
    ) -> tuple[ParseResult, bytes]:
        opts = options or ParseOptions()
        report = SanitizeReport()
        t0 = time.perf_counter()

        ext = Path(filename).suffix.lower()
        file_type = ext.lstrip(".") or "unknown"
        sanitized_bytes = data

        if ext == ".docx":
            sanitized_bytes = sanitize_docx(data, opts, report)
            markdown = self._convert_with_markitdown(sanitized_bytes, ext, filename)
        elif ext == ".doc":
            markdown = extract_safe_doc_markdown(data, opts, report)
        elif ext == ".xlsx":
            sanitized_bytes = sanitize_xlsx(data, opts, report)
            markdown = self._convert_with_markitdown(sanitized_bytes, ext, filename)
        elif ext == ".xls":
            markdown = extract_safe_xls_markdown(data, opts, report)
        elif ext == ".pptx":
            sanitized_bytes = sanitize_pptx(data, opts, report)
            markdown = self._convert_with_markitdown(sanitized_bytes, ext, filename)
        elif ext == ".ppt":
            markdown = extract_safe_ppt_markdown(data, opts, report)
        elif ext == ".pdf":
            markdown = extract_safe_pdf_markdown(data, opts, report)
        elif ext in _PLAIN_TEXT_EXTS:
            markdown = data.decode("utf-8", errors="replace")
        else:
            markdown = self._convert_with_markitdown(data, ext, filename)

        if opts.strip_unicode:
            markdown, stripped = strip_invisible_unicode(markdown)
            report.stripped_unicode_chars += stripped

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        res = ParseResult(
            filename=os.path.basename(filename),
            file_type=file_type,
            markdown=markdown.strip(),
            elapsed_ms=elapsed_ms,
            report=report,
        )
        return res, sanitized_bytes

    def parse_bytes(
        self,
        data: bytes,
        filename: str,
        options: Optional[ParseOptions] = None,
    ) -> ParseResult:
        res, _ = self.parse_bytes_with_sanitized(data, filename, options=options)
        return res

    def parse_file(self, path: str | Path, options: Optional[ParseOptions] = None) -> ParseResult:
        p = Path(path)
        return self.parse_bytes(p.read_bytes(), p.name, options=options)
