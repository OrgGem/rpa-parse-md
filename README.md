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

## API Endpoints

- `GET /health` — Health check + live concurrency/queue metrics (`active`, `queued`, `max_concurrent`).
- `POST /v1/parse` — Multipart upload returning JSON `{ filename, file_type, markdown, elapsed_ms, queue_wait_ms, report }`.
- `POST /v1/parse/raw` — Multipart upload returning plain `text/markdown` with audit headers (`X-Hidden-Removed`, `X-Fallback-Scan-Pages`, `X-Elapsed-Ms`, `X-Queue-Wait-Ms`).

## Test Suite (35 Rich Fixtures: 7 Formats × 5 Injections)

Every fixture in `tests/fixtures/` includes business text, a structured table, a chart, an embedded image, and a distinct hidden-text injection vector (`tests/fixtures/manifest.json`):

```bash
# Regenerate all 35 fixtures (pure Python, no LibreOffice)
uv run python scripts/generate_fixtures.py

# Run all 43 tests (including 35-fixture matrix + FastAPI HTTP across all 7 formats)
uv run pytest -v
```
