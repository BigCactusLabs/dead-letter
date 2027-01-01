"""Bounded MBOX ingestion over MCP (issue #145). Synthetic mail only."""

from __future__ import annotations

import asyncio
import concurrent.futures
import errno
import hashlib
import json
import os
import re
import sys
import threading
import types
from pathlib import Path

import anyio
import anyio.from_thread
import pytest
import yaml

from mcp.server.mcpserver.exceptions import ToolError

from dead_letter.backend import mcp_server
from dead_letter.backend.mcp_server import convert_mbox
from dead_letter.core.mbox import MboxCancelled

POSTMARK = b"From sender@example.test Thu Jun 11 00:38:38 2020\n"


def message(n: int) -> bytes:
    return (
        f"From: alice@example.test\nSubject: Synthetic {n}\n"
        f"Message-ID: <m{n}@example.test>\n\nBody number {n}\n\n"
    ).encode()


def write_mbox(path: Path, count: int, *, empty_at: int | None = None) -> bytes:
    parts = []
    for n in range(1, count + 1):
        parts.append(POSTMARK + (b"" if n == empty_at else message(n)))
    data = b"".join(parts)
    path.write_bytes(data)
    return data


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run(**kwargs) -> dict:
    return json.loads(convert_mbox(**kwargs))


def test_mixed_success_writes_markdown_and_report_without_touching_source(tmp_path):
    source = tmp_path / "mail.mbox"
    write_mbox(source, 3, empty_at=2)
    before = digest(source)
    out = tmp_path / "out"

    result = run(path=str(source), output_directory=str(out))

    assert result["processed"] == 3
    assert result["converted"] == 2
    assert result["failed"] == 1
    assert result["skipped"] == 0
    assert result["truncated"] is False
    assert result["failures"] == [
        {"index": 2, "code": "mbox_empty_message",
         "message": "Stored message is empty or exceeds configured resource limits"},
    ]
    assert result["failures_omitted"] == 0
    assert "message" not in result
    assert result["output_directory"] == str(out.resolve())
    assert len(list(out.glob("0000000*.md"))) == 2
    # Never returns message content.
    assert "Body number" not in json.dumps(result)

    report_path = Path(result["report_path"])
    assert report_path == out.resolve() / ".dead-letter-report.json"
    report = json.loads(report_path.read_text())
    assert report["summary"] == {"total": 3, "written": 2, "skipped": 0, "errors": 1}
    assert report["job"]["status"] == "completed_with_errors"
    assert report["job"]["id"] == "mcp"
    assert report["mbox_options"]["unescape"] == "preserve"
    assert report["mbox_options"]["max_messages"] == mcp_server.MCP_MAX_MBOX_MESSAGES
    assert report["mbox_options"]["truncated"] is False
    assert [row["mbox"]["index"] for row in report["results"]] == [1, 2, 3]
    assert digest(source) == before


def test_bundles_write_one_directory_per_message(tmp_path):
    source = tmp_path / "mail.mbox"
    write_mbox(source, 2)
    out = tmp_path / "out"
    result = run(path=str(source), output_directory=str(out), bundles=True)
    assert result["converted"] == 2
    bundles = sorted(p for p in out.iterdir() if p.is_dir())
    assert len(bundles) == 2
    assert all((b / "message.md").is_file() and (b / "source.eml").is_file() for b in bundles)


def test_cap_stops_cleanly_and_marks_truncated(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_server, "MCP_MAX_MBOX_MESSAGES", 2)
    source = tmp_path / "mail.mbox"
    write_mbox(source, 5)
    out = tmp_path / "out"

    result = run(path=str(source), output_directory=str(out))

    assert result["processed"] == 2
    assert result["converted"] == 2
    assert result["truncated"] is True
    assert "CLI" in result["message"]
    # The third message was never converted.
    assert len(list(out.glob("*.md"))) == 2
    report = json.loads(Path(result["report_path"]).read_text())
    assert report["summary"]["total"] == 2
    assert report["mbox_options"]["truncated"] is True


def test_archive_exactly_at_cap_is_not_truncated(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_server, "MCP_MAX_MBOX_MESSAGES", 2)
    source = tmp_path / "mail.mbox"
    write_mbox(source, 2)
    result = run(path=str(source), output_directory=str(tmp_path / "out"))
    assert result["processed"] == 2
    assert result["truncated"] is False


def test_failure_list_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_server, "MCP_MAX_MBOX_FAILURES_RETURNED", 2)
    source = tmp_path / "mail.mbox"
    source.write_bytes(POSTMARK * 5 + POSTMARK + message(1))
    result = run(path=str(source), output_directory=str(tmp_path / "out"))
    assert result["failed"] == 5
    assert len(result["failures"]) == 2
    assert result["failures_omitted"] == 3
    assert result["converted"] == 1


def test_oversize_source_is_rejected_before_conversion(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_server, "MCP_MAX_MBOX_BYTES", 16)
    source = tmp_path / "mail.mbox"
    write_mbox(source, 1)
    out = tmp_path / "out"
    with pytest.raises(ToolError, match="archives up to .* Use the dead-letter CLI"):
        convert_mbox(path=str(source), output_directory=str(out))
    assert not out.exists()


