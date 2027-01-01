#!/usr/bin/env python3
"""Stage-level profiler for conversions and MBOX imports (manual, opt-in).

Answers "where does the time go?" for one import or a few single messages:
wall time, CPU time and exact call counts per pipeline stage, plus throughput,
peak RSS and disk use. Not part of CI timing or ``scripts/verify.py``.

How it measures
* All hooks live in this file. They replace module attributes in a child
  process for the duration of one trial; nothing in ``src/`` is changed.
* Hooks nest on a stack. ``exclusive`` time is a hook's own time without the
  hooks it calls; ``inclusive`` time contains them. ``exclusive_stages``
  partitions the conversion wall time, so nothing is counted twice.
* Inputs are generated in one child, and the conversion runs in another fresh
  child, so ``importer_peak_rss_bytes`` never includes corpus generation.
* ``--trace-memory`` adds a separate, unhooked child with ``tracemalloc``.

Synthetic inputs are deterministic and nothing is fetched. ``--archive`` opts
into reading a local archive, which is never modified; the output then holds
only aggregate numbers, never mail text, headers, names or paths.

Usage:
    uv run python benchmarks/profile_stages.py --profile message-dense --markdown
    uv run python benchmarks/profile_stages.py --profile html-heavy --messages 100 --json html.json
    uv run python benchmarks/profile_stages.py --profile attachment-heavy --bundles --mode worker --markdown
    uv run python benchmarks/profile_stages.py --profile html-heavy --mode worker --workers 4 --markdown
    uv run python benchmarks/profile_stages.py --profile message-dense --resume rerun --markdown
    uv run python benchmarks/profile_stages.py --archive ~/export.mbox --trace-memory --markdown
    uv run python benchmarks/profile_stages.py --single-message --markdown

Without ``--json`` or ``--markdown`` the JSON document goes to stdout.
"""

from __future__ import annotations

import argparse
import functools
import gc
import hashlib
import json
import math
import os
import platform
import shutil
import stat
import statistics
import subprocess
import sys
import threading
import time
import traceback
from collections import Counter
from collections.abc import Callable, Generator, Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from email.message import EmailMessage
from email.policy import SMTP
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, NoReturn
from unittest.mock import patch

# dead-letter core lives in src/; make it importable when run from the repo root.
REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

SCHEMA = "dead-letter-stage-profile/1"
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
KIB = 1024
MIB = 1024 * 1024
PROFILES = ("message-dense", "html-heavy", "attachment-heavy")
# Same envelope as scripts/benchmark_mbox_import.py.
POSTMARK = b"From benchmark@example.test Thu Jun 11 00:38:38 +0000 2020\n"
JOURNAL_DIR = ".dead-letter-resume"
IMPORT_PROBES = 3
SINGLE_ITERATIONS = 5
SINGLE_FIXTURES = (
    "plaintext__parking-notice.eml",
    "html-only__ci-alert.eml",
    "gmail-html__webhook-thread-4.eml",
    "newsletter__acme-weekly.eml",
)
SINGLE_ATTACHMENT_KIB = 5 * KIB
PRIVACY_NOTE = (
    "Local archive: only aggregate counts, timings, memory and disk totals are recorded. "
    "No mail text, headers, subjects, sender names, file names or paths are included."
)

# --------------------------------------------------------------------------
# Stage names
# --------------------------------------------------------------------------

UNATTRIBUTED = "unattributed_overhead"
CONVERSION_STAGES = (
    "mime_parse",
    "hidden_and_image_filter",
    "html_sanitize",
    "html_segment_and_markdown",
    "text_zoning_and_cleanup",
    "calendar_and_render",
)
DIRECT_STAGES = (
    "framing_and_staging", *CONVERSION_STAGES, "takeout_headers", "output_write", "resume_journal", UNATTRIBUTED,
)
SINGLE_STAGES = (*CONVERSION_STAGES, "output_write", UNATTRIBUTED)
WORKER_STAGES = (
    "framing_and_staging", "worker_subprocess_wall", "worker_receipt_read", "parent_publish", "resume_journal",
    UNATTRIBUTED,
)

# --------------------------------------------------------------------------
# Hook table: the binding each caller actually looks up, not the definition
# --------------------------------------------------------------------------

_MIME = "dead_letter.core.mime"
_EPILOGUE = "dead_letter.core._mime_epilogue"
_PIPELINE = "dead_letter.core._pipeline"
_HTML = "dead_letter.core.html"
_HTML_CONVERSATION = "dead_letter.core.html_conversation"
_THREADS = "dead_letter.core.threads"
_MBOX = "dead_letter.core.mbox"
_IMPORT = "dead_letter.core.mbox_import"
_ISOLATION = "dead_letter.core.mbox_isolation"
_RESUME = "dead_letter.core.mbox_resume"


@dataclass(frozen=True)
class Hook:
    """One patched binding. ``attribute`` may be ``Class.method``.

    ``aliases`` are attributes of the same module that get the *same* wrapper.
    ``_pipeline._call_with_optional_flags`` compares a helper with its
    ``_DEFAULT_*`` alias by identity; patching both keeps its normal fast path.
    """

    module: str
    attribute: str
    stage: str
    group: str
    name: str
    kind: str = "call"  # call | context | parser | framer | digest
    aliases: tuple[str, ...] = ()


def _hooks(
    module: str, stage: str, group: str, names: dict[str, str], kind: str = "call",
) -> tuple[Hook, ...]:
    return tuple(Hook(module, attribute, stage, group, name, kind) for attribute, name in names.items())


CONVERSION_HOOKS: tuple[Hook, ...] = (
    *_hooks(_MIME, "mime_parse", "mime_parse", {"_open_regular_file": "file_read"}, "context"),
    *_hooks(_PIPELINE, "mime_parse", "mime_parse", {"_open_regular_file": "file_read"}, "context"),
    *_hooks(_MIME, "mime_parse", "mime_parse", {"BytesParser": "stdlib_bytes_parser"}, "parser"),
    *_hooks(_EPILOGUE, "mime_parse", "mime_parse", {"BytesParser": "stdlib_bytes_parser"}, "parser"),
    *_hooks(_PIPELINE, "mime_parse", "mime_parse", {
        # Own time only is interesting here: MIME work outside the named steps.
        "_parse_source_bytes": "parse_source_bytes",
        "parse_eml_bytes": "parse_eml_bytes",
    }),
    *_hooks(_MIME, "mime_parse", "mime_parse", {
        "parse_eml_bytes": "parse_eml_bytes",
        "stub_large_binary_attachments": "large_attachment_stub",
        "stub_large_binary_attachments_with_spans": "large_attachment_stub",
        "read_with_mailparser": "mail_parser",
        "_with_texts_as_sent": "body_texts_as_sent",
        "_read_body": "mime_body_read",
        "_collect_stdlib_attachment_candidates": "stdlib_attachment_candidates",
        "_ordered_attachments": "ordered_attachments",
        "collect_attachment_parts": "collect_attachment_parts",
        "collect_inline_cid_data_uris_with_skips": "inline_cid_data_uris",
        "extract_calendar_parts": "extract_calendar_parts",
    }),
    *_hooks(_PIPELINE, "hidden_and_image_filter", "html_and_hidden", {
        "isolate_annotation_groups": "isolate_annotation_groups",
        "may_contain_hidden_html": "may_contain_hidden_html",
        "filter_images_with_remaining_cids": "filter_images_with_remaining_cids",
        "strip_hidden_html": "strip_hidden_html",
        "clean_text": "clean_text",
        "clean_headers": "clean_headers",
        "clean_html": "clean_html",
        "_extract_html_cids": "extract_html_cids",
        "_clean_content_ids": "clean_content_ids",
    }),
    # Three callers import the sanitizer by name; each binding needs its own hook.
    *_hooks(_PIPELINE, "html_sanitize", "html_and_hidden", {"sanitize_html": "sanitize_html"}),
    *_hooks(_HTML, "html_sanitize", "html_and_hidden", {"sanitize_html": "sanitize_html"}),
    *_hooks(_HTML_CONVERSATION, "html_sanitize", "html_and_hidden", {"sanitize_html": "sanitize_html"}),
    Hook(_PIPELINE, "segment_html_conversation", "html_segment_and_markdown", "html_and_hidden",
         "segment_html_conversation", aliases=("_DEFAULT_SEGMENT_HTML_CONVERSATION",)),
    Hook(_PIPELINE, "html_to_markdown", "html_segment_and_markdown", "html_and_hidden",
         "html_to_markdown", aliases=("_DEFAULT_HTML_TO_MARKDOWN",)),
    *_hooks(_PIPELINE, "html_segment_and_markdown", "html_and_hidden", {
        "_threaded_content_from_conversation": "threaded_content_other",
        "_html_to_markdown_with_cids": "html_to_markdown_cid_rewrite",
    }),
    # The segmenter probes replies while it classifies HTML; that is segmentation time.
    *_hooks(_HTML_CONVERSATION, "html_segment_and_markdown", "html_and_hidden", {
        "parse_email_replies": "parse_email_replies",
    }),
    *_hooks(_PIPELINE, "text_zoning_and_cleanup", "html_and_hidden", {
        "_html_markdown_zones": "html_markdown_zones",
        "build_zones": "build_zones",
        "parse_email_replies": "parse_email_replies",
        "annotate_quoted_zones": "annotate_quoted_zones",
        "cleanup_zones": "cleanup_zones",
    }),
    *_hooks(_THREADS, "text_zoning_and_cleanup", "html_and_hidden", {
        "annotate_quoted_zones": "annotate_quoted_zones",
        "cleanup_zones": "cleanup_zones",
    }),
    *_hooks(_PIPELINE, "calendar_and_render", "render_and_output", {
        "extract_calendar_events": "calendar_summary",
        "render_calendar_sections": "render_calendar_sections",
        "render_markdown": "render_markdown",
        "render_report_section": "render_report_section",
        "serialize_markdown": "serialize_markdown",
    }),
)

