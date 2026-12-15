"""FastAPI HTTP service exposing unified POST /convert, GET /download (polling), and GET /health."""

import asyncio
import json
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal, Optional

import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import JSONResponse, PlainTextResponse, Response

from .archive_extractor import extract_archive_bytes
from .assets import OutputArtifact, build_output_artifacts
from .crypto_utils import (
    PasswordConfigError,
    PasswordDecryptError,
    decrypt_password,
    get_password_encryption_key,
)
from .jobs import JobStore, ResponseType, TaskType
from .limiter import ParseConcurrencyLimiter, QueueFullError, QueueTimeoutError
from .multipart_response import build_multipart_mixed_response
from .parser import ParseResult, SafeDocumentParser
from .s3_uploader import S3ArtifactUploader, S3Config
from .sanitizers.common import ParseOptions
from .splitter import split_document_bytes
from .unlocker import unlock_document_bytes

_parser = SafeDocumentParser()
_limiter = ParseConcurrencyLimiter.from_env()
_job_store = JobStore.from_env()
_s3_uploader_override: Optional[S3ArtifactUploader] = None
_s3_uploader_cached: Optional[tuple[S3Config, S3ArtifactUploader]] = None
_background_tasks: set[asyncio.Task] = set()


def configure_limiter(limiter: ParseConcurrencyLimiter) -> None:
    """Replace the active concurrency limiter (useful for tests or programmatic setup)."""
    global _limiter
    old = _limiter
    _limiter = limiter
    old.shutdown()


def configure_s3_uploader(uploader: Optional[S3ArtifactUploader]) -> None:
    """Inject a custom S3ArtifactUploader (or None to revert to ENV-based S3Config)."""
    global _s3_uploader_override, _s3_uploader_cached
    _s3_uploader_override = uploader
    _s3_uploader_cached = None


def configure_job_store(store: JobStore) -> None:
    """Replace the active polling JobStore (useful for tests or custom storage paths)."""
    global _job_store
    _job_store = store


def _resolve_s3_uploader() -> Optional[S3ArtifactUploader]:
    global _s3_uploader_cached
    if _s3_uploader_override is not None:
        return _s3_uploader_override
    cfg = S3Config.from_env()
    if cfg is None:
        _s3_uploader_cached = None
        return None
    if _s3_uploader_cached is not None and _s3_uploader_cached[0] == cfg:
        return _s3_uploader_cached[1]
    uploader = S3ArtifactUploader(cfg)
    _s3_uploader_cached = (cfg, uploader)
    return uploader


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    await _job_store.start_scheduler()
    try:
        yield
    finally:
        await _job_store.stop_scheduler()
        _limiter.shutdown()


app = FastAPI(
    title="rpa-parse-md",
    version="0.4.0",
    description=(
        "Unified document conversion & archive extraction service (DOCX, DOC, XLSX, XLS, PPTX, PPT, PDF, ZIP, 7Z) "
        "via POST /convert (parse, bundle, split, archive; sync or polling; optional encrypted password) and GET /download."
    ),
    lifespan=_lifespan,
)


@dataclass
class _ConvertOutcome:
    response_type: ResponseType
    elapsed_ms: float
    queue_wait_ms: float
    json_payload: Optional[dict[str, Any]] = None
    artifacts: list[OutputArtifact] = field(default_factory=list)
    headers: dict[str, str] = field(default_factory=dict)
    single_file_mode: bool = False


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


async def _run_queued(fn: Callable[[], Any], filename: str):
    try:
        return await _limiter.run(fn)
    except QueueFullError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except QueueTimeoutError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Failed to convert {filename}: {exc}") from exc


async def _upload_to_s3(
    uploader: S3ArtifactUploader,
    artifacts: list[OutputArtifact],
    s3_prefix: Optional[str],
    job_id: Optional[str],
) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(
            uploader.upload_artifacts,
            artifacts,
            prefix_override=s3_prefix,
            job_id=job_id,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"S3 upload failed: {exc}") from exc


