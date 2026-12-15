# rpa-parse-md

Safe, **zero-LibreOffice** document conversion & archive extraction HTTP service built with **FastAPI**, **Microsoft MarkItDown**, and pure-Python in-memory sanitizers.

Designed for RPA, RAG, and LLM document pipelines that need **prompt-injection defense** against invisible/hidden text, **multi-page splitting**, **ZIP/7Z archive extraction**, **shared-key encrypted password unlocking**, **sync or async polling delivery**, and **S3 / AWS IAM Role** integration inside a hardened Docker container.

---

## Key Features

- **100% Pure Python — Zero LibreOffice**: runs cleanly in a lean container without headless office suites.
- **7 Document Formats + 2-Layer PDF Defense**: strips hidden/invisible injection text in-memory for `DOCX`, `DOC`, `XLSX`, `XLS`, `PPTX`, `PPT`, and `PDF` (including 2-layer scanned PDFs via pixel visibility verification), then strips invisible Unicode (Tags `U+E0000–U+E007F`, Zero-Width, BiDi overrides).
- **Archive Extraction (`type=archive`)**: extracts `.zip` (ZipCrypto & AES-256) and `.7z` (body & encrypted headers) with Zip Slip and Zip Bomb protection.
- **Encrypted Password Unlocking (`encrypted_password`)**: decrypts caller-encrypted passwords using a shared ENV key (`PASSWORD_ENCRYPTION_KEY`, AES-256-GCM / Fernet) to unlock password-protected PDF, Office (`.docx/.xlsx/.pptx/.doc/.xls/.ppt`), `.zip`, and `.7z` files in-memory.
- **Unified API (`POST /convert` + `GET /download`)**: single router supporting `parse`, `bundle`, `split`, and `archive` in both `sync` and `polling` modes, returning direct files / RFC 2046 `multipart/mixed` or uploading to S3 and returning JSON metadata.
- **Scheduled Polling Cleanup**: completed polling files remain downloadable across retries and are cleared automatically on schedule (`JOB_TTL_SECONDS`, default `1h`).
- **Concurrency Limiter & FIFO Queue**: caps parallel CPU jobs via `MAX_CONCURRENT_PARSES` so traffic spikes queue gracefully instead of exhausting RAM/CPU.
- **Production Hardened Docker**: multi-stage `python:3.14-slim-trixie`, non-root `uid=10001`, `read_only: true`, `cap_drop: [ALL]`, `no-new-privileges`, `tmpfs` `/tmp`, zero fixable CVEs.

---

## Architecture

```text
Input file (.docx / .doc / .xlsx / .xls / .pptx / .ppt / .pdf / .zip / .7z)
  │
  ├─► [0. Optional Shared-Key Password Unlock (in-memory)]
  │     Decrypts `encrypted_password` via ENV `PASSWORD_ENCRYPTION_KEY` (AES-256-GCM / Fernet)
  │     Unlocks PDF, Office (DOCX/XLSX/PPTX/DOC/XLS/PPT), ZIP (ZipCrypto/AES-256), 7Z (body/header)
  │
  ├─► [1. Pre-Sanitizer / Safe Binary Extractor / Splitter / Archive Extractor (in-memory)]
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
  ├─► [2. Post-Sanitizer]
  │     Strips invisible/steganographic Unicode (Tags U+E0000–U+E007F, Zero-Width, BiDi overrides)
  │
  └─► [3. Delivery]
        • response_type=file : text/markdown (parse) or RFC 2046 multipart/mixed (bundle/split/archive)
        • response_type=json : inline JSON (parse) or S3 upload + metadata JSON (bundle/split/archive)
        • mode=sync          : direct HTTP 200 response
        • mode=polling       : immediate HTTP 202 + job_id -> fetch via GET /download (retained until TTL cleanup)
```

---

## Quick Start

### Option 1: Docker Compose (Recommended)