DIRECT_HOOKS: tuple[Hook, ...] = (
    *CONVERSION_HOOKS,
    Hook(_MBOX, "_frame_mbox", "framing_and_staging", "framing", "frame_and_stage", "framer"),
    *_hooks(_IMPORT, "takeout_headers", "render_and_output", {"_takeout_header_values": "takeout_header_values"}),
    *_hooks(_IMPORT, "calendar_and_render", "render_and_output", {"serialize_markdown": "serialize_markdown"}),
    *_hooks(_IMPORT, "output_write", "render_and_output", {
        "_write_attachment_parts": "write_attachment_parts",
        "_open_collision_safe_output": "create_output",
        "_collision_safe_bundle_dir": "create_output",
        # The writes themselves are inline in _convert_record, so its own time
        # is the write time plus a little provenance bookkeeping.
        "_convert_record": "write_record",
    }),
    *_hooks(_IMPORT, UNATTRIBUTED, "pipeline_glue", {"_build_rendered_markdown": "build_rendered_markdown"}),
)

SINGLE_HOOKS: tuple[Hook, ...] = (
    *CONVERSION_HOOKS,
    *_hooks(_PIPELINE, "output_write", "render_and_output", {
        "_write_attachment_parts": "write_attachment_parts",
        "_open_collision_safe_output": "create_output",
        "_collision_safe_bundle_dir": "create_output",
        "_write_source_artifact": "write_source_artifact",
        "_convert": "write_record",
        "convert_to_bundle_with_diagnostics": "write_record",
    }),
    *_hooks(_PIPELINE, UNATTRIBUTED, "pipeline_glue", {
        "_validate_source": "validate_source",
        "_render_source": "render_source",
        "_build_rendered_markdown": "build_rendered_markdown",
    }),
)

WORKER_HOOKS: tuple[Hook, ...] = (
    Hook(_MBOX, "_frame_mbox", "framing_and_staging", "framing", "frame_and_stage", "framer"),
    *_hooks(_ISOLATION, "worker_subprocess_wall", "worker", {"_run_worker": "run_worker"}),
    *_hooks(_ISOLATION, "worker_receipt_read", "worker", {"_read_receipt": "read_receipt"}),
    *_hooks(_ISOLATION, "parent_publish", "worker", {"_publish": "publish"}),
    # Own time: private workspace creation and removal, and the request file.
    *_hooks(_ISOLATION, UNATTRIBUTED, "worker", {"convert_record_isolated": "workspace_and_request"}),
)

# The importer waits for a whole batch here; the workers' own supervisors run on
# other threads, where hooks only count calls.
PARALLEL_HOOKS: tuple[Hook, ...] = (
    *_hooks(_ISOLATION, "worker_subprocess_wall", "worker", {"_run_worker_batch": "run_worker_batch"}),
)

RESUME_HOOKS: tuple[Hook, ...] = (
    Hook(_RESUME, "_digest", "resume_journal", "resume_journal", "artifact_digest", "digest"),
    *_hooks(_RESUME, "resume_journal", "resume_journal", {
        "_engine_fingerprint": "engine_fingerprint",
        "_bundle_snapshot": "bundle_snapshot",
        "_sync_directory": "sync_directory",
        "ResumeJournal.__enter__": "journal_open",
        "ResumeJournal.__exit__": "journal_close",
        "ResumeJournal.receipt_hint": "journal_receipt_hint",
        "ResumeJournal.retained_limit": "journal_retained_limit",
        "ResumeJournal.peek_reusable": "journal_peek_reusable",
        "ResumeJournal.needs_recovery": "journal_needs_recovery",
        "ResumeJournal.recover": "journal_recover",
        "ResumeJournal.start": "journal_start",
        "ResumeJournal.prepare": "journal_prepare",
        "ResumeJournal.failed": "journal_failed",
    }),
)


def hooks_for(mode: str, resume: str = "none", workers: int = 1) -> tuple[Hook, ...]:
    base = {"direct": DIRECT_HOOKS, "worker": WORKER_HOOKS, "single-message": SINGLE_HOOKS}[mode]
    return (*base, *(PARALLEL_HOOKS if workers > 1 else ()), *(RESUME_HOOKS if resume != "none" else ()))


def stages_for(mode: str) -> tuple[str, ...]:
    return {"direct": DIRECT_STAGES, "worker": WORKER_STAGES, "single-message": SINGLE_STAGES}[mode]


# --------------------------------------------------------------------------
# Timer
# --------------------------------------------------------------------------

Key = tuple[str, str]


class _Frame:
    __slots__ = ("child_cpu", "child_wall", "cpu", "excluded_cpu", "excluded_wall", "key", "stage", "wall")

    def __init__(self, stage: str | None, key: Key | None) -> None:
        self.stage, self.key = stage, key
        self.child_wall = self.child_cpu = 0.0
        self.excluded_wall = self.excluded_cpu = 0.0
        self.cpu = self.wall = 0.0


@dataclass
class Totals:
    calls: int = 0
    inclusive_wall: float = 0.0
    inclusive_cpu: float = 0.0
    exclusive_wall: float = 0.0
    exclusive_cpu: float = 0.0