@pytest.mark.parametrize("name", ["mail.zip", "mail.mbox.gz", "mail.tgz", "mail.eml", "mail"])
def test_non_mbox_suffix_is_rejected(tmp_path, name):
    source = tmp_path / name
    source.write_bytes(POSTMARK + message(1))
    out = tmp_path / "out"
    with pytest.raises(ToolError, match="only a flat .mbox file"):
        convert_mbox(path=str(source), output_directory=str(out))
    assert not out.exists()


def test_missing_path_uses_file_not_found_contract(tmp_path):
    with pytest.raises(ToolError, match="File not found: "):
        convert_mbox(path=str(tmp_path / "absent.mbox"), output_directory=str(tmp_path / "out"))


def test_mbox_directory_is_rejected(tmp_path):
    apple_mail = tmp_path / "Inbox.mbox"
    apple_mail.mkdir()
    with pytest.raises(ToolError, match="not a regular file"):
        convert_mbox(path=str(apple_mail), output_directory=str(tmp_path / "out"))


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0, reason="needs POSIX non-root permissions")
def test_unreadable_source_is_rejected(tmp_path):
    source = tmp_path / "mail.mbox"
    write_mbox(source, 1)
    source.chmod(0)
    try:
        with pytest.raises(ToolError, match="File not readable"):
            convert_mbox(path=str(source), output_directory=str(tmp_path / "out"))
    finally:
        source.chmod(0o600)
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("output_directory", ["", None])
def test_output_directory_is_required(tmp_path, output_directory):
    source = tmp_path / "mail.mbox"
    write_mbox(source, 1)
    with pytest.raises(ToolError, match="output_directory is required"):
        convert_mbox(path=str(source), output_directory=output_directory)


def test_output_directory_must_not_be_a_file(tmp_path):
    source = tmp_path / "mail.mbox"
    write_mbox(source, 1)
    target = tmp_path / "existing.txt"
    target.write_text("keep")
    # The rest of the message is the OS's reason text, which differs on Windows.
    with pytest.raises(ToolError, match=f"^{re.escape(f'Cannot create output_directory {target}: ')}"):
        convert_mbox(path=str(source), output_directory=str(target))
    assert target.read_text() == "keep"


def test_output_directory_ending_in_md_keeps_the_reviewed_message(tmp_path):
    source = tmp_path / "mail.mbox"
    write_mbox(source, 1)
    target = tmp_path / "notes.md"
    target.mkdir()
    with pytest.raises(ToolError) as caught:
        convert_mbox(path=str(source), output_directory=str(target))
    assert str(caught.value) == (
        "MBOX conversion failed: MBOX output must be a directory distinct from the source"
    )
    assert list(target.iterdir()) == []


def test_second_run_is_collision_safe_for_outputs_and_report(tmp_path):
    source = tmp_path / "mail.mbox"
    write_mbox(source, 2)
    out = tmp_path / "out"
    first = run(path=str(source), output_directory=str(out))
    first_report = Path(first["report_path"]).read_bytes()
    second = run(path=str(source), output_directory=str(out))

    assert second["converted"] == 2
    assert Path(second["report_path"]).name == ".dead-letter-report-2.json"
    assert Path(first["report_path"]).read_bytes() == first_report
    json.loads(Path(second["report_path"]).read_text())
    assert len(list(out.glob("0000000*.md"))) == 4


def test_dry_run_writes_nothing(tmp_path):
    source = tmp_path / "mail.mbox"
    write_mbox(source, 2)
    out = tmp_path / "out"
    result = run(path=str(source), output_directory=str(out), dry_run=True)
    assert result["processed"] == 2
    assert result["skipped"] == 2
    assert result["report_path"] is None
    assert not out.exists()


def test_response_size_is_bounded_for_many_failures(tmp_path):
    source = tmp_path / "mail.mbox"
    source.write_bytes(POSTMARK * 200)
    result_text = convert_mbox(path=str(source), output_directory=str(tmp_path / "out"))
    result = json.loads(result_text)
    assert result["failed"] == 200
    assert len(result["failures"]) == mcp_server.MCP_MAX_MBOX_FAILURES_RETURNED
    assert len(result_text) < 8192


def test_conversion_options_reach_the_importer(tmp_path, monkeypatch):
    from dead_letter.core.types import ThreadMode

    captured = {}
    real = mcp_server._convert_mbox_records

    def spy(source, **kwargs):
        captured.update(kwargs)
        return real(source, **kwargs)

    monkeypatch.setattr(mcp_server, "_convert_mbox_records", spy)
    source = tmp_path / "mail.mbox"
    write_mbox(source, 1)
    run(path=str(source), output_directory=str(tmp_path / "out"), preset="clean",
        thread_mode="structured")
    options = captured["options"]
    assert options.strip_disclaimers is True
    assert options.thread_mode is ThreadMode.STRUCTURED
    assert options.allow_fallback_on_html_error is True
    assert "unescape" not in captured and "timeout_seconds" not in captured


@pytest.mark.anyio
async def test_schema_requires_path_and_output_directory():
    from mcp import Client

    async with Client(mcp_server.mcp) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}

    tool = tools["convert_mbox"]
    assert set(tool.input_schema["required"]) == {"path", "output_directory"}
    properties = tool.input_schema["properties"]
    for absent in ("unescape", "timeout_seconds", "max_message_mib", "source_handling", "delete_eml",
                   "ctx"):
        assert absent not in properties
    assert "256 MiB" in tool.description and "1000 messages" in tool.description


