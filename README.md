# rpa-parse-md

Safe, **zero-LibreOffice** document conversion service wrapping **Microsoft MarkItDown** with pure-Python in-memory hidden/invisible text sanitizers across **all 7 formats**: `DOCX`, `DOC`, `XLSX`, `XLS`, `PPTX`, `PPT`, and `PDF` (including 2-layer scanned PDFs).

## Architecture (100% Pure Python — No LibreOffice)

```text
Input file (.docx / .doc / .xlsx / .xls / .pptx / .ppt / .pdf)
  │
  ├─► [1. Pre-Sanitizer / Safe Binary Extractor (in-memory)]
  │     • DOCX : lxml XML strip (<w:vanish/>, <w:webHidden/>, <w:del>, comments, font < 4.5pt, low-contrast) -> MarkItDown
  │     • DOC  : pure-Python olefile MS-DOC FIB/CLX/CHPX SPRM parser (sprmCFVanish, sprmCCv, sprmCIco, sprmCHps, sprmCFRMarkDel, ccpAtn)
  │     • XLSX : openpyxl strip (hidden/veryHidden sheets, hidden rows/cols, ';;;' format, comments, tiny/low-contrast) -> MarkItDown
  │     • XLS  : pure-Python xlrd (formatting_info=True) strip (hidden sheets/rows/cols, ';;;' format, comments, tiny/low-contrast)
  │     • PPTX : python-pptx strip (hidden slides show="0", speaker notes, off-slide shapes, tiny/low-contrast) -> MarkItDown
  │     • PPT  : pure-Python olefile MS-PPT record parser (RT_SlideShowSlideInfoAtom fHidden, RT_Notes, OfficeArtClientAnchor, StyleTextPropAtom)
  │     • PDF  : PyMuPDF cropbox + micro-font + Tr=3 texttrace + 72 DPI double-render pixel visibility verification
  │              (flags pure 2-layer scan or strict-fallback pages in report.fallback_scan_pages)
  │
  └─► [2. Post-Sanitizer]
        Strips invisible/steganographic Unicode (Tags U+E0000–U+E007F, Zero-Width, BiDi overrides)
```

## Quick Start

### Local (`uv`)
```bash
uv sync --extra dev
uv run rpa-parse-md
```

### Docker (lean `python:3.12-slim`, no LibreOffice)
```bash
docker compose up -d --build
```

Server listens on `http://127.0.0.1:8090` (OpenAPI Swagger UI at `/docs`).

## Environment Variables

| Variable | Default | Description |
| --- | :---: | --- |
| `HOST` | `0.0.0.0` | Server bind address |
| `PORT` | `8090` | Server port |
| `MAX_CONCURRENT_PARSES` | `2` | Maximum parallel CPU conversion jobs (excess requests wait in a FIFO queue). |
| `MAX_QUEUE_SIZE` | `0` | Maximum queued requests (`0` = unlimited; `> 0` returns HTTP `429` when full). |
| `QUEUE_WAIT_TIMEOUT_SECONDS` | `0` | Max queue wait time (`0` = wait indefinitely; `> 0` returns HTTP `503` on timeout). |
| `JOB_TTL_SECONDS` | `3600` (`1h`) | How long completed polling job files stay on disk before scheduled cleanup (accepts seconds or `1h`/`30m`/`90s`; blank defaults to `1h`). Downloads never delete files early. |
| `JOB_CLEANUP_INTERVAL_SECONDS` | `min(60, TTL)` | Background cleanup scheduler interval (accepts seconds or `1h`/`30m`/`60s`; if set while `JOB_TTL_SECONDS` is blank, sets both retention and sweep schedule). |
| `JOB_STORAGE_DIR` | `<temp>/rpa-parse-md-jobs` | Directory on disk storing temporary polling download files. |
| `S3_BUCKET` | *(empty)* | Required for `response_type=json` on `bundle`/`split` (or `parse` with `upload_s3=true`). |
| `S3_ENDPOINT_URL` | *(empty)* | Optional custom endpoint for MinIO / S3-compatible storage (e.g. `http://minio:9000`). |
| `S3_REGION` | `us-east-1` | S3 region. |
| `S3_ACCESS_KEY_ID` / `S3_SECRET_ACCESS_KEY` | *(empty)* | S3 credentials (falls back to `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` / IAM role). |
| `S3_PREFIX` | `rpa-parse-md` | Default key prefix for uploaded artifacts. |
| `S3_PUBLIC_BASE_URL` | *(empty)* | Optional public CDN/gateway base URL; when unset, presigned GET URLs are generated. |
| `S3_PRESIGN_EXPIRES_SECONDS` | `3600` | Presigned URL expiry in seconds (`0` to omit `url`). |

