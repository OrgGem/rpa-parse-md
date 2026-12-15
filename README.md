# rpa-parse-md

Safe, **zero-LibreOffice** document-to-Markdown parsing service wrapping **Microsoft MarkItDown** with pure-Python in-memory hidden/invisible text sanitizers across **all 7 formats**: `DOCX`, `DOC`, `XLSX`, `XLS`, `PPTX`, `PPT`, and `PDF` (including 2-layer scanned PDFs).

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

## Environment Variables (Concurrency & Queue)

| Variable | Default | Description |
| --- | :---: | --- |
| `HOST` | `0.0.0.0` | Server bind address |
| `PORT` | `8090` | Server port |
| `MAX_CONCURRENT_PARSES` | `2` | Maximum number of files parsed in parallel (bounded worker pool). Excess requests enter a FIFO waiting queue. |
| `MAX_QUEUE_SIZE` | `0` | Maximum queued requests (`0` = unlimited queue; `> 0` returns HTTP `429` when queue is full). |
| `QUEUE_WAIT_TIMEOUT_SECONDS` | `0` | Max wait time in queue (`0` = wait indefinitely; `> 0` returns HTTP `503` on timeout). |
| `S3_BUCKET` | *(empty)* | Required for `POST /v1/parse/bundle?response_type=json` (target S3/MinIO/R2 bucket). |
| `S3_ENDPOINT_URL` | *(empty)* | Optional custom endpoint for MinIO / S3-compatible storage (e.g. `http://minio:9000`). |
| `S3_REGION` | `us-east-1` | S3 region. |
| `S3_ACCESS_KEY_ID` / `S3_SECRET_ACCESS_KEY` | *(empty)* | S3 credentials (falls back to `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` / IAM role). |
| `S3_PREFIX` | `rpa-parse-md` | Default key prefix for uploaded artifacts. |
| `S3_PUBLIC_BASE_URL` | *(empty)* | Optional public CDN/gateway base URL; when unset, presigned GET URLs are generated. |
| `S3_PRESIGN_EXPIRES_SECONDS` | `3600` | Presigned URL expiry in seconds (`0` to omit `url`). |

## API Endpoints

- `GET /health` — Health check + live concurrency/queue metrics (`active`, `queued`, `max_concurrent`) + `s3_configured`.
- `POST /v1/parse` — Multipart upload returning JSON `{ filename, file_type, markdown, elapsed_ms, queue_wait_ms, report }`.
- `POST /v1/parse/raw` — Multipart upload returning plain `text/markdown` with audit headers (`X-Hidden-Removed`, `X-Fallback-Scan-Pages`, `X-Elapsed-Ms`, `X-Queue-Wait-Ms`).
- `POST /v1/parse/bundle?response_type=file|json` — Multi-artifact parse endpoint producing `document.md`, `report.json`, extracted embedded images (`images/*`), and rendered PDF fallback scan pages (`scan_pages/*`):
  - `response_type=file` (default): returns **RFC 2046 `multipart/mixed`** with each artifact as a separate binary/text part.
  - `response_type=json`: uploads all output artifacts to S3/MinIO and returns JSON metadata (`job_id`, `report`, `s3`, `files: [{ name, content_type, size_bytes, bucket, key, s3_uri, etag, url }]`).
- `POST /v1/split?response_type=file|json` — Simple 1-file → N-pages splitter (supports `PDF` → `pdf`/`png`/`md`, `PPTX` → `pptx`/`md`, `XLSX` → `xlsx`/`md`, and `DOCX`/`DOC`/`PPT`/`XLS` → `md`):
  - Form fields: `pages` (default empty / `"all"` = split all pages; supports `"1,3,5"`, `"2-4"`, `"-3"`, `"4-"`), `pages_per_chunk` (`1`), `output_format` (`auto` | `pdf` | `png` | `md` | `pptx` | `xlsx`), `dpi` (`150`), `sanitize` (`true`), `s3_prefix`.
  - Returns `multipart/mixed` when `response_type=file` or uploads all split pages to S3 and returns metadata JSON when `response_type=json`.

## Test Suite (35 Rich Fixtures: 7 Formats × 5 Injections)

Every fixture in `tests/fixtures/` includes business text, a structured table, a chart, an embedded image, and a distinct hidden-text injection vector (`tests/fixtures/manifest.json`):

```bash
# Regenerate all 35 fixtures (pure Python, no LibreOffice)
uv run python scripts/generate_fixtures.py

# Run all 43 tests (including 35-fixture matrix + FastAPI HTTP across all 7 formats)
uv run pytest -v
```