@pytest.mark.anyio
async def test_real_stdio_round_trip(tmp_path):
    """Spawn the console entry point and call convert_mbox over stdio."""
    from mcp import Client
    from mcp.client.stdio import StdioServerParameters

    source = tmp_path / "mail.mbox"
    write_mbox(source, 3, empty_at=2)
    before = digest(source)
    out = tmp_path / "out"
    oversized = tmp_path / "oversized.mbox"
    # Exercise the shipped byte cap without writing 256 MiB of fixture data.
    with oversized.open("wb") as handle:
        handle.truncate(mcp_server.MCP_MAX_MBOX_BYTES + 1)
    oversized_out = tmp_path / "oversized-out"
    params = StdioServerParameters(
        command=sys.executable,
        args=["-c", "from dead_letter.backend.mcp_server import main; main()"],
    )
    async with Client(params) as client:
        names = {tool.name for tool in (await client.list_tools()).tools}
        result = await client.call_tool(
            "convert_mbox", {"path": str(source), "output_directory": str(out)},
        )
        rejected = await client.call_tool(
            "convert_mbox", {"path": str(tmp_path / "mail.zip"), "output_directory": str(out)},
        )
        oversized_result = await client.call_tool(
            "convert_mbox", {"path": str(oversized), "output_directory": str(oversized_out)},
        )

    assert names == {"convert_eml", "convert_eml_to_bundle", "convert_directory",
                     "get_diagnostics", "convert_mbox"}
    assert result.is_error is False
    payload = json.loads(result.content[0].text)
    assert (payload["converted"], payload["failed"], payload["truncated"]) == (2, 1, False)
    assert json.loads(Path(payload["report_path"]).read_text())["summary"]["total"] == 3
    assert rejected.is_error is True
    assert "only a flat .mbox file" in rejected.content[0].text
    assert oversized_result.is_error is True
    assert "archives up to 256 MiB" in oversized_result.content[0].text
    assert "Use the dead-letter CLI" in oversized_result.content[0].text
    assert not oversized_out.exists()
    assert oversized.stat().st_size == mcp_server.MCP_MAX_MBOX_BYTES + 1
    assert digest(source) == before


@pytest.mark.anyio
async def test_real_stdio_message_cap_preserves_gmail_metadata(tmp_path):
    """Exercise the shipped cap without mocking the server or rendering 1000 mails."""
    from mcp import Client
    from mcp.client.stdio import StdioServerParameters

    cap = mcp_server.MCP_MAX_MBOX_MESSAGES
    source = tmp_path / "mail.mbox"
    labelled = (
        b"X-Gmail-Labels: Inbox,Important,Projects/MCP acceptance\n"
        b"X-GM-THRID: 1669160939957813740\n" + message(1)
    )
    # One real message and empty records fill the actual production cap. A
    # final valid message must stay unconverted; there is no reduced test cap.
    source.write_bytes(POSTMARK + labelled + POSTMARK * (cap - 1)
                       + POSTMARK + message(cap + 1))
    before = digest(source)
    out = tmp_path / "out"
    params = StdioServerParameters(
        command=sys.executable,
        args=["-c", "from dead_letter.backend.mcp_server import main; main()"],
    )
    async with Client(params) as client:
        result = await client.call_tool(
            "convert_mbox",
            {"path": str(source), "output_directory": str(out), "bundles": True},
        )

    assert result.is_error is False
    response = result.content[0].text
    payload = json.loads(response)
    assert (payload["processed"], payload["converted"], payload["failed"]) == (cap, 1, cap - 1)
    assert payload["truncated"] is True
    assert len(payload["failures"]) == mcp_server.MCP_MAX_MBOX_FAILURES_RETURNED
    assert payload["failures_omitted"] == cap - 1 - len(payload["failures"])
    assert len(response) < 8192
    assert "Body number" not in response and "Projects/MCP acceptance" not in response

    report = json.loads(Path(payload["report_path"]).read_text())
    assert report["summary"] == {"total": cap, "written": 1, "skipped": 0, "errors": cap - 1}
    assert report["mbox_options"]["truncated"] is True
    assert [row["mbox"]["index"] for row in report["results"]] == list(range(1, cap + 1))
    outputs = list(out.glob("*/message.md"))
    assert len(outputs) == 1
    metadata = yaml.safe_load(outputs[0].read_text(encoding="utf-8").split("---", 2)[1])
    assert metadata["gmail_labels"] == "Inbox,Important,Projects/MCP acceptance"
    assert str(metadata["gmail_thread_id"]) == "1669160939957813740"
    assert metadata["source_mbox"] == report["results"][0]["mbox"]
    assert (outputs[0].parent / "source.eml").read_bytes() == labelled
    assert digest(source) == before