class StageProfiler:
    """Nesting wall/CPU timer for one thread.

    Every hook interval belongs to exactly one stage: the time of nested hooks
    is subtracted from their parent. A frame with ``stage=None`` is our own
    observation work (disk checks); it is removed from all enclosing totals.
    A hooked call on another thread is counted but not timed: it overlaps the
    owner's wait for it, which is already timed.
    """

    def __init__(self) -> None:
        self.stages: dict[str, list[float]] = {}  # stage -> [exclusive wall, exclusive CPU]
        self.substages: dict[Key, Totals] = {}
        self.hook_calls = 0
        self.wall_seconds = self.cpu_seconds = 0.0
        self._stack: list[_Frame] = []
        self._active: Counter[Key] = Counter()
        self._owner_thread_id = threading.get_ident()
        self._lock = threading.Lock()

    def enter(self, stage: str | None, key: Key | None = None) -> None:
        if threading.get_ident() != self._owner_thread_id:
            if key is not None:
                with self._lock:
                    self.hook_calls += 1
                    self.substages.setdefault(key, Totals()).calls += 1
            return
        frame = _Frame(stage, key)
        if key is not None:
            self._active[key] += 1
            self.hook_calls += 1
        self._stack.append(frame)
        frame.cpu = time.process_time()
        frame.wall = time.perf_counter()

    def leave(self) -> None:
        if threading.get_ident() != self._owner_thread_id:
            return
        wall, cpu = time.perf_counter(), time.process_time()
        frame = self._stack.pop()
        wall, cpu = wall - frame.wall, cpu - frame.cpu
        parent = self._stack[-1] if self._stack else None
        if frame.stage is None:
            if parent is not None:
                parent.excluded_wall += wall
                parent.excluded_cpu += cpu
            return
        wall -= frame.excluded_wall
        cpu -= frame.excluded_cpu
        own_wall, own_cpu = wall - frame.child_wall, cpu - frame.child_cpu
        totals = self.stages.setdefault(frame.stage, [0.0, 0.0])
        totals[0] += own_wall
        totals[1] += own_cpu
        if parent is not None:
            parent.child_wall += wall
            parent.child_cpu += cpu
            parent.excluded_wall += frame.excluded_wall
            parent.excluded_cpu += frame.excluded_cpu
        if frame.key is None:
            return
        self._active[frame.key] -= 1
        entry = self.substages.setdefault(frame.key, Totals())
        entry.calls += 1
        entry.exclusive_wall += own_wall
        entry.exclusive_cpu += own_cpu
        if not self._active[frame.key]:
            # A recursive call is already inside its outermost call's time.
            entry.inclusive_wall += wall
            entry.inclusive_cpu += cpu

    @contextmanager
    def section(self, stage: str | None, key: Key | None = None) -> Iterator[None]:
        self.enter(stage, key)
        try:
            yield
        finally:
            self.leave()

    @contextmanager
    def conversion(self) -> Iterator[None]:
        """The measured operation. Its own time is ``unattributed_overhead``.

        Total time is read from separate clock calls around the root frame, so
        the stage sum can be checked against it.
        """
        root = _Frame(UNATTRIBUTED, None)
        cpu, wall = time.process_time(), time.perf_counter()
        self._stack.append(root)
        root.cpu, root.wall = time.process_time(), time.perf_counter()
        try:
            yield
        finally:
            self.leave()
            self.wall_seconds += time.perf_counter() - wall - root.excluded_wall
            self.cpu_seconds += time.process_time() - cpu - root.excluded_cpu

    # -- wrappers ----------------------------------------------------------

    def call(self, function: Callable[..., Any], stage: str, key: Key) -> Callable[..., Any]:
        @functools.wraps(function)
        def timed(*args: Any, **kwargs: Any) -> Any:
            self.enter(stage, key)
            try:
                return function(*args, **kwargs)
            finally:
                self.leave()

        return timed

    def context(self, function: Callable[..., Any], stage: str, key: Key) -> Callable[..., Any]:
        """Time a context manager from entry to exit, including its body."""

        @functools.wraps(function)
        @contextmanager
        def timed(*args: Any, **kwargs: Any) -> Iterator[Any]:
            with self.section(stage, key), function(*args, **kwargs) as value:
                yield value

        return timed

    def parser(self, base: type[Any], stage: str, key: Key) -> type[Any]:
        """A subclass whose ``parsebytes`` is timed; construction is unchanged."""
        return type(base.__name__, (base,), {
            "__module__": base.__module__,
            "__doc__": base.__doc__,
            "parsebytes": self.call(base.parsebytes, stage, key),
        })

    def framer(self, function: Callable[..., Any], stage: str, key: Key) -> Callable[..., Any]:
        """Time only the framer's own steps, never the consumer between them."""

        @functools.wraps(function)
        def timed(*args: Any, **kwargs: Any) -> Generator[Any, None, None]:
            frames = function(*args, **kwargs)
            try:
                while True:
                    self.enter(stage, key)
                    try:
                        record, materialize = next(frames)
                    except StopIteration:
                        return
                    finally:
                        self.leave()
                    if materialize is not None:
                        materialize = self.call(materialize, stage, (key[0], "materialize_deferred"))
                    yield record, materialize
            finally:
                with self.section(stage, key):
                    frames.close()

        return timed

    def digest(self, function: Callable[..., Any], stage: str, key: Key) -> Callable[..., Any]:
        """Only the whole-source digest passes a cancellation ``check``."""
        initial = self.call(function, stage, (key[0], "initial_source_digest"))
        artifact = self.call(function, stage, key)

        @functools.wraps(function)
        def timed(*args: Any, **kwargs: Any) -> Any:
            return (artifact if kwargs.get("check") is None else initial)(*args, **kwargs)

        return timed


def resolve_target(hook: Hook) -> tuple[Any, str]:
    owner: Any = import_module(hook.module)
    *parents, attribute = hook.attribute.split(".")
    for parent in parents:
        owner = getattr(owner, parent)
    return owner, attribute


@contextmanager
def installed(profiler: StageProfiler, hooks: tuple[Hook, ...]) -> Iterator[None]:
    """Patch every hook, or fail if a target no longer exists; always restore."""
    with ExitStack() as stack:
        # Wrap originals before patching anything, so hooks never wrap hooks.
        wrapped = []
        for hook in hooks:
            owner, attribute = resolve_target(hook)
            factory: Callable[..., Any] = getattr(profiler, hook.kind)
            original = getattr(owner, attribute)
            for alias in hook.aliases:
                if getattr(owner, alias) is not original:
                    raise RuntimeError(f"{hook.module}.{alias} is no longer {attribute}")
            wrapped.append((hook, owner, attribute, factory(original, hook.stage, (hook.group, hook.name))))
        for hook, owner, attribute, wrapper in wrapped:
            for name in (attribute, *hook.aliases):
                stack.enter_context(patch.object(owner, name, wrapper))
        yield


def _hook_cost_seconds(samples: int = 2000) -> float:
    """Wall cost of one empty hook in a hot loop: a lower bound for a real one."""
    timer = StageProfiler()
    hook = timer.call(lambda: None, UNATTRIBUTED, ("calibration", "noop"))
    started = time.perf_counter()
    for _ in range(samples):
        hook()
    return (time.perf_counter() - started) / samples


def stage_document(
    profiler: StageProfiler, mode: str, resume: str, messages: int, workers: int = 1,
) -> dict[str, Any]:
    wall = profiler.wall_seconds
    names = stages_for(mode)
    unknown = profiler.stages.keys() - set(names)
    if unknown:
        raise RuntimeError(f"Hooks reported stages outside this mode: {sorted(unknown)}")
    stages = {}
    for name in names:
        own_wall, own_cpu = profiler.stages.get(name, (0.0, 0.0))
        stages[name] = {
            "wall_seconds": own_wall,
            "cpu_seconds": own_cpu,
            "percent_of_wall": 100 * own_wall / wall if wall else 0.0,
        }
    substages: dict[str, dict[str, Any]] = {}
    keys = dict.fromkeys((hook.group, hook.name) for hook in hooks_for(mode, resume, workers))
    if resume != "none":
        keys["resume_journal", "initial_source_digest"] = None
    for key in (*keys, *(key for key in profiler.substages if key not in keys)):
        totals = profiler.substages.get(key, Totals())
        substages.setdefault(key[0], {})[key[1]] = {
            "calls": totals.calls,
            "calls_per_message": totals.calls / messages if messages else None,
            "inclusive_wall_seconds": totals.inclusive_wall,
            "exclusive_wall_seconds": totals.exclusive_wall,
            "inclusive_cpu_seconds": totals.inclusive_cpu,
            "exclusive_cpu_seconds": totals.exclusive_cpu,
        }
    cost = _hook_cost_seconds()
    return {
        "exclusive_stages": stages,
        "exclusive_stage_sum_seconds": sum(stage["wall_seconds"] for stage in stages.values()),
        "substages": substages,
        "instrumentation": {
            "hook_calls": profiler.hook_calls,
            "estimated_hook_seconds": cost * profiler.hook_calls,
        },
    }


# --------------------------------------------------------------------------
# Synthetic corpus
# --------------------------------------------------------------------------

_PEOPLE = (
    ("Alice Moreau", "alice@example.test"),
    ("Bob Lindqvist", "bob@example.test"),
    ("Chidi Okafor", "chidi@example.test"),
    ("Dana Whitfield", "dana@example.test"),
    ("Elena Petrov", "elena@example.test"),
)
_SENTENCES = (
    "The staging deploy finished and the queue drained in under four minutes.",
    "Please review the revised budget before Thursday so finance can close the quarter.",
    "We should keep the old endpoint alive until every partner has moved over.",
    "The café on the second floor is closed, so lunch moves to the west building.",
    "I compared both proposals and the second one is cheaper after the first year.",
    "Can you confirm the headcount for the workshop and any dietary requirements?",
    "The error only appears when the retry budget is exhausted during a failover.",
    "Attached notes from the call are in the shared folder under this week's date.",
)
_PIXEL = '<img src="https://track.example.test/open?m={index}" width="1" height="1" alt="" style="display:block">'
_GMAIL_STYLE = "margin:0px 0px 0px 0.8ex;border-left:1px solid rgb(204,204,204);padding-left:1ex"


def _sentence(seed: int) -> str:
    return _SENTENCES[seed % len(_SENTENCES)]


def _person(seed: int) -> tuple[str, str]:
    return _PEOPLE[seed % len(_PEOPLE)]


