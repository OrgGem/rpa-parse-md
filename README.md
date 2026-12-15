# rpa-parse-md

Safe, **zero-LibreOffice** document conversion & archive extraction service wrapping **Microsoft MarkItDown** with pure-Python in-memory hidden/invisible text sanitizers across **all 7 document formats** (`DOCX`, `DOC`, `XLSX`, `XLS`, `PPTX`, `PPT`, `PDF` including 2-layer scanned PDFs) plus **archive extraction** (`.zip`, `.7z`) and **shared-key encrypted password unlocking**.

## Architecture (100% Pure Python — No LibreOffice)

```text
Input file (.docx / .doc / .xlsx / .xls / .pptx / .ppt / .pdf / .zip / .7z)
  │
  ├─► [0. Optional Shared-Key Password Unlock (in-memory)]
  │     Decrypts `encrypted_password` with ENV `PASSWORD_ENCRYPTION_KEY` (AES-256-GCM / Fernet)
  │     Unlocks password-protected PDF, Office (DOCX/XLSX/PPTX/DOC/XLS/PPT), ZIP (ZipCrypto/AES-256), and 7Z (body/header)
  │
  ├─► [1. Pre-Sanitizer / Safe Binary Extractor / Archive Extractor (in-memory)]
  │     • DOCX : lxml XML strip (<w:vanish/>, <w:webHidden/>, <w:del>, comments, font < 4.5pt, low-contrast) -> MarkItDown
  │     • DOC  : pure-Python olefile MS-DOC FIB/CLX/CHPX SPRM parser (sprmCFVanish, sprmCCv, sprmCIco, sprmCHps, sprmCFRMarkDel, ccpAtn)
  │     • XLSX : openpyxl strip (hidden/veryHidden sheets, hidden rows/cols, ';;;' format, comments, tiny/low-contrast) -> MarkItDown
  │     • XLS  : pure-Python xlrd (formatting_info=True) strip (hidden sheets/rows/cols, ';;;' format, comments, tiny/low-contrast)
  │     • PPTX : python-pptx strip (hidden slides show="0", speaker notes, off-slide shapes, tiny/low-contrast) -> MarkItDown
  │     • PPT  : pure-Python olefile MS-PPT record parser (RT_SlideShowSlideInfoAtom fHidden, RT_Notes, OfficeArtClientAnchor, StyleTextPropAtom)
  │     • PDF  : PyMuPDF cropbox + micro-font + Tr=3 texttrace + 72 DPI double-render pixel visibility verification
  │              (flags pure 2-layer scan or strict-fallback pages in report.fallback_scan_pages)
  │     • ZIP / 7Z : pyzipper (ZipCrypto + AES-256) & py7zr (body + encrypted header) with Zip Slip & Zip Bomb guards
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

### Docker (hardened multi-stage `python:3.14-slim-trixie`, non-root, read-only, no LibreOffice)
```bash
cp .env.example .env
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
| `PASSWORD_ENCRYPTION_KEY` | *(empty)* | Shared secret key between caller & `rpa-parse-md` to decrypt the optional `encrypted_password` Form field (64-hex raw key or arbitrary passphrase derived via SHA-256). |
| `ARCHIVE_MAX_FILES` | `500` | Maximum number of files allowed per `.zip` / `.7z` archive (`type=archive`). |
| `ARCHIVE_MAX_TOTAL_BYTES` | `209715200` (`200 MB`) | Maximum total uncompressed size per archive (Zip Bomb protection). |
| `JOB_TTL_SECONDS` | `3600` (`1h`) | How long completed polling job files stay on disk before scheduled cleanup (accepts seconds or `1h`/`30m`/`90s`; blank defaults to `1h`). Downloads never delete files early. |
| `JOB_CLEANUP_INTERVAL_SECONDS` | `min(60, TTL)` | Background cleanup scheduler interval (if set while `JOB_TTL_SECONDS` is blank, sets both retention and sweep schedule). |
| `JOB_STORAGE_DIR` | `<temp>/rpa-parse-md-jobs` | Directory on disk storing temporary polling download files. |
| `S3_BUCKET` | *(empty)* | Required for `response_type=json` on `bundle`/`split`/`archive` (or `parse` with `upload_s3=true`). |
| `S3_ENDPOINT_URL` | *(empty)* | Optional custom endpoint for MinIO / S3-compatible storage (e.g. `http://minio:9000`); leave empty for AWS S3. |
| `S3_REGION` | `us-east-1` | S3 region (falls back to `AWS_REGION`). |
| `S3_ADDRESSING_STYLE` | `auto` | S3 addressing style (`auto` \| `path` \| `virtual`; set `path` for MinIO). |
| `S3_ACCESS_KEY_ID` / `S3_SECRET_ACCESS_KEY` | *(empty)* | Optional static credentials (falls back to `AWS_*`). Leave empty on AWS EC2/ECS/EKS to use **IAM Role** automatically. |
| `S3_SESSION_TOKEN` | *(empty)* | Optional STS session token for temporary static keys (falls back to `AWS_SESSION_TOKEN`). |
| `S3_ROLE_ARN` / `S3_ROLE_EXTERNAL_ID` | *(empty)* | Optional IAM Role ARN (+ ExternalId) for auto-refreshing cross-account STS `AssumeRole`. |
| `S3_ROLE_SESSION_NAME` | `rpa-parse-md` | Session name used with `S3_ROLE_ARN`. |
| `S3_PREFIX` | `rpa-parse-md` | Default key prefix for uploaded artifacts. |
| `S3_PUBLIC_BASE_URL` | *(empty)* | Optional public CDN/gateway base URL; when unset, presigned GET URLs are generated. |
| `S3_PRESIGN_EXPIRES_SECONDS` | `3600` | Presigned URL expiry in seconds (`0` to omit `url`). |

