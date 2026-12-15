"""RFC 2046 multipart/mixed HTTP response serializer."""

import uuid
from typing import Sequence

from fastapi.responses import Response

from .assets import OutputArtifact


def _safe_header_filename(name: str) -> str:
    return name.replace('"', "_").replace("\r", "").replace("\n", "")


def serialize_multipart_mixed(artifacts: Sequence[OutputArtifact], boundary: str | None = None) -> tuple[bytes, str]:
    """Serialize artifacts into an RFC 2046 multipart/mixed byte body and return (body, content_type)."""
    bnd = boundary or f"rpa-parse-md-{uuid.uuid4().hex}"
    bnd_bytes = bnd.encode("ascii")

    chunks: list[bytes] = []
    for art in artifacts:
        safe_name = _safe_header_filename(art.name)
        header = (
            b"--" + bnd_bytes + b"\r\n"
            + f"Content-Type: {art.content_type}\r\n".encode("ascii")
            + f'Content-Disposition: attachment; filename="{safe_name}"\r\n'.encode("utf-8")
            + f"Content-Length: {len(art.data)}\r\n".encode("ascii")
            + b"\r\n"
        )
        chunks.append(header)
        chunks.append(art.data)
        chunks.append(b"\r\n")

    chunks.append(b"--" + bnd_bytes + b"--\r\n")
    body = b"".join(chunks)
    content_type = f"multipart/mixed; boundary={bnd}"
    return body, content_type


def build_multipart_mixed_response(
    artifacts: Sequence[OutputArtifact],
    extra_headers: dict[str, str] | None = None,
) -> Response:
    """Create a FastAPI Response with Content-Type: multipart/mixed containing all artifacts."""
    body, content_type = serialize_multipart_mixed(artifacts)
    headers = dict(extra_headers or {})
    headers["X-Artifact-Count"] = str(len(artifacts))
    return Response(content=body, media_type=content_type, headers=headers)
