"""Disk-backed async job store with scheduled TTL cleanup for polling downloads."""

import asyncio
import contextlib
import json
import os
import shutil
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Optional, Sequence

from .assets import OutputArtifact

JobStatus = Literal["queued", "processing", "completed", "failed"]
TaskType = Literal["parse", "bundle", "split", "archive"]
ResponseType = Literal["file", "json"]

DEFAULT_JOB_TTL_SECONDS = 3600.0  # 1 hour


def parse_duration_seconds(raw: Optional[str], default: float = DEFAULT_JOB_TTL_SECONDS) -> float:
    """Parse seconds or duration string ('3600', '1h', '30m', '45s'); blank/None returns default."""
    if raw is None:
        return default
    text = raw.strip().lower()
    if not text:
        return default
    multipliers = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
    if text[-1] in multipliers:
        val = float(text[:-1].strip()) * multipliers[text[-1]]
    else:
        val = float(text)
    if val <= 0:
        raise ValueError(f"Duration must be > 0, got {raw!r}")
    return val


def generate_job_id() -> str:
    return f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"


@dataclass
class StoredArtifactMeta:
    name: str
    content_type: str
    size_bytes: int
    disk_name: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "content_type": self.content_type,
            "size_bytes": self.size_bytes,
        }


@dataclass
class JobRecord:
    job_id: str
    task_type: TaskType
    response_type: ResponseType
    filename: str
    job_dir: Path
    status: JobStatus = "queued"
    created_at: float = field(default_factory=time.time)
    started_at: Optional[float] = None
    completed_at: Optional[float] = None
    expires_at: Optional[float] = None
    queue_wait_ms: Optional[float] = None
    elapsed_ms: Optional[float] = None
    error: Optional[str] = None
    error_status_code: int = 422
    single_file_mode: bool = False
    headers: dict[str, str] = field(default_factory=dict)
    artifacts: list[StoredArtifactMeta] = field(default_factory=list)
    has_json_result: bool = False

    def to_status_dict(self) -> dict[str, Any]:
        now = time.time()
        elapsed = self.elapsed_ms
        if elapsed is None:
            elapsed = round((now - self.created_at) * 1000.0, 2)
        payload: dict[str, Any] = {
            "job_id": self.job_id,
            "status": self.status,
            "type": self.task_type,
            "response_type": self.response_type,
            "filename": self.filename,
            "created_at": datetime.fromtimestamp(self.created_at, tz=timezone.utc).isoformat(),
            "elapsed_ms": elapsed,
            "download_url": f"/download?job_id={self.job_id}",
        }
        if self.queue_wait_ms is not None:
            payload["queue_wait_ms"] = self.queue_wait_ms
        if self.completed_at is not None:
            payload["completed_at"] = datetime.fromtimestamp(self.completed_at, tz=timezone.utc).isoformat()
        if self.expires_at is not None:
            payload["expires_at"] = datetime.fromtimestamp(self.expires_at, tz=timezone.utc).isoformat()
        if self.status == "completed" and self.response_type == "file":
            payload["files"] = [a.to_dict() for a in self.artifacts]
        if self.status == "failed" and self.error is not None:
            payload["error"] = self.error
        return payload


