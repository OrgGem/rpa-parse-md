"""Extract document output artifacts (Markdown, audit report, embedded images, PDF scan pages)."""

import io
import json
import mimetypes
import zipfile
from dataclasses import dataclass
from pathlib import Path

import olefile
import pymupdf

from .parser import ParseResult

_OFFICE_MEDIA_PREFIX = {
    ".docx": "word/media/",
    ".xlsx": "xl/media/",
    ".pptx": "ppt/media/",
}

_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".tif", ".tiff"}


@dataclass
class OutputArtifact:
    name: str
    content_type: str
    data: bytes


def _guess_image_mime(name: str, fallback: str = "application/octet-stream") -> str:
    mime, _ = mimetypes.guess_type(name)
    return mime or fallback


def _extract_ooxml_media(zip_bytes: bytes, media_prefix: str) -> list[OutputArtifact]:
    artifacts: list[OutputArtifact] = []
    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            idx = 0
            for item in zf.infolist():
                if not item.filename.startswith(media_prefix) or item.is_dir():
                    continue
                ext = Path(item.filename).suffix.lower()
                if ext not in _IMAGE_EXTS:
                    continue
                raw = zf.read(item.filename)
                if not raw:
                    continue
                idx += 1
                artifacts.append(
                    OutputArtifact(
                        name=f"images/img_{idx:02d}{ext}",
                        content_type=_guess_image_mime(item.filename),
                        data=raw,
                    )
                )
    except zipfile.BadZipFile:
        pass
    return artifacts


def _carve_png_and_jpeg(blob: bytes) -> list[OutputArtifact]:
    """Carve embedded PNG and JPEG images from legacy OLE2 binary streams (Data / Pictures)."""
    artifacts: list[OutputArtifact] = []
    idx = 0

    # Carve PNGs: \x89PNG\r\n\x1a\n ... IEND + 4-byte CRC
    pos = 0
    png_sig = b"\x89PNG\r\n\x1a\n"
    iend = b"IEND"
    while True:
        start = blob.find(png_sig, pos)
        if start < 0:
            break
        end_marker = blob.find(iend, start + 8)
        if end_marker < 0 or end_marker + 8 > len(blob):
            break
        end = end_marker + 8
        idx += 1
        artifacts.append(
            OutputArtifact(
                name=f"images/img_{idx:02d}.png",
                content_type="image/png",
                data=blob[start:end],
            )
        )
        pos = end

    # Carve JPEGs: \xFF\xD8\xFF ... \xFF\xD9
    pos = 0
    while True:
        start = blob.find(b"\xff\xd8\xff", pos)
        if start < 0:
            break
        end_marker = blob.find(b"\xff\xd9", start + 3)
        if end_marker < 0:
            break
        end = end_marker + 2
        idx += 1
        artifacts.append(
            OutputArtifact(
                name=f"images/img_{idx:02d}.jpg",
                content_type="image/jpeg",
                data=blob[start:end],
            )
        )
        pos = end

    return artifacts


def _extract_ole2_media(data: bytes, stream_names: tuple[str, ...]) -> list[OutputArtifact]:
    artifacts: list[OutputArtifact] = []
    try:
        with olefile.OleFileIO(io.BytesIO(data)) as ole:
            for sname in stream_names:
                if ole.exists(sname):
                    artifacts.extend(_carve_png_and_jpeg(ole.openstream(sname).read()))
    except Exception:
        pass
    return artifacts


def _extract_pdf_artifacts(
    pdf_bytes: bytes,
    fallback_scan_pages: list[int],
    extract_images: bool,
    render_scan_pages: bool,
    scan_dpi: int,
) -> list[OutputArtifact]:
    artifacts: list[OutputArtifact] = []
    fallback_set = set(fallback_scan_pages)
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    try:
        if extract_images:
            seen_xrefs: set[int] = set()
            img_idx = 0
            for idx, page in enumerate(doc):
                page_num = idx + 1
                # Skip extracting full-page scan bitmaps if that page is already rendered to scan_pages/
                if render_scan_pages and page_num in fallback_set:
                    continue
                for info in page.get_images(full=True):
                    xref = info[0]
                    if xref in seen_xrefs:
                        continue
                    seen_xrefs.add(xref)
                    extracted = doc.extract_image(xref)
                    if not extracted or not extracted.get("image"):
                        continue
                    ext = "." + str(extracted.get("ext", "png")).lower().lstrip(".")
                    img_idx += 1
                    artifacts.append(
                        OutputArtifact(
                            name=f"images/page_{page_num:03d}_img_{img_idx:02d}{ext}",
                            content_type=_guess_image_mime(f"x{ext}", "image/png"),
                            data=extracted["image"],
                        )
                    )

        if render_scan_pages and fallback_scan_pages:
            for page_num in fallback_scan_pages:
                if 1 <= page_num <= len(doc):
                    pix = doc[page_num - 1].get_pixmap(dpi=scan_dpi, alpha=False)
                    artifacts.append(
                        OutputArtifact(
                            name=f"scan_pages/page_{page_num:03d}.png",
                            content_type="image/png",
                            data=pix.tobytes("png"),
                        )
                    )
    finally:
        doc.close()
    return artifacts


def build_output_artifacts(
    raw_bytes: bytes,
    filename: str,
    result: ParseResult,
    queue_wait_ms: float = 0.0,
    extract_images: bool = True,
    render_scan_pages: bool = True,
    scan_dpi: int = 150,
) -> list[OutputArtifact]:
    """Assemble document.md, report.json, extracted images, and rendered PDF scan pages."""
    artifacts: list[OutputArtifact] = [
        OutputArtifact(
            name="document.md",
            content_type="text/markdown; charset=utf-8",
            data=result.markdown.encode("utf-8"),
        ),
        OutputArtifact(
            name="report.json",
            content_type="application/json; charset=utf-8",
            data=json.dumps(
                {
                    "filename": result.filename,
                    "file_type": result.file_type,
                    "elapsed_ms": result.elapsed_ms,
                    "queue_wait_ms": queue_wait_ms,
                    "report": result.report.to_dict(),
                },
                ensure_ascii=False,
                indent=2,
            ).encode("utf-8"),
        ),
    ]

    ext = Path(filename).suffix.lower()
    if extract_images and ext in _OFFICE_MEDIA_PREFIX:
        artifacts.extend(_extract_ooxml_media(raw_bytes, _OFFICE_MEDIA_PREFIX[ext]))
    elif extract_images and ext == ".doc":
        artifacts.extend(_extract_ole2_media(raw_bytes, ("Data",)))
    elif extract_images and ext == ".ppt":
        artifacts.extend(_extract_ole2_media(raw_bytes, ("Pictures",)))
    elif ext == ".pdf":
        artifacts.extend(
            _extract_pdf_artifacts(
                raw_bytes,
                result.report.fallback_scan_pages,
                extract_images=extract_images,
                render_scan_pages=render_scan_pages,
                scan_dpi=scan_dpi,
            )
        )

    return artifacts
