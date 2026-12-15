import asyncio
import os

import pytest

from dead_letter.backend import watch
from dead_letter.backend.filesystem import FilesystemBrowser
from dead_letter.backend.watch import WatchManager


@pytest.mark.parametrize(("age_ms", "polls"), [
    pytest.param(2000, 1, id="old"),
    pytest.param(0, 10, id="fresh"),
    pytest.param(1400, 3, id="ages-while-waiting"),
    pytest.param(-10000, 10, id="future"),
])
@pytest.mark.anyio
async def test_watch_quiet_period_uses_mtime_or_observations(tmp_path, monkeypatch, age_ms, polls):
    path = tmp_path / "note.eml"
    path.write_bytes(b"Subject: synthetic\n\nbody")
    now_ns = path.stat().st_mtime_ns + age_ms * 1_000_000
    intervals = []

    async def advance(seconds):
        nonlocal now_ns
        intervals.append(seconds)
        now_ns += round(seconds * 1_000_000_000)

    manager = WatchManager(browser=FilesystemBrowser(root=tmp_path), wall_time_ns=lambda: now_ns)
    monkeypatch.setattr(watch, "monotonic", lambda: now_ns / 1_000_000_000)
    monkeypatch.setattr(asyncio, "sleep", advance)
    assert await manager._wait_for_stable_file(path) == path.resolve()
    assert intervals == [0.2] * polls


@pytest.mark.parametrize("change", ["identity", "size", "mtime", "missing"])
@pytest.mark.anyio
async def test_changed_old_file_needs_two_new_matching_samples(tmp_path, monkeypatch, change):
    path = tmp_path / "note.eml"
    payload = b"Subject: synthetic\n\nbody"
    path.write_bytes(payload)
    first = path.stat()
    now_ns = first.st_mtime_ns + 10_000_000_000
    polls = 0
    saved = tmp_path / "set-aside"

    async def advance(seconds):
        nonlocal now_ns, polls
        polls += 1
        now_ns += round(seconds * 1_000_000_000)
        if polls == 1:
            if change in ("identity", "missing"):
                path.rename(saved)
                if change == "missing":
                    return
                path.write_bytes(payload)
            if change == "size":
                path.write_bytes(payload + b"more")
            mtime = first.st_mtime_ns + (1_000_000_000 if change == "mtime" else 0)
            os.utime(path, ns=(first.st_atime_ns, mtime))
        elif change == "missing" and polls == 2:
            saved.rename(path)

    manager = WatchManager(browser=FilesystemBrowser(root=tmp_path), wall_time_ns=lambda: now_ns)
    monkeypatch.setattr(watch, "monotonic", lambda: now_ns / 1_000_000_000)
    monkeypatch.setattr(asyncio, "sleep", advance)
    assert await manager._wait_for_stable_file(path) == path.resolve()
    assert polls == (3 if change == "missing" else 2)
