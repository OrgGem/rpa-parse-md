"""FastAPI HTTP service exposing safe document-to-Markdown parsing."""

import os
from typing import Optional

import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import PlainTextResponse

from .parser import SafeDocumentParser
from .sanitizers.common import ParseOptions

app = FastAPI(
    title="rpa-parse-md",
    version="0.1.0",
    description="Pre-Sanitize -> MarkItDown -> Post-Sanitize document parsing service (DOCX, XLSX, PPTX, PDF).",
)

_parser = SafeDocumentParser()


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


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "service": "rpa-parse-md"}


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
    try:
        res = _parser.parse_bytes(raw, file.filename, options=opts)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Failed to parse {file.filename}: {exc}") from exc

    return res.to_dict(include_page_details=include_page_details)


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
    try:
        res = _parser.parse_bytes(raw, file.filename, options=opts)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Failed to parse {file.filename}: {exc}") from exc

    headers = {
        "X-File-Type": res.file_type,
        "X-Elapsed-Ms": str(res.elapsed_ms),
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