## Unified API Endpoints

### 1. `GET /health`
Returns service health, live concurrency/queue metrics (`active`, `queued`, `max_concurrent`), `s3_configured`, and polling job store stats.

### 2. `POST /convert`
Single unified endpoint for all conversion types using query parameters `type`, `response_type`, `mode` and flat `multipart/form-data` fields:

| `type` | `response_type` | Behavior |
| --- | --- | --- |
| `parse` *(default)* | `json` *(default)* | Inline JSON `{ filename, file_type, markdown, elapsed_ms, queue_wait_ms, report }` (set Form `upload_s3=true` to upload `document.md` + `report.json` to S3 instead) |
| `parse` | `file` | Raw `text/markdown; charset=utf-8` with audit headers (`X-Hidden-Removed`, `X-Fallback-Scan-Pages`, `X-Elapsed-Ms`, `X-Queue-Wait-Ms`) |
| `bundle` | `file` *(default)* | RFC 2046 `multipart/mixed` with `document.md`, `report.json`, extracted images (`images/*`), and rendered scan fallback pages (`scan_pages/*`) |
| `bundle` | `json` | Uploads all bundle artifacts to S3 and returns metadata JSON (`job_id`, `report`, `s3`, `files`) |
| `split` | `file` *(default)* | Splits 1 file into multiple pages/slides/sheets (`PDF` -> `pdf`/`png`/`md`, `PPTX` -> `pptx`/`md`, `XLSX` -> `xlsx`/`md`, `DOCX`/`DOC`/`PPT`/`XLS` -> `md`) and returns `multipart/mixed` (`manifest.json` + `pages/*`) |
| `split` | `json` | Uploads all split pages + `manifest.json` to S3 and returns metadata JSON (`job_id`, `total_pages`, `selected_pages`, `split_count`, `s3`, `files`) |

**Execution `mode`:**
- `mode=sync` *(default)*: waits in the concurrency queue and returns the final result directly.
- `mode=polling`: returns `HTTP 202 Accepted` immediately with `{ job_id, status, download_url }`; fetch the result via `GET /download?job_id=...`.

**Flat Form fields:**
- Common: `file` *(required)*, `sanitize` (`true`), `dpi` (`150`), `s3_prefix`, `min_font_pt` (`4.5`), `min_contrast_ratio` (`1.25`), `pdf_pixel_check` (`true`), `pdf_strict_fallback` (`false`), `strip_unicode` (`true`).
- `type=parse`: `include_page_details` (`true`), `upload_s3` (`false`).
- `type=bundle`: `extract_images` (`true`), `render_scan_pages` (`true`).
- `type=split`: `pages` (`null` / `"all"` / `"1,3-5"` / `"-3"` / `"4-"`), `pages_per_chunk` (`1`), `output_format` (`auto` | `pdf` | `png` | `md` | `pptx` | `xlsx`).

### 3. `GET /download`
Polls status and downloads completed results created via `POST /convert?mode=polling`:
- Query params:
  - `job_id` *(required)*
  - `status_only=true` *(optional)*: return JSON status/metadata without transferring binary files
  - `file=<artifact_name>` *(optional)*: download a single file from a `response_type=file` job (e.g. `pages/page_001.pdf`)
- Status codes:
  - `202 Accepted` (`Retry-After: 2`): job is `queued` or `processing`
  - `200 OK`: returns the full result (files are **retained** across downloads and cleared automatically by the scheduled cleanup after `JOB_TTL_SECONDS`, default `1h`)
  - `400` / `422` / `502`: job `failed` with JSON error details
  - `404 Not Found`: unknown or expired `job_id`

## Test Suite

```bash
# Regenerate all 35 fixtures (pure Python, no LibreOffice)
uv run python scripts/generate_fixtures.py

# Run full pytest suite
uv run pytest -v
```