def test_append_failure_publishes_partial_failed_report(tmp_path, monkeypatch):
    real = mcp_server.StreamingReport

    class FullSpool(real):
        def append(self, entry):
            if self.total == 2:
                raise OSError("No space left on device")
            super().append(entry)

    monkeypatch.setattr(mcp_server, "StreamingReport", FullSpool)
    source = tmp_path / "mail.mbox"
    write_mbox(source, 4)
    out = tmp_path / "out"

    with pytest.raises(ToolError, match="failed after 3 messages: mbox_io_error.*partial report"):
        convert_mbox(path=str(source), output_directory=str(out))

    report = json.loads((out / ".dead-letter-report.json").read_text())
    assert report["job"]["status"] == "failed"
    assert report["summary"]["total"] == 2
    assert [row["mbox"]["index"] for row in report["results"]] == [1, 2]
    # Message 3 was converted before its append failed; message 4 never was.
    assert len(list(out.glob("*.md"))) == 3


def test_importer_error_mid_stream_publishes_partial_failed_report(tmp_path, monkeypatch):
    real = mcp_server._convert_mbox_records

    def failing(source, **kwargs):
        results = real(source, **kwargs)
        try:
            for count, item in enumerate(results, 1):
                yield item
                if count == 2:
                    raise OSError("disk went away")
        finally:
            results.close()

    monkeypatch.setattr(mcp_server, "_convert_mbox_records", failing)
    source = tmp_path / "mail.mbox"
    write_mbox(source, 4)
    out = tmp_path / "out"

    with pytest.raises(ToolError, match="failed after 2 messages: mbox_io_error"):
        convert_mbox(path=str(source), output_directory=str(out))

    report = json.loads((out / ".dead-letter-report.json").read_text())
    assert report["job"]["status"] == "failed"
    assert report["summary"] == {"total": 2, "written": 2, "skipped": 0, "errors": 0}


def test_report_placeholder_is_removed_when_close_fails(tmp_path, monkeypatch):
    real = mcp_server._open_collision_safe_output

    class BadHandle:
        def __init__(self, handle):
            self._handle = handle

        def close(self):
            self._handle.close()
            raise OSError("close failed")

    def reserve(target):
        handle, path = real(target)
        return BadHandle(handle), path

    monkeypatch.setattr(mcp_server, "_open_collision_safe_output", reserve)
    source = tmp_path / "mail.mbox"
    write_mbox(source, 1)
    out = tmp_path / "out"

    with pytest.raises(ToolError, match="report could not be written after 1 messages: mbox_io_error"):
        convert_mbox(path=str(source), output_directory=str(out))

    assert not list(out.glob(".dead-letter-report*"))
    assert len(list(out.glob("*.md"))) == 1


def swap_before_open(monkeypatch, change):
    """Run ``change`` after the admission stat, just before the importer opens."""
    real = mcp_server._convert_mbox_records

    def swapped(source, **kwargs):
        change(Path(source))
        return real(source, **kwargs)

    monkeypatch.setattr(mcp_server, "_convert_mbox_records", swapped)


def test_growth_past_byte_cap_after_admission_stops_with_failed_report(tmp_path, monkeypatch):
    source = tmp_path / "mail.mbox"
    small = write_mbox(source, 2)
    monkeypatch.setattr(mcp_server, "MCP_MAX_MBOX_BYTES", len(small))
    grown = POSTMARK + message(1) + POSTMARK + message(2) + b"".join(
        POSTMARK + message(n) for n in range(3, 11)
    )
    swap_before_open(monkeypatch, lambda path: path.write_bytes(grown))
    out = tmp_path / "out"

    with pytest.raises(ToolError, match="failed after 3 messages: MBOX archive exceeds the MCP limit"):
        convert_mbox(path=str(source), output_directory=str(out))

    report = json.loads((out / ".dead-letter-report.json").read_text())
    assert report["job"]["status"] == "failed"
    # Records 1-2 fit; record 3 crossed the cap and conversion stopped there.
    assert [row["mbox"]["index"] for row in report["results"]] == [1, 2, 3]
    assert len(list(out.glob("*.md"))) == 3


def test_enlarged_within_cap_after_admission_is_rejected(tmp_path, monkeypatch):
    source = tmp_path / "mail.mbox"
    write_mbox(source, 2)
    swap_before_open(monkeypatch, lambda path: path.write_bytes(path.read_bytes() + POSTMARK + message(3)))
    out = tmp_path / "out"

    with pytest.raises(ToolError, match="MBOX changed during MCP conversion; use an immutable export"):
        convert_mbox(path=str(source), output_directory=str(out))

    report = json.loads((out / ".dead-letter-report.json").read_text())
    assert report["job"]["status"] == "failed"
    assert report["summary"]["total"] == 3


def test_replaced_file_after_admission_is_rejected(tmp_path, monkeypatch):
    source = tmp_path / "mail.mbox"
    data = write_mbox(source, 2)

    def replace(path):
        other = tmp_path / "other.mbox"
        other.write_bytes(data)  # same size and bytes, different file
        os.replace(other, path)

    swap_before_open(monkeypatch, replace)
    out = tmp_path / "out"

    with pytest.raises(ToolError, match="MBOX changed during MCP conversion"):
        convert_mbox(path=str(source), output_directory=str(out))

    report = json.loads((out / ".dead-letter-report.json").read_text())
    assert report["job"]["status"] == "failed"


