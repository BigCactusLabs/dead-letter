"""Regression tests for terminal-output sanitization and resource bounds."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

import dead_letter.backend.mbox_cli as mbox_cli_mod
from dead_letter.backend import watch_cli
from dead_letter.backend.watch import WatchManager
from dead_letter.core import _pipeline
from dead_letter.core.types import ConvertOptions, ConvertResult


def test_mbox_cli_sanitizes_ansi_control_sequences_on_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    source = tmp_path / "sample.mbox"
    source.write_text("", encoding="utf-8")
    evil_item = SimpleNamespace(
        source="bad\x1b[31mname\r\n.eml",
        output=None,
        success=False,
        mbox={"index": 1},
        diagnostics=None,
        error={"code": "bad\x1b[2J", "message": "boom\x1b]52;c;evil\x07line"},
    )
    def _fake_convert(*_args, **_kwargs):
        yield evil_item

    monkeypatch.setattr(mbox_cli_mod, "convert_mbox", _fake_convert)

    rc = mbox_cli_mod.run_mbox(
        source, output=str(tmp_path / "out"), options=ConvertOptions(report=False),
    )

    assert rc == 1
    stderr = capsys.readouterr().err
    assert "\x1b" not in stderr
    assert "\x07" not in stderr


@pytest.mark.anyio
@pytest.mark.parametrize("success", [False, True])
async def test_watch_cli_sanitizes_ansi_control_sequences(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], success: bool,
) -> None:
    # File names and conversion errors can both come from an untrusted sender.
    source = tmp_path / "bad\x1b[31mname\r\n.eml"

    def _fake_convert(_source: Path, *, output: Path, options: ConvertOptions) -> ConvertResult:
        return ConvertResult(
            source=source, output=output / "evil\x1b]0;title\x07.md" if success else None, subject="", sender="unknown",
            date=None, attachments=[], success=success, error=None if success else "boom\x1b]52;c;evil\x07\nline",
            error_code=None if success else "bad\x1b[2J", dry_run=False,
        )

    monkeypatch.setattr(_pipeline, "convert", _fake_convert)
    processor = watch_cli._CliWatchProcessor(
        input_root=tmp_path, output_root=tmp_path / "out", bundle=False, source_handling="copy", json_output=False,
    )
    await processor.process_file(source, ConvertOptions())

    captured = capsys.readouterr()
    shown, other = (captured.out, captured.err) if success else (captured.err, captured.out)
    assert other == ""
    assert "name .eml" in shown
    assert shown.count("\n") == 1 and shown.endswith("\n")
    assert all(char.isprintable() for char in shown[:-1])


def test_watch_recent_paths_evicts_lru(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    watcher = WatchManager(max_recent_paths=2)
    p1, p2, p3 = (root / name for name in ("one.eml", "two.eml", "three.eml"))
    for path in (p1, p2, p3):
        path.write_bytes(b"Subject: x\n\nbody")

    watcher._remember_recent_path(p1)
    watcher._remember_recent_path(p2)
    assert watcher._is_recent_duplicate(p1)  # a duplicate hit refreshes p1, so p2 is oldest
    watcher._remember_recent_path(p3)

    assert list(watcher._recent_paths) == [p1, p3]
    assert not watcher._is_recent_duplicate(p2)


def test_timed_dedupe_window_stays_ordered_by_age(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    watcher = WatchManager(dedupe_window_seconds=60.0)
    p1, p2 = root / "one.eml", root / "two.eml"
    for path in (p1, p2):
        path.write_bytes(b"Subject: x\n\nbody")
        watcher._remember_recent_path(path)
    assert watcher._is_recent_duplicate(p1)
    # A hit does not renew the entry, so expiry can still stop at the first live one.
    assert list(watcher._recent_paths) == [p1, p2]
