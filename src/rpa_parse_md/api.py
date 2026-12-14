"""FastAPI HTTP service exposing safe document-to-Markdown parsing with ENV concurrency queue."""

import os
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import PlainTextResponse

from .limiter import ParseConcurrencyLimiter, QueueFullError, QueueTimeoutError
from .parser import ParseResult, SafeDocumentParser
from .sanitizers.common import ParseOptions

_parser = SafeDocumentParser()
_limiter = ParseConcurrencyLimiter.from_env()


def configure_limiter(limiter: ParseConcurrencyLimiter) -> None:
    """Replace the active concurrency limiter (useful for tests or programmatic setup)."""
    global _limiter
    old = _limiter
    _limiter = limiter
    old.shutdown()


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    yield
    _limiter.shutdown()


app = FastAPI(
    title="rpa-parse-md",
    version="0.1.0",
    description="Pre-Sanitize -> MarkItDown -> Post-Sanitize document parsing service (DOCX, DOC, XLSX, XLS, PPTX, PPT, PDF).",
    lifespan=_lifespan,
)


def _build_options(
    min_font_pt: float,
    min_contrast_ratio: float,
    pdf_pixel_check: bool,
    pdf_strict_fallback: bool,
    strip_unicode: bool,
) -> ParseOptions:
    return ParseOptions(
        min_font_pt=min_font_pt,
        min_contrast_ratio=min_contrast_ratio,
        pdf_pixel_check=pdf_pixel_check,
        pdf_strict_fallback=pdf_strict_fallback,
        strip_unicode=strip_unicode,
    )


async def _parse_with_queue(raw: bytes, filename: str, opts: ParseOptions) -> tuple[ParseResult, float]:
    try:
        return await _limiter.run(lambda: _parser.parse_bytes(raw, filename, options=opts))
    except QueueFullError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except QueueTimeoutError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Failed to parse {filename}: {exc}") from exc


@app.get("/health")
def health() -> dict:
    return {
        "status": "ok",
        "service": "rpa-parse-md",
        "concurrency": _limiter.stats().to_dict(),
    }


@app.post("/v1/parse")
async def parse_document(
    file: UploadFile = File(...),
    min_font_pt: float = Form(4.5),
    min_contrast_ratio: float = Form(1.25),
    pdf_pixel_check: bool = Form(True),
    pdf_strict_fallback: bool = Form(False),
    strip_unicode: bool = Form(True),
    include_page_details: bool = Form(True),
) -> dict:
    if not file.filename:
        raise HTTPException(status_code=400, detail="Missing filename")

    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="Empty file")

    opts = _build_options(
        min_font_pt=min_font_pt,
        min_contrast_ratio=min_contrast_ratio,
        pdf_pixel_check=pdf_pixel_check,
        pdf_strict_fallback=pdf_strict_fallback,
        strip_unicode=strip_unicode,
    )
    res, queue_wait_ms = await _parse_with_queue(raw, file.filename, opts)
    payload = res.to_dict(include_page_details=include_page_details)
    payload["queue_wait_ms"] = queue_wait_ms
    return payload


@app.post("/v1/parse/raw", response_class=PlainTextResponse)
async def parse_document_raw(
    file: UploadFile = File(...),
    min_font_pt: float = Form(4.5),
    min_contrast_ratio: float = Form(1.25),
    pdf_pixel_check: bool = Form(True),
    pdf_strict_fallback: bool = Form(False),
    strip_unicode: bool = Form(True),
) -> PlainTextResponse:
    if not file.filename:
        raise HTTPException(status_code=400, detail="Missing filename")

    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="Empty file")

    opts = _build_options(
        min_font_pt=min_font_pt,
        min_contrast_ratio=min_contrast_ratio,
        pdf_pixel_check=pdf_pixel_check,
        pdf_strict_fallback=pdf_strict_fallback,
        strip_unicode=strip_unicode,
    )
    res, queue_wait_ms = await _parse_with_queue(raw, file.filename, opts)

    headers = {
        "X-File-Type": res.file_type,
        "X-Elapsed-Ms": str(res.elapsed_ms),
        "X-Queue-Wait-Ms": str(queue_wait_ms),
        "X-Hidden-Removed": str(res.report.total_hidden_removed),
        "X-Fallback-Scan-Pages": ",".join(str(p) for p in res.report.fallback_scan_pages),
    }
    return PlainTextResponse(content=res.markdown, headers=headers)


def run() -> None:
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8090"))
    uvicorn.run("rpa_parse_md.api:app", host=host, port=port)


if __name__ == "__main__":
    run()
