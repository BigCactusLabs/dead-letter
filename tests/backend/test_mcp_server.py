"""Tests for the MCP server."""

from __future__ import annotations

import base64
import json
import os
import shutil
import struct
import threading
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from dead_letter.core.mime import APPLEDOUBLE_MAGIC
from dead_letter.core.types import BundleResult, ConvertOptions, ConvertResult


def test_resolve_options_default_preset():
    from dead_letter.backend.mcp_server import _resolve_options

    opts = _resolve_options("default")
    assert opts.strip_signatures is True
    assert opts.strip_tracking_pixels is True
    assert opts.strip_signature_images is True
    assert opts.strip_disclaimers is False
    assert opts.include_all_headers is False
    # MCP resilience defaults always on
    assert opts.allow_fallback_on_html_error is True
    assert opts.allow_html_repair_on_panic is True


def test_resolve_options_clean_preset():
    from dead_letter.backend.mcp_server import _resolve_options

    opts = _resolve_options("clean")
    assert opts.strip_signatures is True
    assert opts.strip_disclaimers is True
    assert opts.strip_quoted_headers is True
    assert opts.strip_tracking_pixels is True
    assert opts.strip_signature_images is True
    assert opts.embed_inline_images is False


def test_resolve_options_verbose_preset():
    from dead_letter.backend.mcp_server import _resolve_options

    opts = _resolve_options("verbose")
    assert opts.include_all_headers is True
    assert opts.include_raw_html is True
    assert opts.strip_signatures is False


def test_resolve_options_raw_preset():
    from dead_letter.backend.mcp_server import _resolve_options

    opts = _resolve_options("raw")
    assert opts.strip_signatures is False
    assert opts.strip_tracking_pixels is False
    assert opts.include_all_headers is False
    assert opts.include_raw_html is False


def test_resolve_options_strip_hidden_text_by_preset():
    from dead_letter.backend.mcp_server import _resolve_options

    assert _resolve_options("default").strip_hidden_text is True
    assert _resolve_options("clean").strip_hidden_text is True
    assert _resolve_options("verbose").strip_hidden_text is False
    assert _resolve_options("raw").strip_hidden_text is False


def test_resolve_options_strip_hidden_text_override():
    from dead_letter.backend.mcp_server import _resolve_options

    assert _resolve_options("default", strip_hidden_text=False).strip_hidden_text is False
    assert _resolve_options("raw", strip_hidden_text=True).strip_hidden_text is True
    assert _resolve_options("default", strip_hidden_text=None).strip_hidden_text is True


def test_mcp_tools_expose_strip_hidden_text():
    import inspect

    from dead_letter.backend import mcp_server

    for name in ("convert_eml", "convert_eml_to_bundle", "convert_directory", "convert_mbox", "get_diagnostics"):
        param = inspect.signature(getattr(mcp_server, name)).parameters["strip_hidden_text"]
        assert param.default is None


def test_resolve_options_override_beats_preset():
    from dead_letter.backend.mcp_server import _resolve_options

    opts = _resolve_options("default", strip_signatures=False)
    assert opts.strip_signatures is False
    # Other preset values unchanged
    assert opts.strip_tracking_pixels is True


def test_resolve_options_none_override_ignored():
    from dead_letter.backend.mcp_server import _resolve_options

    opts = _resolve_options("default", strip_signatures=None)
    assert opts.strip_signatures is True  # Preset value preserved


FIXTURES = Path(__file__).resolve().parent.parent / "core" / "fixtures"


def test_convert_eml_returns_markdown():
    from dead_letter.backend.mcp_server import convert_eml

    result = convert_eml(eml_path=str(FIXTURES / "plain_text.eml"))
    assert result.startswith("---")  # YAML front matter
    assert "subject:" in result.lower() or "sender:" in result.lower()


def test_convert_eml_writes_to_output_path(tmp_path: Path):
    from dead_letter.backend.mcp_server import convert_eml

    out = tmp_path / "output"
    out.mkdir()
    result = convert_eml(
        eml_path=str(FIXTURES / "plain_text.eml"),
        output_path=str(out),
    )
    assert result.startswith("---")
    md_files = list(out.glob("*.md"))
    assert len(md_files) == 1


def test_convert_eml_with_preset():
    from dead_letter.backend.mcp_server import convert_eml

    result = convert_eml(
        eml_path=str(FIXTURES / "html_only.eml"),
        preset="verbose",
    )
    assert result.startswith("---")
    assert "raw_html:" in result  # verbose preset includes raw HTML


def test_convert_eml_with_flag_override():
    from dead_letter.backend.mcp_server import convert_eml

    result = convert_eml(
        eml_path=str(FIXTURES / "plain_text.eml"),
        preset="default",
        include_all_headers=True,
    )
    assert result.startswith("---")


def test_convert_eml_file_not_found():
    from dead_letter.backend.mcp_server import convert_eml

    with pytest.raises(ToolError, match="File not found: /tmp/not_real.eml"):
        convert_eml(eml_path="/tmp/not_real.eml")


def test_convert_eml_to_bundle_returns_json(tmp_path: Path):
    from dead_letter.backend.mcp_server import convert_eml_to_bundle

    source = tmp_path / "input" / "plain_text.eml"
    source.parent.mkdir()
    shutil.copy2(FIXTURES / "plain_text.eml", source)

    cabinet = tmp_path / "cabinet"
    result_str = convert_eml_to_bundle(
        eml_path=str(source),
        bundle_root=str(cabinet),
    )
    result = json.loads(result_str)
    assert "bundle_path" in result
    assert "markdown_path" in result
    assert "attachment_paths" in result
    assert Path(result["markdown_path"]).exists()


def test_convert_eml_to_bundle_with_attachments(tmp_path: Path):
    from dead_letter.backend.mcp_server import convert_eml_to_bundle

    source = tmp_path / "input" / "with_attachment.eml"
    source.parent.mkdir()
    shutil.copy2(FIXTURES / "with_attachment.eml", source)

    cabinet = tmp_path / "cabinet"
    result_str = convert_eml_to_bundle(
        eml_path=str(source),
        bundle_root=str(cabinet),
    )
    result = json.loads(result_str)
    assert len(result["attachment_paths"]) > 0


def test_convert_eml_to_bundle_default_source_handling_is_copy(tmp_path: Path):
    from dead_letter.backend.mcp_server import convert_eml_to_bundle

    source = tmp_path / "input" / "plain_text.eml"
    source.parent.mkdir()
    shutil.copy2(FIXTURES / "plain_text.eml", source)

    cabinet = tmp_path / "cabinet"
    convert_eml_to_bundle(
        eml_path=str(source),
        bundle_root=str(cabinet),
    )
    # MCP wrapper defaults to copy; source must remain in place.
    assert source.exists()


@pytest.mark.parametrize("source_handling", ["move", "delete"])
def test_convert_eml_to_bundle_rejects_source_handling(tmp_path: Path, source_handling: str):
    from mcp.server.mcpserver.exceptions import ToolError

    from dead_letter.backend.mcp_server import convert_eml_to_bundle

    source = tmp_path / "input" / "plain_text.eml"
    source.parent.mkdir()
    shutil.copy2(FIXTURES / "plain_text.eml", source)

    cabinet = tmp_path / "cabinet"
    original = source.read_bytes()
    with pytest.raises(ToolError, match="source_handling='copy'.*use the Python API"):
        convert_eml_to_bundle(
            eml_path=str(source),
            bundle_root=str(cabinet),
            source_handling=source_handling,
        )
    assert source.read_bytes() == original
    assert not cabinet.exists()


def test_convert_eml_to_bundle_file_not_found():
    from dead_letter.backend.mcp_server import convert_eml_to_bundle

    with pytest.raises(ToolError, match="File not found: /tmp/not_real.eml"):
        convert_eml_to_bundle(
            eml_path="/tmp/not_real.eml",
            bundle_root="/tmp/cabinet",
        )


def _make_eml_dir(tmp_path: Path, count: int = 2) -> Path:
    """Copy fixture .eml files into a temp directory for batch testing."""
    eml_dir = tmp_path / "emails"
    eml_dir.mkdir()
    fixtures = ["plain_text.eml", "html_only.eml", "multipart_alternative.eml"]
    for name in fixtures[:count]:
        shutil.copy2(FIXTURES / name, eml_dir / name)
    return eml_dir


def _write_minimal_eml(path: Path, body: str = "Body") -> None:
    path.write_text(
        "\n".join(
            [
                "From: Test <test@example.com>",
                "To: Example <example@example.com>",
                "Subject: Minimal",
                "Date: Thu, 05 Mar 2026 10:20:00 +0000",
                "MIME-Version: 1.0",
                "Content-Type: text/plain; charset=utf-8",
                "",
                body,
            ]
        ),
        encoding="utf-8",
    )


def test_convert_directory_returns_summary(tmp_path: Path):
    from dead_letter.backend.mcp_server import convert_directory

    eml_dir = _make_eml_dir(tmp_path, count=2)
    out_dir = tmp_path / "output"
    out_dir.mkdir()

    result_str = convert_directory(
        directory=str(eml_dir),
        output_directory=str(out_dir),
    )
    result = json.loads(result_str)
    assert result["total"] == 2
    assert result["successes"] == 2
    assert result["failures"] == 0
    assert len(result["output_paths"]) == 2
    assert result["errors"] == []


@pytest.mark.anyio
async def test_convert_directory_schema_requires_output_directory():
    """The published inputSchema must match the runtime requirement."""
    from mcp import Client

    from dead_letter.backend.mcp_server import MCP_MAX_DIRECTORY_FILES, mcp

    async with Client(mcp) as client:
        result = await client.list_tools()

    tool = next(t for t in result.tools if t.name == "convert_directory")
    assert set(tool.input_schema["required"]) == {"directory", "output_directory"}
    assert tool.input_schema["properties"]["output_directory"]["type"] == "string"
    assert f"at most {MCP_MAX_DIRECTORY_FILES} per call" in tool.description


@pytest.mark.parametrize("output_directory", [None, ""])
def test_convert_directory_requires_output_directory(tmp_path: Path, output_directory):
    from dead_letter.backend.mcp_server import convert_directory

    eml_dir = _make_eml_dir(tmp_path, count=1)

    with pytest.raises(ToolError, match="output_directory"):
        convert_directory(directory=str(eml_dir), output_directory=output_directory)

    assert not list(eml_dir.glob("*.md"))


def test_convert_directory_dry_run(tmp_path: Path):
    from dead_letter.backend.mcp_server import convert_directory

    eml_dir = _make_eml_dir(tmp_path, count=1)
    out_dir = tmp_path / "output"

    result_str = convert_directory(
        directory=str(eml_dir),
        output_directory=str(out_dir),
        dry_run=True,
    )
    result = json.loads(result_str)
    assert result["total"] == 1


def test_convert_directory_not_found(tmp_path: Path):
    from dead_letter.backend.mcp_server import convert_directory

    with pytest.raises(ToolError, match="Directory not found: /tmp/not_a_real_dir"):
        convert_directory(
            directory="/tmp/not_a_real_dir",
            output_directory=str(tmp_path / "output"),
        )


def test_convert_directory_with_preset(tmp_path: Path):
    from dead_letter.backend.mcp_server import convert_directory

    eml_dir = _make_eml_dir(tmp_path, count=1)
    out_dir = tmp_path / "output"
    out_dir.mkdir()

    result_str = convert_directory(
        directory=str(eml_dir),
        output_directory=str(out_dir),
        preset="clean",
    )
    result = json.loads(result_str)
    assert result["successes"] == 1


