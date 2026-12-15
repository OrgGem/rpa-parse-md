"""FastAPI HTTP service exposing safe document-to-Markdown parsing, multipart/mixed, and S3 upload."""

import asyncio
import json
import os
from contextlib import asynccontextmanager
from typing import Literal, Optional

import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import JSONResponse, PlainTextResponse, Response

from .assets import OutputArtifact, build_output_artifacts
from .limiter import ParseConcurrencyLimiter, QueueFullError, QueueTimeoutError
from .multipart_response import build_multipart_mixed_response
from .parser import ParseResult, SafeDocumentParser
from .s3_uploader import S3ArtifactUploader, S3Config
from .sanitizers.common import ParseOptions
from .splitter import SplitResult, split_document_bytes

_parser = SafeDocumentParser()
_limiter = ParseConcurrencyLimiter.from_env()
_s3_uploader_override: Optional[S3ArtifactUploader] = None


def configure_limiter(limiter: ParseConcurrencyLimiter) -> None:
    """Replace the active concurrency limiter (useful for tests or programmatic setup)."""
    global _limiter
    old = _limiter
    _limiter = limiter
    old.shutdown()


def configure_s3_uploader(uploader: Optional[S3ArtifactUploader]) -> None:
    """Inject a custom S3ArtifactUploader (or None to revert to ENV-based S3Config)."""
    global _s3_uploader_override
    _s3_uploader_override = uploader


def _resolve_s3_uploader() -> Optional[S3ArtifactUploader]:
    if _s3_uploader_override is not None:
        return _s3_uploader_override
    cfg = S3Config.from_env()
    return S3ArtifactUploader(cfg) if cfg is not None else None


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    yield
    _limiter.shutdown()


