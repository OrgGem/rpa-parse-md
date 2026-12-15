"""Tests for ENV-configurable concurrency limiter and FIFO waiting queue."""

import asyncio
import threading
import time
from pathlib import Path

import httpx
import pytest

from rpa_parse_md import api
from rpa_parse_md.limiter import ParseConcurrencyLimiter, QueueFullError, QueueTimeoutError

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


def test_limiter_from_env(monkeypatch):
    monkeypatch.setenv("MAX_CONCURRENT_PARSES", "3")
    monkeypatch.setenv("MAX_QUEUE_SIZE", "12")
    monkeypatch.setenv("QUEUE_WAIT_TIMEOUT_SECONDS", "45")
    lim = ParseConcurrencyLimiter.from_env()
    try:
        st = lim.stats()
        assert st.max_concurrent == 3
        assert st.max_queue_size == 12
        assert st.queue_wait_timeout == 45.0
    finally:
        lim.shutdown()


def test_limiter_caps_parallelism_and_queues_overflow():
    async def scenario():
        lim = ParseConcurrencyLimiter(max_concurrent=2, max_queue_size=0, queue_wait_timeout=0.0)
        lock = threading.Lock()
        active_now = 0
        peak_active = 0
        order: list[int] = []

        def slow_job(idx: int) -> int:
            nonlocal active_now, peak_active
            with lock:
                active_now += 1
                peak_active = max(peak_active, active_now)
                order.append(idx)
            time.sleep(0.12)
            with lock:
                active_now -= 1
            return idx

        try:
            results = await asyncio.gather(*(lim.run(lambda i=i: slow_job(i)) for i in range(6)))
            values = [v for v, _ in results]
            waits = [w for _, w in results]
            assert values == [0, 1, 2, 3, 4, 5]
            assert peak_active == 2, f"Expected peak concurrency == 2, got {peak_active}"
            # First 2 run immediately; remaining 4 wait in FIFO queue
            assert max(waits[:2]) < 50.0
            assert min(waits[2:]) >= 80.0
            assert lim.stats().active == 0
            assert lim.stats().queued == 0
        finally:
            lim.shutdown()

    asyncio.run(scenario())


def test_limiter_rejects_when_queue_full():
    async def scenario():
        lim = ParseConcurrencyLimiter(max_concurrent=1, max_queue_size=1, queue_wait_timeout=0.0)

        def slow_job() -> str:
            time.sleep(0.15)
            return "ok"

        try:
            t1 = asyncio.create_task(lim.run(slow_job))
            await asyncio.sleep(0.02)
            t2 = asyncio.create_task(lim.run(slow_job))
            await asyncio.sleep(0.02)

            # 1 active + 1 queued == full -> 3rd must raise QueueFullError
            with pytest.raises(QueueFullError):
                await lim.run(slow_job)

            res1, _ = await t1
            res2, _ = await t2
            assert res1 == "ok" and res2 == "ok"
        finally:
            lim.shutdown()

    asyncio.run(scenario())


def test_limiter_timeout_raises_queue_timeout():
    async def scenario():
        lim = ParseConcurrencyLimiter(max_concurrent=1, max_queue_size=0, queue_wait_timeout=0.05)

        def slow_job() -> str:
            time.sleep(0.2)
            return "ok"

        try:
            t1 = asyncio.create_task(lim.run(slow_job))
            await asyncio.sleep(0.02)
            with pytest.raises(QueueTimeoutError):
                await lim.run(slow_job)
            await t1
        finally:
            lim.shutdown()

    asyncio.run(scenario())


def test_fastapi_concurrent_burst_via_asgi():
    """Send 6 real multipart parse requests concurrently through FastAPI with MAX_CONCURRENT_PARSES=2."""
    prev_limiter = api._limiter
    test_limiter = ParseConcurrencyLimiter(max_concurrent=2, max_queue_size=0, queue_wait_timeout=0.0)
    api._limiter = test_limiter

    sample_files = [
        FIXTURES_DIR / "docx" / "docx_01_vanish_body_and_table.docx",
        FIXTURES_DIR / "xlsx" / "xlsx_01_hidden_and_veryhidden_sheets.xlsx",
        FIXTURES_DIR / "pptx" / "pptx_01_hidden_slide.pptx",
        FIXTURES_DIR / "doc" / "doc_01_sprm_cf_vanish.doc",
        FIXTURES_DIR / "xls" / "xls_01_hidden_and_veryhidden_sheets.xls",
        FIXTURES_DIR / "pdf_2layer" / "pdf_2layer_03_hybrid_white_margin_plus_2layer_scan.pdf",
    ]

    async def burst():
        transport = httpx.ASGITransport(app=api.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            h = await client.get("/health")
            assert h.status_code == 200
            assert h.json()["concurrency"]["max_concurrent"] == 2

            async def send(p: Path):
                return await client.post(
                    "/convert?type=parse",
                    files={"file": (p.name, p.read_bytes(), "application/octet-stream")},
                )

            responses = await asyncio.gather(*(send(p) for p in sample_files))
            for p, r in zip(sample_files, responses):
                assert r.status_code == 200, f"Failed {p.name}: {r.text}"
                body = r.json()
                assert "RPA Gem Technology" in body["markdown"]
                assert "queue_wait_ms" in body
                assert body["queue_wait_ms"] >= 0.0

    try:
        asyncio.run(burst())
    finally:
        api._limiter = prev_limiter
        test_limiter.shutdown()