```bash
git clone https://github.com/OrgGem/rpa-parse-md.git
cd rpa-parse-md

cp .env.example .env
# Edit .env as needed (PASSWORD_ENCRYPTION_KEY, MAX_CONCURRENT_PARSES, S3_*, etc.)

docker compose up -d --build
```

Verify health:

```bash
curl http://127.0.0.1:8090/health
```

Interactive OpenAPI Swagger UI is available at `http://127.0.0.1:8090/docs`.

### Option 2: Local Development (`uv`)

Requires Python `>= 3.10` and [`uv`](https://docs.astral.sh/uv/).

```bash
uv sync --extra dev
uv run rpa-parse-md
```

---

## API Reference

The service exposes **3 endpoints**:

| Method & Path | Purpose |
| --- | --- |
| `GET /health` | Health status, live concurrency/queue metrics, S3/password config flags, polling job stats |
| `POST /convert` | Unified conversion/splitting/extraction endpoint (`parse`, `bundle`, `split`, `archive`) |
| `GET /download` | Poll status and download completed results from `POST /convert?mode=polling` |

---

### 1. `GET /health`

```bash
curl http://127.0.0.1:8090/health
```

Example response:

```json
{
  "status": "ok",
  "service": "rpa-parse-md",
  "concurrency": {
    "max_concurrent": 2,
    "max_queue_size": 0,
    "queue_wait_timeout_seconds": 0.0,
    "active": 0,
    "queued": 0
  },
  "s3_configured": false,
  "password_key_configured": true,
  "jobs": {
    "ttl_seconds": 3600.0,
    "cleanup_interval_seconds": 60.0,
    "storage_dir": "/tmp/rpa-parse-md-jobs",
    "total": 0,
    "queued": 0,
    "processing": 0,
    "completed": 0,
    "failed": 0
  }
}
```

---

### 2. `POST /convert`

#### Query Parameters (Routing & Delivery)

| Parameter | Values | Default | Description |
| --- | --- | :---: | --- |
| `type` | `parse` \| `bundle` \| `split` \| `archive` | `parse` | Conversion operation to perform |
| `response_type` | `file` \| `json` | `json` for `parse`; `file` for `bundle`/`split`/`archive` | Output delivery format |
| `mode` | `sync` \| `polling` | `sync` | `sync` waits for result; `polling` returns `202 Accepted` with `job_id` |

#### Output Matrix (`type` × `response_type`)

| `type` | `response_type=file` | `response_type=json` |
| --- | --- | --- |
| `parse` | Raw `text/markdown; charset=utf-8` + `X-*` audit headers | Inline JSON `{ filename, file_type, password_used, markdown, elapsed_ms, queue_wait_ms, report }` *(or S3 upload when Form `upload_s3=true`)* |
| `bundle` | `multipart/mixed`: `document.md`, `report.json`, `images/*`, `scan_pages/*` | Uploads all bundle artifacts to S3 -> returns `{ job_id, filename, file_type, password_used, elapsed_ms, queue_wait_ms, report, s3, files }` |
| `split` | `multipart/mixed`: `manifest.json` + `pages/*` | Uploads all split files + `manifest.json` to S3 -> returns `{ job_id, filename, file_type, password_used, output_format, total_pages, selected_pages, pages_per_chunk, split_count, s3, files }` |
| `archive` | `multipart/mixed`: `manifest.json` + `files/*` | Extracts `.zip`/`.7z`, uploads `manifest.json` + all extracted files to S3 -> returns `{ job_id, filename, file_type, password_used, file_count, total_bytes, s3, files }` |

#### Flat Form Fields (`multipart/form-data`)

| Group | Field | Type | Default | Description |
| --- | --- | :---: | :---: | --- |
| **Required** | `file` | file | *(required)* | Input document or archive |
| **Common** | `encrypted_password` | string | `null` | Optional file/archive password encrypted with `PASSWORD_ENCRYPTION_KEY` |
| **Common** | `sanitize` | bool | `true` | Strip hidden slides/sheets/text (also applies to `split`) |
| **Common** | `dpi` | int | `150` | Render DPI (clamped `72..300`) for `bundle` scan pages or `split` PNG output |
| **Common** | `s3_prefix` | string | `null` | Override default `S3_PREFIX` for this request |
| **Sanitize** | `min_font_pt` | float | `4.5` | Strip text smaller than this font size (pt) |
| **Sanitize** | `min_contrast_ratio` | float | `1.25` | WCAG contrast floor to detect white-on-white / low-contrast text |
| **Sanitize** | `pdf_pixel_check` | bool | `true` | Enable 72 DPI double-render pixel visibility verification for PDFs |
| **Sanitize** | `pdf_strict_fallback` | bool | `false` | Flag any PDF page containing hidden spans into `fallback_scan_pages` |
| **Sanitize** | `strip_unicode` | bool | `true` | Strip steganographic Unicode Tags / Zero-Width / BiDi controls |
| **`parse`** | `include_page_details` | bool | `true` | Include per-page audit breakdown in `report.pages` |
| **`parse`** | `upload_s3` | bool | `false` | For `type=parse&response_type=json`, upload `document.md` + `report.json` to S3 instead of returning inline markdown |
| **`bundle`** | `extract_images` | bool | `true` | Extract embedded images into `images/*` |
| **`bundle`** | `render_scan_pages` | bool | `true` | Render flagged PDF `fallback_scan_pages` as PNG into `scan_pages/*` |
| **`split`** | `pages` | string | `null` | 1-based page spec (`null` / `all` / `*` = all; supports `1,3,5`, `2-4`, `-3`, `4-`) |
| **`split`** | `pages_per_chunk` | int | `1` | Number of pages/slides/sheets grouped into each output file |
| **`split`** | `output_format` | string | `auto` | `auto` \| `pdf` \| `png` \| `md` \| `pptx` \| `xlsx` (`auto`: PDF->`pdf`, PPTX->`pptx`, XLSX->`xlsx`, DOCX/DOC/PPT/XLS->`md`) |

#### Examples (`curl`)

**1. Parse a document to clean Markdown JSON (`type=parse`):**
```bash
curl -X POST "http://127.0.0.1:8090/convert?type=parse&response_type=json" \
  -F "file=@contract.docx"
```

**2. Parse a document to raw Markdown file (`text/markdown`):**
```bash
curl -X POST "http://127.0.0.1:8090/convert?type=parse&response_type=file" \
  -F "file=@report.pdf" -o report.md
```

**3. Parse bundle (Markdown + embedded images + rendered 2-layer scan pages) -> S3 JSON:**
```bash
curl -X POST "http://127.0.0.1:8090/convert?type=bundle&response_type=json" \
  -F "file=@scanned_2layer.pdf" \
  -F "dpi=200" \
  -F "s3_prefix=tenant-a/docs"
```

**4. Split a PDF into selected pages or chunks (`type=split`):**
```bash
# Split pages 1 and 3-5, grouped 2 pages per PDF, returned as multipart/mixed
curl -X POST "http://127.0.0.1:8090/convert?type=split&response_type=file" \
  -F "file=@deck.pdf" \
  -F "pages=1,3-5" \
  -F "pages_per_chunk=2" \
  -F "output_format=pdf"

# Render all PDF pages to PNG at 200 DPI
curl -X POST "http://127.0.0.1:8090/convert?type=split&response_type=file" \
  -F "file=@deck.pdf" \
  -F "output_format=png" \
  -F "dpi=200"
```

**5. Extract a password-protected ZIP / 7Z archive (`type=archive`):**
```bash
curl -X POST "http://127.0.0.1:8090/convert?type=archive&response_type=file" \
  -F "file=@protected.7z" \
  -F "encrypted_password=<AES-256-GCM-TOKEN>"
```

**6. Submit an async polling job (`mode=polling`):**
```bash
curl -X POST "http://127.0.0.1:8090/convert?type=split&response_type=file&mode=polling" \
  -F "file=@large_report.pdf" \
  -F "output_format=png"
```

Immediate `202 Accepted` response:
```json
{
  "job_id": "20261215T053000Z-a1b2c3d4",
  "status": "queued",
  "type": "split",
  "response_type": "file",
  "filename": "large_report.pdf",
  "created_at": "2026-12-15T05:30:00+00:00",
  "elapsed_ms": 0.42,
  "download_url": "/download?job_id=20261215T053000Z-a1b2c3d4"
}
```

---

### 3. `GET /download` (Polling)

#### Query Parameters

| Parameter | Required | Description |
| --- | :---: | --- |
| `job_id` | Yes | Job ID returned by `POST /convert?mode=polling` |
| `status_only` | No (`false`) | When `true`, returns JSON status/metadata + artifact list without transferring binary files |
| `file` | No | Artifact path (e.g. `pages/page_001.pdf`, `files/subdir/doc.pdf`, `document.md`) to download a single file from a `response_type=file` job |

#### Response Behavior

| HTTP Status | Meaning |
| :---: | --- |
| `202 Accepted` | Job is `queued` or `processing` (includes `Retry-After: 2` header) |
| `200 OK` | Job `completed` — returns the exact file / `multipart/mixed` / JSON result (with `X-Job-Id` header) |
| `400` / `422` / `502` | Job `failed` — returns JSON `{ job_id, status: "failed", error: "..." }` |
| `404 Not Found` | Unknown `job_id`, expired after scheduled cleanup, or requested `?file=` not found |

> **File Retention Policy:** Downloading via `GET /download` **does not delete** the job files. Clients may safely retry or download individual artifacts multiple times until the background scheduler clears expired jobs after `JOB_TTL_SECONDS` (default **1 hour** / `3600s`).

```bash
# Check status and list output artifacts without downloading binaries
curl "http://127.0.0.1:8090/download?job_id=20261215T053000Z-a1b2c3d4&status_only=true"

# Download full result (multipart/mixed or JSON)
curl -D - "http://127.0.0.1:8090/download?job_id=20261215T053000Z-a1b2c3d4" -o result.mime

# Download a single file from the completed job
curl "http://127.0.0.1:8090/download?job_id=20261215T053000Z-a1b2c3d4&file=pages/page_001.png" -o page_001.png
```

#### Parsing `multipart/mixed` Responses in Python

```python
from email.parser import BytesParser
from email.policy import default as email_default_policy
import httpx

resp = httpx.post(
    "http://127.0.0.1:8090/convert?type=archive&response_type=file",
    files={"file": ("pack.zip", open("pack.zip", "rb"), "application/zip")},
)
resp.raise_for_status()

raw_mime = f"Content-Type: {resp.headers['content-type']}\r\nMIME-Version: 1.0\r\n\r\n".encode("ascii") + resp.content
msg = BytesParser(policy=email_default_policy).parsebytes(raw_mime)
files = {part.get_filename(): part.get_payload(decode=True) for part in msg.iter_parts()}
print("Extracted:", list(files.keys()))
```

#### Common HTTP Status Codes

| Code | Meaning |
| :---: | --- |
| `200` | Conversion completed / download ready |
| `202` | Polling job accepted (`POST /convert?mode=polling`) or still running (`GET /download`) |
| `400` | Invalid input (empty file, invalid `pages`, corrupted `encrypted_password`, missing/wrong file password, unsupported archive, Zip Bomb limit exceeded) |
| `404` | Job or artifact not found / expired |
| `422` | Schema validation error or unparseable document |
| `429` | Queue full (`MAX_QUEUE_SIZE` reached) |
| `502` | S3 upload failure |
| `503` | Queue wait timeout (`QUEUE_WAIT_TIMEOUT_SECONDS`), or missing `S3_BUCKET` / `PASSWORD_ENCRYPTION_KEY` |

---

## Shared-Key Password Encryption (`encrypted_password`)

To avoid passing plaintext document passwords across services, configure the same `PASSWORD_ENCRYPTION_KEY` in both the caller service and `rpa-parse-md`:

- **Key derivation**:
  - 64-character hex string (e.g. `openssl rand -hex 32`) -> decoded directly as 32 raw AES-256 bytes.
  - Any other passphrase string -> `SHA-256(key.encode("utf-8"))` (32 bytes, deterministic across all languages).
- **Accepted token formats**:
  1. **Packed AES-256-GCM (recommended):** `base64url(nonce_12B || ciphertext || auth_tag_16B)` *(optional `aes256gcm:` prefix)*
  2. **Dot-separated AES-256-GCM:** `base64url(nonce_12B).base64url(ciphertext).base64url(auth_tag_16B)`
  3. **Fernet (`gAAAAA...` or `fernet:<token>`)**

### Python Caller Example

```python
import base64, hashlib, os
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

secret = os.environ["PASSWORD_ENCRYPTION_KEY"].strip()
key = bytes.fromhex(secret) if len(secret) == 64 else hashlib.sha256(secret.encode("utf-8")).digest()
nonce = os.urandom(12)
encrypted_password = base64.urlsafe_b64encode(
    nonce + AESGCM(key).encrypt(nonce, b"my-file-password", None)
).decode("ascii")
```

### Node.js Caller Example

```js
import crypto from "node:crypto";

const secret = process.env.PASSWORD_ENCRYPTION_KEY.trim();
const key = /^[0-9a-fA-F]{64}$/.test(secret)
  ? Buffer.from(secret, "hex")
  : crypto.createHash("sha256").update(secret, "utf8").digest();

const iv = crypto.randomBytes(12);
const cipher = crypto.createCipheriv("aes-256-gcm", key, iv);
const ct = Buffer.concat([cipher.update("my-file-password", "utf8"), cipher.final()]);
const encryptedPassword = Buffer.concat([iv, ct, cipher.getAuthTag()]).toString("base64url");
```

---

## S3 / MinIO / AWS IAM Role Setup

`S3ArtifactUploader` caches its `boto3` client per config (reusing connections and letting `botocore` refresh STS tokens automatically) and signs requests with `s3v4`.

### Mode 1: AWS IAM Role — No Static Keys (EC2 / ECS / EKS)

Set only `S3_BUCKET` and `S3_REGION`; **leave `S3_ACCESS_KEY_ID` and `S3_SECRET_ACCESS_KEY` blank**:

```env
S3_BUCKET=my-rpa-parsed-bucket
S3_REGION=ap-southeast-1
```

`boto3` automatically authenticates via EC2 Instance Profile (IMDSv1/IMDSv2), ECS Task Role, EKS IRSA, or EKS Pod Identity.

> **EC2 IMDSv2 + Docker note:** Ensure the EC2 instance metadata hop limit is `>= 2` (`HttpPutResponseHopLimit=2`) so containers inside the Docker bridge network can reach IMDS.

### Mode 2: Cross-Account IAM Role (`STS AssumeRole`)

```env
S3_BUCKET=target-account-bucket
S3_REGION=ap-southeast-1
S3_ROLE_ARN=arn:aws:iam::123456789012:role/rpa-s3-writer
S3_ROLE_EXTERNAL_ID=optional-external-id
S3_ROLE_SESSION_NAME=rpa-parse-md
```

Credentials are automatically refreshed via `botocore.credentials.RefreshableCredentials` before expiration.

### Mode 3: MinIO / Cloudflare R2 / Static Keys

```env
S3_BUCKET=rpa-docs
S3_REGION=us-east-1
S3_ENDPOINT_URL=http://minio:9000
S3_ADDRESSING_STYLE=path
S3_ACCESS_KEY_ID=minioadmin
S3_SECRET_ACCESS_KEY=minioadmin
```

### Minimum AWS IAM Policy

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["s3:PutObject", "s3:GetObject"],
      "Resource": "arn:aws:s3:::my-rpa-parsed-bucket/rpa-parse-md/*"
    }
  ]
}
```
*(Remove `s3:GetObject` if you set `S3_PRESIGN_EXPIRES_SECONDS=0` or use `S3_PUBLIC_BASE_URL`.)*

---

## Concurrency & Resource Tuning

- All `sync` and `polling` requests share a single bounded worker pool (`MAX_CONCURRENT_PARSES`) backed by an async FIFO queue.
- When raising `MAX_CONCURRENT_PARSES` in Docker, scale `CPU_LIMIT` and `MEM_LIMIT` proportionally (~`400–500 MB` RAM per concurrent slot for large PDFs/XLSX workbooks):
  ```env
  MAX_CONCURRENT_PARSES=4
  CPU_LIMIT=4.0
  MEM_LIMIT=4g
  TMPFS_SIZE=1g
  ```
- **Single-replica note for `mode=polling`:** Polling job artifacts are stored in `JOB_STORAGE_DIR` (local `tmpfs`/disk) per process. For single-container deployments this requires zero external infrastructure (no Redis). For multi-replica horizontal scaling with `mode=polling`, configure sticky sessions by `job_id` or prefer `response_type=json` (S3) + external queue.

---

## Environment Variables Reference

All variables are also documented inline in [docker-compose.yml](docker-compose.yml) and [.env.example](.env.example).

| Group | Variable | Default | Description |
| --- | --- | :---: | --- |
| **Docker** | `IMAGE_NAME` / `IMAGE_TAG` | `rpa-parse-md` / `latest` | Docker image name & tag |
| **Docker** | `HOST_BIND` / `HOST_PORT` | `127.0.0.1` / `8090` | Host bind IP and port (`0.0.0.0` to expose directly) |
| **Docker** | `MEM_LIMIT` / `CPU_LIMIT` | `2g` / `2.0` | Container memory & CPU caps |
| **Docker** | `TMPFS_SIZE` | `512m` | Size cap for writable `/tmp` tmpfs mount |
| **Server** | `HOST` / `PORT` | `0.0.0.0` / `8090` | Uvicorn bind address & port inside container |
| **Queue** | `MAX_CONCURRENT_PARSES` | `2` | Maximum parallel CPU conversion jobs |
| **Queue** | `MAX_QUEUE_SIZE` | `0` | Max queued requests (`0` = unlimited; `> 0` returns `429`) |
| **Queue** | `QUEUE_WAIT_TIMEOUT_SECONDS` | `0` | Max wait time in queue (`0` = infinite; `> 0` returns `503`) |
| **Crypto** | `PASSWORD_ENCRYPTION_KEY` | *(empty)* | Shared secret key to decrypt `encrypted_password` |
| **Archive** | `ARCHIVE_MAX_FILES` | `500` | Max files allowed per `.zip` / `.7z` archive |
| **Archive** | `ARCHIVE_MAX_TOTAL_BYTES` | `209715200` (`200 MB`) | Max uncompressed total bytes per archive |
| **Polling** | `JOB_TTL_SECONDS` | `3600` (`1h`) | Retention time for completed polling files before scheduled cleanup (accepts seconds or `1h`/`30m`/`90s`; blank = `1h`) |
| **Polling** | `JOB_CLEANUP_INTERVAL_SECONDS` | `min(60, TTL)` | Scheduler sweep interval (if set while `JOB_TTL_SECONDS` is blank, sets both TTL & sweep interval) |
| **Polling** | `JOB_STORAGE_DIR` | `<temp>/rpa-parse-md-jobs` | Directory storing temporary polling job outputs |
| **S3** | `S3_BUCKET` | *(empty)* | Target bucket name (required for S3 `response_type=json`) |
| **S3** | `S3_REGION` | `us-east-1` | AWS region (falls back to `AWS_REGION`) |
| **S3** | `S3_ENDPOINT_URL` | *(empty)* | Custom endpoint for MinIO/R2 (leave empty for AWS S3) |
| **S3** | `S3_ADDRESSING_STYLE` | `auto` | `auto` \| `path` \| `virtual` (use `path` for MinIO) |
| **S3** | `S3_ACCESS_KEY_ID` / `S3_SECRET_ACCESS_KEY` | *(empty)* | Static keys (falls back to `AWS_*`; leave empty to use AWS IAM Role) |
| **S3** | `S3_SESSION_TOKEN` | *(empty)* | Optional STS session token (falls back to `AWS_SESSION_TOKEN`) |
| **S3** | `S3_ROLE_ARN` / `S3_ROLE_EXTERNAL_ID` | *(empty)* | Cross-account IAM Role ARN (+ ExternalId) for auto-refreshing `AssumeRole` |
| **S3** | `S3_ROLE_SESSION_NAME` | `rpa-parse-md` | Role session name logged in CloudTrail |
| **S3** | `S3_PREFIX` | `rpa-parse-md` | Default object key prefix inside the bucket |
| **S3** | `S3_PUBLIC_BASE_URL` | *(empty)* | Public CDN/gateway base URL (when empty, generates presigned URLs) |
| **S3** | `S3_PRESIGN_EXPIRES_SECONDS` | `3600` | Presigned URL TTL in seconds (`0` to omit `url`) |

---

## Docker Security & Vulnerability Scanning

The container build ([Dockerfile](Dockerfile)) and runtime ([docker-compose.yml](docker-compose.yml)) follow CIS Docker Benchmark hardening:
- Multi-stage build on `python:3.14-slim-trixie` with frozen `uv.lock` dependencies and `apt-get upgrade`.
- `pip`, `setuptools`, `wheel`, and `ensurepip` removed from the runtime image.
- Unprivileged numeric user `10001:10001` (`/usr/sbin/nologin`), read-only root filesystem, `cap_drop: [ALL]`, `no-new-privileges:true`, `pids_limit: 256`, and `noexec,nosuid` tmpfs.

Re-run vulnerability scans at any time:

```bash
# Scan built Docker image (all CVEs and fixable CVEs)
docker scout quickview rpa-parse-md:latest
docker scout cves rpa-parse-md:latest --only-fixed