def test_truncation_at_cap_still_uses_admitted_size(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_server, "MCP_MAX_MBOX_MESSAGES", 2)
    source = tmp_path / "mail.mbox"
    write_mbox(source, 3)
    result = run(path=str(source), output_directory=str(tmp_path / "out"))
    assert (result["processed"], result["truncated"]) == (2, True)
    report = json.loads(Path(result["report_path"]).read_text())
    assert report["job"]["status"] == "succeeded"


# --- Cooperative cancellation and progress -----------------------------------


class FakeContext:
    """Stands in for the SDK context; ``from_thread.run`` is faked with it."""

    async def report_progress(self, progress, total=None, message=None):
        raise AssertionError("must be scheduled through anyio.from_thread.run")


def install_cancellation(monkeypatch, *, after: int, exc: type[BaseException] = asyncio.CancelledError):
    """Cancel the call once ``after`` records were consumed (0: before the first)."""
    real = mcp_server._convert_mbox_records
    cancelled = threading.Event()
    if after == 0:
        cancelled.set()

    def check():
        if cancelled.is_set():
            raise exc

    def records(source, **kwargs):
        results = real(source, **kwargs)
        try:
            for count, item in enumerate(results, 1):
                yield item
                # Resumed: the caller has committed this record to its report.
                if count == after:
                    cancelled.set()
        finally:
            results.close()

    monkeypatch.setattr(mcp_server, "_MCP_CANCEL_POLL_SECONDS", 0)
    monkeypatch.setattr(anyio.from_thread, "check_cancelled", check)
    monkeypatch.setattr(mcp_server, "_convert_mbox_records", records)


def install_progress(
    monkeypatch,
    *,
    fail: dict[int, BaseException] | None = None,
    timed_out: set[int] | None = None,
):
    """Record progress sends as if in a worker thread; ``fail``/``timed_out`` map send number."""
    sent = []
    attempts = []

    def run_in_loop(func, *args):
        assert func is mcp_server._send_mcp_progress
        ctx, progress, timeout = args
        assert isinstance(ctx, FakeContext)
        assert timeout > 0
        attempts.append((progress, timeout))
        if fail and len(attempts) in fail:
            raise fail[len(attempts)]
        if timed_out and len(attempts) in timed_out:
            return False
        sent.append((progress, None, None))
        return True

    monkeypatch.setattr(anyio.from_thread, "check_cancelled", lambda: None)
    monkeypatch.setattr(anyio.from_thread, "run", run_in_loop)
    return sent, attempts


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


@pytest.mark.parametrize("exc", [asyncio.CancelledError, concurrent.futures.CancelledError])
def test_cancel_before_first_record_writes_nothing(tmp_path, monkeypatch, exc):
    install_cancellation(monkeypatch, after=0, exc=exc)
    source = tmp_path / "mail.mbox"
    write_mbox(source, 3)
    before = digest(source)
    out = tmp_path / "out"

    with pytest.raises(ToolError) as caught:
        convert_mbox(path=str(source), output_directory=str(out))

    assert str(caught.value) == "MBOX conversion cancelled"
    assert not out.exists()
    assert digest(source) == before


def test_cancel_after_records_publishes_the_committed_prefix(tmp_path, monkeypatch):
    install_cancellation(monkeypatch, after=2)
    source = tmp_path / "mail.mbox"
    write_mbox(source, 5)
    before = digest(source)
    out = tmp_path / "out"

    with pytest.raises(ToolError) as caught:
        convert_mbox(path=str(source), output_directory=str(out))

    report_path = out.resolve() / ".dead-letter-report.json"
    assert str(caught.value) == (
        f"MBOX conversion cancelled after 2 messages; partial report: {report_path}"
    )
    report = json.loads(report_path.read_text())
    assert report["job"]["status"] == "cancelled"
    assert report["summary"] == {"total": 2, "written": 2, "skipped": 0, "errors": 0}
    assert [row["mbox"]["index"] for row in report["results"]] == [1, 2]
    assert report["mbox_options"]["truncated"] is False
    assert len(list(out.glob("*.md"))) == 2
    assert digest(source) == before


def test_cancelled_importer_is_closed_before_the_report_is_published(tmp_path, monkeypatch):
    install_cancellation(monkeypatch, after=1)
    events = []
    records, publish = mcp_server._convert_mbox_records, mcp_server._publish_mcp_report

    def tracked(source, **kwargs):
        try:
            yield from records(source, **kwargs)
        finally:
            events.append("closed")

    def tracked_publish(*args, **kwargs):
        events.append("published")
        return publish(*args, **kwargs)

    monkeypatch.setattr(mcp_server, "_convert_mbox_records", tracked)
    monkeypatch.setattr(mcp_server, "_publish_mcp_report", tracked_publish)
    source = tmp_path / "mail.mbox"
    write_mbox(source, 3)
    with pytest.raises(ToolError, match="cancelled after 1 messages"):
        convert_mbox(path=str(source), output_directory=str(tmp_path / "out"))
    assert events == ["closed", "published"]


def test_cancelled_dry_run_writes_no_report(tmp_path, monkeypatch):
    install_cancellation(monkeypatch, after=2)
    source = tmp_path / "mail.mbox"
    write_mbox(source, 5)
    out = tmp_path / "out"
    with pytest.raises(ToolError) as caught:
        convert_mbox(path=str(source), output_directory=str(out), dry_run=True)
    assert str(caught.value) == "MBOX conversion cancelled after 2 messages"
    assert not out.exists()