def test_convert_directory_rejects_more_than_fifty_files_before_writes(
    monkeypatch, tmp_path: Path
):
    from dead_letter.backend import mcp_server

    eml_dir = tmp_path / "emails"
    eml_dir.mkdir()
    for index in range(51):
        _write_minimal_eml(eml_dir / f"{index:02d}.eml")

    def _fail_convert(*_args, **_kwargs):
        pytest.fail("conversion should not start when the MCP cap is exceeded")

    monkeypatch.setattr(mcp_server, "_convert_admitted_eml_files", _fail_convert)

    with pytest.raises(ToolError, match="at most 50"):
        mcp_server.convert_directory(
            directory=str(eml_dir),
            output_directory=str(tmp_path / "output"),
        )

    assert not (tmp_path / "output").exists()


def test_convert_directory_counts_with_core_file_scan_before_cap(
    monkeypatch, tmp_path: Path
):
    from dead_letter.backend import mcp_server

    eml_dir = tmp_path / "emails"
    eml_dir.mkdir()
    for index in range(50):
        _write_minimal_eml(eml_dir / f"{index:02d}.eml")
    outside = tmp_path / "outside.eml"
    _write_minimal_eml(outside)
    (eml_dir / "outside-link.eml").symlink_to(outside)

    def _fake_convert(directory, files, *, output, options):
        return [
            ConvertResult(
                source=file_path,
                output=Path(output) / f"{file_path.stem}.md",
                subject="Minimal",
                sender="test@example.com",
                date=None,
                attachments=[],
                success=True,
                error=None,
                dry_run=options.dry_run,
            )
            for file_path in files
        ]

    monkeypatch.setattr(mcp_server, "_convert_admitted_eml_files", _fake_convert)

    result = json.loads(
        mcp_server.convert_directory(
            directory=str(eml_dir),
            output_directory=str(tmp_path / "output"),
        )
    )

    assert result["total"] == 50
    assert result["successes"] == 50



def _spy_enumerator(monkeypatch, after_admission=None) -> list[list[Path]]:
    """Record each scan shared by directory admission and ordinary conversion."""
    from dead_letter.core import _pipeline

    real = _pipeline._scan_eml_paths
    calls: list[list[Path]] = []

    def _spy(source_dir, **kwargs):
        files = real(source_dir, **kwargs)
        calls.append(sorted(files.values()))
        if after_admission is not None:
            after_admission(source_dir, files)
        return files

    monkeypatch.setattr(_pipeline, "_scan_eml_paths", _spy)
    return calls


def test_convert_directory_walks_source_tree_once(monkeypatch, tmp_path: Path):
    from dead_letter.backend import mcp_server

    eml_dir = _make_eml_dir(tmp_path, count=3)
    calls = _spy_enumerator(monkeypatch)

    result = json.loads(
        mcp_server.convert_directory(
            directory=str(eml_dir), output_directory=str(tmp_path / "output")
        )
    )

    assert len(calls) == 1
    assert result["total"] == 3
    assert result["successes"] == 3


def test_convert_directory_converts_only_the_admitted_snapshot(monkeypatch, tmp_path: Path):
    from dead_letter.backend import mcp_server

    eml_dir = _make_eml_dir(tmp_path, count=2)
    late = eml_dir / "late.eml"

    def _add_late_file(_source_dir, _files):
        _write_minimal_eml(late)

    _spy_enumerator(monkeypatch, after_admission=_add_late_file)
    out_dir = tmp_path / "output"

    result = json.loads(
        mcp_server.convert_directory(directory=str(eml_dir), output_directory=str(out_dir))
    )

    assert late.exists()
    assert result["total"] == 2
    assert result["successes"] == 2
    assert len(list(out_dir.glob("*.md"))) == 2
    # Copy-only: every admitted source is left in place.
    assert sorted(p.name for p in eml_dir.iterdir()) == [
        "html_only.eml",
        "late.eml",
        "plain_text.eml",
    ]


def test_convert_directory_over_cap_stops_walking_early(monkeypatch, tmp_path: Path):
    from dead_letter.backend import mcp_server

    eml_dir = tmp_path / "emails"
    eml_dir.mkdir()
    for index in range(80):
        _write_minimal_eml(eml_dir / f"{index:02d}.eml")

    import os

    real_scandir = os.scandir
    consumed: list[str] = []

    class _CountingScandir:
        def __init__(self, path):
            self._entries = real_scandir(path)

        def __iter__(self):
            return self

        def __next__(self):
            entry = next(self._entries)
            consumed.append(entry.name)
            return entry

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            self.close()

        def close(self):
            self._entries.close()

    monkeypatch.setattr(os, "scandir", _CountingScandir)

    with pytest.raises(ToolError) as excinfo:
        mcp_server.convert_directory(
            directory=str(eml_dir), output_directory=str(tmp_path / "output")
        )

    assert str(excinfo.value) == (
        "MCP directory conversion supports at most 50 .eml files; found more than 50."
    )
    # The walk stops reading entries at the first file past the cap instead of
    # reading all 80.
    assert len(consumed) == 51
    assert not (tmp_path / "output").exists()


def test_convert_directory_empty_tree_returns_empty_summary(tmp_path: Path):
    from dead_letter.backend import mcp_server

    eml_dir = tmp_path / "emails"
    (eml_dir / "nested").mkdir(parents=True)
    (eml_dir / "notes.txt").write_text("not mail", encoding="utf-8")

    result = json.loads(
        mcp_server.convert_directory(
            directory=str(eml_dir), output_directory=str(tmp_path / "output")
        )
    )

    assert result == {
        "total": 0,
        "successes": 0,
        "failures": 0,
        "output_paths": [],
        "errors": [],
    }


def test_convert_directory_rejects_symlink_escape_after_admission(
    monkeypatch, tmp_path: Path
):
    from dead_letter.backend import mcp_server

    eml_dir = tmp_path / "emails"
    eml_dir.mkdir()
    _write_minimal_eml(eml_dir / "a.eml", body="inside")
    swapped = eml_dir / "b.eml"
    _write_minimal_eml(swapped, body="inside")
    outside = tmp_path / "outside.eml"
    _write_minimal_eml(outside, body="OUTSIDE-SECRET")
    outside_before = outside.read_bytes()

    def _swap_for_escape(_source_dir, _files):
        swapped.unlink()
        swapped.symlink_to(outside)

    _spy_enumerator(monkeypatch, after_admission=_swap_for_escape)
    out_dir = tmp_path / "output"

    result = json.loads(
        mcp_server.convert_directory(directory=str(eml_dir), output_directory=str(out_dir))
    )

    assert result["total"] == 2
    assert result["successes"] == 1
    assert result["errors"] == [{"file": str(swapped), "error_code": "conversion_error"}]
    written = [p.read_text(encoding="utf-8") for p in out_dir.rglob("*.md")]
    assert len(written) == 1
    assert not any("OUTSIDE-SECRET" in text for text in written)
    assert outside.read_bytes() == outside_before


def test_convert_directory_vanished_file_is_a_per_file_failure(monkeypatch, tmp_path: Path):
    from dead_letter.backend import mcp_server

    eml_dir = tmp_path / "emails"
    eml_dir.mkdir()
    _write_minimal_eml(eml_dir / "a.eml")
    gone = eml_dir / "b.eml"
    _write_minimal_eml(gone)
    _write_minimal_eml(eml_dir / "c.eml")

    def _remove(_source_dir, _files):
        gone.unlink()

    _spy_enumerator(monkeypatch, after_admission=_remove)

    result = json.loads(
        mcp_server.convert_directory(
            directory=str(eml_dir), output_directory=str(tmp_path / "output")
        )
    )

    assert result["total"] == 3
    assert result["successes"] == 2
    assert result["errors"] == [{"file": str(gone.resolve()), "error_code": "conversion_error"}]


@pytest.mark.parametrize("failure", [ValueError, RuntimeError, FileNotFoundError])
def test_convert_directory_reports_late_validation_errors_per_file(tmp_path, monkeypatch, failure):
    from dead_letter.core import _pipeline

    source = tmp_path / "mail"
    source.mkdir()
    target = source / "original.txt"
    _write_minimal_eml(target)
    rejected = source / "a.eml"
    rejected.symlink_to(target)
    _write_minimal_eml(source / "b.eml")
    validate = _pipeline._validate_source

    def validate_source(path):
        if path == target:
            raise failure("synthetic validation failure")
        return validate(path)

    monkeypatch.setattr(_pipeline, "_validate_source", validate_source)
    out = tmp_path / "out"
    result = json.loads(mcp_server.convert_directory(str(source), output_directory=str(out)))

    assert result["errors"] == [{"file": str(rejected), "error_code": "conversion_error"}]
    assert result["successes"] == 1
    assert len(list(out.glob("*.md"))) == 1


def test_convert_directory_symlink_loop_after_admission_is_a_per_file_failure(
    monkeypatch, tmp_path: Path
):
    from dead_letter.backend import mcp_server

    eml_dir = tmp_path / "emails"
    eml_dir.mkdir()
    _write_minimal_eml(eml_dir / "a.eml")
    looped = eml_dir / "b.eml"
    _write_minimal_eml(looped)
    _write_minimal_eml(eml_dir / "c.eml")

    def _swap_for_loop(_source_dir, _files):
        looped.unlink()
        looped.symlink_to(looped)

    _spy_enumerator(monkeypatch, after_admission=_swap_for_loop)

    result = json.loads(
        mcp_server.convert_directory(
            directory=str(eml_dir), output_directory=str(tmp_path / "output")
        )
    )

    assert result["total"] == 3
    assert result["successes"] == 2
    assert result["errors"] == [{"file": str(looped), "error_code": "conversion_error"}]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO requires POSIX")
def test_convert_directory_never_opens_non_regular_file_after_admission(
    monkeypatch, tmp_path: Path
):
    import errno
    import os
    import threading

    from dead_letter.backend import mcp_server

    eml_dir = tmp_path / "emails"
    eml_dir.mkdir()
    _write_minimal_eml(eml_dir / "a.eml")
    fifo = eml_dir / "b.eml"
    _write_minimal_eml(fifo)

    # A writer can open the FIFO without blocking only while a reader has it
    # open. Poll for that during the call: a success means conversion opened
    # the FIFO (and is released by this writer instead of hanging the test).
    opened = threading.Event()
    done = threading.Event()

    def _watch_for_reader():
        while not done.is_set():
            try:
                fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
            except OSError as exc:
                if exc.errno not in (errno.ENXIO, errno.ENOENT):
                    raise
            else:
                opened.set()
                os.close(fd)
            done.wait(0.01)

    watcher = threading.Thread(target=_watch_for_reader, daemon=True)

    def _swap_for_fifo(_source_dir, _files):
        fifo.unlink()
        os.mkfifo(fifo)
        watcher.start()

    _spy_enumerator(monkeypatch, after_admission=_swap_for_fifo)
    try:
        result = json.loads(
            mcp_server.convert_directory(
                directory=str(eml_dir), output_directory=str(tmp_path / "output")
            )
        )
    finally:
        done.set()
        # The watcher starts only after the FIFO exists; setup may have failed first.
        if watcher.ident is not None:
            watcher.join(timeout=5)

    assert not opened.is_set()
    assert result["total"] == 2
    assert result["successes"] == 1
    assert result["errors"] == [{"file": str(fifo), "error_code": "conversion_error"}]


