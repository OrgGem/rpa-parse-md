"""S3 / MinIO / R2 uploader configured via ENV for response_type=json bundle responses."""

import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional, Sequence

from .assets import OutputArtifact


class S3ConfigError(Exception):
    """Raised when response_type=json is requested without valid S3 configuration."""


@dataclass
class S3Config:
    bucket: str
    endpoint_url: Optional[str] = None
    region: str = "us-east-1"
    access_key_id: Optional[str] = None
    secret_access_key: Optional[str] = None
    prefix: str = "rpa-parse-md"
    public_base_url: Optional[str] = None
    presign_expires_seconds: int = 3600

    @classmethod
    def from_env(cls) -> Optional["S3Config"]:
        bucket = os.environ.get("S3_BUCKET", "").strip()
        if not bucket:
            return None
        return cls(
            bucket=bucket,
            endpoint_url=os.environ.get("S3_ENDPOINT_URL", "").strip() or None,
            region=os.environ.get("S3_REGION") or os.environ.get("AWS_REGION") or "us-east-1",
            access_key_id=os.environ.get("S3_ACCESS_KEY_ID") or os.environ.get("AWS_ACCESS_KEY_ID"),
            secret_access_key=os.environ.get("S3_SECRET_ACCESS_KEY") or os.environ.get("AWS_SECRET_ACCESS_KEY"),
            prefix=os.environ.get("S3_PREFIX", "rpa-parse-md").strip("/"),
            public_base_url=os.environ.get("S3_PUBLIC_BASE_URL", "").strip().rstrip("/") or None,
            presign_expires_seconds=max(0, int(os.environ.get("S3_PRESIGN_EXPIRES_SECONDS", "3600"))),
        )


class S3ArtifactUploader:
    """Uploads parsed output artifacts to S3-compatible object storage and returns file metadata."""

    def __init__(self, config: S3Config, client: Any = None) -> None:
        self.config = config
        self._client = client

    def _get_client(self) -> Any:
        if self._client is None:
            import boto3

            kwargs: dict[str, Any] = {"region_name": self.config.region}
            if self.config.endpoint_url:
                kwargs["endpoint_url"] = self.config.endpoint_url
            if self.config.access_key_id and self.config.secret_access_key:
                kwargs["aws_access_key_id"] = self.config.access_key_id
                kwargs["aws_secret_access_key"] = self.config.secret_access_key
            self._client = boto3.client("s3", **kwargs)
        return self._client

    def _build_url(self, client: Any, key: str) -> Optional[str]:
        if self.config.public_base_url:
            return f"{self.config.public_base_url}/{key}"
        if self.config.presign_expires_seconds > 0:
            return client.generate_presigned_url(
                "get_object",
                Params={"Bucket": self.config.bucket, "Key": key},
                ExpiresIn=self.config.presign_expires_seconds,
            )
        return None

    def upload_artifacts(
        self,
        artifacts: Sequence[OutputArtifact],
        prefix_override: Optional[str] = None,
        job_id: Optional[str] = None,
    ) -> dict:
        client = self._get_client()
        jid = job_id or f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"
        base_prefix = (prefix_override if prefix_override is not None else self.config.prefix).strip("/")
        job_prefix = f"{base_prefix}/{jid}" if base_prefix else jid

        uploaded_files: list[dict] = []
        for art in artifacts:
            clean_name = art.name.lstrip("/")
            key = f"{job_prefix}/{clean_name}"
            put_resp = client.put_object(
                Bucket=self.config.bucket,
                Key=key,
                Body=art.data,
                ContentType=art.content_type,
            )
            etag = (put_resp or {}).get("ETag")
            if isinstance(etag, str):
                etag = etag.strip('"')

            entry: dict[str, Any] = {
                "name": art.name,
                "content_type": art.content_type,
                "size_bytes": len(art.data),
                "bucket": self.config.bucket,
                "key": key,
                "s3_uri": f"s3://{self.config.bucket}/{key}",
                "etag": etag,
            }
            url = self._build_url(client, key)
            if url:
                entry["url"] = url
            uploaded_files.append(entry)

        return {
            "job_id": jid,
            "s3": {
                "bucket": self.config.bucket,
                "prefix": job_prefix,
            },
            "files": uploaded_files,
        }