app = FastAPI(
    title="rpa-parse-md",
    version="0.2.0",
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


async def _run_queued(fn, filename: str):
    try:
        return await _limiter.run(fn)
    except QueueFullError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except QueueTimeoutError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Failed to parse {filename}: {exc}") from exc


@app.get("/health")
def health() -> dict:
    return {
        "status": "ok",
        "service": "rpa-parse-md",
        "concurrency": _limiter.stats().to_dict(),
        "s3_configured": _resolve_s3_uploader() is not None,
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
    res, queue_wait_ms = await _run_queued(
        lambda: _parser.parse_bytes(raw, file.filename, options=opts),
        file.filename,
    )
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
    res, queue_wait_ms = await _run_queued(
        lambda: _parser.parse_bytes(raw, file.filename, options=opts),
        file.filename,
    )

    headers = {
        "X-File-Type": res.file_type,
        "X-Elapsed-Ms": str(res.elapsed_ms),
        "X-Queue-Wait-Ms": str(queue_wait_ms),
        "X-Hidden-Removed": str(res.report.total_hidden_removed),
        "X-Fallback-Scan-Pages": ",".join(str(p) for p in res.report.fallback_scan_pages),
    }
    return PlainTextResponse(content=res.markdown, headers=headers)


@app.post("/v1/parse/bundle")
async def parse_document_bundle(
    file: UploadFile = File(...),
    response_type: Literal["file", "json"] = Query(
        "file",
        description="file = return multipart/mixed containing all output files; json = upload output files to S3 and return uploaded file metadata",
    ),
    extract_images: bool = Form(True),
    render_scan_pages: bool = Form(True),
    scan_dpi: int = Form(150),
    s3_prefix: Optional[str] = Form(None),
    min_font_pt: float = Form(4.5),
    min_contrast_ratio: float = Form(1.25),
    pdf_pixel_check: bool = Form(True),
    pdf_strict_fallback: bool = Form(False),
    strip_unicode: bool = Form(True),
) -> Response:
    if not file.filename:
        raise HTTPException(status_code=400, detail="Missing filename")

    uploader: Optional[S3ArtifactUploader] = None
    if response_type == "json":
        uploader = _resolve_s3_uploader()
        if uploader is None:
            raise HTTPException(
                status_code=503,
                detail="S3 is not configured. Set S3_BUCKET (and S3_ENDPOINT_URL / credentials) to use response_type=json.",
            )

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
    clamped_dpi = max(72, min(scan_dpi, 300))

    def _work() -> tuple[ParseResult, list[OutputArtifact]]:
        res, sanitized = _parser.parse_bytes_with_sanitized(raw, file.filename, options=opts)
        arts = build_output_artifacts(
            raw_bytes=sanitized,
            filename=file.filename,
            result=res,
            extract_images=extract_images,
            render_scan_pages=render_scan_pages,
            scan_dpi=clamped_dpi,
        )
        return res, arts

    (res, artifacts), queue_wait_ms = await _run_queued(_work, file.filename)

    # Refresh report.json artifact with exact queue_wait_ms
    artifacts[1] = OutputArtifact(
        name="report.json",
        content_type="application/json; charset=utf-8",
        data=json.dumps(
            {
                "filename": res.filename,
                "file_type": res.file_type,
                "elapsed_ms": res.elapsed_ms,
                "queue_wait_ms": queue_wait_ms,
                "report": res.report.to_dict(),
            },
            ensure_ascii=False,
            indent=2,
        ).encode("utf-8"),
    )

    if response_type == "file":
        return build_multipart_mixed_response(
            artifacts,
            extra_headers={
                "X-File-Type": res.file_type,
                "X-Elapsed-Ms": str(res.elapsed_ms),
                "X-Queue-Wait-Ms": str(queue_wait_ms),
                "X-Hidden-Removed": str(res.report.total_hidden_removed),
                "X-Fallback-Scan-Pages": ",".join(str(p) for p in res.report.fallback_scan_pages),
            },
        )

    # response_type == "json": upload artifacts to S3 without holding a CPU parse slot
    assert uploader is not None
    try:
        upload_payload = await asyncio.to_thread(
            uploader.upload_artifacts,
            artifacts,
            prefix_override=s3_prefix,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"S3 upload failed: {exc}") from exc

    return JSONResponse(
        content={
            "job_id": upload_payload["job_id"],
            "filename": res.filename,
            "file_type": res.file_type,
            "elapsed_ms": res.elapsed_ms,
            "queue_wait_ms": queue_wait_ms,
            "report": res.report.to_dict(),
            "s3": upload_payload["s3"],
            "files": upload_payload["files"],
        }
    )


@app.post("/v1/split")
async def split_document(
    file: UploadFile = File(...),
    response_type: Literal["file", "json"] = Query(
        "file",
        description="file = return multipart/mixed with each split page; json = upload split pages to S3 and return metadata",
    ),
    pages: Optional[str] = Form(
        None,
        description="1-based page list/ranges (e.g. '1,3,5', '2-4', '-3', '4-'); omit or 'all' to split all pages",
    ),
    pages_per_chunk: int = Form(1, description="Number of pages per split output file (default 1)"),
    output_format: Literal["auto", "pdf", "png", "md", "pptx", "xlsx"] = Form("auto"),
    dpi: int = Form(150),
    sanitize: bool = Form(True),
    s3_prefix: Optional[str] = Form(None),
    min_font_pt: float = Form(4.5),
    min_contrast_ratio: float = Form(1.25),
    pdf_pixel_check: bool = Form(True),
    pdf_strict_fallback: bool = Form(False),
    strip_unicode: bool = Form(True),
) -> Response:
    if not file.filename:
        raise HTTPException(status_code=400, detail="Missing filename")

    uploader: Optional[S3ArtifactUploader] = None
    if response_type == "json":
        uploader = _resolve_s3_uploader()
        if uploader is None:
            raise HTTPException(
                status_code=503,
                detail="S3 is not configured. Set S3_BUCKET (and S3_ENDPOINT_URL / credentials) to use response_type=json.",
            )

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

    split_res, queue_wait_ms = await _run_queued(
        lambda: split_document_bytes(
            data=raw,
            filename=file.filename,
            pages=pages,
            pages_per_chunk=pages_per_chunk,
            output_format=output_format,
            dpi=dpi,
            sanitize=sanitize,
            options=opts,
            parser=_parser,
        ),
        file.filename,
    )

    if response_type == "file":
        return build_multipart_mixed_response(
            split_res.artifacts,
            extra_headers={
                "X-File-Type": split_res.file_type,
                "X-Output-Format": split_res.output_format,
                "X-Total-Pages": str(split_res.total_pages),
                "X-Split-Count": str(len(split_res.artifacts) - 1),
                "X-Elapsed-Ms": str(split_res.elapsed_ms),
                "X-Queue-Wait-Ms": str(queue_wait_ms),
            },
        )

    assert uploader is not None
    try:
        upload_payload = await asyncio.to_thread(
            uploader.upload_artifacts,
            split_res.artifacts,
            prefix_override=s3_prefix,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"S3 upload failed: {exc}") from exc

    return JSONResponse(
        content={
            "job_id": upload_payload["job_id"],
            "filename": split_res.filename,
            "file_type": split_res.file_type,
            "output_format": split_res.output_format,
            "total_pages": split_res.total_pages,
            "selected_pages": split_res.selected_pages,
            "pages_per_chunk": split_res.pages_per_chunk,
            "split_count": len(split_res.artifacts) - 1,
            "elapsed_ms": split_res.elapsed_ms,
            "queue_wait_ms": queue_wait_ms,
            "s3": upload_payload["s3"],
            "files": upload_payload["files"],
        }
    )


def run() -> None:
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8090"))
    uvicorn.run("rpa_parse_md.api:app", host=host, port=port)


if __name__ == "__main__":
    run()
