"""Contract tests for the stage profiler (benchmarks/profile_stages.py).

They check accounting, call counts, privacy and output schema on tiny inputs,
never timing thresholds.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import mailbox
import os
import re
import subprocess
import sys
import threading
from collections import defaultdict
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "benchmarks" / "profile_stages.py"


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


bench = _load("dead_letter_profile_stages", SCRIPT)


def _profile(tmp_path: Path, *args: str) -> dict[str, Any]:
    target = tmp_path / "profile.json"
    assert bench.main([*args, "--work-dir", str(tmp_path), "--json", str(target)]) == 0
    # Every temporary file is gone; only the requested document stays.
    assert not list(tmp_path.glob("dead-letter-stage-profile-*"))
    document = json.loads(target.read_text(encoding="utf-8"))
    assert document["schema"] == "dead-letter-stage-profile/1"
    return document


def _assert_partition(result: dict[str, Any], stages: tuple[str, ...]) -> None:
    wall = result["summary"]["conversion_wall_seconds"]
    assert wall > 0
    assert tuple(result["exclusive_stages"]) == stages
    values = [stage["wall_seconds"] for stage in result["exclusive_stages"].values()]
    # Differences of nested clock readings can round a hair below zero.
    assert all(value >= -1e-6 for value in values)
    assert sum(values) == pytest.approx(wall, rel=0.02)
    assert sum(stage["percent_of_wall"] for stage in result["exclusive_stages"].values()) == pytest.approx(100, abs=2)
    for items in result["substages"].values():
        for item in items.values():
            assert item["exclusive_wall_seconds"] <= item["inclusive_wall_seconds"] + 1e-6


def _assert_rss(summary: dict[str, Any], *, worker: bool) -> None:
    if sys.platform == "win32":
        assert summary["importer_peak_rss_bytes"] is None
        assert summary["largest_reaped_worker_peak_rss_bytes"] is None
        return
    assert (
        0 < summary["importer_rss_at_start_bytes"] <= summary["importer_rss_after_imports_bytes"]
        <= summary["importer_peak_rss_bytes"]
    )
    # A unit mix-up (KiB for bytes, or the reverse) falls far outside this range.
    assert 10 * bench.MIB < summary["importer_peak_rss_bytes"] < 2048 * bench.MIB
    if worker:
        assert 10 * bench.MIB < summary["largest_reaped_worker_peak_rss_bytes"] < 2048 * bench.MIB
    else:
        assert summary["largest_reaped_worker_peak_rss_bytes"] is None


# --------------------------------------------------------------------------
# Corpus
# --------------------------------------------------------------------------


@pytest.mark.parametrize("profile", bench.PROFILES)
def test_synthetic_profiles_are_deterministic_and_readable(tmp_path: Path, profile: str) -> None:
    first, second = tmp_path / "one.mbox", tmp_path / "two.mbox"
    digest = bench.write_corpus(first, profile, 12, 16)
    assert digest == bench.write_corpus(second, profile, 12, 16)
    assert first.read_bytes() == second.read_bytes()
    assert digest == hashlib.sha256(first.read_bytes()).hexdigest()
    with closing(mailbox.mbox(first, create=False)) as archive:
        messages = list(archive)
    assert len(messages) == 12
    assert len({message["Message-ID"] for message in messages}) == 12
    with pytest.raises(FileExistsError):
        bench.write_corpus(first, profile, 1, 1)


def test_profile_shapes(tmp_path: Path) -> None:
    def parts(profile: str) -> list[list[Any]]:
        path = tmp_path / f"{profile}.mbox"
        bench.write_corpus(path, profile, 12, 16)
        with closing(mailbox.mbox(path, create=False)) as archive:
            return [list(message.walk()) for message in archive]

    dense = parts("message-dense")
    for cycle in (dense[:6], dense[6:]):
        kinds = [{part.get_content_type() for part in message} for message in cycle]
        assert kinds[0] == {"text/plain"}
        assert kinds[1] == kinds[2] == {"multipart/alternative", "text/plain", "text/html"}
        assert kinds[3] == {"text/html"}
        assert "text/calendar" in kinds[4]
        assert [p.get_payload(decode=True) for p in cycle[5] if p.get_filename()] == [bytes(range(256)) * 32]
        markup = [
            next((p.get_payload(decode=True).decode() for p in message if p.get_content_type() == "text/html"), "")
            for message in cycle
        ]
        assert markup[1].count("<blockquote") == 3 and "gmail_signature" in markup[1] and 'width="1"' in markup[1]
        assert "<hr>" in markup[2] and "MsoTableGrid" in markup[2] and markup[2].count("<b>Sent:</b>") == 2
        assert "display:none" in markup[3] and chr(0x200B) in markup[3]

    for message in parts("html-heavy"):
        assert 30 * 1024 <= len(message[0].get_payload(decode=True)) <= 60 * 1024

    heavy = parts("attachment-heavy")
    payloads = [[p.get_payload(decode=True) for p in message if p.get_filename()] for message in heavy]
    assert [index for index, found in enumerate(payloads) if found] == [0, 4, 8]
    assert payloads[0] == [bytes(range(256)) * 64]


def test_postmark_and_mboxo_quoting(tmp_path: Path) -> None:
    audit = _load("dead_letter_profile_audit", ROOT / "scripts" / "benchmark_mbox_import.py")
    assert bench.POSTMARK == audit.POSTMARK
    path = tmp_path / "quoted.mbox"
    bench.write_corpus(path, "message-dense", 6, 1)
    raw = path.read_bytes()
    assert b"\n>From the engineering side" in raw
    assert len(re.findall(rb"^From ", raw, re.MULTILINE)) == 6


# --------------------------------------------------------------------------
# Timer and hooks
# --------------------------------------------------------------------------


def test_nested_recursive_and_excluded_time(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(bench, "time", SimpleNamespace(
        perf_counter=lambda: clock.now, process_time=lambda: clock.now / 2,
    ))

    def advance(seconds: float) -> None:
        clock.now += seconds

    profiler = bench.StageProfiler()
    inner = profiler.call(lambda: advance(3), "inner", ("g", "inner"))

    def observe() -> None:
        with profiler.section(None):
            advance(100)

    def body(depth: int) -> None:
        advance(1)
        if depth:
            outer(depth - 1)
        inner()
        observe()

    outer = profiler.call(body, "outer", ("g", "outer"))
    with profiler.conversion():
        advance(5)
        outer(1)

    assert profiler.wall_seconds == 5 + 2 * (1 + 3)
    assert profiler.cpu_seconds == profiler.wall_seconds / 2
    assert {name: wall for name, (wall, _cpu) in profiler.stages.items()} == {
        "outer": 2, "inner": 6, bench.UNATTRIBUTED: 5,
    }
    totals = profiler.substages["g", "outer"]
    # The recursive call is not added to the inclusive time a second time.
    assert (totals.calls, totals.inclusive_wall, totals.exclusive_wall) == (2, 8, 2)
    totals = profiler.substages["g", "inner"]
    assert (totals.calls, totals.inclusive_wall, totals.exclusive_wall) == (2, 6, 6)


def test_time_is_recorded_when_a_hooked_call_raises() -> None:
    profiler = bench.StageProfiler()

    def fail() -> None:
        raise LookupError

    with pytest.raises(LookupError), profiler.conversion():
        profiler.call(fail, "stage", ("g", "fail"))()
    assert profiler.substages["g", "fail"].calls == 1
    assert not profiler._stack


@pytest.mark.parametrize("mode", ["direct", "worker", "single-message"])
def test_hooks_keep_signatures_and_are_removed(mode: str) -> None:
    import inspect

    hooks = bench.hooks_for(mode, "none" if mode == "single-message" else "fresh")
    targets = [bench.resolve_target(hook) for hook in hooks]
    assert len({(id(owner), name) for owner, name in targets}) == len(targets), "a binding is hooked twice"
    originals = [getattr(owner, name) for owner, name in targets]
    with bench.installed(bench.StageProfiler(), hooks):
        for hook, (owner, name), original in zip(hooks, targets, originals):
            current = getattr(owner, name)
            assert current is not original
            assert inspect.signature(current) == inspect.signature(original)
            assert all(getattr(owner, alias) is current for alias in hook.aliases)
    assert [getattr(owner, name) for owner, name in targets] == originals


# Bindings of hooked functions that are left alone on purpose: their time
# belongs to the stage of the hook around them.
_UNHOOKED = {
    ("dead_letter.core.calendar", "clean_text"),  # calendar_summary
    ("dead_letter.core.render", "clean_text"),  # render_markdown
    ("dead_letter.core.mbox_import", "BytesParser"),  # takeout_header_values
    ("dead_letter.core.mbox_import", "read_with_mailparser"),  # takeout_header_values
}
# Reached only through mbox_import, whose own binding is hooked.
_NOT_ON_MBOX_PATH = {
    ("dead_letter.core._pipeline", "_open_collision_safe_output"),
    ("dead_letter.core._pipeline", "_collision_safe_bundle_dir"),
    ("dead_letter.core._pipeline", "_write_attachment_parts"),
    ("dead_letter.core._pipeline", "_build_rendered_markdown"),
    ("dead_letter.core.maildir", "_build_rendered_markdown"),
    ("dead_letter.core.maildir", "_open_collision_safe_output"),
    ("dead_letter.core.maildir", "_open_regular_file"),
    ("dead_letter.core.maildir", "parse_eml_bytes"),
    ("dead_letter.core.maildir", "serialize_markdown"),
    # Only for Outlook .msg files, which an archive never holds.
    ("dead_letter.core._mapi", "BytesParser"),
    ("dead_letter.core._mapi", "collect_inline_cid_data_uris_with_skips"),
    ("dead_letter.core._mapi", "parse_eml_bytes"),
}
# Profiled lazy wrappers in _pipeline and the defining modules they forward to.
_LAZY_PIPELINE_TARGETS = {
    "sanitize_html": "dead_letter.core.sanitize",
    "may_contain_hidden_html": "dead_letter.core.hidden_text",
    "strip_hidden_html": "dead_letter.core.hidden_text",
    "filter_images_with_remaining_cids": "dead_letter.core.image_filter",
    "segment_html_conversation": "dead_letter.core.html_conversation",
    "html_to_markdown": "dead_letter.core.html",
}


def _find_unhooked_bindings() -> set[tuple[str, str]]:
    hooks = bench.hooks_for("direct", "fresh")
    hooked = defaultdict(set)
    for hook in hooks:
        owner, name = bench.resolve_target(hook)
        if isinstance(owner, ModuleType):
            bindings = [(hook.module, attr) for attr in (name, *hook.aliases)]
            hooked[id(getattr(owner, name))].update(bindings)
            if hook.module == "dead_letter.core._pipeline" and name in _LAZY_PIPELINE_TARGETS:
                target_mod = importlib.import_module(_LAZY_PIPELINE_TARGETS[name])
                hooked[id(getattr(target_mod, name))].update(bindings)
    unhooked = set()
    for module_name, module in list(sys.modules.items()):
        if not module_name.startswith("dead_letter.core.") or module is None:
            continue
        for name, value in vars(module).items():
            known = hooked.get(id(value))
            # The defining module itself matters only when it calls the function.
            if known and (module_name, name) not in known and getattr(value, "__module__", None) != module_name:
                unhooked.add((module_name, name))
    return unhooked


def test_every_binding_a_caller_can_use_is_hooked_or_listed() -> None:
    """A new ``from x import sanitize_html`` must not silently lose its time."""
    assert _find_unhooked_bindings() <= _UNHOOKED | _NOT_ON_MBOX_PATH


def test_binding_guard_catches_unhooked_direct_alias_of_lazy_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    from dead_letter.core import html as html_mod, render as render_mod

    monkeypatch.setattr(render_mod, "_test_direct_html_to_markdown", html_mod.html_to_markdown, raising=False)
    assert ("dead_letter.core.render", "_test_direct_html_to_markdown") in _find_unhooked_bindings()


def test_hooks_do_not_change_output(tmp_path: Path) -> None:
    source = tmp_path / "corpus.mbox"
    bench.write_corpus(source, "message-dense", 6, 1)
    spec = {
        "source": str(source), "mode": "direct", "bundles": True, "resume": "none", "preset": "default",
        "worker_timeout": 30.0, "max_message_mib": 32,
    }

    def files(name: str, profiler: Any) -> dict[str, bytes]:
        root = tmp_path / name
        assert bench._convert_archive({**spec, "output": str(root)}, profiler)["succeeded"] == 6
        return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}

    plain = files("plain", None)
    profiler = bench.StageProfiler()
    with bench.installed(profiler, bench.hooks_for("direct")):
        hooked = files("hooked", profiler)
    assert hooked == plain
    # Two files per bundle, the binary attachment and the invitation.
    assert len(plain) == 6 * 2 + 2


# --------------------------------------------------------------------------
# End to end
# --------------------------------------------------------------------------


@pytest.mark.parametrize(("bundles", "preset"), [(False, "bare"), (False, "default"), (True, "bare"), (True, "default")])
def test_direct_mode(tmp_path: Path, bundles: bool, preset: str) -> None:
    document = _profile(
        tmp_path, "--profile", "message-dense", "--messages", "6", "--preset", preset, *(["--bundles"] * bundles),
    )
    _assert_partition(document, bench.DIRECT_STAGES)
    summary = document["summary"]
    assert (summary["messages"], summary["succeeded"], summary["failed"], summary["failure_rate"]) == (6, 6, 0, 0)
    assert summary["archive_bytes"] == document["corpus"]["bytes"] > 0
    assert summary["traced_peak_bytes"] is None
    assert summary["msg_per_second"] > 0 and summary["mb_per_second"] > 0
    assert summary["final_output_bytes"] > 0
    # Staging holds one message at a time, never the archive.
    assert 0 < summary["scratch_staged_max_bytes"] < summary["archive_bytes"]
    assert "recovery_status" not in summary and "import_probes" not in document
    _assert_rss(summary, worker=False)
    assert document["config"]["bundles"] is bundles and document["config"]["preset"] == preset
    assert document["exclusive_stages"]["resume_journal"]["wall_seconds"] == 0

    mime, html = document["substages"]["mime_parse"], document["substages"]["html_and_hidden"]
    assert mime["file_read"]["calls"] == mime["parse_eml_bytes"]["calls"] == 6
    # All six message-dense shapes, including the unnamed text/calendar invite,
    # stay on the stdlib fast path without falling back to mail-parser.
    assert mime["mail_parser"]["calls"] == mime["body_texts_as_sent"]["calls"] == 0
    assert mime["stdlib_bytes_parser"]["calls"] >= 6
    assert mime["collect_attachment_parts"]["calls"] == (6 if bundles else 0)
    # Four of six shapes have an HTML body, each sanitized at least once.
    assert html["sanitize_html"]["calls"] >= 4 and html["html_to_markdown"]["calls"] >= 4
    assert html["segment_html_conversation"]["calls"] == 4
    # Image filtering is a default-preset feature; the bare preset strips hidden text alone.
    assert html["filter_images_with_remaining_cids"]["calls"] == (4 if preset == "default" else 0)
    assert html["strip_hidden_html"]["calls"] == (0 if preset == "default" else 4)
    for stage in ("framing_and_staging", *bench.CONVERSION_STAGES, "takeout_headers", "output_write"):
        assert document["exclusive_stages"][stage]["wall_seconds"] > 0


def test_direct_mode_profiles_mail_parser_fallback(tmp_path: Path) -> None:
    archive = tmp_path / "fallback.mbox"
    archive.write_bytes(
        bench.POSTMARK
        + b"From: alice@example.test\nTo: bob@example.test\nSubject: Fallback probe\n"
        + b"Date: Mon, 02 Feb 2026 10:00:00 +0000\n"
        + b"Content-Type: text/plain; charset=utf-8 (comment)\n\n"
        + b"Hello via mail-parser fallback.\n"
    )
    document = _profile(tmp_path, "--archive", str(archive))
    mime = document["substages"]["mime_parse"]
    assert mime["parse_eml_bytes"]["calls"] == 1
    assert mime["mail_parser"]["calls"] == mime["body_texts_as_sent"]["calls"] == 1


@pytest.mark.parametrize("messages", [1, 4])
def test_attachment_heavy_direct_mode_uses_the_attachment_stub(tmp_path: Path, messages: int) -> None:
    document = _profile(
        tmp_path, "--profile", "attachment-heavy", "--messages", str(messages), "--attachment-kib", "1024",
    )
    assert document["corpus"]["attachment_kib"] == 1024
    assert document["substages"]["mime_parse"]["large_attachment_stub"]["calls"] == 1
    assert document["summary"]["scratch_staged_max_bytes"] > bench.MIB


def test_worker_mode(tmp_path: Path) -> None:
    document = _profile(tmp_path, "--profile", "message-dense", "--messages", "3", "--mode", "worker", "--bundles")
    _assert_partition(document, bench.WORKER_STAGES)
    summary = document["summary"]
    assert (summary["messages"], summary["succeeded"]) == (3, 3)
    assert summary["scratch_staged_max_bytes"] > 0
    _assert_rss(summary, worker=True)
    worker = document["substages"]["worker"]
    assert {name: worker[name]["calls"] for name in ("run_worker", "read_receipt", "publish")} == {
        "run_worker": 3, "read_receipt": 3, "publish": 3,
    }
    assert "run_worker_batch" not in worker and document["config"]["workers"] == 1
    assert document["exclusive_stages"]["worker_subprocess_wall"]["wall_seconds"] > 0
    assert document["exclusive_stages"]["parent_publish"]["wall_seconds"] > 0
    # Stages inside the worker process are not observable, so none are claimed.
    assert "mime_parse" not in document["substages"]
    probes = document["import_probes"]
    assert len(probes["samples"]) == 3 and probes["worker_launches"] == 3
    for probe in probes["samples"]:
        assert 0 < probe["dependency_import_seconds"] < probe["process_elapsed_seconds"]


@pytest.mark.parametrize("resume", [(), ("--resume", "fresh")])
def test_parallel_worker_mode(tmp_path: Path, resume: tuple[str, ...]) -> None:
    document = _profile(
        tmp_path, "--profile", "message-dense", "--messages", "5", "--mode", "worker", "--workers", "2", *resume,
    )
    _assert_partition(document, bench.WORKER_STAGES)
    summary = document["summary"]
    assert (summary["messages"], summary["succeeded"]) == (5, 5)
    assert summary["scratch_staged_max_bytes"] > 0
    _assert_rss(summary, worker=True)
    worker = document["substages"]["worker"]
    # Calls on supervisor threads are counted once each; only the batch wait is timed.
    assert {name: item["calls"] for name, item in worker.items()} == {
        "run_worker": 5, "read_receipt": 5, "publish": 5, "run_worker_batch": 3, "workspace_and_request": 0,
    }
    assert worker["run_worker_batch"]["inclusive_wall_seconds"] > 0
    assert document["exclusive_stages"]["worker_subprocess_wall"]["wall_seconds"] > 0
    assert document["import_probes"]["worker_launches"] == 5
    assert document["import_probes"]["estimated_startup_share_of_worker_wall"] is None
    assert document["config"]["workers"] == 2
    assert any("supervisor threads" in note for note in document["notes"])


def test_hooks_on_other_threads_are_counted_without_touching_the_timer() -> None:
    profiler = bench.StageProfiler()
    hooked = profiler.call(lambda: None, "inner", ("g", "inner"))

    def many() -> None:
        for _ in range(500):
            hooked()

    def wait() -> None:
        threads = [threading.Thread(target=many) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    with profiler.conversion():
        profiler.call(wait, "outer", ("g", "outer"))()
        hooked()
    assert profiler.substages["g", "inner"].calls == 2001 and profiler.hook_calls == 2002
    assert not profiler._stack
    assert sum(wall for wall, _cpu in profiler.stages.values()) == pytest.approx(profiler.wall_seconds, rel=0.02)


@pytest.mark.parametrize("bundles", [False, True])
def test_resume_fresh(tmp_path: Path, bundles: bool) -> None:
    document = _profile(
        tmp_path, "--profile", "message-dense", "--messages", "6", "--resume", "fresh", *(["--bundles"] * bundles),
    )
    _assert_partition(document, bench.DIRECT_STAGES)
    assert document["summary"]["recovery_status"] == {"new": 6}
    assert document["summary"]["resume_state_bytes"] > 0
    journal = document["substages"]["resume_journal"]
    assert journal["initial_source_digest"]["calls"] == journal["journal_open"]["calls"] == 1
    assert journal["journal_start"]["calls"] == journal["journal_prepare"]["calls"] == 6
    # One look for a reusable record, one publication.
    assert journal["journal_recover"]["calls"] == 12
    assert journal["journal_failed"]["calls"] == 0
    assert (journal["bundle_snapshot"]["calls"] > 0) is bundles


def test_resume_rerun(tmp_path: Path) -> None:
    document = _profile(
        tmp_path, "--profile", "message-dense", "--messages", "6", "--resume", "rerun", "--trace-memory",
    )
    _assert_partition(document, bench.DIRECT_STAGES)
    summary = document["summary"]
    assert (summary["messages"], summary["succeeded"]) == (6, 6)
    assert summary["recovery_status"] == {"reused": 6}
    assert summary["traced_peak_bytes"] > 0
    journal = document["substages"]["resume_journal"]
    assert journal["initial_source_digest"]["calls"] == 1 and journal["journal_recover"]["calls"] == 6
    assert journal["initial_source_digest"]["inclusive_wall_seconds"] > 0
    assert journal["journal_recover"]["inclusive_wall_seconds"] > 0
    assert journal["journal_start"]["calls"] == 0
    # Nothing is converted again.
    assert document["exclusive_stages"]["mime_parse"]["wall_seconds"] == 0


def test_trace_memory_is_a_separate_run(tmp_path: Path) -> None:
    document = _profile(tmp_path, "--profile", "html-heavy", "--messages", "2", "--trace-memory")
    assert document["summary"]["traced_peak_bytes"] > 0
    # The timed trial still saw each message exactly once.
    assert document["substages"]["mime_parse"]["parse_eml_bytes"]["calls"] == 2


_COUNTS = {
    "messages": 6, "succeeded": 5, "failed": 1, "archive_errors": 0,
    "failure_codes": {"mbox_empty_message": 1}, "recovery_status": {"reused": 5, "new": 1},
}


class _FakeWorkspace:
    """Records child actions; every run returns ``counts``."""

    def __init__(self, root: Path, counts: dict[str, Any]) -> None:
        self.root, self.counts = root, counts
        self.calls: list[tuple[str, str]] = []

    def child(self, action: str, **spec: Any) -> dict[str, Any]:
        self.calls.append((action, spec["output"]))
        return self.counts if action == "prepare" else {"traced_peak_bytes": 7, "counts": self.counts}


def test_traced_run_with_the_same_outcome_is_accepted(tmp_path: Path) -> None:
    work = _FakeWorkspace(tmp_path, _COUNTS)
    assert bench._trace_archive(work, {"resume": "fresh", "output": "timed"}, _COUNTS) == 7
    assert work.calls == [("trace", str(tmp_path / "traced-output"))]
    # Without resume the summary has no recovery_status and the child reports none.
    work.counts = {**_COUNTS, "recovery_status": {}}
    summary = {name: value for name, value in _COUNTS.items() if name != "recovery_status"}
    assert bench._trace_archive(work, {"resume": "none", "output": "timed"}, summary) == 7


@pytest.mark.parametrize(("field", "value"), [
    ("messages", 5), ("succeeded", 4), ("failed", 2), ("archive_errors", 1),
    ("failure_codes", {"mbox_parse_error": 1}), ("recovery_status", {"reused": 6}),
])
def test_traced_run_with_another_outcome_is_rejected(tmp_path: Path, field: str, value: Any) -> None:
    work = _FakeWorkspace(tmp_path, {**_COUNTS, field: value})
    with pytest.raises(bench.ProfileError, match=rf"timed run in: {field}$"):
        bench._trace_archive(work, {"resume": "fresh", "output": "timed"}, _COUNTS)


def test_traced_rerun_starts_from_its_own_completed_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str]] = []
    child = bench.Workspace.child

    def recording(self: Any, action: str, **spec: Any) -> dict[str, Any]:
        calls.append((action, Path(spec.get("output", "")).name))
        return child(self, action, **spec)

    monkeypatch.setattr(bench.Workspace, "child", recording)
    document = _profile(
        tmp_path, "--profile", "message-dense", "--messages", "2", "--resume", "rerun", "--trace-memory",
    )
    assert document["summary"]["recovery_status"] == {"reused": 2}
    assert calls[1:] == [
        ("prepare", "output"), ("trial", "output"), ("prepare", "traced-output"), ("trace", "traced-output"),
    ]


def test_single_message_command_line(tmp_path: Path) -> None:
    target = tmp_path / "single.json"
    process = subprocess.run(
        [sys.executable, str(SCRIPT), "--single-message", "--markdown", "--json", str(target),
         "--work-dir", str(tmp_path)],
        capture_output=True, text=True, timeout=120, check=False,
    )
    assert process.returncode == 0, process.stderr
    document = json.loads(target.read_text(encoding="utf-8"))
    assert document["schema"] == "dead-letter-stage-profile/1" and document["mode"] == "single-message"
    scenarios = document["scenarios"]
    assert list(scenarios) == [
        *(f"convert/{Path(name).stem}" for name in bench.SINGLE_FIXTURES),
        "convert/synthetic-attachment-5mib", "bundle/synthetic-attachment-5mib",
    ]
    for name, result in scenarios.items():
        _assert_partition(result, bench.SINGLE_STAGES)
        _assert_rss(result["summary"], worker=False)
        calls = result["summary"]["messages"]
        assert result["substages"]["mime_parse"]["file_read"]["calls"] == calls
        assert result["substages"]["render_and_output"]["write_record"]["calls"] == calls
        assert f"### {name}" in process.stdout
    assert scenarios["convert/html-only__ci-alert"]["substages"]["html_and_hidden"]["sanitize_html"]["calls"] > 0
    bundle = scenarios["bundle/synthetic-attachment-5mib"]
    assert bundle["summary"]["final_output_bytes"] > 10 * bench.MIB  # the source copy and the decoded file
    assert "| Stage (exclusive) | Wall | % of wall |" in process.stdout


# --------------------------------------------------------------------------
# Disk use
# --------------------------------------------------------------------------


def _symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError:
        pytest.skip("symbolic links are not available")


def test_tree_bytes_counts_regular_files_only(tmp_path: Path) -> None:
    data, links = tmp_path / "data", tmp_path / "links"
    (data / "skipped").mkdir(parents=True)
    links.mkdir()
    (data / "file").write_bytes(b"12345")
    (data / "skipped" / "file").write_bytes(b"123")
    assert bench.tree_bytes(data) == 8
    assert bench.tree_bytes(data, skip="skipped") == 5
    assert bench.tree_bytes(links) == 0
    assert bench.tree_bytes(tmp_path / "missing") is None
    _symlink(links / "file", data / "file")
    _symlink(links / "directory", data)
    _symlink(links / "dangling", tmp_path / "missing")
    assert bench.tree_bytes(links) == 0


def test_tree_bytes_tolerates_a_vanishing_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "stays").write_bytes(b"12345")
    (tmp_path / "vanishes").write_bytes(b"123")
    lstat = Path.lstat

    def racing(path: Path) -> os.stat_result:
        if path.name == "vanishes":
            path.unlink(missing_ok=True)
        return lstat(path)

    monkeypatch.setattr(Path, "lstat", racing)
    assert bench.tree_bytes(tmp_path) == 5
    assert not (tmp_path / "vanishes").exists()


def _deny_scandir(monkeypatch: pytest.MonkeyPatch, denied: Path, error: type[OSError]) -> None:
    scandir = os.scandir

    def guarded(path: Any = ".") -> Any:
        if Path(path) == denied:
            raise error(str(denied))
        return scandir(path)

    monkeypatch.setattr(os, "scandir", guarded)


def test_tree_bytes_reports_an_unreadable_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "file").write_bytes(b"12345")
    (tmp_path / "sub").mkdir()
    with monkeypatch.context() as patched:
        _deny_scandir(patched, tmp_path / "sub", FileNotFoundError)
        assert bench.tree_bytes(tmp_path) == 5
    _deny_scandir(monkeypatch, tmp_path / "sub", PermissionError)
    with pytest.raises(PermissionError):
        bench.tree_bytes(tmp_path)


def test_incomplete_scratch_sample_makes_the_peak_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "file").write_bytes(b"12345")
    peak: list[int | None] = [0]
    observed = bench._observing(bench.StageProfiler(), lambda: "converted", tmp_path, peak)
    assert observed() == "converted"
    assert peak == [5]
    with monkeypatch.context() as patched:
        _deny_scandir(patched, tmp_path, PermissionError)
        assert observed() == "converted"
    assert peak == [None]
    # A later complete sample cannot restore the missing one.
    assert observed() == "converted"
    assert peak == [None]


# --------------------------------------------------------------------------
# Local archives
# --------------------------------------------------------------------------

_SECRETS = ("SECRET-PRIVATE-MAILBOX", "TOP_SECRET_BODY_TOKEN", "TOP_SECRET_SUBJECT", "secret.sender", "secret-file")


def _private_archive(directory: Path) -> Path:
    folder = directory / "secret-folder"
    folder.mkdir()
    archive = folder / "SECRET-PRIVATE-MAILBOX.mbox"
    message = (
        b"From: secret.sender@example.test\nTo: bob@example.test\nSubject: TOP_SECRET_SUBJECT\n"
        b"Message-ID: <secret-id@example.test>\nMIME-Version: 1.0\n"
        b'Content-Type: multipart/mixed; boundary="b"\n\n--b\nContent-Type: text/html\n\n'
        b"<p>TOP_SECRET_BODY_TOKEN</p>\n--b\nContent-Type: application/pdf\n"
        b'Content-Disposition: attachment; filename="secret-file.pdf"\nContent-Transfer-Encoding: base64\n\n'
        b"JVBERi0=\n--b--\n\n"
    )
    # The empty second record fails on its own; the import goes on.
    archive.write_bytes(bench.POSTMARK + message + bench.POSTMARK + bench.POSTMARK + message)
    return archive


@pytest.mark.parametrize("extra", [(), ("--mode", "worker", "--bundles"), ("--resume", "rerun", "--trace-memory")])
def test_archive_output_is_private_and_source_unchanged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], extra: tuple[str, ...],
) -> None:
    archive = _private_archive(tmp_path)
    before, stat = archive.read_bytes(), archive.stat()
    document = _profile(tmp_path, "--archive", str(archive), "--markdown", *extra)
    captured = capsys.readouterr()

    assert archive.read_bytes() == before
    assert (archive.stat().st_mtime_ns, archive.stat().st_ino) == (stat.st_mtime_ns, stat.st_ino)
    assert [path.name for path in archive.parent.iterdir()] == [archive.name]
    assert document["corpus"] == {"kind": "local_archive", "bytes": len(before)}
    assert document["privacy_note"] in captured.out
    summary = document["summary"]
    assert (summary["messages"], summary["succeeded"], summary["failed"]) == (3, 2, 1)
    assert summary["failure_codes"] == {"mbox_empty_message": 1}
    raw = (tmp_path / "profile.json").read_text(encoding="utf-8")
    for output in (raw, captured.out, captured.err):
        assert not [secret for secret in (*_SECRETS, "secret-id", str(tmp_path)) if secret.lower() in output.lower()]


def test_archive_failures_do_not_name_the_archive(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    archive = tmp_path / "SECRET-PRIVATE-MAILBOX.mbox"
    archive.write_bytes(b"TOP_SECRET_BODY_TOKEN is not an mbox\n")
    # Framing fails for the whole archive: reported by code, with a failing exit.
    assert bench.main(["--archive", str(archive), "--work-dir", str(tmp_path)]) == 1
    captured = capsys.readouterr()
    summary = json.loads(captured.out)["summary"]
    assert summary["archive_errors"] == 1 and summary["failure_codes"] == {"mbox_archive_error": 1}
    assert bench.main(["--archive", str(archive), "--work-dir", str(tmp_path), "--resume", "rerun"]) == 1
    captured_rerun = capsys.readouterr()
    with pytest.raises(SystemExit):
        bench.main(["--archive", str(tmp_path / "SECRET-PRIVATE-MAILBOX-missing.mbox")])
    captured_missing = capsys.readouterr()
    for text in (*captured, *captured_rerun, *captured_missing):
        assert "SECRET" not in text


@pytest.mark.parametrize("args", [
    ("--archive", "SECRET", "PRIVATE.mbox"),
    ("--archive=SECRET", "PRIVATE.mbox"),
    ("PRIVATE.mbox", "--arc", "SECRET"),
    ("--archve", "SECRET", "PRIVATE.mbox"),
    ("-archive", "SECRET"),
    ("--a", "SECRET"),
    ("--a=SECRET",),
    ("--archive", "SECRET", "--mode", "PRIVATE"),
    ("--archive", "SECRET", "--messages", "PRIVATE"),
    ("--archive", "/SECRET/path/missing.mbox"),
    ("--archive", str(SCRIPT), "--json", "/SECRET/dir/out.json"),
    ("--archive", str(SCRIPT), "--work-dir", "/SECRET/dir"),
])
def test_private_argument_errors_are_redacted(args: tuple[str, ...], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as error:
        bench.main(list(args))
    assert error.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "profile_stages.py: error: " in captured.err
    for secret in ("SECRET", "PRIVATE", "missing.mbox", "out.json", str(SCRIPT)):
        assert secret not in captured.err


def test_other_argument_errors_stay_specific(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        bench.main(["--profile", "html-heavy", "stray-word"])
    assert "stray-word" in capsys.readouterr().err


def test_private_errors_while_checking_arguments_are_redacted(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    def fail(path: Path) -> Path:
        raise RuntimeError(f"no home for {path}")

    monkeypatch.setattr(Path, "expanduser", fail)
    assert bench.main(["--archive", "SECRET.mbox"]) == 1
    assert capsys.readouterr().err == "profile_stages.py: failed with RuntimeError\n"


def _after_profiling(monkeypatch: pytest.MonkeyPatch, change: Callable[[], None]) -> None:
    """Run ``change`` between the measured run and the report's publication."""
    build = bench.build_document

    def changed(args: Any) -> dict[str, Any]:
        document = build(args)
        change()
        return document

    monkeypatch.setattr(bench, "build_document", changed)


