"""Local preparation and sidecar disk work stay off the asyncio event loop."""

import asyncio
import json
import time

import pytest

from dead_letter.analysis import sidecar
from dead_letter.analysis.providers.typesafe import SDK_VERSION
from tests.backend.test_analysis_eml import email_file

SLOW = 0.4


class FailedProvider:
    """Fake provider: one failed HTTP attempt, so an attempt record is published."""

    async def evaluate(self, request, **kwargs):
        return {
            "execution_status": "failed", "error_code": "provider_unavailable",
            "attempts": [{"number": 1, "http_status": 503, "request_id": None,
                          "wire_sha256": "a" * 64, "status": "response_received",
                          "duration_ms": 1}],
            "retry_count": 0, "billing_status": "unknown", "sdk_version": SDK_VERSION,
        }


def analyze(source, output):
    return sidecar.analyze_to_sidecar(
        source, output, provider="typesafe", allow_remote=True,
        _preflight=lambda **kwargs: None, _provider=FailedProvider(),
    )


async def with_heartbeat(awaitable):
    """Return the awaited value and the longest gap between 10 ms heartbeat ticks."""
    gaps = []
    last = time.monotonic()

    async def beat():
        nonlocal last
        while True:
            await asyncio.sleep(0.01)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    task = asyncio.create_task(beat())
    await asyncio.sleep(0)
    try:
        value = await awaitable
        # Include the span after the last tick, in case the loop never yielded.
        gaps.append(time.monotonic() - last)
        return value, max(gaps)
    finally:
        task.cancel()


def slowed(monkeypatch, name):
    original = getattr(sidecar, name)

    def slow(*args, **kwargs):
        time.sleep(SLOW)
        return original(*args, **kwargs)

    monkeypatch.setattr(sidecar, name, slow)


@pytest.mark.parametrize("name", ["prepare_eml", "_fsync_file", "_validate_destination"])
def test_slow_local_work_does_not_stall_the_event_loop(tmp_path, monkeypatch, name):
    source = email_file(tmp_path)
    output = tmp_path / "out" / "analysis.json"
    output.parent.mkdir()
    slowed(monkeypatch, name)
    result, gap = asyncio.run(with_heartbeat(analyze(source, output)))
    assert result["sidecar"]["outcome"] == "attempt_recorded"
    assert gap < SLOW / 2, f"event loop blocked for {gap:.3f}s"


def test_slow_reuse_validation_does_not_stall_the_event_loop(tmp_path, monkeypatch):
    source = email_file(tmp_path)
    output = tmp_path / "analysis.json"
    asyncio.run(analyze(source, output))
    attempt = next(output.parent.glob("*.attempts/*.json"))
    # Reuse needs a successful envelope; a recorded attempt is refused as a mismatch.
    output.write_bytes(attempt.read_bytes())
    slowed(monkeypatch, "_reuse")

    async def refused():
        with pytest.raises(sidecar.AnalysisError):
            await analyze(source, output)

    _, gap = asyncio.run(with_heartbeat(refused()))
    assert gap < SLOW / 2, f"event loop blocked for {gap:.3f}s"


def test_cancellation_during_a_durable_write_keeps_its_outcome(tmp_path, monkeypatch):
    source = email_file(tmp_path)
    output = tmp_path / "analysis.json"
    slowed(monkeypatch, "_fsync_file")

    async def scenario():
        task = asyncio.create_task(analyze(source, output))
        loop = asyncio.get_running_loop()
        # A thread timer reaches the loop even if the write blocked it.
        loop.call_soon_threadsafe(lambda: None)
        handle = loop.call_later(SLOW / 4, task.cancel)
        try:
            return await task
        except asyncio.CancelledError as exc:
            assert task.cancelled()
            return getattr(exc, "dead_letter_result", None)
        finally:
            handle.cancel()

    result = asyncio.run(scenario())
    records = list(output.parent.glob("*.attempts/*.json"))
    # The started write finished, and its outcome is still reported to the caller.
    assert len(records) == 1 and not list(tmp_path.rglob("*.tmp"))
    assert result is not None and result["sidecar"]["outcome"] == "attempt_recorded"
    assert json.loads(records[0].read_text())["error_code"] == "provider_unavailable"