def test_fatal_archive_entry_dominates_a_later_cancellation(tmp_path, monkeypatch):
    # Record 1 sends progress, the fatal entry is throttled, and the final
    # update is where the cancellation surfaces.
    monkeypatch.setattr(mcp_server, "_MCP_PROGRESS_SECONDS", 3600)
    _, attempts = install_progress(monkeypatch, fail={2: concurrent.futures.CancelledError()})
    source = tmp_path / "mail.mbox"
    source.write_bytes(POSTMARK + message(1) + POSTMARK + b"Content-Length: 5\n" + message(2))
    out = tmp_path / "out"

    with pytest.raises(ToolError) as caught:
        convert_mbox(path=str(source), output_directory=str(out), ctx=FakeContext())

    report_path = out.resolve() / ".dead-letter-report.json"
    assert str(caught.value) == (
        f"MBOX conversion failed after 2 messages: mbox_archive_error; partial report: {report_path}"
    )
    assert len(attempts) == 2
    report = json.loads(report_path.read_text())
    assert report["job"]["status"] == "failed"
    assert report["summary"] == {"total": 2, "written": 1, "skipped": 0, "errors": 1}


@pytest.mark.parametrize("change", ["modified", "missing"])
def test_source_changed_during_cancellation_is_a_failure(tmp_path, monkeypatch, change):
    install_cancellation(monkeypatch, after=1)
    records = mcp_server._convert_mbox_records

    def changing(source, **kwargs):
        try:
            yield from records(source, **kwargs)
        finally:
            # After the importer closed its handle, so Windows can delete it.
            if change == "missing":
                Path(source).unlink()
            else:
                Path(source).write_bytes(b"changed")

    monkeypatch.setattr(mcp_server, "_convert_mbox_records", changing)
    source = tmp_path / "mail.mbox"
    write_mbox(source, 3)
    out = tmp_path / "out"

    with pytest.raises(ToolError, match="failed after 1 messages: MBOX changed during MCP conversion"):
        convert_mbox(path=str(source), output_directory=str(out))

    report = json.loads((out / ".dead-letter-report.json").read_text())
    assert report["job"]["status"] == "failed"
    assert report["summary"]["total"] == 1


def test_report_failure_during_cancellation_leaves_no_placeholder(tmp_path, monkeypatch):
    install_cancellation(monkeypatch, after=1)

    def full_disk(*args, **kwargs):
        raise OSError(errno.ENOSPC, "private text")

    monkeypatch.setattr(mcp_server.StreamingReport, "finish", full_disk)
    source = tmp_path / "mail.mbox"
    write_mbox(source, 3)
    out = tmp_path / "out"

    with pytest.raises(ToolError) as caught:
        convert_mbox(path=str(source), output_directory=str(out))

    text = str(caught.value)
    assert text.startswith(
        "MBOX conversion cancelled after 1 messages; the report could not be written: "
        "mbox_io_error (ENOSPC: "
    )
    assert "private text" not in text
    assert not list(out.glob(".dead-letter-report*"))
    assert len(list(out.glob("*.md"))) == 1


def test_cancellation_poll_is_throttled_and_latched(monkeypatch):
    clock = Clock()
    polls = []
    cancelled = False

    def check():
        polls.append(clock.now)
        if cancelled:
            raise asyncio.CancelledError

    monkeypatch.setattr(mcp_server, "monotonic", clock)
    monkeypatch.setattr(anyio.from_thread, "check_cancelled", check)
    call = mcp_server._McpMboxCall(None)

    assert [call.cancel_requested() for _ in range(100)] == [False] * 100
    assert polls == [0.0]
    cancelled = True
    clock.now = 0.019
    assert call.cancel_requested() is False
    clock.now = 0.021
    assert call.cancel_requested() is True
    cancelled = False
    clock.now = 10.0
    assert call.cancel_requested() is True
    assert polls == [0.0, 0.021]
    with pytest.raises(MboxCancelled):
        call.report_progress(1)


def test_outside_a_worker_thread_polling_stops_and_progress_is_skipped(monkeypatch):
    real = anyio.from_thread.check_cancelled
    polls = []

    def check():
        polls.append(1)
        real()

    def unexpected(*args):
        raise AssertionError("progress sent without a worker thread")

    monkeypatch.setattr(mcp_server, "_MCP_CANCEL_POLL_SECONDS", 0)
    monkeypatch.setattr(anyio.from_thread, "check_cancelled", check)
    monkeypatch.setattr(anyio.from_thread, "run", unexpected)
    call = mcp_server._McpMboxCall(FakeContext())
    assert [call.cancel_requested() for _ in range(3)] == [False] * 3
    assert polls == [1]
    call.report_progress(1, final=True)


@pytest.mark.parametrize("exc", [KeyboardInterrupt, SystemExit, GeneratorExit])
def test_interrupts_are_not_taken_for_cancellation(monkeypatch, exc):
    def check():
        raise exc

    monkeypatch.setattr(anyio.from_thread, "check_cancelled", check)
    with pytest.raises(exc):
        mcp_server._McpMboxCall(None).cancel_requested()