def test_private_report_write_errors_are_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    archive = _private_archive(tmp_path)
    folder = tmp_path / "SECRET-reports"
    folder.mkdir()
    _after_profiling(monkeypatch, folder.rmdir)
    assert bench.main([
        "--archive", str(archive), "--work-dir", str(tmp_path), "--json", str(folder / "out.json"),
    ]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "profile_stages.py: failed with FileNotFoundError\n"


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("kind", ["hardlink", "symlink"])
def test_report_path_that_becomes_the_archive_is_not_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], kind: str, existing: bool,
) -> None:
    archive = _private_archive(tmp_path)
    before = archive.read_bytes()
    target = tmp_path / "SECRET-report.json"
    if existing:
        target.write_text("an older report", encoding="utf-8")

    def switch() -> None:
        target.unlink(missing_ok=True)
        if kind == "hardlink":
            os.link(archive, target)
        else:
            _symlink(target, archive)

    _after_profiling(monkeypatch, switch)
    assert bench.main(["--archive", str(archive), "--work-dir", str(tmp_path), "--json", str(target)]) == 1
    assert archive.read_bytes() == before
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "profile_stages.py: --json must not be " + (
        "the archive\n" if kind == "hardlink" else "a symbolic link\n"
    )


def test_report_never_replaces_the_archive_that_was_profiled(tmp_path: Path) -> None:
    """The original file keeps its protection when the archive path is replaced."""
    archive, target = tmp_path / "archive.mbox", tmp_path / "report.json"
    archive.write_bytes(b"original")
    initial = archive.stat()
    archive.rename(target)
    archive.write_bytes(b"replacement")
    with pytest.raises(bench.ProfileError, match="must not be the archive"):
        bench._write_json_safely(target, "{}", archive, initial)
    assert target.read_bytes() == b"original"
    assert archive.read_bytes() == b"replacement"