async def _execute_convert(
    *,
    raw: bytes,
    filename: str,
    task_type: TaskType,
    response_type: ResponseType,
    opts: ParseOptions,
    dpi: int,
    sanitize: bool,
    include_page_details: bool,
    upload_s3: bool,
    extract_images: bool,
    render_scan_pages: bool,
    pages: Optional[str],
    pages_per_chunk: int,
    output_format: Literal["auto", "pdf", "png", "md", "pptx", "xlsx"],
    s3_prefix: Optional[str],
    uploader: Optional[S3ArtifactUploader],
    password: Optional[str] = None,
    job_id: Optional[str] = None,
    on_start: Optional[Callable[[], None]] = None,
) -> _ConvertOutcome:
    clamped_dpi = max(72, min(dpi, 300))

    if task_type == "parse":
        def _work_parse() -> tuple[ParseResult, bool]:
            if on_start is not None:
                on_start()
            unlocked, pw_used = unlock_document_bytes(raw, filename, password=password)
            return _parser.parse_bytes(unlocked, filename, options=opts), pw_used

        (res, pw_used), queue_wait_ms = await _run_queued(_work_parse, filename)

        if response_type == "file":
            art = OutputArtifact(
                name="document.md",
                content_type="text/markdown; charset=utf-8",
                data=res.markdown.encode("utf-8"),
            )
            return _ConvertOutcome(
                response_type="file",
                elapsed_ms=res.elapsed_ms,
                queue_wait_ms=queue_wait_ms,
                artifacts=[art],
                single_file_mode=True,
                headers={
                    "X-File-Type": res.file_type,
                    "X-Password-Used": str(pw_used).lower(),
                    "X-Elapsed-Ms": str(res.elapsed_ms),
                    "X-Queue-Wait-Ms": str(queue_wait_ms),
                    "X-Hidden-Removed": str(res.report.total_hidden_removed),
                    "X-Fallback-Scan-Pages": ",".join(str(p) for p in res.report.fallback_scan_pages),
                },
            )

        if upload_s3:
            assert uploader is not None
            artifacts = [
                OutputArtifact(
                    name="document.md",
                    content_type="text/markdown; charset=utf-8",
                    data=res.markdown.encode("utf-8"),
                ),
                OutputArtifact(
                    name="report.json",
                    content_type="application/json; charset=utf-8",
                    data=json.dumps(
                        {
                            "filename": res.filename,
                            "file_type": res.file_type,
                            "password_used": pw_used,
                            "elapsed_ms": res.elapsed_ms,
                            "queue_wait_ms": queue_wait_ms,
                            "report": res.report.to_dict(),
                        },
                        ensure_ascii=False,
                        indent=2,
                    ).encode("utf-8"),
                ),
            ]
            upload_payload = await _upload_to_s3(uploader, artifacts, s3_prefix, job_id)
            return _ConvertOutcome(
                response_type="json",
                elapsed_ms=res.elapsed_ms,
                queue_wait_ms=queue_wait_ms,
                json_payload={
                    "job_id": upload_payload["job_id"],
                    "filename": res.filename,
                    "file_type": res.file_type,
                    "password_used": pw_used,
                    "elapsed_ms": res.elapsed_ms,
                    "queue_wait_ms": queue_wait_ms,
                    "report": res.report.to_dict(),
                    "s3": upload_payload["s3"],
                    "files": upload_payload["files"],
                },
            )

        payload = res.to_dict(include_page_details=include_page_details)
        payload["password_used"] = pw_used
        payload["queue_wait_ms"] = queue_wait_ms
        if job_id is not None:
            payload["job_id"] = job_id
        return _ConvertOutcome(
            response_type="json",
            elapsed_ms=res.elapsed_ms,
            queue_wait_ms=queue_wait_ms,
            json_payload=payload,
        )

    if task_type == "bundle":
        def _work_bundle() -> tuple[ParseResult, list[OutputArtifact], bool]:
            if on_start is not None:
                on_start()
            unlocked, pw_used = unlock_document_bytes(raw, filename, password=password)
            res, sanitized = _parser.parse_bytes_with_sanitized(unlocked, filename, options=opts)
            arts = build_output_artifacts(
                raw_bytes=sanitized,
                filename=filename,
                result=res,
                extract_images=extract_images,
                render_scan_pages=render_scan_pages,
                scan_dpi=clamped_dpi,
            )
            return res, arts, pw_used

        (res, artifacts, pw_used), queue_wait_ms = await _run_queued(_work_bundle, filename)

        artifacts[1] = OutputArtifact(
            name="report.json",
            content_type="application/json; charset=utf-8",
            data=json.dumps(
                {
                    "filename": res.filename,
                    "file_type": res.file_type,
                    "password_used": pw_used,
                    "elapsed_ms": res.elapsed_ms,
                    "queue_wait_ms": queue_wait_ms,
                    "report": res.report.to_dict(),
                },
                ensure_ascii=False,
                indent=2,
            ).encode("utf-8"),
        )

        if response_type == "file":
            return _ConvertOutcome(
                response_type="file",
                elapsed_ms=res.elapsed_ms,
                queue_wait_ms=queue_wait_ms,
                artifacts=artifacts,
                single_file_mode=False,
                headers={
                    "X-File-Type": res.file_type,
                    "X-Password-Used": str(pw_used).lower(),
                    "X-Elapsed-Ms": str(res.elapsed_ms),
                    "X-Queue-Wait-Ms": str(queue_wait_ms),
                    "X-Hidden-Removed": str(res.report.total_hidden_removed),
                    "X-Fallback-Scan-Pages": ",".join(str(p) for p in res.report.fallback_scan_pages),
                },
            )

        assert uploader is not None
        upload_payload = await _upload_to_s3(uploader, artifacts, s3_prefix, job_id)
        return _ConvertOutcome(
            response_type="json",
            elapsed_ms=res.elapsed_ms,
            queue_wait_ms=queue_wait_ms,
            json_payload={
                "job_id": upload_payload["job_id"],
                "filename": res.filename,
                "file_type": res.file_type,
                "password_used": pw_used,
                "elapsed_ms": res.elapsed_ms,
                "queue_wait_ms": queue_wait_ms,
                "report": res.report.to_dict(),
                "s3": upload_payload["s3"],
                "files": upload_payload["files"],
            },
        )

    if task_type == "split":
        def _work_split():
            if on_start is not None:
                on_start()
            unlocked, pw_used = unlock_document_bytes(raw, filename, password=password)
            split_res = split_document_bytes(
                data=unlocked,
                filename=filename,
                pages=pages,
                pages_per_chunk=pages_per_chunk,
                output_format=output_format,
                dpi=clamped_dpi,
                sanitize=sanitize,
                options=opts,
                parser=_parser,
            )
            return split_res, pw_used

        (split_res, pw_used), queue_wait_ms = await _run_queued(_work_split, filename)

        if response_type == "file":
            return _ConvertOutcome(
                response_type="file",
                elapsed_ms=split_res.elapsed_ms,
                queue_wait_ms=queue_wait_ms,
                artifacts=split_res.artifacts,
                single_file_mode=False,
                headers={
                    "X-File-Type": split_res.file_type,
                    "X-Password-Used": str(pw_used).lower(),
                    "X-Output-Format": split_res.output_format,
                    "X-Total-Pages": str(split_res.total_pages),
                    "X-Split-Count": str(len(split_res.artifacts) - 1),
                    "X-Elapsed-Ms": str(split_res.elapsed_ms),
                    "X-Queue-Wait-Ms": str(queue_wait_ms),
                },
            )

        assert uploader is not None
        upload_payload = await _upload_to_s3(uploader, split_res.artifacts, s3_prefix, job_id)
        return _ConvertOutcome(
            response_type="json",
            elapsed_ms=split_res.elapsed_ms,
            queue_wait_ms=queue_wait_ms,
            json_payload={
                "job_id": upload_payload["job_id"],
                "filename": split_res.filename,
                "file_type": split_res.file_type,
                "password_used": pw_used,
                "output_format": split_res.output_format,
                "total_pages": split_res.total_pages,
                "selected_pages": split_res.selected_pages,
                "pages_per_chunk": split_res.pages_per_chunk,
                "split_count": len(split_res.artifacts) - 1,
                "elapsed_ms": split_res.elapsed_ms,
                "queue_wait_ms": queue_wait_ms,
                "s3": upload_payload["s3"],
                "files": upload_payload["files"],
            },
        )

    # task_type == "archive"
    def _work_archive():
        if on_start is not None:
            on_start()
        return extract_archive_bytes(data=raw, filename=filename, password=password)

    arc_res, queue_wait_ms = await _run_queued(_work_archive, filename)

    if response_type == "file":
        return _ConvertOutcome(
            response_type="file",
            elapsed_ms=arc_res.elapsed_ms,
            queue_wait_ms=queue_wait_ms,
            artifacts=arc_res.artifacts,
            single_file_mode=False,
            headers={
                "X-File-Type": arc_res.archive_type,
                "X-Password-Used": str(arc_res.password_used).lower(),
                "X-File-Count": str(arc_res.file_count),
                "X-Total-Bytes": str(arc_res.total_bytes),
                "X-Elapsed-Ms": str(arc_res.elapsed_ms),
                "X-Queue-Wait-Ms": str(queue_wait_ms),
            },
        )

    assert uploader is not None
    upload_payload = await _upload_to_s3(uploader, arc_res.artifacts, s3_prefix, job_id)
    return _ConvertOutcome(
        response_type="json",
        elapsed_ms=arc_res.elapsed_ms,
        queue_wait_ms=queue_wait_ms,
        json_payload={
            "job_id": upload_payload["job_id"],
            "filename": arc_res.filename,
            "file_type": arc_res.archive_type,
            "password_used": arc_res.password_used,
            "file_count": arc_res.file_count,
            "total_bytes": arc_res.total_bytes,
            "elapsed_ms": arc_res.elapsed_ms,
            "queue_wait_ms": queue_wait_ms,
            "s3": upload_payload["s3"],
            "files": upload_payload["files"],
        },
    )


