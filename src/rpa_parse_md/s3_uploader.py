"""S3 / MinIO / R2 uploader configured via ENV with IAM Role, STS AssumeRole, and client caching."""

import os
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional, Sequence

from .assets import OutputArtifact


class S3ConfigError(Exception):
    """Raised when response_type=json is requested without valid S3 configuration."""


@dataclass(frozen=True)
class S3Config:
    bucket: str
    endpoint_url: Optional[str] = None
    region: str = "us-east-1"
    access_key_id: Optional[str] = None
    secret_access_key: Optional[str] = None
    session_token: Optional[str] = None
    role_arn: Optional[str] = None
    role_external_id: Optional[str] = None
    role_session_name: str = "rpa-parse-md"
    addressing_style: str = "auto"
    prefix: str = "rpa-parse-md"
    public_base_url: Optional[str] = None
    presign_expires_seconds: int = 3600

    @classmethod
    def from_env(cls) -> Optional["S3Config"]:
        bucket = os.environ.get("S3_BUCKET", "").strip()
        if not bucket:
            return None
        access_key = (os.environ.get("S3_ACCESS_KEY_ID") or os.environ.get("AWS_ACCESS_KEY_ID") or "").strip() or None
        secret_key = (
            os.environ.get("S3_SECRET_ACCESS_KEY") or os.environ.get("AWS_SECRET_ACCESS_KEY") or ""
        ).strip() or None
        session_tok = (
            os.environ.get("S3_SESSION_TOKEN") or os.environ.get("AWS_SESSION_TOKEN") or ""
        ).strip() or None
        raw_presign = os.environ.get("S3_PRESIGN_EXPIRES_SECONDS", "").strip()
        presign_s = max(0, int(raw_presign)) if raw_presign else 3600
        style = (os.environ.get("S3_ADDRESSING_STYLE", "").strip().lower() or "auto")
        if style not in ("auto", "path", "virtual"):
            style = "auto"
        return cls(
            bucket=bucket,
            endpoint_url=os.environ.get("S3_ENDPOINT_URL", "").strip() or None,
            region=(os.environ.get("S3_REGION") or os.environ.get("AWS_REGION") or "us-east-1").strip(),
            access_key_id=access_key,
            secret_access_key=secret_key,
            session_token=session_tok,
            role_arn=os.environ.get("S3_ROLE_ARN", "").strip() or None,
            role_external_id=os.environ.get("S3_ROLE_EXTERNAL_ID", "").strip() or None,
            role_session_name=os.environ.get("S3_ROLE_SESSION_NAME", "").strip() or "rpa-parse-md",
            addressing_style=style,
            prefix=os.environ.get("S3_PREFIX", "rpa-parse-md").strip("/"),
            public_base_url=os.environ.get("S3_PUBLIC_BASE_URL", "").strip().rstrip("/") or None,
            presign_expires_seconds=presign_s,
        )


class S3ArtifactUploader:
    """Uploads parsed output artifacts to S3-compatible object storage and returns file metadata.

    Authentication order:
      1. If S3_ROLE_ARN is set -> STS AssumeRole (auto-refreshing credentials) using base creds or IAM Role.
      2. If S3_ACCESS_KEY_ID + S3_SECRET_ACCESS_KEY are set -> static/temporary credentials (with optional S3_SESSION_TOKEN).
      3. Otherwise -> boto3 default credential provider chain (EC2 IMDS, ECS Task Role, EKS IRSA / Pod Identity).
    """

    def __init__(self, config: S3Config, client: Any = None) -> None:
        self.config = config
        self._client = client
        self._lock = threading.Lock()

    def _build_session(self) -> Any:
        import boto3
        from botocore.credentials import RefreshableCredentials
        from botocore.session import get_session

        base_kwargs: dict[str, Any] = {"region_name": self.config.region}
        if self.config.access_key_id and self.config.secret_access_key:
            base_kwargs["aws_access_key_id"] = self.config.access_key_id
            base_kwargs["aws_secret_access_key"] = self.config.secret_access_key
            if self.config.session_token:
                base_kwargs["aws_session_token"] = self.config.session_token

        base_session = boto3.Session(**base_kwargs)
        if not self.config.role_arn:
            return base_session

        sts_client = base_session.client("sts", region_name=self.config.region)
        assume_kwargs: dict[str, Any] = {
            "RoleArn": self.config.role_arn,
            "RoleSessionName": self.config.role_session_name,
        }
        if self.config.role_external_id:
            assume_kwargs["ExternalId"] = self.config.role_external_id

        def _refresh() -> dict[str, Any]:
            creds = sts_client.assume_role(**assume_kwargs)["Credentials"]
            return {
                "access_key": creds["AccessKeyId"],
                "secret_key": creds["SecretAccessKey"],
                "token": creds["SessionToken"],
                "expiry_time": creds["Expiration"].isoformat(),
            }

        refreshable = RefreshableCredentials.create_from_metadata(
            metadata=_refresh(),
            refresh_using=_refresh,
            method="sts-assume-role",
        )
        botocore_session = get_session()
        botocore_session._credentials = refreshable  # noqa: SLF001
        botocore_session.set_config_variable("region", self.config.region)
        return boto3.Session(botocore_session=botocore_session)

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        with self._lock:
            if self._client is None:
                from botocore.config import Config

                session = self._build_session()
                s3_cfg = Config(
                    signature_version="s3v4",
                    s3={"addressing_style": self.config.addressing_style},
                )
                kwargs: dict[str, Any] = {
                    "region_name": self.config.region,
                    "config": s3_cfg,
                }
                if self.config.endpoint_url:
                    kwargs["endpoint_url"] = self.config.endpoint_url
                self._client = session.client("s3", **kwargs)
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