def _envelope(index: int, subject: str) -> EmailMessage:
    message = EmailMessage(policy=SMTP)
    name, address = _person(index)
    message["X-GM-THRID"] = str(1669160939957813740 + index // 4)
    message["X-Gmail-Labels"] = "Inbox,Projects/Benchmark,Important"
    message["From"] = f"{name} <{address}>"
    message["To"] = "Team <team@example.test>"
    message["Date"] = f"Thu, 11 Jun 2020 {index // 3600 % 24:02d}:{index // 60 % 60:02d}:{index % 60:02d} +0000"
    message["Subject"] = subject
    message["Message-ID"] = f"<profile-{index}@example.test>"
    return message


def _plain_reply(index: int, _attachment_kib: int) -> EmailMessage:
    message = _envelope(index, f"Re: Status of item {index}")
    message.set_content(
        f"Thanks, item {index} looks good to me.\n\n{_sentence(index)}\n"
        "From the engineering side there is nothing left to do.\n\n-- \nSent from my phone\n"
    )
    return message


def _gmail_signature(index: int) -> str:
    name, address = _person(index)
    return (
        f'<div class="gmail_signature" data-smartmail="gmail_signature"><div dir="ltr">--<br><b>{name}</b><br>'
        f'<span style="color:#888888;font-size:12px">Platform team</span><br>'
        f'<a href="mailto:{address}">{address}</a></div></div>'
    )


def _gmail_quote(index: int, turn: int, inner: str) -> str:
    name, address = _person(index + turn)
    return (
        f'<div class="gmail_quote"><div dir="ltr" class="gmail_attr">On Wed, Jun {10 - turn % 9}, 2020 at '
        f'{turn % 12 + 1}:15 PM {name} &lt;<a href="mailto:{address}">{address}</a>&gt; wrote:<br></div>'
        f'<blockquote class="gmail_quote" style="{_GMAIL_STYLE}">{inner}</blockquote></div>'
    )


def _gmail_chain(index: int, _attachment_kib: int) -> EmailMessage:
    message = _envelope(index, f"Re: Rollout plan {index}")
    message.set_content(f"{_sentence(index)}\n\nThe HTML version holds the earlier replies.\n")
    quoted = ""
    for turn in range(3, 0, -1):
        body = "".join(
            f'<div style="font-family:arial,sans-serif;font-size:small">{_sentence(index + turn + line)}</div>'
            for line in range(3)
        )
        quoted = _gmail_quote(index, turn, f'<div dir="ltr">{body}{_gmail_signature(index + turn)}</div>{quoted}')
    message.add_alternative(
        f'<div dir="ltr"><p style="margin:0 0 1em">{_sentence(index)}</p>'
        f'<ul><li>Step <b>{index}</b></li><li>{_sentence(index + 5)}</li></ul></div>'
        f"{_gmail_signature(index)}<br>{quoted}{_PIXEL.format(index=index)}",
        subtype="html",
    )
    return message


def _outlook_block(index: int, turn: int) -> str:
    name, address = _person(index + turn)
    return (
        '<div style="border:none;border-top:solid #E1E1E1 1.0pt;padding:3.0pt 0in 0in 0in">'
        f'<p class="MsoNormal"><b>From:</b> {name} &lt;{address}&gt;<br><b>Sent:</b> Wednesday, June {10 - turn}, 2020 '
        f"9:0{turn} AM<br><b>To:</b> Team &lt;team@example.test&gt;<br><b>Subject:</b> RE: Contract {index}</p></div>"
        f'<p class="MsoNormal" style="margin-bottom:12.0pt">{_sentence(index + turn)}</p>'
        f'<p class="MsoNormal">{_sentence(index + turn + 3)}</p>'
    )


def _outlook_thread(index: int, _attachment_kib: int) -> EmailMessage:
    message = _envelope(index, f"RE: Contract {index}")
    message.set_content(f"{_sentence(index)}\n\nSee the HTML version for the table.\n")
    rows = "".join(
        f'<tr><td style="border:solid windowtext 1.0pt;padding:0in 5.4pt">Line {row}</td>'
        f'<td style="border:solid windowtext 1.0pt;padding:0in 5.4pt">{(index + row) * 125}.00</td></tr>'
        for row in range(4)
    )
    message.add_alternative(
        '<html xmlns:o="urn:schemas-microsoft-com:office:office"><head><style>'
        "p.MsoNormal{margin:0in;font-size:11.0pt;font-family:Calibri,sans-serif}</style></head>"
        f'<body lang="EN-US"><div class="WordSection1"><p class="MsoNormal">{_sentence(index)}<o:p></o:p></p>'
        '<table class="MsoTableGrid" border="1" cellspacing="0" cellpadding="0" style="border-collapse:collapse">'
        f"<tr><th>Item</th><th>Amount</th></tr>{rows}</table><hr>"
        f"{_outlook_block(index, 1)}<hr>{_outlook_block(index, 2)}</div></body></html>",
        subtype="html",
    )
    return message


def _newsletter(index: int, _attachment_kib: int) -> EmailMessage:
    message = _envelope(index, f"Weekly digest {index}: what changed")
    message["List-Unsubscribe"] = f"<https://news.example.test/unsubscribe/{index}>"
    cards = "".join(
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>'
        f'<td style="padding:16px 24px;font-family:Helvetica,Arial,sans-serif"><h2 style="margin:0">Story {card}</h2>'
        f"<p>{_sentence(index + card)}</p>"
        f'<a href="https://news.example.test/{index}/{card}?utm_source=digest" style="color:#0a66c2">Read more</a>'
        f'<img src="https://cdn.example.test/{index}/{card}.png" width="560" height="280" alt="Story {card}">'
        "</td></tr></table>"
        for card in range(4)
    )
    message.set_content(
        '<html><body style="margin:0;background:#f4f4f4">'
        '<span style="display:none;max-height:0;overflow:hidden">Preview: four stories this week'
        f"{chr(0x200B) * 12}</span>"
        '<table role="presentation" width="100%"><tr><td align="center"><table role="presentation" width="600"><tr><td>'
        f"{cards}</td></tr></table></td></tr></table>"
        f'<p style="font-size:11px">You receive this because you subscribed. '
        f'<a href="https://news.example.test/unsubscribe/{index}">Unsubscribe</a></p>'
        f"{_PIXEL.format(index=index)}</body></html>",
        subtype="html",
    )
    return message


def _calendar_invite(index: int, _attachment_kib: int) -> EmailMessage:
    message = _envelope(index, f"Invitation: Planning {index}")
    day = index % 28 + 1
    message.set_content(f"Planning {index} on {day} July 2020.\n")
    message.add_alternative(
        f'<div><h3>Planning {index}</h3><p><b>When:</b> {day} July 2020, 15:00 UTC</p>'
        f"<p><b>Where:</b> Room {index % 9 + 1}</p><p>{_sentence(index)}</p></div>",
        subtype="html",
    )
    message.add_alternative(
        "BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:-//dead-letter//profile//EN\nMETHOD:REQUEST\nBEGIN:VEVENT\n"
        f"UID:profile-{index}@example.test\nDTSTAMP:20200611T003838Z\nDTSTART:202007{day:02d}T150000Z\n"
        f"DTEND:202007{day:02d}T160000Z\nSUMMARY:Planning {index}\nLOCATION:Room {index % 9 + 1}\n"
        "ORGANIZER;CN=Alice Moreau:mailto:alice@example.test\n"
        "ATTENDEE;CN=Bob Lindqvist:mailto:bob@example.test\n"
        "DESCRIPTION:Agenda and open questions.\nEND:VEVENT\nEND:VCALENDAR\n",
        subtype="calendar",
        params={"method": "REQUEST"},
    )
    return message


def _binary(kib: int) -> bytes:
    return bytes(range(256)) * (4 * kib)


def _quoted_with_attachment(index: int, _attachment_kib: int) -> EmailMessage:
    message = _envelope(index, f"Re: Measurements {index}")
    name, address = _person(index + 1)
    earlier = "".join(f"> {_sentence(index + line)}\n" for line in range(6))
    message.set_content(
        f"Approved, file attached.\n\n{_sentence(index)}\n\n"
        f"On Wed, Jun 10, 2020 at 4:15 PM {name} <{address}> wrote:\n{earlier}>\n"
        f"> On Tue, Jun 9, 2020 at 9:00 AM Dana Whitfield <dana@example.test> wrote:\n>> {_sentence(index + 7)}\n"
    )
    message.add_attachment(
        _binary(8), maintype="application", subtype="octet-stream", filename=f"measurements-{index}.bin",
    )
    return message


def _large_attachment(index: int, attachment_kib: int) -> EmailMessage:
    message = _envelope(index, f"Archive upload {index}")
    message.set_content(f"{_sentence(index)}\n\nThe archive is attached.\n")
    message.add_attachment(
        _binary(attachment_kib), maintype="application", subtype="octet-stream", filename=f"archive-{index}.bin",
    )
    return message


def _html_thread(index: int, _attachment_kib: int) -> EmailMessage:
    """Roughly 30-60 KiB of styled HTML with four to six nested replies."""
    message = _envelope(index, f"Re: Migration review {index}")
    rules = "".join(
        f".c{rule}{{margin:{rule % 7}px;padding:{rule % 5}px 0;color:#{rule * 4111 % 0xFFFFFF:06x};line-height:1.5}}"
        for rule in range(60)
    )
    quoted = ""
    turns = 4 + index % 3
    for turn in range(turns, 0, -1):
        paragraphs = "".join(
            f'<p class="c{(turn * 13 + line) % 60}" style="font-family:Arial,Helvetica,sans-serif;font-size:14px;'
            f'color:#222222;margin:0 0 12px"><span style="background-color:#ffffff">{_sentence(index + turn + line)}'
            f'</span> See <a href="https://wiki.example.test/{index}/{turn}/{line}" target="_blank" '
            f'style="color:#1155cc">note {line}</a>, <b>item {line}</b>{chr(0x200C)}{chr(0x200B)}.'
            + (f'<span style="display:none;font-size:0">internal marker {line}</span>' if line % 4 == 0 else "")
            + "</p>"
            for line in range(18)
        )
        quoted = _gmail_quote(
            index, turn,
            f'<div dir="ltr">{paragraphs}{_gmail_signature(index + turn)}{_PIXEL.format(index=index + turn)}</div>'
            f"{quoted}",
        )
    message.set_content(
        f"<html><head><style>.preheader{{display:none!important}}{rules}</style></head><body>"
        f'<div class="preheader">Preview text for thread {index}{chr(0x200B) * 40}</div>'
        f'<div dir="ltr"><p>{_sentence(index)}</p><p style="visibility:hidden">hidden note</p>'
        f"<ol><li>{_sentence(index + 1)}</li><li>{_sentence(index + 2)}</li></ol></div>"
        f"{_gmail_signature(index)}<br>{quoted}{_PIXEL.format(index=index)}</body></html>",
        subtype="html",
    )
    return message


_SHAPES: dict[str, tuple[Callable[[int, int], EmailMessage], ...]] = {
    "message-dense": (
        _plain_reply, _gmail_chain, _outlook_thread, _newsletter, _calendar_invite, _quoted_with_attachment,
    ),
    "html-heavy": (_html_thread,),
    # The attachment comes first, so even a one-message run measures it.
    "attachment-heavy": (_large_attachment, _plain_reply, _gmail_chain, _outlook_thread),
}


def _message_bytes(message: EmailMessage, index: int) -> bytes:
    # Fixed boundaries: the email package otherwise picks random ones.
    for number, part in enumerate(message.walk()):
        if part.is_multipart():
            part.set_boundary(f"===============profile-{index}-{number}==")
    return message.as_bytes()


def write_corpus(path: Path, profile: str, messages: int, attachment_kib: int) -> str:
    """Write a deterministic mboxo archive one message at a time; return its SHA-256."""
    shapes = _SHAPES[profile]
    digest = hashlib.sha256()
    with path.open("xb") as out:
        for index in range(messages):
            raw = _message_bytes(shapes[index % len(shapes)](index, attachment_kib), index)
            for chunk in (POSTMARK, raw.replace(b"\nFrom ", b"\n>From "), b"\n"):
                digest.update(chunk)
                out.write(chunk)
    return digest.hexdigest()


def write_single_inputs(directory: Path) -> None:
    directory.mkdir()
    for name in SINGLE_FIXTURES:
        shutil.copyfile(FIXTURES_DIR / name, directory / name)
    message = _large_attachment(0, SINGLE_ATTACHMENT_KIB)
    (directory / "synthetic-attachment-5mib.eml").write_bytes(_message_bytes(message, 0))


# --------------------------------------------------------------------------
# Child process: one action per fresh interpreter
# --------------------------------------------------------------------------


def _rusage(children: bool = False) -> Any:
    if sys.platform == "win32":
        return None
    import resource

    return resource.getrusage(resource.RUSAGE_CHILDREN if children else resource.RUSAGE_SELF)


def peak_rss_bytes(children: bool = False) -> int | None:
    """High-water mark: macOS reports bytes, Linux KiB, Windows nothing."""
    usage = _rusage(children)
    if usage is None:
        return None
    return usage.ru_maxrss if sys.platform == "darwin" else usage.ru_maxrss * KIB


def _children_cpu_seconds() -> float | None:
    usage = _rusage(children=True)
    return None if usage is None else usage.ru_utime + usage.ru_stime


def tree_bytes(root: Path, skip: str | None = None) -> int | None:
    """Logical bytes of regular files below ``root``, or None if it is missing.

    Links are neither followed nor counted. Entries that vanish during the walk
    hold no bytes any more; any other error is raised, because a total without
    an unreadable subtree would look like a valid smaller one.
    """
    if not root.exists():
        return None

    def failed(error: OSError) -> None:
        if not isinstance(error, FileNotFoundError):
            raise error

    total = 0
    for directory, names, files in os.walk(root, onerror=failed, followlinks=False):
        if skip in names and Path(directory) == root:
            names.remove(skip)
        for name in files:
            try:
                status = (Path(directory) / name).lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISREG(status.st_mode):
                total += status.st_size
    return total


def _options(preset: str) -> Any:
    from dead_letter.core.presets import PRESETS
    from dead_letter.core.types import ConvertOptions, ThreadMode

    # "bare" profiles conversion with hidden-text stripping as the only cleanup.
    # Named explicitly: the ConvertOptions defaults equal the default preset.
    flags: dict[str, Any] = PRESETS["default"] if preset == "default" else {**PRESETS["raw"], "strip_hidden_text": True}
    return ConvertOptions(**flags, thread_mode=ThreadMode.STRUCTURED)


def _convert_archive(spec: dict[str, Any], profiler: StageProfiler | None) -> dict[str, Any]:
    """Run one import to the end; keep only aggregate counts."""
    from dead_letter.core.mbox import MboxLimits
    from dead_letter.core.mbox_import import convert_mbox

    counts: Counter[str] = Counter()
    recovery: Counter[str] = Counter()
    failures: Counter[str] = Counter()
    options = _options(spec["preset"])
    limits = MboxLimits(max_message_bytes=spec["max_message_mib"] * MIB)
    with ExitStack() as stack:
        if profiler is not None:
            stack.enter_context(profiler.conversion())
        rows = stack.enter_context(closing(convert_mbox(
            spec["source"], output=spec["output"], options=options, limits=limits, bundles=spec["bundles"],
            timeout_seconds=spec["worker_timeout"] if spec["mode"] == "worker" else None,
            workers=spec.get("workers", 1),
            resume=spec["resume"] != "none",
        )))
        for item in rows:
            if item.mbox is None:
                counts["archive_errors"] += 1
            else:
                counts["messages"] += 1
                counts["succeeded"] += item.success
                if item.recovery is not None:
                    recovery[item.recovery["status"]] += 1
            if not item.success:
                # Codes are fixed identifiers; messages can hold names or mail text.
                failures[(item.error or {}).get("code", "unknown")] += 1
    return {
        "messages": counts["messages"], "succeeded": counts["succeeded"],
        "failed": counts["messages"] - counts["succeeded"], "archive_errors": counts["archive_errors"],
        "failure_codes": dict(sorted(failures.items())), "recovery_status": dict(sorted(recovery.items())),
    }


def _observing(
    profiler: StageProfiler, function: Callable[..., Any], scratch: Path, peak: list[int | None],
) -> Callable[..., Any]:
    """Measure staged bytes after each record or batch, outside every measured total.

    An incomplete sample never fails the conversion; it makes the peak unknown.
    """

    @functools.wraps(function)
    def observed(*args: Any, **kwargs: Any) -> Any:
        try:
            return function(*args, **kwargs)
        finally:
            with profiler.section(None):
                try:
                    size = tree_bytes(scratch)
                except OSError:
                    size = None
                peak[0] = None if size is None or peak[0] is None else max(peak[0], size)

    return observed


def _trial_archive(spec: dict[str, Any]) -> dict[str, Any]:
    baseline_rss = peak_rss_bytes()
    from dead_letter.core import mbox_import, mbox_isolation

    if spec["resume"] != "none":
        import_module(_RESUME)
    imported_rss = peak_rss_bytes()
    profiler = StageProfiler()
    mode, resume, workers = spec["mode"], spec["resume"], spec.get("workers", 1)
    if mode != "worker":
        owner, attribute = mbox_import, "_convert_record"
    else:
        owner, attribute = mbox_isolation, "_run_worker" if workers == 1 else "_run_worker_batch"
    staged: list[int | None] = [0]
    with installed(profiler, hooks_for(mode, resume, workers)):
        observed = _observing(profiler, getattr(owner, attribute), Path(os.environ["TMPDIR"]), staged)
        with patch.object(owner, attribute, observed):
            gc.collect()
            worker_cpu = _children_cpu_seconds()
            counts = _convert_archive(spec, profiler)
            rss, worker_rss = peak_rss_bytes(), peak_rss_bytes(children=True)
            total_worker_cpu = _children_cpu_seconds()
    output = Path(spec["output"])
    size = Path(spec["source"]).stat().st_size
    messages, wall = counts["messages"], profiler.wall_seconds
    recovery = counts.pop("recovery_status")
    summary = {
        **counts,
        "failure_rate": counts["failed"] / messages if messages else 0.0,
        "archive_bytes": size,
        "conversion_wall_seconds": wall,
        "conversion_cpu_seconds": profiler.cpu_seconds,
        "reaped_worker_cpu_seconds": (
            total_worker_cpu - worker_cpu
            if mode == "worker" and total_worker_cpu is not None and worker_cpu is not None else None
        ),
        "msg_per_second": messages / wall if wall else None,
        "mb_per_second": size / 1e6 / wall if wall else None,
        "importer_peak_rss_bytes": rss,
        "importer_rss_at_start_bytes": baseline_rss,
        "importer_rss_after_imports_bytes": imported_rss,
        "largest_reaped_worker_peak_rss_bytes": worker_rss if mode == "worker" else None,
        "traced_peak_bytes": None,
        "scratch_staged_max_bytes": staged[0],
        "final_output_bytes": tree_bytes(output, skip=JOURNAL_DIR),
    }
    if resume != "none":
        summary["resume_state_bytes"] = tree_bytes(output / JOURNAL_DIR)
        summary["recovery_status"] = recovery
    return {"summary": summary, **stage_document(profiler, mode, resume, messages, workers)}


def _single_operation(spec: dict[str, Any]) -> Callable[[Path], None]:
    from dead_letter.core import _pipeline

    source, options = Path(spec["source"]), _options(spec["preset"])

    def run(target: Path) -> None:
        # Attribute lookups at call time, so installed hooks are used.
        if spec["operation"] == "bundle":
            result: Any = _pipeline.convert_to_bundle(
                source, bundle_root=target, options=options, source_handling="copy",
            )
        else:
            result = _pipeline.convert(source, output=target / "out.md", options=options)
        if not result.success:
            raise RuntimeError(f"Single-message conversion failed: {result.error}")

    return run


def _trial_single(spec: dict[str, Any]) -> dict[str, Any]:
    baseline_rss = peak_rss_bytes()
    operation = _single_operation(spec)
    imported_rss = peak_rss_bytes()
    root = Path(spec["output"])
    root.mkdir()
    # The first call also pays for lazy imports and caches; it is not reported.
    operation(root / "warmup")
    profiler = StageProfiler()
    iterations = spec["iterations"]
    with installed(profiler, hooks_for("single-message")):
        gc.collect()
        for index in range(iterations):
            with profiler.conversion():
                operation(root / str(index))
    size, wall = Path(spec["source"]).stat().st_size, profiler.wall_seconds
    summary = {
        "messages": iterations, "succeeded": iterations, "failed": 0, "failure_rate": 0.0,
        "archive_bytes": size,
        "conversion_wall_seconds": wall,
        "conversion_cpu_seconds": profiler.cpu_seconds,
        "msg_per_second": iterations / wall if wall else None,
        "mb_per_second": size * iterations / 1e6 / wall if wall else None,
        "importer_peak_rss_bytes": peak_rss_bytes(),
        "importer_rss_at_start_bytes": baseline_rss,
        "importer_rss_after_imports_bytes": imported_rss,
        "largest_reaped_worker_peak_rss_bytes": None,
        "traced_peak_bytes": None,
        "scratch_staged_max_bytes": None,
        "final_output_bytes": tree_bytes(root / "0"),
    }
    return {"summary": summary, **stage_document(profiler, "single-message", "none", iterations)}


def _traced(spec: dict[str, Any]) -> dict[str, Any]:
    """Peak traced allocations of one unhooked run, excluding module imports."""
    import tracemalloc

    if spec["kind"] == "single":
        operation = _single_operation(spec)
        root = Path(spec["output"])
        root.mkdir()
        # Warm lazy imports before tracing, matching _trial_single.
        operation(root / "warmup")

        def run() -> Any:
            operation(root / "traced")
    else:
        for name in (
            _IMPORT, _ISOLATION, _RESUME, _HTML, _HTML_CONVERSATION,
            "dead_letter.core.hidden_text", "dead_letter.core.image_filter",
            "dead_letter.core.sanitize", "dead_letter.core.calendar",
        ):
            import_module(name)

        def run() -> Any:
            return _convert_archive(spec, None)

    gc.collect()
    tracemalloc.start()
    try:
        counts = run()
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    return {"traced_peak_bytes": peak, "counts": counts}


def run_action(spec: dict[str, Any]) -> dict[str, Any]:
    action = spec["action"]
    if action == "corpus":
        source = Path(spec["source"])
        digest = write_corpus(source, spec["profile"], spec["messages"], spec["attachment_kib"])
        return {"sha256": digest, "bytes": source.stat().st_size}
    if action == "single-inputs":
        write_single_inputs(Path(spec["source"]))
        return {}
    if action == "prepare":
        return _convert_archive(spec, None)
    if action == "trace":
        return _traced(spec)
    if action == "trial":
        return _trial_single(spec) if spec["kind"] == "single" else _trial_archive(spec)
    raise ValueError("Unknown child action")


def child_main(spec_path: Path) -> int:
    """Run one action and leave its result in a file; stdio is not a data channel."""
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    try:
        result = {"ok": run_action(spec)}
    except Exception as exc:
        # Exception text can hold mail or paths, so private runs keep only the type.
        result = {"error": type(exc).__name__}
        if not spec["private"]:
            result["traceback"] = traceback.format_exc()
    Path(spec["result"]).write_text(json.dumps(result, allow_nan=False), encoding="utf-8")
    return 0


# --------------------------------------------------------------------------
# Parent: orchestration
# --------------------------------------------------------------------------


class ProfileError(RuntimeError):
    """A failed run, worded without private content."""


class Workspace:
    """One temporary directory; each child gets its own TMPDIR inside it."""

    def __init__(self, root: Path, *, private: bool) -> None:
        self.root, self.private = root, private
        self._children = 0

    def child(self, action: str, **spec: Any) -> dict[str, Any]:
        self._children += 1
        base = self.root / f"child-{self._children}"
        scratch = base / "tmp"
        scratch.mkdir(parents=True)
        request, result = base / "spec.json", base / "result.json"
        request.write_text(json.dumps({
            **spec, "action": action, "result": str(result), "private": self.private,
        }), encoding="utf-8")
        environment = {**os.environ, **dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(scratch))}
        # Parsers may write mail content to stdout or stderr; discard both.
        process = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--_child-trial", str(request)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=environment, check=False,
        )
        if process.returncode != 0 or not result.is_file():
            raise ProfileError(f"The {action} child exited with status {process.returncode}")
        document = json.loads(result.read_text(encoding="utf-8"))
        if "error" in document:
            detail = f"\n{document['traceback']}" if "traceback" in document else ""
            raise ProfileError(f"The {action} child failed with {document['error']}{detail}")
        return document["ok"]