def test_report_replaces_longer_content_and_rejects_special_files(tmp_path: Path) -> None:
    target = tmp_path / "report.json"
    bench._write_json_safely(target, "a longer first report\n", None)
    bench._write_json_safely(target, "é\n", None)
    assert target.read_bytes() == "é\n".encode()
    if sys.platform != "win32":
        pipe = tmp_path / "pipe"
        os.mkfifo(pipe)
        with pytest.raises(bench.ProfileError, match="regular file"):
            bench._write_json_safely(pipe, "{}", None)
    link = tmp_path / "link.json"
    _symlink(link, target)
    with pytest.raises(SystemExit):
        bench.main(["--profile", "html-heavy", "--json", str(link)])


@pytest.mark.parametrize("args", [
    (),
    ("--profile", "html-heavy", "--single-message"),
    ("--profile", "html-heavy", "--messages", "0"),
    ("--single-message", "--messages", "5"),
    ("--single-message", "--mode", "worker"),
    ("--profile", "html-heavy", "--worker-timeout", "nan"),
    ("--profile", "html-heavy", "--workers", "1"),
    ("--profile", "html-heavy", "--mode", "direct", "--workers", "2"),
    ("--single-message", "--workers", "2"),
    ("--profile", "html-heavy", "--mode", "worker", "--workers", "0"),
    ("--profile", "html-heavy", "--mode", "worker", "--workers", "33"),
    ("--profile", "html-heavy", "--mode", "worker", "--workers", "many"),
    ("--profile", "html-heavy", "--work-dir", "/no/such/directory"),
    ("--profile", "html-heavy", "--json", "/no/such/directory/out.json"),
])
def test_invalid_arguments(args: tuple[str, ...]) -> None:
    with pytest.raises(SystemExit) as error:
        bench.main(list(args))
    assert error.value.code == 2


def test_json_never_overwrites_the_archive(tmp_path: Path) -> None:
    archive = _private_archive(tmp_path)
    before = archive.read_bytes()
    with pytest.raises(SystemExit):
        bench.main(["--archive", str(archive), "--json", str(archive)])
    assert archive.read_bytes() == before


def test_defaults() -> None:
    args = bench.parse_args(["--profile", "message-dense"])
    assert (args.messages, args.attachment_kib, args.mode, args.resume, args.preset) == (
        200, 4096, "direct", "none", "default",
    )
    assert (args.worker_timeout, args.max_message_mib, args.bundles, args.trace_memory) == (30.0, 32, False, False)
    assert args.workers == 1
    auto = bench.parse_args(["--profile", "message-dense", "--mode", "worker", "--workers", "auto"])
    assert 1 <= auto.workers <= 4