def test_loaded_trio_cancellation_is_recognized(monkeypatch):
    class Cancelled(BaseException):
        pass

    monkeypatch.setitem(sys.modules, "trio", types.SimpleNamespace(Cancelled=Cancelled))
    assert Cancelled in mcp_server._cancellation_types()
    monkeypatch.delitem(sys.modules, "trio")
    assert mcp_server._cancellation_types() == (
        asyncio.CancelledError, concurrent.futures.CancelledError,
    )


def test_progress_is_throttled_numeric_and_ends_with_the_total(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(mcp_server, "monotonic", clock)
    sent, _ = install_progress(monkeypatch)
    call = mcp_server._McpMboxCall(FakeContext())
    for processed, now in [(1, 0.0), (2, 0.1), (3, 0.24), (4, 0.25), (5, 0.3)]:
        clock.now = now
        call.report_progress(processed)
    assert sent == [(1.0, None, None), (4.0, None, None)]
    call.report_progress(5, final=True)
    call.report_progress(5, final=True)
    assert sent == [(1.0, None, None), (4.0, None, None), (5.0, None, None)]
    assert all(type(args[0]) is float for args in sent)


@pytest.mark.parametrize("error", [
    anyio.ClosedResourceError(), RuntimeError("PRIVATE"), OSError(errno.EPIPE, "PRIVATE"),
])
def test_progress_failure_never_fails_the_conversion(tmp_path, monkeypatch, caplog, error):
    monkeypatch.setattr(mcp_server, "_MCP_PROGRESS_SECONDS", 0)
    sent, attempts = install_progress(monkeypatch, fail={2: error})
    caplog.set_level("DEBUG", logger=mcp_server.__name__)
    source = tmp_path / "mail.mbox"
    write_mbox(source, 4)

    result = run(path=str(source), output_directory=str(tmp_path / "out"), ctx=FakeContext())

    assert result["converted"] == 4
    assert json.loads(Path(result["report_path"]).read_text())["job"]["status"] == "succeeded"
    assert sent == [(1.0, None, None)]
    assert len(attempts) == 2  # Disabled after the first failure.
    assert "progress disabled" in caplog.text and "PRIVATE" not in caplog.text


@pytest.mark.parametrize("exc", [asyncio.CancelledError, concurrent.futures.CancelledError])
def test_cancellation_seen_by_progress_stops_the_conversion(tmp_path, monkeypatch, exc):
    monkeypatch.setattr(mcp_server, "_MCP_PROGRESS_SECONDS", 0)
    _, attempts = install_progress(monkeypatch, fail={2: exc()})
    source = tmp_path / "mail.mbox"
    write_mbox(source, 5)
    out = tmp_path / "out"

    with pytest.raises(ToolError, match="cancelled after 2 messages; partial report"):
        convert_mbox(path=str(source), output_directory=str(out), ctx=FakeContext())

    assert len(attempts) == 2
    report = json.loads((out / ".dead-letter-report.json").read_text())
    assert report["job"]["status"] == "cancelled"
    assert report["summary"]["total"] == 2
    assert len(list(out.glob("*.md"))) == 2


def test_progress_timeout_disables_updates_without_failing(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(mcp_server, "_MCP_PROGRESS_SECONDS", 0)
    sent, attempts = install_progress(monkeypatch, timed_out={2})
    caplog.set_level("DEBUG", logger=mcp_server.__name__)
    source = tmp_path / "mail.mbox"
    write_mbox(source, 4)

    result = run(path=str(source), output_directory=str(tmp_path / "out"), ctx=FakeContext())

    assert result["converted"] == 4
    assert json.loads(Path(result["report_path"]).read_text())["job"]["status"] == "succeeded"
    assert sent == [(1.0, None, None)]
    assert len(attempts) == 2
    assert "progress disabled after timeout" in caplog.text


@pytest.mark.anyio
async def test_concurrent_progress_timeout_avoids_worker_pool_deadlock(tmp_path, monkeypatch):
    """Exhausting the default worker pool on slow progress must not deadlock."""
    monkeypatch.setattr(mcp_server, "_MCP_PROGRESS_SECONDS", 0)
    monkeypatch.setattr(mcp_server, "_MCP_PROGRESS_TIMEOUT_SECONDS", 0.05)

    class WorkerBackedContext:
        async def report_progress(self, progress, total=None, message=None):
            # Mimics stdio's anyio.wrap_file(stdout).write borrowing a worker.
            await anyio.to_thread.run_sync(lambda: None)

    source = tmp_path / "mail.mbox"
    write_mbox(source, 2)
    limiter = anyio.to_thread.current_default_thread_limiter()
    previous = limiter.total_tokens
    limiter.total_tokens = 2
    outcomes: list[dict] = []
    try:
        async def run_one(idx: int) -> None:
            raw = await anyio.to_thread.run_sync(
                lambda: convert_mbox(
                    path=str(source),
                    output_directory=str(tmp_path / f"out-{idx}"),
                    dry_run=True,
                    ctx=WorkerBackedContext(),  # type: ignore[arg-type]
                )
            )
            outcomes.append(json.loads(raw))

        with anyio.fail_after(10):
            async with anyio.create_task_group() as tg:
                for i in range(4):
                    tg.start_soon(run_one, i)
    finally:
        limiter.total_tokens = previous

    assert len(outcomes) == 4
    assert all(item["processed"] == 2 and item["skipped"] == 2 for item in outcomes)


@pytest.mark.anyio
async def test_cancel_before_progress_does_not_send_or_block_cleanup(tmp_path, monkeypatch):
    """A cancel arriving while a message finishes must suppress the pending progress send."""
    monkeypatch.setattr(mcp_server, "_MCP_PROGRESS_SECONDS", 0)
    monkeypatch.setattr(mcp_server, "_MCP_CANCEL_POLL_SECONDS", 3600)
    monkeypatch.setattr(mcp_server, "_MCP_PROGRESS_TIMEOUT_SECONDS", 5.0)

    sent: list[float] = []
    release_second = threading.Event()
    second_ready = anyio.Event()
    events: list[str] = []

    class BlockedAfterFirstContext:
        async def report_progress(self, progress, total=None, message=None):
            sent.append(progress)
            if progress >= 2.0:
                await anyio.sleep(60)

    real = mcp_server._convert_mbox_records

    def gated_records(source, **kwargs):
        results = real(source, **kwargs)
        try:
            for count, item in enumerate(results, 1):
                if count == 2:
                    anyio.from_thread.run_sync(second_ready.set)
                    assert release_second.wait(timeout=10)
                yield item
        finally:
            results.close()
            events.append("closed")

    monkeypatch.setattr(mcp_server, "_convert_mbox_records", gated_records)
    source = tmp_path / "mail.mbox"
    write_mbox(source, 3)
    out = tmp_path / "out"
    caught_errors: list[ToolError] = []

    def run_conversion() -> None:
        try:
            convert_mbox(
                path=str(source),
                output_directory=str(out),
                ctx=BlockedAfterFirstContext(),  # type: ignore[arg-type]
            )
        except ToolError as exc:
            caught_errors.append(exc)

    with anyio.fail_after(10):
        with anyio.CancelScope() as scope:
            async def cancel_while_gated() -> None:
                await second_ready.wait()
                scope.cancel()
                release_second.set()

            async with anyio.create_task_group() as tg:
                tg.start_soon(cancel_while_gated)
                await anyio.to_thread.run_sync(run_conversion)

    assert scope.cancel_called
    assert sent == [1.0]  # Record 2 progress was suppressed once cancelled.
    assert events == ["closed"]
    assert len(caught_errors) == 1
    assert "cancelled after 2 messages; partial report:" in str(caught_errors[0])
    report = json.loads((out / ".dead-letter-report.json").read_text())
    assert report["job"]["status"] == "cancelled"
    assert report["summary"]["total"] == 2


@pytest.mark.anyio
async def test_send_mcp_progress_rejects_already_cancelled_scope():
    """Even if cancel lands after the worker poll, _send_mcp_progress must not send."""
    called = False

    class RecordingContext:
        async def report_progress(self, progress, total=None, message=None):
            nonlocal called
            called = True

    with anyio.CancelScope() as scope:
        scope.cancel()
        with pytest.raises(anyio.get_cancelled_exc_class()):
            await mcp_server._send_mcp_progress(
                RecordingContext(), 2.0, 5.0,  # type: ignore[arg-type]
            )
    assert called is False


@pytest.mark.parametrize("inode", ["usable", "zero"])
@pytest.mark.parametrize("cached", [False, True])
def test_package_swapped_in_after_admission_is_never_converted(tmp_path, monkeypatch, cached, inode):
    """A flat file replaced by an Apple Mail export package before the import starts."""
    source = tmp_path / "mail.mbox"
    write_mbox(source, 2)
    out = tmp_path / "out"
    # Any earlier access to the lazy attribute leaves the public importer there.
    monkeypatch.delitem(vars(mcp_server), "_convert_mbox_records", raising=False)
    if cached:
        from dead_letter.core import mbox_import

        monkeypatch.setitem(vars(mcp_server), "_convert_mbox_records", mbox_import.convert_mbox)
    real = mcp_server._run_mcp_mbox

    def swapped(path, admitted, *args, **kwargs):
        source.unlink()
        source.mkdir()
        write_mbox(source / "mbox", 2)
        if inode == "zero":
            admitted = os.stat_result((admitted.st_mode, 0, *admitted[2:]))
        return real(path, admitted, *args, **kwargs)

    monkeypatch.setattr(mcp_server, "_run_mcp_mbox", swapped)
    with pytest.raises(ToolError, match="MBOX conversion failed"):
        convert_mbox(path=str(source), output_directory=str(out))
    assert not out.exists()


def test_flat_file_swapped_in_after_admission_writes_no_message(tmp_path, monkeypatch):
    source = tmp_path / "mail.mbox"
    write_mbox(source, 2)
    out = tmp_path / "out"
    monkeypatch.delitem(vars(mcp_server), "_convert_mbox_records", raising=False)
    real = mcp_server._run_mcp_mbox

    def swapped(*args, **kwargs):
        write_mbox(tmp_path / "other", 3)
        os.replace(tmp_path / "other", source)
        return real(*args, **kwargs)

    monkeypatch.setattr(mcp_server, "_run_mcp_mbox", swapped)
    with pytest.raises(ToolError, match="MBOX changed during MCP conversion"):
        convert_mbox(path=str(source), output_directory=str(out))
    assert not list(out.glob("*.md"))