def import_probe() -> dict[str, float]:
    """Start-up cost of a fresh isolated interpreter that imports the worker's converter modules."""
    code = (
        "import json,time; started=time.perf_counter(); "
        "import dead_letter.core.mbox_import, dead_letter.core.report; "
        "print(json.dumps(time.perf_counter()-started))"
    )
    started = time.perf_counter()
    process = subprocess.run([sys.executable, "-I", "-c", code], check=True, capture_output=True, text=True)
    elapsed = time.perf_counter() - started
    imports = float(json.loads(process.stdout))
    return {
        "process_elapsed_seconds": elapsed,
        "dependency_import_seconds": imports,
        "interpreter_seconds": elapsed - imports,
    }


def _command(*args: str) -> str | None:
    try:
        process = subprocess.run(args, capture_output=True, text=True, check=False, cwd=REPO_ROOT)
    except OSError:
        return None
    return process.stdout.strip() if process.returncode == 0 else None


def metadata_block() -> dict[str, Any]:
    from importlib import metadata

    versions: dict[str, str | None] = {}
    for name in ("dead-letter", "mail-parser", "nh3", "html-to-markdown", "selectolax"):
        try:
            versions[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            versions[name] = None
    status = _command("git", "status", "--porcelain")
    return {
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "machine": platform.machine(),
        "cpu": _command("sysctl", "-n", "machdep.cpu.brand_string") if sys.platform == "darwin" else (
            platform.processor() or None),
        "cpu_count": os.cpu_count(),
        "git_sha": _command("git", "rev-parse", "HEAD"),
        "git_dirty": None if status is None else bool(status),
        "versions": versions,
    }


def _notes(mode: str, resume: str, workers: int = 1) -> list[str]:
    notes = [
        "exclusive_stages partitions conversion_wall_seconds; do not add inclusive substage times together.",
        "Hooks slow every hooked call and inflate their callers' own time. "
        "instrumentation.estimated_hook_seconds times an empty hook in a loop, so it is a lower bound.",
        "RSS values are separate process high-water marks, include Python and imports, and must not be added.",
        "File caches are not flushed; this is not a cold-storage benchmark.",
        "Single run: compare several fresh runs before drawing conclusions.",
    ]
    if mode == "worker":
        notes += [
            "worker_subprocess_wall includes start-up, imports, conversion, receipt and exit of each worker. "
            "Stages inside a worker are not visible from the importer.",
            "conversion_cpu_seconds covers the importer only; reaped_worker_cpu_seconds covers its workers.",
            "import_probes is a reference for worker start-up, measured outside the trial.",
        ]
        if workers > 1:
            notes.append(
                "With parallel workers, run_worker_batch is the importer's wait for each batch. Multi-worker "
                "batches run run_worker and read_receipt on supervisor threads inside that wait (where only "
                "their calls are counted); singleton batches run on the main thread and receive timings. "
                "scratch_staged_max_bytes is sampled after each batch."
            )
    else:
        notes.append(
            "output_write is the record writer's own time: creating, writing and copying files, plus a little "
            "provenance bookkeeping. unattributed_overhead is pipeline glue between hooks."
        )
    if mode != "single-message":
        notes.append(
            "scratch_staged_max_bytes is sampled in TMPDIR after each "
            + ("batch" if mode == "worker" and workers > 1 else "record")
            + "; it is not a true disk peak. It is null if a sample was incomplete."
        )
    if resume != "none":
        notes.append(
            "Resume stages its output below the output directory, not in TMPDIR, so scratch excludes it. "
            "journal_recover is called once to look for a reusable record and once to publish a new one."
        )
    return notes


PARITY_FIELDS = ("messages", "succeeded", "failed", "archive_errors", "failure_codes", "recovery_status")


def _prepare_rerun(work: Workspace, spec: dict[str, Any]) -> None:
    """Complete one import, so that the next one over the same output resumes it."""
    prepared = work.child("prepare", **spec)
    if prepared["archive_errors"]:
        raise ProfileError(f"Preparing the resume directory failed: {prepared['failure_codes']}")


def _trace_archive(work: Workspace, spec: dict[str, Any], summary: dict[str, Any]) -> int:
    """Trace a second run from the same initial state; it must end like the timed one."""
    # Never the timed output: that run has already changed its resume journal.
    spec = {**spec, "output": str(work.root / "traced-output")}
    if spec["resume"] == "rerun":
        _prepare_rerun(work, spec)
    traced = work.child("trace", **spec)
    # The summary has no recovery_status without resume; the child then reports {}.
    timed = {"recovery_status": {}, **summary}
    different = [name for name in PARITY_FIELDS if traced["counts"][name] != timed[name]]
    if different:
        raise ProfileError(f"The traced run differs from the timed run in: {', '.join(different)}")
    return traced["traced_peak_bytes"]


def profile_archive(args: argparse.Namespace, work: Workspace) -> dict[str, Any]:
    if args.archive is not None:
        source = args.archive
        corpus: dict[str, Any] = {"kind": "local_archive", "bytes": source.stat().st_size}
    else:
        source = work.root / "synthetic.mbox"
        generated = work.child(
            "corpus", source=str(source), profile=args.profile, messages=args.messages,
            attachment_kib=args.attachment_kib,
        )
        corpus = {"kind": "synthetic", "profile": args.profile, "messages": args.messages, **generated}
        if args.profile == "attachment-heavy":
            corpus["attachment_kib"] = args.attachment_kib
    spec: dict[str, Any] = {
        "kind": "archive", "source": str(source), "output": str(work.root / "output"), "mode": args.mode,
        "bundles": args.bundles, "resume": args.resume, "preset": args.preset,
        "worker_timeout": args.worker_timeout, "max_message_mib": args.max_message_mib,
        "workers": args.workers,
    }
    before = source.stat()
    probes = [import_probe() for _ in range(IMPORT_PROBES)] if args.mode == "worker" else None
    if args.resume == "rerun":
        _prepare_rerun(work, spec)
    trial = work.child("trial", **spec)
    summary = trial["summary"]
    if args.trace_memory:
        summary["traced_peak_bytes"] = _trace_archive(work, spec, summary)
    after = source.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ProfileError("The archive changed during the run")
    if args.archive is None and summary["messages"] != args.messages:
        raise ProfileError(f"Expected {args.messages} messages, imported {summary['messages']}")
    document = {"corpus": corpus, **trial}
    if probes is not None:
        typical = statistics.median(probe["process_elapsed_seconds"] for probe in probes)
        launches = trial["substages"]["worker"]["run_worker"]["calls"]
        worker_wall = trial["exclusive_stages"]["worker_subprocess_wall"]["wall_seconds"]
        document["import_probes"] = {
            "samples": probes,
            "median_process_seconds": typical,
            "worker_launches": launches,
            "estimated_startup_seconds": typical * launches,
            # Overlapping start-ups are not a share of the importer's wait.
            "estimated_startup_share_of_worker_wall": (
                typical * launches / worker_wall if worker_wall and args.workers == 1 else None
            ),
        }
    if args.archive is not None:
        document["privacy_note"] = PRIVACY_NOTE
    return document


def profile_single(args: argparse.Namespace, work: Workspace) -> dict[str, Any]:
    inputs = work.root / "inputs"
    work.child("single-inputs", source=str(inputs))
    large = "synthetic-attachment-5mib.eml"
    scenarios = {
        **{f"convert/{Path(name).stem}": (name, "convert") for name in SINGLE_FIXTURES},
        "convert/synthetic-attachment-5mib": (large, "convert"),
        "bundle/synthetic-attachment-5mib": (large, "bundle"),
    }
    results = {}
    for number, (label, (name, operation)) in enumerate(scenarios.items()):
        spec = {
            "kind": "single", "source": str(inputs / name), "operation": operation, "preset": args.preset,
            "iterations": SINGLE_ITERATIONS,
        }
        trial = work.child("trial", output=str(work.root / f"single-{number}"), **spec)
        if args.trace_memory:
            traced = work.child("trace", output=str(work.root / f"single-{number}-traced"), **spec)
            trial["summary"]["traced_peak_bytes"] = traced["traced_peak_bytes"]
        results[label] = trial
    return {
        "corpus": {"kind": "single_message_fixtures", "iterations": SINGLE_ITERATIONS, "warmups": 1},
        "scenarios": results,
    }


def build_document(args: argparse.Namespace) -> dict[str, Any]:
    mode = "single-message" if args.single_message else args.mode
    with TemporaryDirectory(prefix="dead-letter-stage-profile-", dir=args.work_dir) as temporary:
        work = Workspace(Path(temporary).resolve(), private=args.archive is not None)
        measured = profile_single(args, work) if args.single_message else profile_archive(args, work)
    config: dict[str, Any] = {"preset": args.preset, "thread_mode": "structured", "trace_memory": args.trace_memory}
    if not args.single_message:
        config.update(
            bundles=args.bundles, resume=args.resume, max_message_mib=args.max_message_mib,
            worker_timeout_seconds=args.worker_timeout if mode == "worker" else None,
        )
        if mode == "worker":
            config["workers"] = args.workers
    return {
        "schema": SCHEMA, "mode": mode, "metadata": metadata_block(), "config": config, **measured,
        "notes": _notes(mode, args.resume, args.workers),
    }


# --------------------------------------------------------------------------
# Markdown
# --------------------------------------------------------------------------


def _seconds(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value:.2f} s" if abs(value) >= 1 else f"{value * 1000:.2f} ms"


def _size(value: int | None) -> str:
    if value is None:
        return "—"
    return f"{value / MIB:.1f} MiB" if value >= MIB else f"{value / KIB:.1f} KiB"


def _number(value: float | None, digits: int = 1) -> str:
    return "—" if value is None else f"{value:,.{digits}f}"


def _render_result(result: dict[str, Any]) -> list[str]:
    summary = result["summary"]
    messages = summary["messages"]
    rows = [
        ("Messages (succeeded / failed)", f"{messages:,} ({summary['succeeded']:,} / {summary['failed']:,})"),
        ("Input size", _size(summary["archive_bytes"])),
        ("Conversion wall", _seconds(summary["conversion_wall_seconds"])),
        ("Conversion CPU", _seconds(summary["conversion_cpu_seconds"])),
        ("Throughput", f"{_number(summary['msg_per_second'])} msg/s, {_number(summary['mb_per_second'], 2)} MB/s"),
        ("Importer peak RSS", _size(summary["importer_peak_rss_bytes"])),
        ("Importer RSS after imports", _size(summary["importer_rss_after_imports_bytes"])),
    ]
    if summary.get("reaped_worker_cpu_seconds") is not None:
        rows.append(("Worker CPU (all workers)", _seconds(summary["reaped_worker_cpu_seconds"])))
    if summary["largest_reaped_worker_peak_rss_bytes"] is not None:
        rows.append(("Largest worker peak RSS", _size(summary["largest_reaped_worker_peak_rss_bytes"])))
    if summary["traced_peak_bytes"] is not None:
        rows.append(("Traced allocation peak", _size(summary["traced_peak_bytes"])))
    if summary["scratch_staged_max_bytes"] is not None:
        rows.append(("Scratch staged max", _size(summary["scratch_staged_max_bytes"])))
    rows.append(("Final output", _size(summary["final_output_bytes"])))
    for label, field in (("Recovery status", "recovery_status"), ("Failure codes", "failure_codes")):
        if summary.get(field):
            rows.append((label, ", ".join(f"{key}: {value:,}" for key, value in summary[field].items())))
    out = ["| Metric | Value |", "|---|---:|", *(f"| {label} | {value} |" for label, value in rows)]
    probes = result.get("import_probes")
    if probes is not None:
        out.append(
            f"\nWorker start-up reference: {_seconds(probes['median_process_seconds'])} per process (median of "
            f"{len(probes['samples'])}), about {_seconds(probes['estimated_startup_seconds'])} for "
            f"{probes['worker_launches']:,} workers."
        )
    out += ["", "| Stage (exclusive) | Wall | % of wall | CPU | Wall per message |", "|---|---:|---:|---:|---:|"]
    out += [
        f"| {name} | {_seconds(stage['wall_seconds'])} | {stage['percent_of_wall']:.1f}% | "
        f"{_seconds(stage['cpu_seconds'])} | {_seconds(stage['wall_seconds'] / messages if messages else None)} |"
        for name, stage in result["exclusive_stages"].items()
    ]
    out += [
        "", "| Substage | Calls | Calls/msg | Inclusive wall | Exclusive wall | Exclusive CPU |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    out += [
        f"| {group}: {name} | {item['calls']:,} | {_number(item['calls_per_message'], 2)} | "
        f"{_seconds(item['inclusive_wall_seconds'])} | {_seconds(item['exclusive_wall_seconds'])} | "
        f"{_seconds(item['exclusive_cpu_seconds'])} |"
        for group, items in result["substages"].items() for name, item in items.items()
    ]
    return out


def render_markdown(document: dict[str, Any]) -> str:
    corpus, config, meta = document["corpus"], document["config"], document["metadata"]
    title = corpus.get("profile", corpus["kind"])
    out = [f"## Stage profile: {title}, {document['mode']}", ""]
    settings = [f"{key}={value}" for key, value in config.items() if value is not None]
    dirty = {True: " (dirty)", False: "", None: " (dirty state unknown)"}[meta["git_dirty"]]
    out += [
        f"Settings: {', '.join(settings)}. Python {meta['python']}, {meta['platform']}, "
        f"{meta['cpu'] or 'CPU unknown'}, git {(meta['git_sha'] or 'unknown')[:12]}{dirty}.",
        "",
    ]
    if "scenarios" in document:
        for name, result in document["scenarios"].items():
            out += [f"### {name}", "", *_render_result(result), ""]
    else:
        out += [*_render_result(document), ""]
    if "privacy_note" in document:
        out += [document["privacy_note"], ""]
    out += [f"- {note}" for note in document["notes"]]
    return "\n".join(out)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def positive_seconds(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("must be finite and positive")
    return number


def worker_count(value: str) -> int:
    """The effective worker count; argparse turns a ValueError into a usage error."""
    from dead_letter.core.mbox_isolation import resolve_workers

    return resolve_workers("auto" if value == "auto" else int(value), worker_mode=True)


def _is_private(argv: list[str]) -> bool:
    """Whether the raw arguments name an archive, even if they do not parse.

    argparse accepts abbreviations, and a mistyped flag still comes with a
    private path, so ``--arc``, ``-archive`` and ``--archve`` count as well.
    """
    names = (token.partition("=")[0].lstrip("-").lower() for token in argv if token.startswith("-"))
    return any(name == "a" or name.startswith("ar") for name in names)


class _Parser(argparse.ArgumentParser):
    """Withholds argparse's own messages, which repeat arguments, in private runs."""

    private = False

    def error(self, message: str) -> NoReturn:
        self.reject("invalid arguments (details withheld because of --archive)" if self.private else message)

    def reject(self, message: str) -> NoReturn:
        """Fail with a fixed message that never contains an argument's value."""
        super().error(message)


def build_parser(*, private: bool = False) -> _Parser:
    parser = _Parser(
        prog="profile_stages.py", description="Stage-level profiler for conversions and MBOX imports (manual).",
    )
    parser.private = private
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--profile", choices=PROFILES, help="deterministic synthetic MBOX")
    inputs.add_argument("--archive", type=Path, help="opt in to a local MBOX; read-only, aggregate output only")
    inputs.add_argument("--single-message", action="store_true", help="representative single-message conversions")
    parser.add_argument("--messages", type=positive_int, help="messages for --profile (default: 200)")
    parser.add_argument("--attachment-kib", type=positive_int, default=4096,
                        help="attachment size for attachment-heavy (default: 4096)")
    parser.add_argument("--mode", choices=("direct", "worker"), default="direct")
    parser.add_argument("--bundles", action="store_true", help="write bundles instead of flat Markdown")
    parser.add_argument("--resume", choices=("none", "fresh", "rerun"), default="none",
                        help="rerun profiles a second run over a completed resume directory")
    parser.add_argument("--preset", choices=("bare", "default"), default="default")
    parser.add_argument("--worker-timeout", type=positive_seconds, default=30.0, help="seconds per message")
    parser.add_argument("--workers", type=worker_count, metavar="N|auto",
                        help="workers to run at once with --mode worker, 1 to 32 or auto (default: 1)")
    parser.add_argument("--max-message-mib", type=positive_int, default=32)
    parser.add_argument("--trace-memory", action="store_true", help="add a separate tracemalloc run")
    parser.add_argument("--work-dir", type=Path, help="existing directory for temporary files")
    parser.add_argument("--json", type=Path, metavar="PATH", help="write the JSON document here")
    parser.add_argument("--markdown", action="store_true", help="print a Markdown summary to stdout")
    return parser


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = build_parser(private=_is_private(argv))
    args = parser.parse_args(argv)
    if args.messages is not None and args.profile is None:
        parser.reject("--messages applies only to --profile")
    args.messages = args.messages or 200
    if args.single_message and (args.mode != "direct" or args.bundles or args.resume != "none"):
        parser.reject("--mode, --bundles and --resume do not apply to --single-message")
    if args.workers is not None and args.mode != "worker":
        parser.reject("--workers applies only to --mode worker")
    args.workers = args.workers or 1
    if args.work_dir is not None and not args.work_dir.is_dir():
        parser.reject("--work-dir must be an existing directory")
    if args.json is not None:
        if args.json.is_dir() or not args.json.parent.is_dir():
            parser.reject("--json must name a file in an existing directory")
        # Checked again when writing; failing here saves a long run.
        if args.json.is_symlink() or (args.json.exists() and not args.json.is_file()):
            parser.reject("--json must be a regular file, not a link or device")
    if args.archive is not None:
        args.archive = args.archive.expanduser().resolve()
        if not args.archive.is_file():
            parser.reject("--archive must be an existing regular file")
        if args.resume != "none" and args.archive.suffix.lower() != ".mbox":
            parser.reject("--resume needs an archive with an .mbox suffix")
        if args.json is not None and args.json.exists() and args.json.samefile(args.archive):
            parser.reject("--json must not be the archive")
    return args


def _write_json_safely(
    dest: Path, text: str, archive: Path | None, archive_stat: os.stat_result | None = None,
) -> None:
    """Replace ``dest``'s content unless it is, or has become, the archive.

    A profile can run for minutes, so ``dest`` may no longer be the file that
    was checked at start-up. The open descriptor is checked, before truncation,
    against the archive as it is now and as it was (``archive_stat``).
    """
    if dest.is_symlink():  # O_NOFOLLOW does not exist on Windows
        raise ProfileError("--json must not be a symbolic link")
    flags = os.O_RDWR | os.O_CREAT
    for name in ("O_NOFOLLOW", "O_NONBLOCK", "O_BINARY"):
        flags |= getattr(os, name, 0)
    with os.fdopen(os.open(dest, flags, 0o666), "wb") as handle:
        opened = os.fstat(handle.fileno())
        if not stat.S_ISREG(opened.st_mode):
            raise ProfileError("--json must be a regular file")
        if archive is not None:
            known = [archive.stat(), *([] if archive_stat is None else [archive_stat])]
            if any(os.path.samestat(opened, item) for item in known):
                raise ProfileError("--json must not be the archive")
        os.ftruncate(handle.fileno(), 0)
        handle.write(text.encode("utf-8"))


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--_child-trial"]:
        return child_main(Path(argv[1]))
    try:
        return _run(argv)
    except ProfileError as exc:
        print(f"profile_stages.py: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        if not _is_private(argv):
            raise
        # The message or traceback could name the archive or the report.
        print(f"profile_stages.py: failed with {type(exc).__name__}", file=sys.stderr)
        return 1


def _run(argv: list[str]) -> int:
    args = parse_args(argv)
    archive_stat = None if args.archive is None else args.archive.stat()
    document = build_document(args)
    text = json.dumps(document, indent=2, allow_nan=False)
    if args.json is not None:
        _write_json_safely(args.json, text + "\n", args.archive, archive_stat)
    if args.markdown:
        print(render_markdown(document))
    elif args.json is None:
        print(text)
    if args.single_message:
        return 0
    summary = document["summary"]
    # Real archives can hold unreadable messages; a synthetic one must not.
    return 1 if summary["archive_errors"] or (summary["failed"] and args.archive is None) else 0


if __name__ == "__main__":
    raise SystemExit(main())