def _run_bounded(call, fifo: Path, timeout: float = 10.0):
    """Run ``call`` in a thread; fail loudly if it is still blocked on ``fifo``."""
    outcome: dict[str, object] = {}

    def _target() -> None:
        try:
            outcome["value"] = call()
        except BaseException as exc:  # re-raised in the test thread
            outcome["error"] = exc

    thread = threading.Thread(target=_target, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        # Give a blocked reader end-of-file so the daemon thread can finish.
        for _ in range(100):
            try:
                os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
            except OSError:
                pass
            thread.join(0.05)
            if not thread.is_alive():
                break
        pytest.fail(f"blocked on the FIFO {fifo.name} for {timeout} s")
    if "error" in outcome:
        raise outcome["error"]  # type: ignore[misc]
    return outcome["value"]


def _swap_after_validation(monkeypatch, target: Path, swap) -> list[Path]:
    """Swap ``target`` once, after conversion validated its path and before the read."""
    from dead_letter.core import _pipeline

    real = _pipeline._validate_source
    key = target.resolve()
    swapped: list[Path] = []

    def _validate_then_swap(path):
        source = real(path)
        if source == key and not swapped:
            swap()
            swapped.append(source)
        return source

    monkeypatch.setattr(_pipeline, "_validate_source", _validate_then_swap)
    return swapped


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO requires POSIX")
def test_convert_directory_fifo_swapped_in_before_the_read_fails_without_blocking(
    monkeypatch, tmp_path: Path
):
    from dead_letter.backend import mcp_server

    eml_dir = tmp_path / "emails"
    eml_dir.mkdir()
    _write_minimal_eml(eml_dir / "a.eml")
    fifo = eml_dir / "b.eml"
    _write_minimal_eml(fifo)

    def _swap_for_fifo():
        fifo.unlink()
        os.mkfifo(fifo)

    swapped = _swap_after_validation(monkeypatch, fifo, _swap_for_fifo)

    result = json.loads(
        _run_bounded(
            lambda: mcp_server.convert_directory(
                directory=str(eml_dir), output_directory=str(tmp_path / "output")
            ),
            fifo,
        )
    )

    assert swapped
    assert result["total"] == 2
    assert result["successes"] == 1
    assert result["errors"] == [{"file": str(fifo), "error_code": "conversion_error"}]


def test_convert_directory_escape_swapped_in_before_the_read_is_never_read(
    monkeypatch, tmp_path: Path
):
    from dead_letter.backend import mcp_server

    eml_dir = tmp_path / "emails"
    eml_dir.mkdir()
    _write_minimal_eml(eml_dir / "a.eml", body="inside")
    escaped = eml_dir / "b.eml"
    _write_minimal_eml(escaped, body="inside")
    outside = tmp_path / "outside.eml"
    _write_minimal_eml(outside, body="OUTSIDE-SECRET")

    def _swap_for_escape():
        escaped.unlink()
        escaped.symlink_to(outside)

    swapped = _swap_after_validation(monkeypatch, escaped, _swap_for_escape)
    out_dir = tmp_path / "output"

    summary = mcp_server.convert_directory(directory=str(eml_dir), output_directory=str(out_dir))
    result = json.loads(summary)

    assert swapped
    assert result["total"] == 2
    assert result["successes"] == 1
    assert result["errors"] == [{"file": str(escaped), "error_code": "conversion_error"}]
    assert "OUTSIDE-SECRET" not in summary
    written = [p.read_text(encoding="utf-8") for p in out_dir.rglob("*") if p.is_file()]
    assert len(written) == 1
    assert not any("OUTSIDE-SECRET" in text for text in written)


def test_convert_directory_atomic_replace_after_admission_is_a_per_file_failure(
    monkeypatch, tmp_path: Path
):
    from dead_letter.backend import mcp_server

    eml_dir = tmp_path / "emails"
    eml_dir.mkdir()
    _write_minimal_eml(eml_dir / "a.eml", body="inside")
    replaced = eml_dir / "b.eml"
    _write_minimal_eml(replaced, body="inside")

    def _replace_atomically(_source_dir, _files):
        staged = eml_dir / ".b.eml.staged"
        _write_minimal_eml(staged, body="REPLACED-AFTER-ADMISSION")
        os.replace(staged, replaced)

    _spy_enumerator(monkeypatch, after_admission=_replace_atomically)
    out_dir = tmp_path / "output"

    result = json.loads(
        mcp_server.convert_directory(directory=str(eml_dir), output_directory=str(out_dir))
    )

    assert result["total"] == 2
    assert result["successes"] == 1
    assert result["errors"] == [{"file": str(replaced), "error_code": "conversion_error"}]
    written = [p.read_text(encoding="utf-8") for p in out_dir.rglob("*") if p.is_file()]
    assert len(written) == 1
    assert not any("REPLACED-AFTER-ADMISSION" in text for text in written)
    assert "REPLACED-AFTER-ADMISSION" in replaced.read_text(encoding="utf-8")


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO requires POSIX")
@pytest.mark.parametrize("tool", ["convert_eml", "convert_eml_to_bundle", "get_diagnostics"])
def test_single_file_tools_fail_promptly_on_a_fifo_named_eml(tmp_path: Path, tool: str):
    from dead_letter.backend import mcp_server

    fifo = tmp_path / "pipe.eml"
    os.mkfifo(fifo)
    calls = {
        "convert_eml": lambda: mcp_server.convert_eml(eml_path=str(fifo)),
        "convert_eml_to_bundle": lambda: mcp_server.convert_eml_to_bundle(
            eml_path=str(fifo), bundle_root=str(tmp_path / "bundles")
        ),
        "get_diagnostics": lambda: mcp_server.get_diagnostics(eml_path=str(fifo)),
    }

    def _call():
        with pytest.raises(ToolError) as excinfo:
            calls[tool]()
        return str(excinfo.value)

    assert _run_bounded(_call, fifo) == "Conversion failed: conversion_error"


def test_convert_directory_alias_keeps_the_real_files_layout(tmp_path: Path):
    from dead_letter.backend import mcp_server

    eml_dir = tmp_path / "emails"
    (eml_dir / "first" / "deep").mkdir(parents=True)
    (eml_dir / "second").mkdir()
    real = eml_dir / "second" / "message.eml"
    _write_minimal_eml(real)
    (eml_dir / "first" / "deep" / "alias.eml").symlink_to(real)
    out_dir = tmp_path / "output"

    result = json.loads(
        mcp_server.convert_directory(directory=str(eml_dir), output_directory=str(out_dir))
    )

    assert result["total"] == 1
    assert result["successes"] == 1
    assert [Path(p).parent.relative_to(out_dir).as_posix() for p in result["output_paths"]] == [
        "second"
    ]


def test_convert_directory_keeps_layout_and_alias_dedup(tmp_path: Path):
    from dead_letter.backend import mcp_server

    eml_dir = tmp_path / "emails"
    nested = eml_dir / "clients" / "acme"
    nested.mkdir(parents=True)
    _write_minimal_eml(eml_dir / "top.eml")
    _write_minimal_eml(nested / "deep.eml")
    (eml_dir / "alias.eml").symlink_to(nested / "deep.eml")
    out_dir = tmp_path / "output"

    result = json.loads(
        mcp_server.convert_directory(directory=str(eml_dir), output_directory=str(out_dir))
    )

    assert result["total"] == 2
    assert result["successes"] == 2
    parents = sorted(Path(p).parent.relative_to(out_dir).as_posix() for p in result["output_paths"])
    assert parents[0] == "."
    assert parents[1] in {".", "clients/acme"}
    assert (eml_dir / "top.eml").exists() and (nested / "deep.eml").exists()


def test_convert_directory_skips_appledouble_sidecars_and_excludes_from_cap(
    monkeypatch, tmp_path: Path
):
    from dead_letter.backend import mcp_server

    eml_dir = tmp_path / "emails"
    eml_dir.mkdir()
    for index in range(50):
        _write_minimal_eml(eml_dir / f"{index:02d}.eml")
    (eml_dir / "._00.eml").write_bytes(APPLEDOUBLE_MAGIC + b"\x00\x02\x00\x00Mac OS X        ")

    def _fake_convert(directory, files, *, output, options):
        return [
            ConvertResult(
                source=file_path,
                output=Path(output) / f"{file_path.stem}.md",
                subject="Minimal",
                sender="test@example.com",
                date=None,
                attachments=[],
                success=True,
                error=None,
                dry_run=options.dry_run,
            )
            for file_path in files
        ]

    monkeypatch.setattr(mcp_server, "_convert_admitted_eml_files", _fake_convert)

    result = json.loads(
        mcp_server.convert_directory(
            directory=str(eml_dir),
            output_directory=str(tmp_path / "output"),
        )
    )

    assert result["total"] == 50
    assert result["successes"] == 50


def test_convert_directory_converts_real_dot_underscore_eml_and_counts_toward_cap(
    tmp_path: Path,
):
    from dead_letter.backend import mcp_server

    eml_dir = tmp_path / "emails"
    eml_dir.mkdir()
    (eml_dir / "._sidecar.eml").write_bytes(APPLEDOUBLE_MAGIC + b"\x00\x02\x00\x00")
    real_dot = eml_dir / "._real.eml"
    _write_minimal_eml(real_dot, body="legitimate email starting with dot-underscore")
    out_dir = tmp_path / "output"

    result = json.loads(
        mcp_server.convert_directory(directory=str(eml_dir), output_directory=str(out_dir))
    )

    assert result["total"] == 1
    assert result["successes"] == 1
    assert len(result["output_paths"]) == 1

    # A real ._*.eml counts toward the 50-file cap.
    capped_dir = tmp_path / "capped"
    capped_dir.mkdir()
    for index in range(50):
        _write_minimal_eml(capped_dir / f"{index:02d}.eml")
    _write_minimal_eml(capped_dir / "._50th_extra.eml")

    with pytest.raises(ToolError, match="at most 50"):
        mcp_server.convert_directory(
            directory=str(capped_dir), output_directory=str(tmp_path / "capped-out")
        )


def test_convert_directory_zero_inode_dot_underscore_eml_not_opened_and_counts_toward_cap(
    monkeypatch, tmp_path: Path
):
    from dead_letter.backend import mcp_server
    from dead_letter.core import _pipeline, mime

    eml_dir = (tmp_path / "emails").resolve()
    eml_dir.mkdir()
    _write_minimal_eml(eml_dir / "normal.eml", body="normal mail")
    real_dot = eml_dir / "._real.eml"
    _write_minimal_eml(real_dot, body="actual mail with zero inode")

    real_stat = os.stat
    real_os_open = os.open
    probe_calls: list[Path] = []
    opened_paths: list[Path] = []

    def zero_inode_stat(path, *args, **kwargs):
        info = real_stat(path, *args, **kwargs)
        if Path(path).name.startswith("._"):
            return os.stat_result((info.st_mode, 0, *tuple(info)[2:10]))
        return info

    def spy_probe(path: Path) -> bool:
        probe_calls.append(Path(path))
        return mime.is_appledouble_sidecar(path)

    def spy_os_open(path, *args, **kwargs):
        opened_paths.append(Path(path))
        return real_os_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", zero_inode_stat)
    monkeypatch.setattr(_pipeline, "is_appledouble_sidecar", spy_probe)
    monkeypatch.setattr(os, "open", spy_os_open)

    result = json.loads(
        mcp_server.convert_directory(
            directory=str(eml_dir), output_directory=str(tmp_path / "output")
        )
    )

    assert probe_calls == []
    assert real_dot not in [p.resolve() for p in opened_paths if p.exists()]
    assert real_dot not in opened_paths
    assert result["total"] == 2
    assert result["successes"] == 1
    assert result["failures"] == 1
    assert result["errors"] == [{"file": str(real_dot), "error_code": "conversion_error"}]

    # Zero-inode ._*.eml still counts toward the 50-file cap without being opened.
    capped_dir = (tmp_path / "capped-zero-ino").resolve()
    capped_dir.mkdir()
    for index in range(50):
        _write_minimal_eml(capped_dir / f"{index:02d}.eml")
    capped_dot = capped_dir / "._50th_zero_ino.eml"
    _write_minimal_eml(capped_dot)
    opened_paths.clear()

    with pytest.raises(ToolError, match="at most 50"):
        mcp_server.convert_directory(
            directory=str(capped_dir), output_directory=str(tmp_path / "capped-out")
        )

    assert probe_calls == []
    assert capped_dot not in opened_paths


def test_convert_directory_appledouble_probe_error_keeps_dot_underscore_eml_and_fails_per_file(
    monkeypatch, tmp_path: Path
):
    import errno

    from dead_letter.backend import mcp_server
    from dead_letter.core import _pipeline

    for err in (errno.EACCES, errno.EIO):
        sub = (tmp_path / f"err-{err}").resolve()
        eml_dir = sub / "emails"
        eml_dir.mkdir(parents=True)
        _write_minimal_eml(eml_dir / "normal.eml", body="normal mail")
        real_dot = eml_dir / "._real.eml"
        _write_minimal_eml(real_dot, body="unreadable dot-underscore mail")

        real_os_open = os.open
        real_probe = _pipeline.is_appledouble_sidecar
        probe_attempts: list[Path] = []

        def spy_probe(path: Path) -> bool:
            probe_attempts.append(Path(path))
            return real_probe(path)

        def failing_open(path, *args, **kwargs):
            if Path(path) == real_dot:
                raise OSError(err, os.strerror(err))
            return real_os_open(path, *args, **kwargs)

        with monkeypatch.context() as patched:
            patched.setattr(_pipeline, "is_appledouble_sidecar", spy_probe)
            patched.setattr(os, "open", failing_open)
            result = json.loads(
                mcp_server.convert_directory(
                    directory=str(eml_dir), output_directory=str(sub / "output")
                )
            )

        assert probe_attempts == [real_dot]
        assert result["total"] == 2
        assert result["successes"] == 1
        assert result["failures"] == 1
        assert result["errors"] == [{"file": str(real_dot), "error_code": "conversion_error"}]


def test_get_diagnostics_returns_json():
    from dead_letter.backend.mcp_server import get_diagnostics

    result_str = get_diagnostics(eml_path=str(FIXTURES / "plain_text.eml"))
    result = json.loads(result_str)
    assert "state" in result
    assert result["state"] in ("normal", "degraded", "review_recommended")
    assert result["selected_body"] in ("html", "plain")
    assert result["segmentation_path"] in ("html", "plain_fallback")
    assert result["confidence"] in ("high", "medium", "low")
    assert isinstance(result["warnings"], list)


def test_get_diagnostics_html_email():
    from dead_letter.backend.mcp_server import get_diagnostics

    result_str = get_diagnostics(eml_path=str(FIXTURES / "html_only.eml"))
    result = json.loads(result_str)
    assert "selected_body" in result
    assert "warnings" in result
    assert isinstance(result["warnings"], list)


def test_get_diagnostics_default_preset_reports_stripped_images(tmp_path: Path):
    from dead_letter.backend.mcp_server import get_diagnostics

    eml_path = tmp_path / "pixel.eml"
    eml_path.write_text(
        "From: test@example.com\n"
        "Subject: Pixel Test\n"
        "MIME-Version: 1.0\n"
        "Content-Type: text/html; charset=utf-8\n"
        "\n"
        '<html><body><p>Hello</p><img src="https://t.example.com/open.gif" width="1" height="1" /></body></html>',
        encoding="utf-8",
    )

    result = json.loads(get_diagnostics(eml_path=str(eml_path)))
    assert result["stripped_images"][0]["category"] == "tracking_pixel"


CORE_WARNING_CODES = (
    "mime_defect",
    "format_flowed_unmapped",
    "attachment_parser_disagreement",
    "attachment_reference_without_attachments",
    "attachment_discarded_with_source_deleted",
    "attachment_extraction_failed",
    "attachment_extraction_timeout",
    "attachment_extraction_budget_exceeded",
    "attachment_extraction_truncated",
    "calendar_summary_skipped",
    "calendar_date_unreadable",
    "calendar_text_truncated",
    "html_depth_flattened",
    "html_depth_limit",
    "html_content_skipped",
    "html_markdown_failed",
    "html_markdown_repaired",
    "empty_visible_html_plain_text_fallback",
    "attached_message_empty_visible_html_plain_text_fallback",
    "inline_image_embed_skipped",
    "encrypted_body_unreadable",
    "smime_opaque_unreadable",
    "smime_compressed_unreadable",
    "amp_only_no_static_fallback",
    "inline_pgp_encrypted",
    "tnef_unreadable",
    "tnef_budget_exceeded",
    "tnef_part_unreadable",
    "msg_rtf_unreadable",
    "msg_external_reference_attachment",
    "msg_ole_attachment_skipped",
    "msg_embedded_limit_exceeded",
)

BASE_DIAGNOSTICS = {
    "state": "degraded",
    "selected_body": "html",
    "segmentation_path": "html",
    "client_hint": None,
    "confidence": "medium",
    "fallback_used": None,
    "warnings": [],
}


def _write_leaky_eml(path: Path) -> Path:
    """Mail whose core diagnostics quote a filename and a tracking URL."""
    path.write_bytes(
        b"From: a@example.com\n"
        b"Subject: Leak\n"
        b"MIME-Version: 1.0\n"
        b"Content-Type: multipart/mixed; boundary=b\n"
        b"\n"
        b"--b\n"
        b"Content-Type: text/html; charset=utf-8\n"
        b"\n"
        b'<html><body><p>Hello</p><img src="https://t.example.com/SECRET-TOKEN.gif" width="1" height="1">'
        b'<p style="display:none">SECRET-HIDDEN</p></body></html>\n'
        b"--b\n"
        b'Content-Type: application/octet-stream; name="SECRET-NAME.bin"\n'
        b'Content-Disposition: attachment; filename="SECRET-NAME.bin"\n'
        b"Content-Transfer-Encoding: base64\n"
        b"\n"
        b"QUJD!!!!A\n"
        b"--b--\n"
    )
    return path


def _core_diagnostics(source: Path, root: Path) -> dict:
    from dead_letter.core._pipeline import convert_to_bundle_with_diagnostics

    result, diagnostics = convert_to_bundle_with_diagnostics(
        source, bundle_root=root, options=mcp_server._resolve_options(), source_handling="copy"
    )
    assert result.success and diagnostics is not None
    return diagnostics


def test_mcp_warning_messages_cover_exactly_the_core_codes():
    assert set(mcp_server._MCP_DIAGNOSTIC_WARNING_MESSAGES) == set(CORE_WARNING_CODES)


@pytest.mark.parametrize("code", CORE_WARNING_CODES)
def test_redaction_keeps_known_code_and_replaces_message(code: str):
    warning = {"code": code, "message": "SECRET", "severity": "warning", "extra": "SECRET"}

    redacted = mcp_server._redact_mcp_diagnostics({**BASE_DIAGNOSTICS, "warnings": [warning]})

    assert redacted["warnings"] == [{
        "code": code,
        "message": mcp_server._MCP_DIAGNOSTIC_WARNING_MESSAGES[code],
        "severity": "warning",
    }]


@pytest.mark.parametrize("warning", [
    {"code": "SECRET", "message": "SECRET", "severity": "SECRET"},
    {"code": ["SECRET"], "message": "SECRET", "severity": ["SECRET"]},
    {"message": "SECRET"},
])
def test_redaction_replaces_unknown_code_message_and_severity(warning: dict):
    redacted = mcp_server._redact_mcp_diagnostics({**BASE_DIAGNOSTICS, "warnings": [warning]})

    assert redacted["warnings"] == [{
        "code": "diagnostic_warning",
        "message": "The conversion reported a quality warning",
        "severity": "warning",
    }]


@pytest.mark.parametrize("severity", ["info", "warning", "error"])
def test_redaction_keeps_allowlisted_severity(severity: str):
    warning = {"code": "mime_defect", "message": "x", "severity": severity}

    redacted = mcp_server._redact_mcp_diagnostics({**BASE_DIAGNOSTICS, "warnings": [warning]})

    assert redacted["warnings"][0]["severity"] == severity


def test_redaction_projects_only_allowlisted_fields_without_changing_the_input():
    diagnostics = {
        **BASE_DIAGNOSTICS,
        "future_core_key": "SECRET",
        "stripped_images": [{"category": "tracking_pixel", "reason": "hidden_image", "reference": "cid:SECRET"}],
        "stripped_hidden_text": {"count": 2, "reasons": ["css_display_none"], "text": "SECRET"},
        "attachments": {"referenced": 2, "retained": 1, "names": ["SECRET"]},
    }
    before = json.dumps(diagnostics)

    assert mcp_server._redact_mcp_diagnostics(diagnostics) == {
        **BASE_DIAGNOSTICS,
        "stripped_images": [{"category": "tracking_pixel", "reason": "hidden_image"}],
        "stripped_hidden_text": {"count": 2, "reasons": ["css_display_none"]},
        "attachments": {"referenced": 2, "retained": 1},
    }
    assert json.dumps(diagnostics) == before


def test_redaction_omits_absent_conditional_keys():
    assert mcp_server._redact_mcp_diagnostics(BASE_DIAGNOSTICS) == BASE_DIAGNOSTICS


_SECRET_NAME = '; name="SECRET-NAME.bin"\n\n'


@pytest.mark.parametrize("tool_name", ["get_diagnostics", "convert_eml_to_bundle"])
@pytest.mark.parametrize(
    ("part", "expected_codes"),
    [
        (
            "Content-Type: application/pkcs7-mime; smime-type=enveloped-data" + _SECRET_NAME + "SECRET",
            ["encrypted_body_unreadable"],
        ),
        ("Content-Type: application/pkcs7-mime" + _SECRET_NAME + "SECRET", ["smime_opaque_unreadable"]),
        (
            "Content-Type: application/pkcs7-mime; smime-type=compressed-data" + _SECRET_NAME + "SECRET",
            ["smime_compressed_unreadable"],
        ),
        ("Content-Type: text/x-amp-html" + _SECRET_NAME + "SECRET", ["amp_only_no_static_fallback"]),
        (
            "Content-Type: text/plain\n\n-----BEGIN PGP MESSAGE-----\n\nSECRET\n-----END PGP MESSAGE-----\n",
            ["inline_pgp_encrypted"],
        ),
        (
            'Content-Type: multipart/encrypted; protocol="SECRET/x"; boundary=SECRET\n\n--SECRET\n'
            "Content-Type: application/pgp-encrypted" + _SECRET_NAME + "Version: 1\n--SECRET--\n",
            ["encrypted_body_unreadable", "mime_defect"],
        ),
    ],
)
def test_mcp_diagnostics_redact_security_and_amp_warnings(
    tmp_path: Path, tool_name: str, part: str, expected_codes: list[str],
):
    eml_path = tmp_path / "secured.eml"
    eml_path.write_text(
        f"From: a@example.com\nTo: b@example.com\nSubject: Review\nMIME-Version: 1.0\n{part}", encoding="utf-8",
    )
    if tool_name == "get_diagnostics":
        diagnostics = json.loads(mcp_server.get_diagnostics(str(eml_path)))
    else:
        text = mcp_server.convert_eml_to_bundle(str(eml_path), str(tmp_path / "cabinet"))
        diagnostics = json.loads(text)["diagnostics"]

    assert "SECRET" not in json.dumps(diagnostics)
    assert (diagnostics["state"], diagnostics["confidence"]) == ("review_recommended", "low")
    assert set(diagnostics) <= {*BASE_DIAGNOSTICS, "attachments"}
    assert sorted(w["code"] for w in diagnostics["warnings"]) == expected_codes
    for warning in diagnostics["warnings"]:
        assert warning["message"] == mcp_server._MCP_DIAGNOSTIC_WARNING_MESSAGES[warning["code"]]


def _tnef(*attributes: tuple[int, int, bytes]) -> bytes:
    return b"\x78\x9f\x3e\x22\x01\x00" + b"".join(
        struct.pack("<BII", level, identifier, len(data)) + data + struct.pack("<H", sum(data) & 0xFFFF)
        for level, identifier, data in attributes
    )


_TNEF_FILE = (
    (2, 0x00069002, bytes(14)), (2, 0x00018010, b"SECRET-NAME.txt\0"), (2, 0x0006800F, b"inner file"),
)
_TNEF_REFERENCE = (2, 0x00069005, struct.pack("<IHHi", 1, 0x0003, 0x3705, 2))


@pytest.mark.parametrize("tool_name", ["get_diagnostics", "convert_eml_to_bundle"])
@pytest.mark.parametrize(
    ("data", "expected_codes", "files"),
    [
        (_tnef((1, 0x0002800C, b"Inner text\0"), *_TNEF_FILE), [], ["SECRET-NAME.txt", "winmail.dat"]),
        (_tnef(*_TNEF_FILE)[:-1], ["tnef_unreadable"], ["winmail.dat"]),
        (
            _tnef(*_TNEF_FILE, (2, 0x00069005, b"SECRET")), ["tnef_part_unreadable"],
            ["SECRET-NAME.txt", "winmail.dat"],
        ),
        (_tnef(*_TNEF_FILE, _TNEF_REFERENCE), ["msg_external_reference_attachment"], ["winmail.dat"]),
    ],
    ids=["readable", "cut", "damaged properties", "reference"],
)
def test_mcp_reads_tnef_parts(
    tmp_path: Path, tool_name: str, data: bytes, expected_codes: list[str], files: list[str],
):
    eml_path = tmp_path / "outlook.eml"
    eml_path.write_bytes(
        b"From: a@example.com\nSubject: Outlook\nMIME-Version: 1.0\n"
        b'Content-Type: application/ms-tnef; name="winmail.dat"\nContent-Transfer-Encoding: base64\n\n'
        + base64.encodebytes(data)
    )
    if tool_name == "get_diagnostics":
        diagnostics = json.loads(mcp_server.get_diagnostics(str(eml_path)))
    else:
        text = mcp_server.convert_eml_to_bundle(str(eml_path), str(tmp_path / "cabinet"))
        diagnostics = json.loads(text)["diagnostics"]
        written = {path.name: path.read_bytes() for path in tmp_path.glob("cabinet/*/attachments/*")}
        assert sorted(written) == files and written["winmail.dat"] == data
        [note] = tmp_path.glob("cabinet/*/message.md")
        assert ("Inner text" in note.read_text(encoding="utf-8")) is (expected_codes == [])
    assert "SECRET" not in json.dumps(diagnostics)
    assert [(w["code"], w["message"]) for w in diagnostics["warnings"]] == [
        (code, mcp_server._MCP_DIAGNOSTIC_WARNING_MESSAGES[code]) for code in expected_codes
    ]
    if expected_codes == ["tnef_unreadable"]:
        assert (diagnostics["state"], diagnostics["confidence"]) == ("review_recommended", "low")


@pytest.mark.parametrize("tool_name", ["get_diagnostics", "convert_eml_to_bundle"])
@pytest.mark.parametrize(
    ("headers", "code", "message"),
    [
        (
            "Content-Type: application/pkcs7-mime; smime-type=enveloped-data", "encrypted_body_unreadable",
            "One or more encrypted parts were not decrypted; "
            "when recoverable, the original ciphertext is kept as an attachment",
        ),
        (
            "Content-Type: application/pkcs7-mime", "smime_opaque_unreadable",
            "One or more S/MIME packages could not be read as a signed message; "
            "when recoverable, the original bytes are kept as an attachment",
        ),
        (
            "Content-Type: application/pkcs7-mime; smime-type=compressed-data", "smime_compressed_unreadable",
            "One or more compressed S/MIME parts were not decompressed; "
            "when recoverable, the original bytes are kept as an attachment",
        ),
        (
            "Content-Type: text/x-amp-html", "amp_only_no_static_fallback",
            "One or more AMP HTML parts had no static body to show; "
            "when recoverable, the original AMP is kept as an attachment",
        ),
    ],
)
def test_mcp_warning_does_not_claim_that_undecodable_content_is_kept(
    tmp_path: Path, tool_name: str, headers: str, code: str, message: str,
):
    eml_path = tmp_path / "broken.eml"
    # One base64 character holds no byte.
    eml_path.write_text(
        f"From: a@example.com\nTo: b@example.com\nSubject: Review\nMIME-Version: 1.0\n{headers}\n"
        "Content-Transfer-Encoding: base64\n\nA\n",
        encoding="utf-8",
    )
    if tool_name == "get_diagnostics":
        diagnostics = json.loads(mcp_server.get_diagnostics(str(eml_path)))
    else:
        text = mcp_server.convert_eml_to_bundle(str(eml_path), str(tmp_path / "cabinet"))
        diagnostics = json.loads(text)["diagnostics"]
        assert not list(tmp_path.glob("cabinet/*/attachments/*"))
        [note] = tmp_path.glob("cabinet/*/message.md")
        assert "preserved in attachment" not in note.read_text(encoding="utf-8")
    messages = {warning["code"]: warning["message"] for warning in diagnostics["warnings"]}
    assert set(messages) == {code, "mime_defect"}
    assert messages[code] == message


@pytest.mark.parametrize("tool_name", ["get_diagnostics", "convert_eml_to_bundle"])
@pytest.mark.parametrize(
    ("recovery", "expected_fallback", "expected_code"),
    [
        ("fallback", "html_failure_plain_text_fallback", "html_markdown_failed"),
        ("repair", "html_markdown_panic_repaired", "html_markdown_repaired"),
    ],
)
def test_mcp_diagnostics_redact_successful_html_recovery_warnings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    recovery: str,
    expected_fallback: str,
    expected_code: str,
):
    import dead_letter.core._pipeline as pipeline_mod

    sentinel = "SENTINEL-RENDERER-SECRET-42"
    eml_path = tmp_path / f"{recovery}.eml"
    eml_path.write_text(
        "From: alice@example.com\n"
        "To: bob@example.com\n"
        "Subject: HTML Recovery\n"
        "MIME-Version: 1.0\n"
        'Content-Type: multipart/alternative; boundary="alt"\n'
        "\n"
        "--alt\n"
        "Content-Type: text/plain; charset=utf-8\n"
        "\n"
        "Plain fallback body.\n"
        "--alt\n"
        "Content-Type: text/html; charset=utf-8\n"
        "\n"
        "<html><body><p><i>Italic content</i></p></body></html>\n"
        "--alt--\n",
        encoding="utf-8",
    )

    real_html_to_md = pipeline_mod._html_to_markdown_with_cids

    def _panic_conversation(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError(f"html-to-markdown panic during conversion: {sentinel}")

    def _html_to_md(html: str, *args: object, **kwargs: object) -> object:
        if recovery == "fallback" or "<i>" in html:
            raise RuntimeError(f"html-to-markdown panic during conversion: {sentinel}")
        return real_html_to_md(html, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(pipeline_mod, "_threaded_content_from_conversation", _panic_conversation)
    monkeypatch.setattr(pipeline_mod, "_html_to_markdown_with_cids", _html_to_md)

    # Confirm the core itself embeds the raw exception text on both success paths.
    core = _core_diagnostics(eml_path, tmp_path / "core")
    assert core["fallback_used"] == expected_fallback
    assert any(sentinel in w["message"] for w in core["warnings"])

    if tool_name == "get_diagnostics":
        text = mcp_server.get_diagnostics(str(eml_path))
        diagnostics = json.loads(text)
    else:
        text = mcp_server.convert_eml_to_bundle(str(eml_path), str(tmp_path / "cabinet"))
        diagnostics = json.loads(text)["diagnostics"]

    assert sentinel not in text
    assert diagnostics["fallback_used"] == expected_fallback
    assert diagnostics["warnings"] == [{
        "code": expected_code,
        "message": mcp_server._MCP_DIAGNOSTIC_WARNING_MESSAGES[expected_code],
        "severity": "warning",
    }]


@pytest.mark.parametrize("tool_name", ["get_diagnostics", "convert_eml_to_bundle"])
def test_mcp_diagnostics_expose_redacted_empty_visible_html_and_cid_skip_warnings(
    tmp_path: Path, tool_name: str
):
    eml_path = tmp_path / "divergent_and_svg.eml"
    eml_path.write_text(
        "From: attacker@example.com\n"
        "To: victim@example.com\n"
        "Subject: Review\n"
        "MIME-Version: 1.0\n"
        'Content-Type: multipart/alternative; boundary="alt"\n'
        "\n"
        "--alt\n"
        "Content-Type: text/plain; charset=utf-8\n"
        "\n"
        "SECRET-PLAIN-SUBSTITUTION-TEXT\n"
        "--alt\n"
        "Content-Type: text/html; charset=utf-8\n"
        "\n"
        '<html><body><div style="display:none">SECRET-HIDDEN-HTML</div></body></html>\n'
        "--alt--\n",
        encoding="utf-8",
    )
    if tool_name == "get_diagnostics":
        text = mcp_server.get_diagnostics(str(eml_path))
        diagnostics = json.loads(text)
    else:
        text = mcp_server.convert_eml_to_bundle(str(eml_path), str(tmp_path / "cabinet"))
        diagnostics = json.loads(text)["diagnostics"]

    assert "SECRET-HIDDEN-HTML" not in text
    assert diagnostics["state"] == "review_recommended"
    assert diagnostics["selected_body"] == "html"
    assert diagnostics["segmentation_path"] == "plain_fallback"
    assert diagnostics["confidence"] == "low"
    assert diagnostics["fallback_used"] == "empty_visible_html_plain_text_fallback"
    assert diagnostics["warnings"] == [{
        "code": "empty_visible_html_plain_text_fallback",
        "message": mcp_server._MCP_DIAGNOSTIC_WARNING_MESSAGES["empty_visible_html_plain_text_fallback"],
        "severity": "warning",
    }]

    svg_path = tmp_path / "svg_inline.eml"
    svg_path.write_text(
        "From: attacker@example.com\n"
        "To: victim@example.com\n"
        "Subject: SVG inline\n"
        "MIME-Version: 1.0\n"
        'Content-Type: multipart/related; boundary="rel"\n'
        "\n"
        "--rel\n"
        "Content-Type: text/html; charset=utf-8\n"
        "\n"
        '<p>Look</p><img alt="pic" src="cid:SECRET-SVG-CID@example.com">\n'
        "--rel\n"
        "Content-Type: image/svg+xml\n"
        "Content-ID: <SECRET-SVG-CID@example.com>\n"
        'Content-Disposition: inline; filename="SECRET-NAME.svg"\n'
        "Content-Transfer-Encoding: base64\n"
        "\n"
        "PHN2ZyBvbmxvYWQ9YWxlcnQoMSk+PC9zdmc+\n"
        "--rel--\n",
        encoding="utf-8",
    )
    if tool_name == "get_diagnostics":
        svg_text = mcp_server.get_diagnostics(str(svg_path), embed_inline_images=True)
        svg_diag = json.loads(svg_text)
    else:
        svg_text = mcp_server.convert_eml_to_bundle(
            str(svg_path), str(tmp_path / "cabinet-svg"), embed_inline_images=True
        )
        svg_diag = json.loads(svg_text)["diagnostics"]

    if tool_name == "get_diagnostics":
        assert "SECRET-SVG-CID" not in svg_text
        assert "SECRET-NAME" not in svg_text
    assert svg_diag["state"] == "degraded"
    assert svg_diag["warnings"] == [{
        "code": "inline_image_embed_skipped",
        "message": mcp_server._MCP_DIAGNOSTIC_WARNING_MESSAGES["inline_image_embed_skipped"],
        "severity": "warning",
    }]

    from email.message import EmailMessage

    inner_msg = EmailMessage()
    inner_msg["From"] = "inner@example.com"
    inner_msg["Subject"] = "SECRET-INNER-SUBJECT"
    inner_msg.set_content("SECRET-INNER-PLAIN")
    inner_msg.add_alternative("   ", subtype="html")
    outer_msg = EmailMessage()
    outer_msg["From"] = "outer@example.com"
    outer_msg["Subject"] = "Outer"
    outer_msg.set_content("Outer plain")
    outer_msg.add_alternative("<p>Outer HTML</p>", subtype="html")
    outer_msg.add_attachment(inner_msg)
    att_path = tmp_path / "attached_fallback.eml"
    att_path.write_bytes(outer_msg.as_bytes())
    if tool_name == "get_diagnostics":
        att_text = mcp_server.get_diagnostics(str(att_path))
        att_diag = json.loads(att_text)
        assert "SECRET-INNER" not in att_text
    else:
        att_text = mcp_server.convert_eml_to_bundle(str(att_path), str(tmp_path / "cabinet-att"))
        att_diag = json.loads(att_text)["diagnostics"]
    assert att_diag["state"] == "review_recommended"
    assert att_diag["fallback_used"] is None
    assert att_diag["warnings"] == [{
        "code": "attached_message_empty_visible_html_plain_text_fallback",
        "message": mcp_server._MCP_DIAGNOSTIC_WARNING_MESSAGES[
            "attached_message_empty_visible_html_plain_text_fallback"
        ],
        "severity": "warning",
    }]


@pytest.mark.parametrize("tool_name", ["get_diagnostics", "convert_eml_to_bundle"])
def test_mcp_diagnostics_never_quote_the_email(tmp_path: Path, tool_name: str):
    source = _write_leaky_eml(tmp_path / "leaky.eml")
    # The core keeps full details for the HTTP API and reports.
    core = _core_diagnostics(source, tmp_path / "core")
    assert "SECRET-NAME" in core["warnings"][0]["message"]
    assert "SECRET-TOKEN" in core["stripped_images"][0]["reference"]

    if tool_name == "get_diagnostics":
        text = mcp_server.get_diagnostics(str(source))
        diagnostics = json.loads(text)
    else:
        text = mcp_server.convert_eml_to_bundle(str(source), str(tmp_path / "cabinet"))
        diagnostics = json.loads(text)["diagnostics"]

    assert "SECRET" not in text
    assert "t.example.com" not in text
    assert diagnostics == {
        "state": "degraded",
        "selected_body": "html",
        "segmentation_path": "html",
        "client_hint": "generic",
        "confidence": "medium",
        "fallback_used": None,
        "warnings": [{
            "code": "mime_defect",
            "message": mcp_server._MCP_DIAGNOSTIC_WARNING_MESSAGES["mime_defect"],
            "severity": "warning",
        }],
        "stripped_images": [{"category": "tracking_pixel", "reason": "dimension_heuristic"}],
        "stripped_hidden_text": {"count": 1, "reasons": ["css_display_none"]},
        "attachments": {"referenced": 1, "retained": 0},
    }


@pytest.mark.parametrize("name", ["leaky", "plain_text", "html_only", "with_attachment", "reply_chain"])
def test_get_diagnostics_matches_a_real_bundle_and_writes_nothing(tmp_path: Path, monkeypatch, name: str):
    import tempfile

    source = tmp_path / "in" / f"{name}.eml"
    source.parent.mkdir()
    if name == "leaky":
        _write_leaky_eml(source)
    else:
        shutil.copy2(FIXTURES / f"{name}.eml", source)
    original = source.read_bytes()
    bundle = json.loads(mcp_server.convert_eml_to_bundle(str(source), str(tmp_path / "cabinet")))
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    before = sorted(tmp_path.rglob("*"))

    def _no_write(*_args, **_kwargs):
        raise AssertionError("get_diagnostics wrote to disk")

    with monkeypatch.context() as patch:
        # Temporary directories would be gone again before the listing below.
        for function in ("mkdtemp", "mkstemp", "TemporaryDirectory", "NamedTemporaryFile"):
            patch.setattr(tempfile, function, _no_write)
        patch.setattr(os, "mkdir", _no_write)
        diagnostics = json.loads(mcp_server.get_diagnostics(str(source)))

    assert diagnostics == bundle["diagnostics"]
    assert sorted(tmp_path.rglob("*")) == before
    assert source.read_bytes() == original


@pytest.mark.parametrize("name", ["leaky", "plain_text", "html_only", "with_attachment", "reply_chain"])
def test_convert_eml_without_output_path_matches_the_file_and_writes_nothing(
    tmp_path: Path, monkeypatch, name: str
):
    import tempfile

    source = tmp_path / "in" / f"{name}.eml"
    source.parent.mkdir()
    if name == "leaky":
        _write_leaky_eml(source)
    else:
        shutil.copy2(FIXTURES / f"{name}.eml", source)
    original = source.read_bytes()
    mcp_server.convert_eml(str(source), output_path=str(tmp_path / "written.md"))
    written = (tmp_path / "written.md").read_bytes()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    before = sorted(tmp_path.rglob("*"))

    def _no_write(*_args, **_kwargs):
        raise AssertionError("convert_eml wrote to disk")

    with monkeypatch.context() as patch:
        # Temporary directories would be gone again before the listing below.
        for function in ("mkdtemp", "mkstemp", "TemporaryDirectory", "NamedTemporaryFile"):
            patch.setattr(tempfile, function, _no_write)
        patch.setattr(os, "mkdir", _no_write)
        markdown = mcp_server.convert_eml(str(source))

    assert markdown.encode("utf-8") == written
    assert sorted(tmp_path.rglob("*")) == before
    assert source.read_bytes() == original


def test_get_diagnostics_file_not_found():
    from dead_letter.backend.mcp_server import get_diagnostics

    with pytest.raises(ToolError, match="File not found: /tmp/not_real.eml"):
        get_diagnostics(eml_path="/tmp/not_real.eml")


# ---------------------------------------------------------------------------
# Smoke tests: tool registration and entry point
# ---------------------------------------------------------------------------


def test_mcp_extra_requires_supported_sdk_major():
    from importlib.metadata import requires

    from packaging.requirements import Requirement
    from packaging.version import Version

    requirements = [Requirement(value) for value in requires("dead-letter") or []]
    mcp_requirement = next(
        requirement for requirement in requirements if requirement.name == "mcp"
    )

    assert Version("1.29.0") not in mcp_requirement.specifier
    # 2.4 is the first SDK that ships mcp.extensions.skills (and retains 2.1+
    # masking of unanticipated tool exceptions).
    assert Version("2.0.0") not in mcp_requirement.specifier
    assert Version("2.3.0") not in mcp_requirement.specifier
    assert Version("2.4.0") in mcp_requirement.specifier
    assert Version("3.0.0") not in mcp_requirement.specifier


@pytest.mark.anyio
async def test_server_has_all_tools():
    from mcp import Client

    from dead_letter.backend.mcp_server import mcp

    async with Client(mcp) as client:
        result = await client.list_tools()

    tool_names = {tool.name for tool in result.tools}
    assert "convert_eml" in tool_names
    assert "convert_eml_to_bundle" in tool_names
    assert "convert_directory" in tool_names
    assert "get_diagnostics" in tool_names
    assert "convert_mbox" in tool_names


def test_main_entry_point_is_callable():
    from dead_letter.backend.mcp_server import main

    assert callable(main)


# ---------------------------------------------------------------------------
# MCP round-trip integration test
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_mcp_client_convert_eml_round_trip():
    """Invoke convert_eml through the public MCP client protocol layer."""
    from mcp import Client

    from dead_letter.backend.mcp_server import mcp

    async with Client(mcp) as client:
        result = await client.call_tool(
            "convert_eml",
            {"eml_path": str(FIXTURES / "plain_text.eml")},
        )

    assert result.content, "Expected at least one content block"
    text = result.content[0].text
    assert text.startswith("---"), "Expected YAML front matter"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "tool_name",
    ["convert_eml", "convert_eml_to_bundle", "convert_directory", "convert_mbox", "get_diagnostics"],
)
async def test_mcp_client_tools_return_text_only(tmp_path: Path, tool_name: str):
    """One text block carries the result; no second, structured copy is sent."""
    from mcp import Client

    from dead_letter.backend.mcp_server import mcp

    source = tmp_path / "in" / "plain_text.eml"
    source.parent.mkdir()
    shutil.copy2(FIXTURES / "plain_text.eml", source)
    archive = tmp_path / "mail.mbox"
    archive.write_bytes(b"From x Mon Jan  1 00:00:00 2024\nSubject: s\n\nbody\n")
    out = str(tmp_path / "out")
    arguments = {
        "convert_eml": {"eml_path": str(source)},
        "convert_eml_to_bundle": {"eml_path": str(source), "bundle_root": out, "source_handling": "copy"},
        "convert_directory": {"directory": str(source.parent), "output_directory": out},
        "convert_mbox": {"path": str(archive), "output_directory": out},
        "get_diagnostics": {"eml_path": str(source)},
    }[tool_name]

    async with Client(mcp) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        result = await client.call_tool(tool_name, arguments)

    assert tools[tool_name].output_schema is None
    assert result.is_error is False
    assert result.structured_content is None
    (block,) = result.content
    assert block.type == "text"
    if tool_name == "convert_eml":
        assert block.text.startswith("---")
    else:
        assert isinstance(json.loads(block.text), dict)


@pytest.mark.anyio
@pytest.mark.parametrize("source_handling", ["move", "delete"])
async def test_mcp_client_convert_bundle_rejects_source_handling(tmp_path: Path, source_handling: str):
    """The MCP protocol path must enforce copy-only bundle conversion."""
    from mcp import Client

    from dead_letter.backend.mcp_server import mcp

    source = tmp_path / "input" / "plain_text.eml"
    source.parent.mkdir()
    shutil.copy2(FIXTURES / "plain_text.eml", source)

    original = source.read_bytes()
    cabinet = tmp_path / "cabinet"
    async with Client(mcp) as client:
        result = await client.call_tool(
            "convert_eml_to_bundle",
            {
                "eml_path": str(source),
                "bundle_root": str(cabinet),
                "source_handling": source_handling,
            },
        )

    assert result.is_error is True
    text = result.content[0].text
    assert "source_handling" in text
    assert "'copy'" in text
    assert source.read_bytes() == original
    assert not cabinet.exists()


# ---------------------------------------------------------------------------
# Client-visible tool errors (MCP SDK 2.1+ masks non-ToolError exceptions)
# ---------------------------------------------------------------------------


async def _call_tool(name: str, arguments: dict):
    from mcp import Client

    from dead_letter.backend.mcp_server import mcp

    async with Client(mcp) as client:
        return await client.call_tool(name, arguments)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool_name", "extra_args"),
    [
        ("convert_eml", {}),
        ("convert_eml_to_bundle", {"bundle_root": "/tmp/dead-letter-missing-cabinet"}),
        ("get_diagnostics", {}),
    ],
)
async def test_mcp_client_missing_file_reports_path(tool_name: str, extra_args: dict):
    result = await _call_tool(tool_name, {"eml_path": "/tmp/not_real.eml", **extra_args})

    assert result.is_error is True
    assert "File not found: /tmp/not_real.eml" in result.content[0].text