class JobStore:
    """Stores polling job outputs on disk and sweeps expired jobs on a schedule (never deletes on download)."""

    def __init__(
        self,
        storage_dir: Optional[Path | str] = None,
        ttl_seconds: float = DEFAULT_JOB_TTL_SECONDS,
        cleanup_interval_seconds: Optional[float] = None,
    ) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be > 0")
        self.ttl_seconds = float(ttl_seconds)
        if cleanup_interval_seconds is None:
            self.cleanup_interval_seconds = min(60.0, self.ttl_seconds)
        else:
            if cleanup_interval_seconds <= 0:
                raise ValueError("cleanup_interval_seconds must be > 0")
            self.cleanup_interval_seconds = float(cleanup_interval_seconds)

        base = Path(storage_dir) if storage_dir else Path(tempfile.gettempdir()) / "rpa-parse-md-jobs"
        self.storage_dir = base
        self.storage_dir.mkdir(parents=True, exist_ok=True)

        self._lock = threading.RLock()
        self._jobs: dict[str, JobRecord] = {}
        self._cleanup_task: Optional[asyncio.Task] = None

    @classmethod
    def from_env(cls) -> "JobStore":
        raw_ttl = os.environ.get("JOB_TTL_SECONDS", "").strip()
        raw_interval = os.environ.get("JOB_CLEANUP_INTERVAL_SECONDS", "").strip()
        storage_dir = os.environ.get("JOB_STORAGE_DIR", "").strip() or None

        if raw_ttl and raw_interval:
            ttl = parse_duration_seconds(raw_ttl, DEFAULT_JOB_TTL_SECONDS)
            interval = parse_duration_seconds(raw_interval, min(60.0, ttl))
        elif raw_ttl:
            ttl = parse_duration_seconds(raw_ttl, DEFAULT_JOB_TTL_SECONDS)
            interval = min(60.0, ttl)
        elif raw_interval:
            # If user only sets schedule interval ENV, use it as both retention & sweep schedule
            interval = parse_duration_seconds(raw_interval, DEFAULT_JOB_TTL_SECONDS)
            ttl = interval
        else:
            ttl = DEFAULT_JOB_TTL_SECONDS
            interval = min(60.0, ttl)

        return cls(
            storage_dir=storage_dir,
            ttl_seconds=ttl,
            cleanup_interval_seconds=interval,
        )

    def create(self, task_type: TaskType, response_type: ResponseType, filename: str) -> JobRecord:
        job_id = generate_job_id()
        job_dir = self.storage_dir / job_id
        rec = JobRecord(
            job_id=job_id,
            task_type=task_type,
            response_type=response_type,
            filename=filename,
            job_dir=job_dir,
        )
        with self._lock:
            self._jobs[job_id] = rec
        return rec

    def get(self, job_id: str) -> Optional[JobRecord]:
        with self._lock:
            return self._jobs.get(job_id)

    def mark_processing(self, job_id: str) -> None:
        with self._lock:
            rec = self._jobs.get(job_id)
            if rec is not None and rec.status == "queued":
                rec.status = "processing"
                rec.started_at = time.time()

    def mark_completed_json(
        self,
        job_id: str,
        payload: dict[str, Any],
        elapsed_ms: float,
        queue_wait_ms: float,
    ) -> None:
        with self._lock:
            rec = self._jobs.get(job_id)
            if rec is None:
                return
            job_dir = rec.job_dir

        job_dir.mkdir(parents=True, exist_ok=True)
        (job_dir / "result.json").write_text(
            json.dumps(payload, ensure_ascii=False),
            encoding="utf-8",
        )
        now = time.time()
        with self._lock:
            rec = self._jobs.get(job_id)
            if rec is None:
                shutil.rmtree(job_dir, ignore_errors=True)
                return
            rec.status = "completed"
            rec.completed_at = now
            rec.expires_at = now + self.ttl_seconds
            rec.elapsed_ms = elapsed_ms
            rec.queue_wait_ms = queue_wait_ms
            rec.has_json_result = True

    def mark_completed_files(
        self,
        job_id: str,
        artifacts: Sequence[OutputArtifact],
        headers: dict[str, str],
        single_file_mode: bool,
        elapsed_ms: float,
        queue_wait_ms: float,
    ) -> None:
        with self._lock:
            rec = self._jobs.get(job_id)
            if rec is None:
                return
            job_dir = rec.job_dir

        job_dir.mkdir(parents=True, exist_ok=True)
        metas: list[StoredArtifactMeta] = []
        for idx, art in enumerate(artifacts):
            disk_name = f"{idx:04d}.bin"
            (job_dir / disk_name).write_bytes(art.data)
            metas.append(
                StoredArtifactMeta(
                    name=art.name,
                    content_type=art.content_type,
                    size_bytes=len(art.data),
                    disk_name=disk_name,
                )
            )

        now = time.time()
        with self._lock:
            rec = self._jobs.get(job_id)
            if rec is None:
                shutil.rmtree(job_dir, ignore_errors=True)
                return
            rec.status = "completed"
            rec.completed_at = now
            rec.expires_at = now + self.ttl_seconds
            rec.elapsed_ms = elapsed_ms
            rec.queue_wait_ms = queue_wait_ms
            rec.single_file_mode = single_file_mode
            rec.headers = dict(headers)
            rec.artifacts = metas

    def mark_failed(self, job_id: str, error: str, status_code: int = 422) -> None:
        now = time.time()
        with self._lock:
            rec = self._jobs.get(job_id)
            if rec is None:
                return
            rec.status = "failed"
            rec.error = error
            rec.error_status_code = status_code
            rec.completed_at = now
            rec.expires_at = now + self.ttl_seconds
            rec.elapsed_ms = round((now - rec.created_at) * 1000.0, 2)

    def read_json_result(self, rec: JobRecord) -> dict[str, Any]:
        return json.loads((rec.job_dir / "result.json").read_text(encoding="utf-8"))

    def read_artifacts(self, rec: JobRecord) -> list[OutputArtifact]:
        out: list[OutputArtifact] = []
        for meta in rec.artifacts:
            data = (rec.job_dir / meta.disk_name).read_bytes()
            out.append(OutputArtifact(name=meta.name, content_type=meta.content_type, data=data))
        return out

    def read_single_artifact(self, rec: JobRecord, artifact_name: str) -> Optional[OutputArtifact]:
        target = artifact_name.lstrip("/")
        for meta in rec.artifacts:
            if meta.name.lstrip("/") == target:
                data = (rec.job_dir / meta.disk_name).read_bytes()
                return OutputArtifact(name=meta.name, content_type=meta.content_type, data=data)
        return None

    def cleanup_expired(self, now: Optional[float] = None) -> int:
        """Remove finished jobs past expires_at and orphaned disk folders older than ttl_seconds."""
        ts = time.time() if now is None else now
        expired_dirs: list[Path] = []
        active_ids: set[str] = set()

        with self._lock:
            for jid, rec in list(self._jobs.items()):
                if rec.expires_at is not None and ts >= rec.expires_at:
                    expired_dirs.append(rec.job_dir)
                    del self._jobs[jid]
                else:
                    active_ids.add(jid)

        removed = 0
        for d in expired_dirs:
            if d.exists():
                shutil.rmtree(d, ignore_errors=True)
            removed += 1

        # Sweep orphaned directories left on disk from prior runs
        if self.storage_dir.exists():
            for child in self.storage_dir.iterdir():
                if not child.is_dir() or child.name in active_ids:
                    continue
                try:
                    if ts - child.stat().st_mtime >= self.ttl_seconds:
                        shutil.rmtree(child, ignore_errors=True)
                        removed += 1
                except OSError:
                    continue
        return removed

    async def start_scheduler(self) -> None:
        if self._cleanup_task is not None and not self._cleanup_task.done():
            return

        async def _loop() -> None:
            while True:
                await asyncio.sleep(self.cleanup_interval_seconds)
                await asyncio.to_thread(self.cleanup_expired)

        self._cleanup_task = asyncio.create_task(_loop(), name="job-cleanup-scheduler")

    async def stop_scheduler(self) -> None:
        task = self._cleanup_task
        self._cleanup_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    def stats(self) -> dict[str, Any]:
        counts = {"queued": 0, "processing": 0, "completed": 0, "failed": 0}
        with self._lock:
            for rec in self._jobs.values():
                counts[rec.status] += 1
            total = len(self._jobs)
        return {
            "ttl_seconds": self.ttl_seconds,
            "cleanup_interval_seconds": self.cleanup_interval_seconds,
            "storage_dir": str(self.storage_dir),
            "total": total,
            **counts,
        }