# Scan frozen Python production dependencies
uv export --frozen --no-dev --no-hashes --no-emit-project --format requirements-txt -o /tmp/reqs.txt
uvx pip-audit -r /tmp/reqs.txt --no-deps --disable-pip
```

---

## Project Structure & Testing

```text
src/rpa_parse_md/
├── api.py                  # FastAPI app: GET /health, POST /convert, GET /download
├── parser.py               # SafeDocumentParser orchestrating pre-sanitize -> MarkItDown -> post-sanitize
├── splitter.py             # Pure-Python 1-file -> N-pages/slides/sheets splitter
├── archive_extractor.py    # Pure-Python ZIP (ZipCrypto/AES-256) & 7Z extractor + Zip Slip/Bomb guards
├── unlocker.py             # In-memory unlocker for locked PDF & Office files
├── crypto_utils.py         # Shared-ENV AES-256-GCM & Fernet password decryption
├── assets.py               # Embedded image extraction & fallback scan page rendering
├── multipart_response.py   # RFC 2046 multipart/mixed response builder
├── s3_uploader.py          # Cached S3/MinIO uploader with IAM Role & auto-refreshing STS AssumeRole
├── jobs.py                 # Disk-backed polling job store + scheduled TTL cleanup
├── limiter.py              # ENV-configurable concurrency limiter + FIFO waiting queue
├── unicode_filter.py       # Invisible Unicode post-sanitizer
└── sanitizers/             # Format-specific pre-sanitizers (docx, doc, xlsx, xls, pptx, ppt, pdf)
```

### Running Tests

The test suite includes **35 real injection fixtures** (`7 formats × 5 distinct injection vectors`, each containing business prose, tables, charts, and embedded images) plus API, concurrency, polling/cleanup, password encryption, archive, and S3 IAM tests (**73 tests total**):

```bash
# Regenerate all 35 fixtures (pure Python, no LibreOffice)
uv run python scripts/generate_fixtures.py

# Run full pytest suite
uv run pytest -v
```