def _outcome_to_response(outcome: _ConvertOutcome, extra_headers: Optional[dict[str, str]] = None) -> Response:
    hdrs = dict(outcome.headers)
    if extra_headers:
        hdrs.update(extra_headers)

    if outcome.response_type == "json":
        return JSONResponse(content=outcome.json_payload, headers=hdrs or None)

    if outcome.single_file_mode:
        art = outcome.artifacts[0]
        return PlainTextResponse(
            content=art.data.decode("utf-8"),
            media_type=art.content_type,
            headers=hdrs,
        )

    return build_multipart_mixed_response(outcome.artifacts, extra_headers=hdrs)


@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "rpa-parse-md",
        "concurrency": _limiter.stats().to_dict(),
        "s3_configured": _resolve_s3_uploader() is not None,
        "password_key_configured": get_password_encryption_key() is not None,
        "jobs": _job_store.stats(),
    }


@app.post("/convert")
async def convert_document(
    file: UploadFile = File(...),
    task_type: TaskType = Query(
        "parse",
        alias="type",
        description="Conversion type: parse (Markdown), bundle (Markdown + images/scan pages), split (multi-page split), archive (extract zip/7z)",
    ),
    response_type: Optional[ResponseType] = Query(
        None,
        description="file = direct file or multipart/mixed; json = JSON payload (inline for parse, S3 metadata for bundle/split/archive). Defaults to json for parse, file for bundle/split/archive.",
    ),
    mode: Literal["sync", "polling"] = Query(
        "sync",
        description="sync = wait and return result immediately; polling = return 202 with job_id and download via GET /download",
    ),
    # Flat common Form options
    encrypted_password: Optional[str] = Form(
        None,
        description="Optional file/archive password encrypted with shared ENV PASSWORD_ENCRYPTION_KEY (AES-256-GCM or Fernet)",
    ),
    sanitize: bool = Form(True),
    min_font_pt: float = Form(4.5),
    min_contrast_ratio: float = Form(1.25),
    pdf_pixel_check: bool = Form(True),
    pdf_strict_fallback: bool = Form(False),
    strip_unicode: bool = Form(True),
    dpi: int = Form(150),
    s3_prefix: Optional[str] = Form(None),
    # Flat parse Form options
    include_page_details: bool = Form(True),
    upload_s3: bool = Form(False),
    # Flat bundle Form options
    extract_images: bool = Form(True),
    render_scan_pages: bool = Form(True),
    # Flat split Form options
    pages: Optional[str] = Form(None),
    pages_per_chunk: int = Form(1),
    output_format: Literal["auto", "pdf", "png", "md", "pptx", "xlsx"] = Form("auto"),
) -> Response:
    if not file.filename:
        raise HTTPException(status_code=400, detail="Missing filename")

    effective_response_type: ResponseType = (
        response_type if response_type is not None else ("json" if task_type == "parse" else "file")
    )

    if task_type == "split" and pages_per_chunk < 1:
        raise HTTPException(status_code=400, detail="pages_per_chunk must be >= 1")

    plain_password: Optional[str] = None
    if encrypted_password is not None and encrypted_password.strip():
        try:
            plain_password = decrypt_password(encrypted_password)
        except PasswordConfigError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except PasswordDecryptError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    needs_s3 = effective_response_type == "json" and (task_type in ("bundle", "split", "archive") or upload_s3)
    uploader: Optional[S3ArtifactUploader] = None
    if needs_s3:
        uploader = _resolve_s3_uploader()
        if uploader is None:
            raise HTTPException(
                status_code=503,
                detail="S3 is not configured. Set S3_BUCKET (and S3_ENDPOINT_URL / credentials) to use S3 JSON mode.",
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

    if mode == "sync":
        outcome = await _execute_convert(
            raw=raw,
            filename=file.filename,
            task_type=task_type,
            response_type=effective_response_type,
            opts=opts,
            dpi=dpi,
            sanitize=sanitize,
            include_page_details=include_page_details,
            upload_s3=upload_s3,
            extract_images=extract_images,
            render_scan_pages=render_scan_pages,
            pages=pages,
            pages_per_chunk=pages_per_chunk,
            output_format=output_format,
            s3_prefix=s3_prefix,
            uploader=uploader,
            password=plain_password,
        )
        return _outcome_to_response(outcome)

    # mode == "polling"
    if _limiter.is_queue_full():
        raise HTTPException(
            status_code=429,
            detail=f"Parse queue is full (max_queue_size={_limiter.max_queue_size})",
        )

    store = _job_store
    job = store.create(task_type=task_type, response_type=effective_response_type, filename=file.filename)

    async def _run_background() -> None:
        try:
            outcome = await _execute_convert(
                raw=raw,
                filename=file.filename,
                task_type=task_type,
                response_type=effective_response_type,
                opts=opts,
                dpi=dpi,
                sanitize=sanitize,
                include_page_details=include_page_details,
                upload_s3=upload_s3,
                extract_images=extract_images,
                render_scan_pages=render_scan_pages,
                pages=pages,
                pages_per_chunk=pages_per_chunk,
                output_format=output_format,
                s3_prefix=s3_prefix,
                uploader=uploader,
                password=plain_password,
                job_id=job.job_id,
                on_start=lambda: store.mark_processing(job.job_id),
            )
            if outcome.response_type == "json":
                assert outcome.json_payload is not None
                await asyncio.to_thread(
                    store.mark_completed_json,
                    job.job_id,
                    outcome.json_payload,
                    outcome.elapsed_ms,
                    outcome.queue_wait_ms,
                )
            else:
                await asyncio.to_thread(
                    store.mark_completed_files,
                    job.job_id,
                    outcome.artifacts,
                    outcome.headers,
                    outcome.single_file_mode,
                    outcome.elapsed_ms,
                    outcome.queue_wait_ms,
                )
        except HTTPException as exc:
            store.mark_failed(job.job_id, error=str(exc.detail), status_code=exc.status_code)
        except Exception as exc:
            store.mark_failed(job.job_id, error=str(exc), status_code=500)

    task = asyncio.create_task(_run_background(), name=f"convert-job-{job.job_id}")
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)

    return JSONResponse(status_code=202, content=job.to_status_dict())


