# rpa-parse-md

Safe document-to-Markdown parsing service wrapping **Microsoft MarkItDown** with an in-memory **Pre-Sanitize → MarkItDown → Unicode Post-Sanitize** pipeline to strip hidden/invisible text across `DOCX`, `XLSX`, `PPTX`, and `PDF`.

## Architecture

```text
Input file (.docx / .xlsx / .pptx / .pdf)
  │
  ├─► [1. Pre-Sanitizer (in-memory BytesIO)]
  │     • DOCX : strips <w:vanish/>, <w:webHidden/>, <w:del>, comments, font < 4.5pt, low-contrast text
  │     • XLSX : strips hidden/veryHidden sheets, hidden rows/cols, ';;;' format, comments, low-contrast/tiny cells
  │     • PPTX : strips hidden slides (show="0"), speaker notes, off-slide shapes, low-contrast/tiny text
  │     • PDF  : PyMuPDF cropbox + micro-font + Tr=3/alpha + 72 DPI double-render pixel visibility verification
  │              (flags scanned or strict-fallback pages in report.fallback_scan_pages)
  │
  ├─► [2. MarkItDown (DOCX / XLSX / PPTX) or PyMuPDF Visible Extractor (PDF)]
  │
  └─► [3. Post-Sanitizer]
        Strips invisible/steganographic Unicode (Tags U+E0000–U+E007F, Zero-Width, BiDi overrides)
```

## Quick Start

### Local (uv)
```bash
uv sync --extra dev
uv run rpa-parse-md
```

### Docker
```bash
docker compose up -d --build
```

Server listens on `http://127.0.0.1:8090` (OpenAPI docs at `/docs`).

## API Endpoints

- `GET /health` — Health check.
- `POST /v1/parse` — Multipart file upload returning JSON `{ filename, file_type, markdown, elapsed_ms, report }`.
  - Optional form fields: `min_font_pt` (`4.5`), `min_contrast_ratio` (`1.25`), `pdf_pixel_check` (`true`), `pdf_strict_fallback` (`false`), `strip_unicode` (`true`), `include_page_details` (`true`).
- `POST /v1/parse/raw` — Multipart file upload returning plain `text/markdown` with audit headers (`X-Hidden-Removed`, `X-Fallback-Scan-Pages`, `X-Elapsed-Ms`).

## Tests

```bash
uv run pytest
```