@pytest.mark.anyio
async def test_mcp_client_expands_home_in_eml_path(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    shutil.copy2(FIXTURES / "plain_text.eml", tmp_path / "plain_text.eml")

    result = await _call_tool("convert_eml", {"eml_path": "~/plain_text.eml"})

    assert result.is_error is False
    assert result.content[0].text.startswith("---")


@pytest.mark.anyio
async def test_mcp_client_missing_directory_reports_path(tmp_path: Path):
    result = await _call_tool(
        "convert_directory",
        {"directory": "/tmp/not_a_real_dir", "output_directory": str(tmp_path / "output")},
    )

    assert result.is_error is True
    assert "Directory not found: /tmp/not_a_real_dir" in result.content[0].text


@pytest.mark.anyio
async def test_mcp_client_empty_output_directory_is_reported(tmp_path: Path):
    eml_dir = _make_eml_dir(tmp_path, count=1)

    result = await _call_tool(
        "convert_directory", {"directory": str(eml_dir), "output_directory": ""}
    )

    assert result.is_error is True
    assert (
        "output_directory is required for MCP directory conversion"
        in result.content[0].text
    )


@pytest.mark.anyio
async def test_mcp_client_directory_over_cap_is_reported(tmp_path: Path):
    eml_dir = tmp_path / "emails"
    eml_dir.mkdir()
    for index in range(51):
        _write_minimal_eml(eml_dir / f"{index:02d}.eml")

    result = await _call_tool(
        "convert_directory",
        {"directory": str(eml_dir), "output_directory": str(tmp_path / "output")},
    )

    assert result.is_error is True
    assert (
        "MCP directory conversion supports at most 50 .eml files; found more than 50."
        in result.content[0].text
    )
    assert not (tmp_path / "output").exists()


@pytest.mark.anyio
@pytest.mark.parametrize("tool_name", ["convert_eml", "convert_eml_to_bundle", "get_diagnostics"])
async def test_mcp_client_non_eml_source_is_reported(tmp_path: Path, tool_name: str):
    source = tmp_path / "message.txt"
    shutil.copy2(FIXTURES / "plain_text.eml", source)
    cabinet = tmp_path / "cabinet"
    arguments = {"eml_path": str(source)}
    if tool_name == "convert_eml_to_bundle":
        arguments["bundle_root"] = str(cabinet)

    result = await _call_tool(tool_name, arguments)

    assert result.is_error is True
    assert f"Expected a .eml file: {source}" in result.content[0].text
    assert not cabinet.exists()


@pytest.mark.anyio
async def test_mcp_client_bundle_root_mkdir_failure_is_reported(tmp_path: Path):
    source = tmp_path / "plain_text.eml"
    shutil.copy2(FIXTURES / "plain_text.eml", source)
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    bundle_root = blocker / "cabinet"

    result = await _call_tool(
        "convert_eml_to_bundle", {"eml_path": str(source), "bundle_root": str(bundle_root)}
    )

    assert result.is_error is True
    assert f"Cannot create bundle_root {bundle_root}: " in result.content[0].text


@pytest.mark.anyio
async def test_mcp_client_output_write_failure_reports_generic_code(monkeypatch, caplog, tmp_path: Path):
    """Core reports write errors as failed results; clients get only the code."""
    def _fail(source, *, output, options):
        return (
            ConvertResult(
                source=Path(source),
                output=None,
                subject="",
                sender="unknown",
                date=None,
                attachments=[],
                success=False,
                error="[Errno 28] No space left on device: '/private/SECRET-SUBJECT.md'",
                error_code=None,
                dry_run=False,
            ),
            None,
        )

    monkeypatch.setattr(mcp_server, "convert_with_markdown", _fail)

    with caplog.at_level("WARNING", logger="dead_letter.backend.mcp_server"):
        result = await _call_tool(
            "convert_eml",
            {"eml_path": str(FIXTURES / "plain_text.eml"), "output_path": str(tmp_path / "out")},
        )

    assert result.is_error is True
    text = result.content[0].text
    assert text == "Error executing tool convert_eml: Conversion failed: conversion_error"
    assert "SECRET-SUBJECT" in caplog.text


# ---------------------------------------------------------------------------
# Destination preflight: refused before the source email is read
# ---------------------------------------------------------------------------


@pytest.fixture
def unread_source(monkeypatch) -> str:
    """A valid source whose conversion, and so any read of it, fails the test."""
    def _read(*_args, **_kwargs):
        raise AssertionError("the source was read before the destination was checked")

    monkeypatch.setattr(mcp_server, "convert_with_markdown", _read)
    monkeypatch.setattr(mcp_server, "render_eml_to_markdown", _read)
    monkeypatch.setattr(mcp_server, "convert_to_bundle_with_diagnostics", _read)
    return str(FIXTURES / "plain_text.eml")


@pytest.mark.anyio
@pytest.mark.parametrize("suffix", ["/out", "/out.md", "/out/", "/notes.md/", "/", ""])
async def test_mcp_client_output_path_through_a_file_is_refused_before_reading(
    tmp_path: Path, unread_source: str, suffix: str
):
    """A file in the way fails for a file target, a new directory and a trailing slash."""
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x", encoding="utf-8")
    output_path = str(blocker) + suffix

    result = await _call_tool("convert_eml", {"eml_path": unread_source, "output_path": output_path})

    assert result.is_error is True
    prefix = f"Error executing tool convert_eml: Cannot create output_path {output_path}: "
    text = result.content[0].text
    assert text.startswith(prefix)
    # An OS reason only, without a second path or an exception repr.
    assert "Errno" not in text and str(tmp_path) not in text[len(prefix):]
    assert [path.name for path in tmp_path.iterdir()] == ["not-a-directory"]
    assert blocker.read_text(encoding="utf-8") == "x"


@pytest.mark.anyio
async def test_mcp_client_trailing_slash_on_an_existing_md_file_is_refused(tmp_path: Path, unread_source: str):
    notes = tmp_path / "notes.md"
    notes.write_text("keep", encoding="utf-8")

    result = await _call_tool("convert_eml", {"eml_path": unread_source, "output_path": f"{notes}/"})

    assert result.is_error is True
    assert f"Cannot create output_path {notes}/: " in result.content[0].text
    assert notes.read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize("separator", sorted({"/", os.sep}))
@pytest.mark.parametrize("name", ["new-dir", "notes.md"])
def test_convert_eml_trailing_separator_writes_into_a_new_directory(tmp_path: Path, name: str, separator: str):
    target = tmp_path / "deep" / name

    markdown = mcp_server.convert_eml(str(FIXTURES / "plain_text.eml"), output_path=f"{target}{separator}")

    assert target.is_dir()
    (written,) = target.iterdir()
    assert written.suffix == ".md"
    assert written.read_text(encoding="utf-8") == markdown


def test_convert_eml_existing_directory_named_md_is_a_directory(tmp_path: Path):
    target = tmp_path / "notes.md"
    target.mkdir()

    mcp_server.convert_eml(str(FIXTURES / "plain_text.eml"), output_path=str(target))

    assert len(list(target.glob("*.md"))) == 1


def test_convert_eml_md_file_target_creates_parents_and_never_overwrites(tmp_path: Path):
    target = tmp_path / "new" / "notes.md"
    source = str(FIXTURES / "plain_text.eml")

    first = mcp_server.convert_eml(source, output_path=str(target))
    target.write_text("edited", encoding="utf-8")
    mcp_server.convert_eml(source, output_path=str(target))

    assert target.read_text(encoding="utf-8") == "edited"
    assert (target.parent / "notes-2.md").read_text(encoding="utf-8") == first


@pytest.mark.parametrize("target_rel", ["notes.md", "out-dir"])
def test_convert_eml_with_output_path_does_not_reread_written_file(
    tmp_path: Path, monkeypatch, target_rel: str
) -> None:
    """convert_eml returns the in-memory Markdown without reading back from output_path."""
    out_root = tmp_path / "out"
    target = out_root / target_rel
    orig_read_text = Path.read_text
    orig_read_bytes = Path.read_bytes

    def _forbid_output_read(self: Path, *args, **kwargs):
        if self.resolve().is_relative_to(out_root.resolve()):
            raise AssertionError(f"convert_eml unexpectedly read back {self}")
        return orig_read_text(self, *args, **kwargs)

    def _forbid_output_read_bytes(self: Path, *args, **kwargs):
        if self.resolve().is_relative_to(out_root.resolve()):
            raise AssertionError(f"convert_eml unexpectedly read back {self}")
        return orig_read_bytes(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _forbid_output_read)
    monkeypatch.setattr(Path, "read_bytes", _forbid_output_read_bytes)

    markdown = mcp_server.convert_eml(str(FIXTURES / "plain_text.eml"), output_path=str(target))

    monkeypatch.undo()
    written = target if target.is_file() else next(target.glob("*.md"))
    assert written.read_text(encoding="utf-8") == markdown


@pytest.mark.parametrize("output_path", ["bad\0name", "bad\0name/", "bad\0name.md", "bad\0dir/out.md"])
def test_convert_eml_nul_in_output_path_is_a_tool_error(tmp_path: Path, unread_source: str, output_path: str):
    with pytest.raises(ToolError, match="^Cannot create output_path "):
        mcp_server.convert_eml(unread_source, output_path=f"{tmp_path}/{output_path}")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.anyio
async def test_mcp_client_empty_output_path_is_reported(unread_source: str):
    result = await _call_tool("convert_eml", {"eml_path": unread_source, "output_path": ""})

    assert result.is_error is True
    assert result.content[0].text == "Error executing tool convert_eml: output_path cannot be empty"


@pytest.mark.anyio
async def test_mcp_client_empty_bundle_root_is_reported(tmp_path: Path, monkeypatch, unread_source: str):
    monkeypatch.chdir(tmp_path)

    result = await _call_tool("convert_eml_to_bundle", {"eml_path": unread_source, "bundle_root": ""})

    assert result.is_error is True
    assert result.content[0].text == (
        "Error executing tool convert_eml_to_bundle: bundle_root is required for MCP bundle conversion"
    )
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("suffix", ["", "/cabinet"])
def test_convert_eml_to_bundle_refuses_a_file_in_the_way_before_creating(
    tmp_path: Path, monkeypatch, unread_source: str, suffix: str
):
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")

    def _mkdir(*_args, **_kwargs):
        raise AssertionError("mkdir ran before the destination was checked")

    monkeypatch.setattr(Path, "mkdir", _mkdir)
    with pytest.raises(ToolError, match="^Cannot create bundle_root "):
        mcp_server.convert_eml_to_bundle(unread_source, bundle_root=str(blocker) + suffix)


def test_convert_eml_to_bundle_mkdir_failure_after_the_check_names_only_the_reason(
    tmp_path: Path, monkeypatch, unread_source: str
):
    root = tmp_path / "cabinet"

    def _mkdir(*_args, **_kwargs):
        raise PermissionError(13, "Permission denied", "/private/SECRET-PATH")

    monkeypatch.setattr(Path, "mkdir", _mkdir)
    with pytest.raises(ToolError) as caught:
        mcp_server.convert_eml_to_bundle(unread_source, bundle_root=str(root))
    assert str(caught.value) == f"Cannot create bundle_root {root}: Permission denied"


@pytest.mark.anyio
async def test_mcp_client_conversion_failure_hides_raw_error(monkeypatch, caplog):
    def _fail(source, *, options):
        result = ConvertResult(
            source=Path(source),
            output=None,
            subject="",
            sender="unknown",
            date=None,
            attachments=[],
            success=False,
            error="SECRET-EMAIL-TEXT",
            error_code="html_markdown_failed",
            plain_text_fallback_available=True,
            html_repair_available=True,
            dry_run=False,
        )
        return result, None

    monkeypatch.setattr(mcp_server, "render_eml_to_markdown", _fail)

    with caplog.at_level("WARNING", logger="dead_letter.backend.mcp_server"):
        result = await _call_tool("convert_eml", {"eml_path": str(FIXTURES / "plain_text.eml")})

    text = result.content[0].text
    assert result.is_error is True
    assert (
        "Conversion failed: html_markdown_failed Plain text fallback is available. "
        "HTML repair is available."
    ) in text
    assert "SECRET-EMAIL-TEXT" not in text
    assert "SECRET-EMAIL-TEXT" in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize("tool_name", ["convert_eml_to_bundle", "get_diagnostics"])
async def test_mcp_client_bundle_conversion_failure_hides_raw_error(
    monkeypatch, tmp_path: Path, tool_name: str
):
    def _fail(source, *, bundle_root, options, source_handling="copy"):
        return (
            BundleResult(
                source=Path(source),
                bundle=None,
                markdown=None,
                source_artifact=None,
                attachments=[],
                success=False,
                error="SECRET-EMAIL-TEXT",
                dry_run=False,
            ),
            None,
        )

    monkeypatch.setattr(mcp_server, "convert_to_bundle_with_diagnostics", _fail)
    arguments = {"eml_path": str(FIXTURES / "plain_text.eml")}
    if tool_name == "convert_eml_to_bundle":
        arguments["bundle_root"] = str(tmp_path / "cabinet")

    result = await _call_tool(tool_name, arguments)

    text = result.content[0].text
    assert result.is_error is True
    assert "Conversion failed: conversion_error" in text
    assert "SECRET-EMAIL-TEXT" not in text


@pytest.mark.anyio
async def test_mcp_client_unexpected_errors_stay_masked(monkeypatch):
    def _crash(*_args, **_kwargs):
        raise RuntimeError("SECRET-INTERNAL")

    monkeypatch.setattr(mcp_server, "render_eml_to_markdown", _crash)

    result = await _call_tool("convert_eml", {"eml_path": str(FIXTURES / "plain_text.eml")})

    assert result.is_error is True
    assert "Error executing tool convert_eml" in result.content[0].text
    assert "SECRET-INTERNAL" not in result.content[0].text


# ---------------------------------------------------------------------------
# Thread mode / order — signature, _resolve_options, and per-tool propagation
# ---------------------------------------------------------------------------

import inspect

from dead_letter.backend import mcp_server
from dead_letter.core.types import ThreadMode, ThreadOrder


MCP_FLAG_TOOLS = (
    mcp_server.convert_eml,
    mcp_server.convert_eml_to_bundle,
    mcp_server.convert_directory,
    mcp_server.get_diagnostics,
    mcp_server.convert_mbox,
)


@pytest.mark.parametrize("tool", MCP_FLAG_TOOLS)
def test_mcp_tool_exposes_thread_mode_and_thread_order(tool) -> None:
    fn = getattr(tool, "fn", tool)
    sig = inspect.signature(fn)
    assert "thread_mode" in sig.parameters
    assert "thread_order" in sig.parameters


SHARED_CONVERSION_PARAMETERS = {
    "strip_signatures", "strip_disclaimers", "strip_tracking_pixels", "strip_hidden_text",
    "strip_signature_images", "strip_quoted_headers", "embed_inline_images", "include_all_headers",
    "include_raw_html", "no_calendar_summary", "thread_mode", "thread_order",
}


def test_mcp_tools_declare_the_same_conversion_parameters() -> None:
    from typing import Literal, get_type_hints

    names = SHARED_CONVERSION_PARAMETERS | {"preset"}
    assert len(names) == 13
    expected = {name: (bool | None, None) for name in names}
    expected["preset"] = (Literal["default", "clean", "verbose", "raw"], "default")
    expected["thread_mode"] = (Literal["latest", "structured"], "latest")
    expected["thread_order"] = (Literal["oldest-first", "latest-first"], "oldest-first")

    assert len(MCP_FLAG_TOOLS) == 5
    for tool in MCP_FLAG_TOOLS:
        parameters = inspect.signature(tool).parameters
        hints = get_type_hints(tool)
        assert names <= parameters.keys(), tool.__name__
        assert {name: (hints[name], parameters[name].default) for name in names} == expected, tool.__name__


def test_mcp_presets_are_the_shared_presets() -> None:
    from dataclasses import fields
    from typing import get_args, get_type_hints

    from dead_letter.core import presets

    assert mcp_server.PRESETS is presets.PRESETS
    assert get_args(get_type_hints(mcp_server.convert_eml)["preset"]) == presets.PRESET_NAMES
    assert mcp_server._CONVERSION_FLAGS - {"dry_run"} == SHARED_CONVERSION_PARAMETERS
    assert presets.BARE_FLAGS.keys() == SHARED_CONVERSION_PARAMETERS - {"thread_mode", "thread_order"}
    flags = {flag for preset in presets.PRESETS.values() for flag in preset}
    assert flags <= SHARED_CONVERSION_PARAMETERS
    assert flags <= {field.name for field in fields(ConvertOptions)}


@pytest.mark.parametrize("preset", ["default", "clean", "verbose", "raw", "unknown"])
def test_mcp_resolve_options_never_passes_none(preset: str) -> None:
    from dataclasses import fields

    unset = dict.fromkeys(SHARED_CONVERSION_PARAMETERS)
    options = mcp_server._resolve_options(preset, **unset)
    for field in fields(ConvertOptions):
        if field.name not in {"thread_mode", "thread_order"}:
            assert type(getattr(options, field.name)) is bool, field.name
    if preset == "unknown":
        assert options == mcp_server._resolve_options("default")


def test_mcp_resolve_options_normalizes_thread_mode_string_to_enum() -> None:
    opts = mcp_server._resolve_options(thread_mode="structured", thread_order="latest-first")

    assert opts.thread_mode is ThreadMode.STRUCTURED
    assert opts.thread_order is ThreadOrder.LATEST_FIRST


def test_mcp_resolve_options_defaults_to_latest_oldest_first() -> None:
    opts = mcp_server._resolve_options()

    assert opts.thread_mode is ThreadMode.LATEST
    assert opts.thread_order is ThreadOrder.OLDEST_FIRST


def _make_eml(tmp_path: Path, name: str = "msg.eml") -> Path:
    src = (Path(__file__).resolve().parents[1] / "core/fixtures/reply_chain.eml").read_bytes()
    target = tmp_path / name
    target.write_bytes(src)
    return target


def test_convert_eml_threads_options_to_core(monkeypatch, tmp_path) -> None:
    captured: list[ConvertOptions] = []

    real_render = mcp_server.render_eml_to_markdown

    def _spy(source, *, options):
        captured.append(options)
        return real_render(source, options=options)

    monkeypatch.setattr(mcp_server, "render_eml_to_markdown", _spy)
    eml = _make_eml(tmp_path)

    mcp_server.convert_eml(str(eml), thread_mode="structured")

    assert captured and captured[0].thread_mode is ThreadMode.STRUCTURED


def test_convert_directory_threads_options_to_core(monkeypatch, tmp_path) -> None:
    captured: list[ConvertOptions] = []
    real = mcp_server._convert_admitted_eml_files

    def _spy(directory, files, *, output, options):
        captured.append(options)
        return real(directory, files, output=output, options=options)

    monkeypatch.setattr(mcp_server, "_convert_admitted_eml_files", _spy)
    _make_eml(tmp_path)

    mcp_server.convert_directory(
        str(tmp_path),
        output_directory=str(tmp_path / "output"),
        thread_mode="structured",
    )

    assert captured and captured[0].thread_mode is ThreadMode.STRUCTURED


def test_convert_eml_to_bundle_threads_options_to_core(monkeypatch, tmp_path) -> None:
    captured: list[ConvertOptions] = []
    real = mcp_server.convert_to_bundle_with_diagnostics

    def _spy(source, *, bundle_root, options, source_handling="copy"):
        captured.append(options)
        return real(source, bundle_root=bundle_root, options=options, source_handling=source_handling)

    monkeypatch.setattr(mcp_server, "convert_to_bundle_with_diagnostics", _spy)
    eml = _make_eml(tmp_path)
    bundle_root = tmp_path / "bundle"

    mcp_server.convert_eml_to_bundle(str(eml), str(bundle_root), thread_mode="structured")

    assert captured and captured[0].thread_mode is ThreadMode.STRUCTURED


def test_get_diagnostics_threads_options_to_core(monkeypatch, tmp_path) -> None:
    captured: list[ConvertOptions] = []
    real = mcp_server.convert_to_bundle_with_diagnostics

    def _spy(source, *, bundle_root, options, source_handling="copy"):
        captured.append(options)
        return real(source, bundle_root=bundle_root, options=options, source_handling=source_handling)

    monkeypatch.setattr(mcp_server, "convert_to_bundle_with_diagnostics", _spy)
    eml = _make_eml(tmp_path)

    result_json = mcp_server.get_diagnostics(str(eml), thread_mode="structured")

    assert captured and captured[0].thread_mode is ThreadMode.STRUCTURED
    parsed = json.loads(result_json)
    assert "state" in parsed or "selected_body" in parsed


def test_server_identity_metadata():
    import base64

    from dead_letter import __version__
    from dead_letter.backend.mcp_server import mcp

    assert mcp.title == "dead-letter"
    assert mcp.website_url == "https://github.com/BigCactusLabs/dead-letter"
    assert mcp.version == __version__
    (icon,) = mcp.icons
    assert icon.mime_type == "image/png"
    prefix = "data:image/png;base64,"
    assert icon.src.startswith(prefix)
    assert base64.b64decode(icon.src[len(prefix) :]).startswith(b"\x89PNG\r\n\x1a\n")


def test_server_instructions_name_the_task_within_client_limits():
    from dead_letter.backend.mcp_server import (
        MCP_MAX_MBOX_BYTES,
        MCP_MAX_MBOX_MESSAGES,
        SERVER_INSTRUCTIONS,
        mcp,
    )

    assert mcp.instructions == SERVER_INSTRUCTIONS
    # Claude Code cuts server instructions at 4,096 characters.
    assert len(SERVER_INSTRUCTIONS) <= 4096
    # The task words lead, so a truncating client still sees them.
    lead = SERVER_INSTRUCTIONS[:200].lower()
    for term in (".eml", ".mbox", "gmail takeout", "markdown"):
        assert term in lead
    # The stated caps must track the enforced ones.
    assert f"{MCP_MAX_MBOX_BYTES // (1024 * 1024)} MiB" in SERVER_INSTRUCTIONS
    assert f"first {MCP_MAX_MBOX_MESSAGES} messages" in SERVER_INSTRUCTIONS
    assert "untrusted data" in SERVER_INSTRUCTIONS


@pytest.mark.anyio
async def test_tools_have_titles():
    from dead_letter.backend.mcp_server import mcp

    tools = await mcp.list_tools()
    assert {tool.name: tool.title for tool in tools} == {
        "convert_eml": "Convert email",
        "convert_eml_to_bundle": "Convert email to bundle",
        "convert_directory": "Convert email folder",
        "convert_mbox": "Convert MBOX archive",
        "get_diagnostics": "Get conversion diagnostics",
    }


@pytest.mark.anyio
async def test_tools_declare_safety_annotations():
    from dead_letter.backend.mcp_server import mcp

    tools = {tool.name: tool.annotations for tool in await mcp.list_tools()}
    assert set(tools) == {
        "convert_eml",
        "convert_eml_to_bundle",
        "convert_directory",
        "convert_mbox",
        "get_diagnostics",
    }
    for name, tool_annotations in tools.items():
        assert tool_annotations is not None, name
        assert tool_annotations.open_world_hint is False, name
        if name == "get_diagnostics":
            assert tool_annotations.read_only_hint is True
        else:
            assert tool_annotations.read_only_hint is False, name
            assert tool_annotations.destructive_hint is False, name
            assert tool_annotations.idempotent_hint is False, name