@app.get("/download")
async def download_result(
    job_id: str = Query(..., description="Job ID returned by POST /convert?mode=polling"),
    status_only: bool = Query(
        False,
        description="Return JSON job status/metadata without downloading binary output",
    ),
    file: Optional[str] = Query(
        None,
        description="Optional artifact name (e.g. 'pages/page_001.pdf', 'files/doc.pdf', or 'document.md') to download a single file",
    ),
) -> Response:
    store = _job_store
    rec = store.get(job_id)
    if rec is None:
        raise HTTPException(status_code=404, detail=f"Job not found or expired: {job_id}")

    if rec.status in ("queued", "processing"):
        return JSONResponse(
            status_code=202,
            headers={"Retry-After": "2"},
            content=rec.to_status_dict(),
        )

    if rec.status == "failed":
        return JSONResponse(
            status_code=rec.error_status_code,
            content=rec.to_status_dict(),
        )

    # status == "completed" (never deleted on download; cleaned up by scheduled TTL sweeper)
    if status_only:
        return JSONResponse(status_code=200, content=rec.to_status_dict())

    if file is not None:
        if rec.response_type != "file":
            raise HTTPException(
                status_code=400,
                detail="Single-file download (?file=...) is only available for jobs created with response_type=file.",
            )
        art = await asyncio.to_thread(store.read_single_artifact, rec, file)
        if art is None:
            raise HTTPException(status_code=404, detail=f"Artifact {file!r} not found in job {job_id}")
        dl_name = Path(art.name).name.replace('"', "")
        return Response(
            content=art.data,
            media_type=art.content_type,
            headers={
                "Content-Disposition": f'attachment; filename="{dl_name}"',
                "X-Job-Id": job_id,
                "X-Artifact-Name": art.name,
            },
        )

    if rec.response_type == "json":
        payload = await asyncio.to_thread(store.read_json_result, rec)
        return JSONResponse(status_code=200, content=payload, headers={"X-Job-Id": job_id})

    artifacts = await asyncio.to_thread(store.read_artifacts, rec)
    hdrs = {**rec.headers, "X-Job-Id": job_id}
    if rec.single_file_mode:
        art = artifacts[0]
        return PlainTextResponse(
            content=art.data.decode("utf-8"),
            media_type=art.content_type,
            headers=hdrs,
        )

    return build_multipart_mixed_response(artifacts, extra_headers=hdrs)


def run() -> None:
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8090"))
    uvicorn.run("rpa_parse_md.api:app", host=host, port=port)


if __name__ == "__main__":
    run()