## Unified API Endpoints

### 1. `GET /health`
Returns service health, live concurrency/queue metrics, `s3_configured`, `password_key_configured`, and polling job store stats.

### 2. `POST /convert`
Single unified endpoint for all conversion types using query parameters `type`, `response_type`, `mode` and flat `multipart/form-data` fields:

| `type` | `response_type` | Behavior |
| --- | --- | --- |
| `parse` *(default)* | `json` *(default)* | Inline JSON `{ filename, file_type, password_used, markdown, elapsed_ms, queue_wait_ms, report }` (set Form `upload_s3=true` to upload `document.md` + `report.json` to S3 instead) |
| `parse` | `file` | Raw `text/markdown; charset=utf-8` with audit headers (`X-Password-Used`, `X-Hidden-Removed`, `X-Fallback-Scan-Pages`, `X-Elapsed-Ms`, `X-Queue-Wait-Ms`) |
| `bundle` | `file` *(default)* | RFC 2046 `multipart/mixed` with `document.md`, `report.json`, extracted images (`images/*`), and rendered scan fallback pages (`scan_pages/*`) |
| `bundle` | `json` | Uploads all bundle artifacts to S3 and returns metadata JSON (`job_id`, `password_used`, `report`, `s3`, `files`) |
| `split` | `file` *(default)* | Splits 1 file into multiple pages/slides/sheets (`PDF` -> `pdf`/`png`/`md`, `PPTX` -> `pptx`/`md`, `XLSX` -> `xlsx`/`md`, `DOCX`/`DOC`/`PPT`/`XLS` -> `md`) and returns `multipart/mixed` (`manifest.json` + `pages/*`) |
| `split` | `json` | Uploads all split pages + `manifest.json` to S3 and returns metadata JSON (`job_id`, `password_used`, `total_pages`, `selected_pages`, `split_count`, `s3`, `files`) |
| `archive` | `file` *(default)* | Extracts `.zip` (ZipCrypto + AES-256) or `.7z` (body + encrypted header) and returns `multipart/mixed` (`manifest.json` + `files/*`) |
| `archive` | `json` | Extracts `.zip` / `.7z`, uploads `manifest.json` + all extracted files to S3, and returns metadata JSON (`job_id`, `file_type`, `password_used`, `file_count`, `total_bytes`, `s3`, `files`) |

**Execution `mode`:**
- `mode=sync` *(default)*: waits in the concurrency queue and returns the final result directly.
- `mode=polling`: returns `HTTP 202 Accepted` immediately with `{ job_id, status, download_url }`; fetch the result via `GET /download?job_id=...`.

**Flat Form fields:**
- Common: `file` *(required)*, `encrypted_password` *(optional)*, `sanitize` (`true`), `dpi` (`150`), `s3_prefix`, `min_font_pt` (`4.5`), `min_contrast_ratio` (`1.25`), `pdf_pixel_check` (`true`), `pdf_strict_fallback` (`false`), `strip_unicode` (`true`).
- `type=parse`: `include_page_details` (`true`), `upload_s3` (`false`).
- `type=bundle`: `extract_images` (`true`), `render_scan_pages` (`true`).
- `type=split`: `pages` (`null` / `"all"` / `"1,3-5"` / `"-3"` / `"4-"`), `pages_per_chunk` (`1`), `output_format` (`auto` | `pdf` | `png` | `md` | `pptx` | `xlsx`).

### Encrypting `encrypted_password` in the Caller Environment

Both environments share `PASSWORD_ENCRYPTION_KEY`. Supported cipher formats:
1. **Packed AES-256-GCM (recommended):** `base64url(nonce_12B || ciphertext || auth_tag_16B)`
2. **Dot-separated AES-256-GCM (Node.js friendly):** `base64url(nonce_12B).base64url(ciphertext).base64url(auth_tag_16B)`
3. **Fernet (`gAAAAA...`)**

Key derivation: 64-char hex key -> raw 32 bytes; any other passphrase -> `SHA-256(key_utf8)`.

**Python caller snippet:**
```python
import base64, hashlib, os
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

key = hashlib.sha256(os.environ["PASSWORD_ENCRYPTION_KEY"].encode()).digest()
nonce = os.urandom(12)
encrypted_password = base64.urlsafe_b64encode(nonce + AESGCM(key).encrypt(nonce, b"file-pass", None)).decode()
```

**Node.js caller snippet:**
```js
import crypto from "node:crypto";

const key = crypto.createHash("sha256").update(process.env.PASSWORD_ENCRYPTION_KEY).digest();
const iv = crypto.randomBytes(12);
const cipher = crypto.createCipheriv("aes-256-gcm", key, iv);
const ct = Buffer.concat([cipher.update("file-pass", "utf8"), cipher.final()]);
const encryptedPassword = Buffer.concat([iv, ct, cipher.getAuthTag()]).toString("base64url");
```

### 3. `GET /download`
Polls status and downloads completed results created via `POST /convert?mode=polling`:
- Query params:
  - `job_id` *(required)*
  - `status_only=true` *(optional)*: return JSON status/metadata without transferring binary files
  - `file=<artifact_name>` *(optional)*: download a single file from a `response_type=file` job (e.g. `pages/page_001.pdf` or `files/subdir/doc.pdf`)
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
