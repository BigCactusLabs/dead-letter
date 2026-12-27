"""Fault injection at the report spool/publication boundary."""
from __future__ import annotations

import json
from dataclasses import dataclass

import pytest

from dead_letter.core import stream_report
from dead_letter.core.report import sanitize_string
from dead_letter.core.stream_report import StreamingReport


@dataclass
class Options:
    report: bool = True


def finish(report, root):
    target = report.finish(root, options=Options(), input_path="mail.mbox", duration_ms=1, status="interrupted")
    return json.loads(target.read_text(encoding="utf-8"))


@pytest.mark.parametrize("prefix_entries", [0, 1])
@pytest.mark.parametrize("failure", [KeyboardInterrupt, OSError])
@pytest.mark.parametrize("point", ["partial_write", "complete_write"])
def test_partial_append_cannot_corrupt_published_json(tmp_path, monkeypatch, prefix_entries, failure, point):
    with StreamingReport() as report:
        if prefix_entries:
            report.append({"source": "Café", "output": "one.md", "success": True})
        spool = report._entries
        original_write = spool.write

        def fail_partial(value):
            original_write(value[:max(1, len(value) // 2)])
            raise failure("injected append failure")

        def fail_complete(value):
            # Every byte reached the spool, but the append never committed.
            original_write(value)
            raise failure("injected pre-commit failure")

        with monkeypatch.context() as patch:
            patch.setattr(spool, "write", {"partial_write": fail_partial, "complete_write": fail_complete}[point])
            with pytest.raises(failure):
                report.append({"source": "incomplete", "output": None, "success": False})
        data = finish(report, tmp_path)
        assert data["summary"] == {"total": prefix_entries, "written": prefix_entries, "skipped": 0, "errors": 0}
        assert len(data["results"]) == prefix_entries
        assert "incomplete" not in str(data["results"])
        # A subsequent append must overwrite the uncommitted tail, too.
        report.append({"source": "next", "output": None, "success": True})
        data = finish(report, tmp_path)
        assert data["summary"]["total"] == prefix_entries + 1
        assert data["summary"]["skipped"] == 1
        assert data["results"][-1]["source"] == "next"


class _CountingSpool:
    def __init__(self, inner):
        self.inner = inner
        self.calls = {"seek": 0, "truncate": 0, "flush": 0, "tell": 0}

    def __getattr__(self, name):
        attribute = getattr(self.inner, name)
        if name in self.calls:
            def counted(*args, **kwargs):
                self.calls[name] += 1
                return attribute(*args, **kwargs)
            return counted
        return attribute


def test_committed_appends_do_not_seek_truncate_or_flush_per_record(tmp_path):
    with StreamingReport() as report:
        spool = report._entries = _CountingSpool(report._entries)
        for index in range(1000):
            report.append({"source": f"m{index}", "output": f"{index}.md", "success": True})
        assert spool.calls == {"seek": 0, "truncate": 0, "flush": 0, "tell": 0}
        data = finish(report, tmp_path)
        assert [entry["source"] for entry in data["results"]] == [f"m{index}" for index in range(1000)]
        # Publication still repairs the tail exactly once before copying.
        assert spool.calls["truncate"] == 1
        # finish() moved the spool position; the next append repairs it once.
        report.append({"source": "after", "output": None, "success": True})
        report.append({"source": "last", "output": None, "success": True})
        assert spool.calls["truncate"] == 2
        data = finish(report, tmp_path)
    assert data["summary"]["total"] == 1002
    assert [entry["source"] for entry in data["results"][-2:]] == ["after", "last"]


def test_interrupted_final_copy_leaves_previous_report_intact(tmp_path, monkeypatch):
    target = tmp_path / ".dead-letter-report.json"
    target.write_text("previous report")

    def interrupted_copy(source, output, **kwargs):
        output.write(source.read(12))
        raise KeyboardInterrupt

    monkeypatch.setattr(stream_report.shutil, "copyfileobj", interrupted_copy)
    with StreamingReport() as report:
        report.append({"source": "one", "output": "one.md", "success": True})
        with pytest.raises(KeyboardInterrupt):
            finish(report, tmp_path)
    assert target.read_text() == "previous report"
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.parametrize("value", ["\ud800", "\udfff", "\udc80", "\ud800\udfff", "A\x00\ud900Z"])
def test_all_lone_surrogates_are_safe_for_reports(tmp_path, value):
    clean = sanitize_string(value)
    assert "\x00" not in clean
    assert not any(0xD800 <= ord(char) <= 0xDFFF for char in clean)
    clean.encode("utf-8")
    with StreamingReport() as report:
        report.append({"source": value, "output": None, "success": False, "error": {value: value}})
        data = finish(report, tmp_path)
    assert data["results"][0]["source"] == clean


def test_valid_unicode_and_surrogateescaped_utf8_keep_existing_semantics():
    assert sanitize_string("Caf\u00e9 \U0001f600") == "Caf\u00e9 \U0001f600"
    assert sanitize_string("\udcc3\udca9") == "\u00e9"


@pytest.mark.parametrize("close_raises", [False, True])
def test_finish_closes_fd_and_unlinks_temp_when_fdopen_raises(tmp_path, monkeypatch, close_raises):
    import errno
    import os

    closed: list[int] = []
    real_close = os.close

    def tracking_close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)
        if close_raises:
            raise OSError(errno.EBADF, "already closed")

    def failing_fdopen(_fd: int, *_args, **_kwargs):
        raise OSError("injected fdopen failure")

    monkeypatch.setattr(stream_report.os, "fdopen", failing_fdopen)
    monkeypatch.setattr(stream_report.os, "close", tracking_close)

    allocated_fds: list[int] = []
    real_mkstemp = stream_report.tempfile.mkstemp

    def tracking_mkstemp(*args, **kwargs):
        fd, name = real_mkstemp(*args, **kwargs)
        allocated_fds.append(fd)
        return fd, name

    monkeypatch.setattr(stream_report.tempfile, "mkstemp", tracking_mkstemp)

    try:
        with StreamingReport() as report:
            report.append({"source": "one", "output": "one.md", "success": True})
            with pytest.raises(OSError, match="injected fdopen failure"):
                finish(report, tmp_path)
    finally:
        for fd in allocated_fds:
            if fd not in closed:
                try:
                    real_close(fd)
                except OSError:
                    pass

    assert closed == allocated_fds
    assert list(tmp_path.iterdir()) == []


def test_finish_does_not_mask_original_error_when_unlink_fails(tmp_path, monkeypatch):
    def failing_fdopen(_fd: int, *_args, **_kwargs):
        raise OSError("injected fdopen failure")

    def failing_unlink(self, *args, **kwargs):
        raise PermissionError("file in use")

    monkeypatch.setattr(stream_report.os, "fdopen", failing_fdopen)
    monkeypatch.setattr(stream_report.Path, "unlink", failing_unlink)

    with StreamingReport() as report:
        report.append({"source": "one", "output": "one.md", "success": True})
        with pytest.raises(OSError, match="injected fdopen failure"):
            finish(report, tmp_path)
