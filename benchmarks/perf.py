#!/usr/bin/env python3
"""Runtime and memory benchmark for dead-letter (manual, opt-in).

Times the public conversion API on synthetic inputs and records memory:

* **convert/**      — single-message `convert()` over repository fixtures
                      (plain, HTML, threaded, newsletter).
* **attachment/**   — 5 and 25 MB generated base64 attachments: Markdown via
                      `convert()` (payload not decoded) versus a bundle via
                      `convert_to_bundle(source_handling="copy")` (payload
                      decoded and written).
* **adversarial/**  — worst-case shapes the core guards against: deep HTML
                      nesting, many signature siblings, indentation-sentinel
                      and whitespace runs.
* **mbox/**         — `convert_mbox()` streaming throughput, a fresh resumable
                      run, and a resume rerun over a completed journal.

Every timing value comes from a fresh child process (pyperf's method without
depending on pyperf): one calibration child picks the inner loop count, then
each worker child runs discarded warm-ups and timed values with
`time.perf_counter_ns`. GC stays enabled and is recorded. Memory comes from
separate children: tracemalloc peak around one call, and `ru_maxrss` of a
fresh child that runs one call.

All inputs are synthetic and generated deterministically into a temporary
directory; nothing is fetched. This is not part of CI or `scripts/verify.py`.

Usage:
    uv run python benchmarks/perf.py                     # full run (20 processes per scenario)
    uv run python benchmarks/perf.py --quick             # 5 processes, shorter values
    uv run python benchmarks/perf.py --scenario 'convert/*' --json before.json
    uv run python benchmarks/perf.py --compare before.json after.json
    uv run python benchmarks/perf.py --list
"""

from __future__ import annotations

import argparse
import fnmatch
import gc
import json
import os
import platform
import random
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from email.message import EmailMessage
from enum import Enum
from pathlib import Path
from typing import Any, Callable

# dead-letter core lives in src/; make it importable when run from the repo root.
REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
SCHEMA = "dead-letter-perf/1"
SEED = 323
MIB = 1024 * 1024
# Indentation sentinel format used by core/text_conversation.py. Text that
# already contains it forces the sentinel search past its default value.
_SENTINEL_PREFIX = "\ue000dead-letter-indent-"
_SENTINEL_SUFFIX = "\ue001"


# --------------------------------------------------------------------------
# Scenarios
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Scenario:
    name: str
    description: str
    kind: str  # convert | bundle | mbox | mbox-resume-fresh | mbox-resume-rerun
    build: Callable[[Path], Path]  # writes the input into a work dir, returns its path
    options: dict[str, Any] = field(default_factory=dict)
    messages: int = 1  # messages per operation, for throughput


def _fixture(name: str) -> Callable[[Path], Path]:
    def build(work: Path) -> Path:
        target = work / name
        shutil.copyfile(FIXTURES_DIR / name, target)
        return target

    return build


def _message(subject: str) -> EmailMessage:
    message = EmailMessage()
    message["From"] = "Sender <sender@example.test>"
    message["To"] = "Recipient <recipient@example.test>"
    message["Subject"] = subject
    message["Date"] = "Mon, 02 Mar 2026 09:00:00 +0000"
    message["Message-ID"] = f"<{subject.replace(' ', '-').lower()}@example.test>"
    return message


def _write(work: Path, name: str, message: EmailMessage) -> Path:
    target = work / name
    target.write_bytes(bytes(message))
    return target


def _attachment(megabytes: int) -> Callable[[Path], Path]:
    def build(work: Path) -> Path:
        message = _message(f"Synthetic {megabytes} MB attachment")
        message.set_content("A synthetic message carrying one binary attachment.\n")
        payload = random.Random(SEED).randbytes(megabytes * MIB)
        message.add_attachment(
            payload,
            maintype="application",
            subtype="octet-stream",
            filename=f"synthetic-{megabytes}mb.bin",
        )
        message.set_boundary(f"synthetic-mixed-{megabytes}")
        return _write(work, f"attachment-{megabytes}mb.eml", message)

    return build


def _html(name: str, markup: str) -> Callable[[Path], Path]:
    def build(work: Path) -> Path:
        message = _message(f"Synthetic {name}")
        message.set_content(markup, subtype="html")
        return _write(work, f"{name}.eml", message)

    return build


def _plain(name: str, text: Callable[[], str]) -> Callable[[Path], Path]:
    def build(work: Path) -> Path:
        message = _message(f"Synthetic {name}")
        message.set_content(text())
        return _write(work, f"{name}.eml", message)

    return build


def _sentinel_text() -> str:
    lines = [f"  {_SENTINEL_PREFIX}{i}{_SENTINEL_SUFFIX}" for i in range(10_000)]
    return (
        "  Indented lead\n"
        + "\n".join(lines)
        + "\n\nOn Thu someone wrote:\n>   Quoted indented line\n"
    )


def _whitespace_text() -> str:
    return (
        "Start"
        + " " * 200_000
        + "middle\n"
        + "\n" * 50_000
        + " \t" * 50_000
        + "end\n\nOn Thu someone wrote:\n> quoted\n"
    )


MBOX_MESSAGES = 100
MBOX_SOURCES = (
    "plaintext__standup-thread.eml",
    "html-only__ci-alert.eml",
    "gmail-html__webhook-thread-4.eml",
    "newsletter__acme-weekly.eml",
)


def _mbox(work: Path) -> Path:
    """Cycle the representative fixtures into one mboxrd-style archive."""
    target = work / "synthetic.mbox"
    bodies = [
        (FIXTURES_DIR / name).read_bytes().replace(b"\r\n", b"\n")
        for name in MBOX_SOURCES
    ]
    with target.open("xb") as out:
        for index in range(MBOX_MESSAGES):
            body = bodies[index % len(bodies)]
            out.write(b"From sender@example.test Thu Jun 11 00:38:38 2020\n")
            out.write(body.replace(b"\nFrom ", b"\n>From "))
            if not body.endswith(b"\n"):
                out.write(b"\n")
            out.write(b"\n")
    return target


_SIGNATURE_OPTIONS = {
    "strip_signatures": True,
    "strip_signature_images": True,
    "strip_tracking_pixels": True,
}

SCENARIOS: dict[str, Scenario] = {
    s.name: s
    for s in (
        Scenario(
            "convert/plain",
            "plaintext__parking-notice.eml, default options",
            "convert",
            _fixture("plaintext__parking-notice.eml"),
        ),
        Scenario(
            "convert/html",
            "html-only__ci-alert.eml, default options",
            "convert",
            _fixture("html-only__ci-alert.eml"),
        ),
        Scenario(
            "convert/thread",
            "gmail-html__webhook-thread-4.eml, structured thread mode",
            "convert",
            _fixture("gmail-html__webhook-thread-4.eml"),
            {"thread_mode": "structured"},
        ),
        Scenario(
            "convert/newsletter",
            "newsletter__acme-weekly.eml, image stripping on",
            "convert",
            _fixture("newsletter__acme-weekly.eml"),
            {"strip_signature_images": True, "strip_tracking_pixels": True},
        ),
        Scenario(
            "attachment/5mb-markdown",
            "5 MB base64 attachment, convert() (payload not decoded)",
            "convert",
            _attachment(5),
        ),
        Scenario(
            "attachment/5mb-bundle",
            "5 MB base64 attachment, convert_to_bundle(copy) (payload decoded, written)",
            "bundle",
            _attachment(5),
        ),
        Scenario(
            "attachment/25mb-markdown",
            "25 MB base64 attachment, convert() (payload not decoded)",
            "convert",
            _attachment(25),
        ),
        Scenario(
            "attachment/25mb-bundle",
            "25 MB base64 attachment, convert_to_bundle(copy) (payload decoded, written)",
            "bundle",
            _attachment(25),
        ),
        Scenario(
            "adversarial/deep-nesting",
            "4,000 nested <div> elements",
            "convert",
            _html("deep-nesting", "<div>" * 4000 + "deep" + "</div>" * 4000),
        ),
        Scenario(
            "adversarial/signature-siblings",
            "2,500 adjacent gmail_signature spans, signature stripping on",
            "convert",
            _html(
                "signature-siblings",
                '<span class="gmail_signature"></span>' * 2500
                + '<img src="cid:trailing.png">',
            ),
            _SIGNATURE_OPTIONS,
        ),
        Scenario(
            "adversarial/indent-sentinels",
            "10,000 lines that collide with the indentation sentinel",
            "convert",
            _plain("indent-sentinels", _sentinel_text),
        ),
        Scenario(
            "adversarial/whitespace-runs",
            "200,000-space, 50,000-newline and 100,000-char tab/space runs",
            "convert",
            _plain("whitespace-runs", _whitespace_text),
        ),
        Scenario(
            "mbox/stream",
            f"convert_mbox() over {MBOX_MESSAGES} messages, no resume",
            "mbox",
            _mbox,
            messages=MBOX_MESSAGES,
        ),
        Scenario(
            "mbox/resume-fresh",
            f"convert_mbox(resume=True) first run, {MBOX_MESSAGES} messages",
            "mbox-resume-fresh",
            _mbox,
            messages=MBOX_MESSAGES,
        ),
        Scenario(
            "mbox/resume-rerun",
            f"convert_mbox(resume=True) rerun over a completed journal, {MBOX_MESSAGES} messages",
            "mbox-resume-rerun",
            _mbox,
            messages=MBOX_MESSAGES,
        ),
    )
}


def select(patterns: list[str] | None) -> list[Scenario]:
    if not patterns:
        return list(SCENARIOS.values())
    chosen = [
        s
        for s in SCENARIOS.values()
        if any(
            p == s.name
            or fnmatch.fnmatchcase(s.name, p)
            or s.name.startswith(p.rstrip("/") + "/")
            for p in patterns
        )
    ]
    if not chosen:
        sys.exit(f"No scenario matches {patterns}. Use --list to see names.")
    return chosen


# --------------------------------------------------------------------------
# Child process: one scenario, one measurement mode
# --------------------------------------------------------------------------


def _tree_bytes(root: Path) -> int:
    return sum(p.stat().st_size for p in root.rglob("*") if p.is_file())


def _operation(
    scenario: Scenario, source: Path
) -> tuple[
    Callable[[Path], None],
    Callable[[Path], dict[str, Any]],
    Callable[[Path], dict[str, Any]],
]:
    """Return (untimed setup, timed operation, untimed observation).

    Each operation gets a fresh empty directory. The observation runs only in
    a separate untimed, untraced pass (see `_observation`), never around a
    timed or traced call, once per scenario of a kind in `_OBSERVED_KINDS`.
    """
    from dead_letter.core import (
        ConvertOptions,
        convert,
        convert_mbox,
        convert_to_bundle,
    )

    options = ConvertOptions(**scenario.options)

    def nothing(_: Path) -> None:
        return None

    def no_observation(_: Path) -> dict[str, Any]:
        return {}

    if scenario.kind == "convert":

        def op(target: Path) -> dict[str, Any]:
            result = convert(source, output=target / "out.md", options=options)
            if not result.success:
                raise RuntimeError(f"conversion failed: {result.error}")
            return {}

        return nothing, op, no_observation

    if scenario.kind == "bundle":

        def op(target: Path) -> dict[str, Any]:
            result = convert_to_bundle(
                source, bundle_root=target, options=options, source_handling="copy"
            )
            if not result.success:
                raise RuntimeError(f"bundle conversion failed: {result.error}")
            return {}

        return nothing, op, no_observation

    def run_mbox(target: Path, resume: bool) -> dict[str, Any]:
        statuses: dict[str, int] = {}
        converted = 0
        for item in convert_mbox(
            source, output=target / "out", options=options, resume=resume
        ):
            if item.mbox is None or not item.success:
                raise RuntimeError(f"MBOX conversion failed: {item.error}")
            converted += 1
            status = str((item.recovery or {}).get("status", "none"))
            statuses[status] = statuses.get(status, 0) + 1
        if converted != scenario.messages:
            raise RuntimeError(
                f"expected {scenario.messages} messages, converted {converted}"
            )
        return {"recovery_status": statuses}

    if scenario.kind == "mbox":
        return nothing, lambda target: run_mbox(target, False), no_observation
    if scenario.kind == "mbox-resume-fresh":
        return nothing, lambda target: run_mbox(target, True), no_observation
    if scenario.kind == "mbox-resume-rerun":

        def prime(target: Path) -> None:
            run_mbox(target, True)

        def tree(target: Path) -> dict[str, Any]:
            # Only the final tree is observable through the public API; bytes
            # written to temporary files and removed again are not counted.
            return {"output_tree_bytes": _tree_bytes(target)}

        return prime, lambda target: run_mbox(target, True), tree
    raise ValueError(f"unknown scenario kind {scenario.kind}")


def _run_ops(setup, op, scratch: Path, count: int) -> tuple[int, dict[str, Any]]:
    """Run `count` operations, timing only `op`; return total ns and the last result."""
    total, result = 0, {}
    for _ in range(count):
        target = Path(tempfile.mkdtemp(dir=scratch))
        setup(target)
        started = time.perf_counter_ns()
        result = op(target)
        total += time.perf_counter_ns() - started
        shutil.rmtree(target)
    return total, result


# Kinds whose final output tree is measured by one extra untimed run per scenario.
_OBSERVED_KINDS = {"mbox-resume-rerun"}


def _observation(setup, op, observe, scratch: Path) -> dict[str, Any]:
    """One extra untimed, untraced operation that records what it observed."""
    target = Path(tempfile.mkdtemp(dir=scratch))
    setup(target)
    before = observe(target)
    observed = op(target)
    after = observe(target)
    shutil.rmtree(target)
    observed.update({f"{key}_before": value for key, value in before.items()})
    observed.update({f"{key}_after": value for key, value in after.items()})
    return observed


def _maxrss_bytes() -> int | None:
    try:
        import resource
    except ImportError:  # Windows
        return None
    value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # macOS reports bytes; Linux and the BSDs report KiB.
    return int(value) if sys.platform == "darwin" else int(value) * 1024


def child(spec: dict[str, Any]) -> dict[str, Any]:
    scenario = SCENARIOS[spec["scenario"]]
    source = Path(spec["source"])
    scratch = Path(tempfile.mkdtemp(dir=spec["scratch"]))
    out: dict[str, Any] = {
        "gc_enabled": gc.isenabled(),
        "gc_threshold": list(gc.get_threshold()),
    }
    try:
        mode = spec["mode"]
        setup, op, observe = _operation(scenario, source)
        if mode == "rss":
            # Fresh process: the high-water mark before the call covers the
            # interpreter, imports and setup; nothing else has run yet.
            target = Path(tempfile.mkdtemp(dir=scratch))
            setup(target)
            out["rss_before_call_bytes"] = _maxrss_bytes()
            op(target)
            out["rss_peak_bytes"] = _maxrss_bytes()
            return out

        if mode == "tracemalloc":
            import tracemalloc

            _run_ops(setup, op, scratch, 1)  # warm lazy imports and caches untraced
            target = Path(tempfile.mkdtemp(dir=scratch))
            setup(target)
            tracemalloc.start()
            tracemalloc.reset_peak()
            op(target)
            out["tracemalloc_peak_bytes"] = tracemalloc.get_traced_memory()[1]
            tracemalloc.stop()
            return out

        if mode == "calibrate":
            _run_ops(setup, op, scratch, 1)
            loops = 1
            while True:
                total, observed = _run_ops(setup, op, scratch, loops)
                if total >= spec["min_time_ns"] or loops >= spec["max_loops"]:
                    break
                estimate = int(loops * spec["min_time_ns"] / max(total, 1)) + 1
                loops = min(spec["max_loops"], max(loops * 2, estimate))
            out.update(loops=loops, observed=observed)
            return out

        if mode == "time":
            loops = spec["loops"]
            for _ in range(spec["warmups"]):
                _run_ops(setup, op, scratch, loops)
            values, observed = [], {}
            for _ in range(spec["values"]):
                total, observed = _run_ops(setup, op, scratch, loops)
                values.append(total / loops)
            out.update(values_ns=values, observed=observed)
            return out

        if mode == "observe":
            out["observed"] = _observation(setup, op, observe, scratch)
            return out
        raise ValueError(f"unknown mode {mode}")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def spawn(spec: dict[str, Any]) -> dict[str, Any]:
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            str(Path(__file__).resolve()),
            "--_child",
            json.dumps(spec),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"{spec['scenario']} ({spec['mode']}) child failed:\n{proc.stderr.strip()}"
        )
    return json.loads(proc.stdout.strip().splitlines()[-1])


# --------------------------------------------------------------------------
# Parent: orchestration, statistics, metadata
# --------------------------------------------------------------------------


def summarize(values: list[float]) -> dict[str, float | int | None]:
    ordered = sorted(values)
    if len(ordered) >= 2:
        deciles = statistics.quantiles(ordered, n=10, method="inclusive")
        p10, p90 = deciles[0], deciles[8]
        stdev: float | None = statistics.stdev(ordered)
    else:
        p10 = p90 = ordered[0]
        stdev = None
    return {
        "n": len(ordered),
        "median": statistics.median(ordered),
        "p10": p10,
        "p90": p90,
        "min": ordered[0],
        "max": ordered[-1],
        "mean": statistics.fmean(ordered),
        "stdev": stdev,
    }


def _median_or_none(values: list[int | None]) -> float | None:
    present = [v for v in values if v is not None]
    return statistics.median(present) if present else None


def _command(*args: str) -> str | None:
    try:
        proc = subprocess.run(
            list(args), capture_output=True, text=True, check=False, timeout=10
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def _cpu() -> str | None:
    if sys.platform == "darwin":
        value = _command("sysctl", "-n", "machdep.cpu.brand_string")
        if value:
            return value
    cpuinfo = Path("/proc/cpuinfo")
    if cpuinfo.exists():
        for line in cpuinfo.read_text(errors="replace").splitlines():
            if line.lower().startswith(("model name", "hardware")):
                return line.split(":", 1)[1].strip()
    return platform.processor() or None


def _versions() -> dict[str, str | None]:
    from importlib import metadata

    found: dict[str, str | None] = {}
    for name in (
        "dead-letter",
        "mail-parser",
        "mail-parser-reply",
        "html-to-markdown",
        "nh3",
        "selectolax",
        "pyyaml",
        "icalendar",
    ):
        try:
            found[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            found[name] = None
    return found


def metadata_block(settings: dict[str, Any]) -> dict[str, Any]:
    sha = _command("git", "-C", str(REPO_ROOT), "rev-parse", "HEAD")
    status = _command(
        "git", "-C", str(REPO_ROOT), "status", "--porcelain", "--untracked-files=no"
    )
    return {
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "python": platform.python_version(),
        "implementation": platform.python_implementation(),
        "platform": platform.platform(),
        "machine": platform.machine(),
        "cpu": _cpu(),
        "cpu_count": os.cpu_count(),
        "git_sha": sha,
        "git_dirty": None if status is None else bool(status),
        "versions": _versions(),
        "settings": settings,
    }


def _jsonable_options(options: dict[str, Any]) -> dict[str, Any]:
    from dead_letter.core import ConvertOptions

    full = asdict(ConvertOptions(**options))
    return {k: (v.value if isinstance(v, Enum) else v) for k, v in full.items()}


def run_scenario(
    scenario: Scenario, work: Path, settings: dict[str, Any]
) -> dict[str, Any]:
    inputs = work / "inputs" / scenario.name.replace("/", "__")
    inputs.mkdir(parents=True)
    source = scenario.build(inputs)
    input_bytes = source.stat().st_size
    scratch = work / "scratch"
    scratch.mkdir(exist_ok=True)
    base = {"scenario": scenario.name, "source": str(source), "scratch": str(scratch)}

    gc_states: list[bool] = []
    if settings["loops"]:
        loops, observed = settings["loops"], {}
    else:
        calibration = spawn(
            {
                **base,
                "mode": "calibrate",
                "min_time_ns": int(settings["min_time"] * 1e9),
                "max_loops": settings["max_loops"],
            }
        )
        loops, observed = calibration["loops"], calibration["observed"]
        gc_states.append(calibration["gc_enabled"])

    raw: list[list[float]] = []
    for index in range(settings["processes"]):
        print(
            f"  {scenario.name}: process {index + 1}/{settings['processes']}",
            file=sys.stderr,
        )
        result = spawn(
            {
                **base,
                "mode": "time",
                "loops": loops,
                "warmups": settings["warmups"],
                "values": settings["values"],
            }
        )
        raw.append(result["values_ns"])
        observed = result["observed"] or observed
        gc_states.append(result["gc_enabled"])
    if scenario.kind in _OBSERVED_KINDS:
        observed = {**observed, **spawn({**base, "mode": "observe"})["observed"]}

    traced: list[int | None] = []
    rss_peak: list[int | None] = []
    rss_before: list[int | None] = []
    for _ in range(settings["memory_processes"]):
        traced.append(spawn({**base, "mode": "tracemalloc"})["tracemalloc_peak_bytes"])
        rss = spawn({**base, "mode": "rss"})
        rss_peak.append(rss["rss_peak_bytes"])
        rss_before.append(rss["rss_before_call_bytes"])
    shutil.rmtree(inputs)

    time_stats = summarize([v for process in raw for v in process])
    return {
        "description": scenario.description,
        "kind": scenario.kind,
        "options": _jsonable_options(scenario.options),
        "input_bytes": input_bytes,
        "messages_per_op": scenario.messages,
        "loops": loops,
        "gc_enabled": all(gc_states),
        "raw_ns_per_op": raw,
        "time_ns_per_op": time_stats,
        "throughput_msg_per_s": {
            "median": scenario.messages * 1e9 / time_stats["median"]
            if time_stats["median"]
            else None,
            "best": scenario.messages * 1e9 / time_stats["min"]
            if time_stats["min"]
            else None,
        },
        "memory": {
            "tracemalloc_peak_bytes": traced,
            "rss_peak_bytes": rss_peak,
            "rss_before_call_bytes": rss_before,
            "tracemalloc_peak_bytes_median": _median_or_none(traced),
            "rss_peak_bytes_median": _median_or_none(rss_peak),
        },
        "observed": observed,
    }


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------


def fmt_time(ns: float | None) -> str:
    if ns is None:
        return "—"
    if ns >= 1e9:
        return f"{ns / 1e9:.2f} s"
    if ns >= 1e6:
        return f"{ns / 1e6:.2f} ms"
    return f"{ns / 1e3:.1f} µs"


def fmt_bytes(value: float | None) -> str:
    return "—" if value is None else f"{value / MIB:.1f} MiB"


def fmt_rate(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value:,.0f}" if value >= 100 else f"{value:,.1f}"


def render(doc: dict[str, Any]) -> str:
    meta = doc["metadata"]
    settings = meta["settings"]
    out = [
        "| Scenario | Median | p10–p90 | Min | msg/s (median) | tracemalloc peak | RSS peak | Values × loops |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for name, s in doc["scenarios"].items():
        t = s["time_ns_per_op"]
        m = s["memory"]
        out.append(
            f"| {name} | {fmt_time(t['median'])} | {fmt_time(t['p10'])}–{fmt_time(t['p90'])} | "
            f"{fmt_time(t['min'])} | {fmt_rate(s['throughput_msg_per_s']['median'])} | "
            f"{fmt_bytes(m['tracemalloc_peak_bytes_median'])} | {fmt_bytes(m['rss_peak_bytes_median'])} | "
            f"{t['n']} × {s['loops']} |"
        )
    dirty = {True: " (dirty)", False: "", None: " (dirty state unknown)"}[
        meta["git_dirty"]
    ]
    gc_on = all(s["gc_enabled"] for s in doc["scenarios"].values())
    out.append(
        f"\n_Times are per operation. {settings['processes']} processes × {settings['values']} values "
        f"({settings['warmups']} warm-up discarded per process); GC enabled: {gc_on}. "
        f"Memory: median of {settings['memory_processes']} fresh child(ren) per mode. "
        f"Python {meta['python']}, {meta['platform']}, {meta['cpu'] or 'CPU unknown'}, "
        f"dead-letter {meta['versions'].get('dead-letter')}, git {(meta['git_sha'] or 'unknown')[:12]}{dirty}._"
    )
    return "\n".join(out)


def _ratio(a: float | None, b: float | None) -> str:
    if not a or b is None:
        return "—"
    return f"{b / a:.2f}×"


def _short_sha(doc: dict[str, Any]) -> str:
    return (doc["metadata"].get("git_sha") or "unknown")[:12]


def render_compare(a: dict[str, Any], b: dict[str, Any]) -> str:
    out = [
        "| Scenario | A median | B median | B/A | Significant | A tracemalloc | B tracemalloc | B/A |",
        "|---|---:|---:|---:|:--:|---:|---:|---:|",
    ]
    for name in (n for n in a["scenarios"] if n in b["scenarios"]):
        ta, tb = (
            a["scenarios"][name]["time_ns_per_op"],
            b["scenarios"][name]["time_ns_per_op"],
        )
        spread = max(ta["p90"] - ta["p10"], tb["p90"] - tb["p10"])
        significant = "yes" if abs(tb["median"] - ta["median"]) > spread else "no"
        ma = a["scenarios"][name]["memory"]["tracemalloc_peak_bytes_median"]
        mb = b["scenarios"][name]["memory"]["tracemalloc_peak_bytes_median"]
        out.append(
            f"| {name} | {fmt_time(ta['median'])} | {fmt_time(tb['median'])} | {_ratio(ta['median'], tb['median'])} | "
            f"{significant} | {fmt_bytes(ma)} | {fmt_bytes(mb)} | {_ratio(ma, mb)} |"
        )
    notes = [
        '\n_B/A below 1.00× means B is faster or smaller. "no" means the median difference is '
        "smaller than the wider p10–p90 spread of the two runs._"
    ]
    only = sorted(set(a["scenarios"]) ^ set(b["scenarios"]))
    if only:
        notes.append(f"_Not in both runs: {', '.join(only)}._")
    for key in ("python", "platform", "cpu"):
        if a["metadata"].get(key) != b["metadata"].get(key):
            notes.append(
                f"_Warning: {key} differs ({a['metadata'].get(key)} vs {b['metadata'].get(key)})._"
            )
    notes.append(f"_A: git {_short_sha(a)}; B: git {_short_sha(b)}._")
    return "\n".join(out) + "\n" + "\n".join(notes)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def main() -> None:
    if len(sys.argv) == 3 and sys.argv[1] == "--_child":
        print(json.dumps(child(json.loads(sys.argv[2]))))
        return

    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument(
        "--quick",
        action="store_true",
        help="5 processes, 0.05 s minimum value, 1 memory child per mode",
    )
    ap.add_argument(
        "--scenario",
        action="append",
        metavar="PATTERN",
        help="name, group prefix (convert) or glob ('adversarial/*'); repeatable",
    )
    ap.add_argument(
        "--processes",
        type=int,
        help="timing processes per scenario (default 20, quick 5)",
    )
    ap.add_argument(
        "--values", type=int, default=3, help="timed values per process (default 3)"
    )
    ap.add_argument(
        "--warmups",
        type=int,
        default=1,
        help="discarded values per process (default 1)",
    )
    ap.add_argument(
        "--min-time",
        type=float,
        help="calibrated minimum seconds per value (default 0.1, quick 0.05)",
    )
    ap.add_argument(
        "--max-loops",
        type=int,
        default=10_000,
        help="calibration cap on operations per value",
    )
    ap.add_argument(
        "--loops", type=int, help="fixed operations per value; skips calibration"
    )
    ap.add_argument(
        "--memory-processes",
        type=int,
        help="fresh children per memory mode (default 3, quick 1)",
    )
    ap.add_argument(
        "--json",
        type=Path,
        help="output JSON path (default: a new file under the temp directory)",
    )
    ap.add_argument(
        "--compare",
        nargs=2,
        type=Path,
        metavar=("A.json", "B.json"),
        help="print a before/after table for two result files and exit",
    )
    ap.add_argument("--list", action="store_true", help="list scenarios and exit")
    args = ap.parse_args()

    if args.list:
        for s in SCENARIOS.values():
            print(f"{s.name:32} {s.description}")
        return
    if args.compare:
        docs = [json.loads(p.read_text(encoding="utf-8")) for p in args.compare]
        for path, doc in zip(args.compare, docs):
            if doc.get("schema") != SCHEMA:
                sys.exit(f"{path} is not a {SCHEMA} result")
        print(render_compare(*docs))
        return

    settings = {
        "quick": args.quick,
        "processes": args.processes or (5 if args.quick else 20),
        "values": args.values,
        "warmups": args.warmups,
        "min_time": args.min_time
        if args.min_time is not None
        else (0.05 if args.quick else 0.1),
        "max_loops": args.max_loops,
        "loops": args.loops,
        "memory_processes": args.memory_processes
        if args.memory_processes is not None
        else (1 if args.quick else 3),
        "timer": "time.perf_counter_ns",
        "child_flags": ["-I"],
        "seed": SEED,
    }
    if settings["processes"] < 1 or settings["values"] < 1 or settings["warmups"] < 0:
        sys.exit("--processes and --values must be >= 1, --warmups >= 0")
    if settings["loops"] is not None and settings["loops"] < 1:
        sys.exit("--loops must be >= 1")
    if settings["memory_processes"] < 0:
        sys.exit("--memory-processes must be >= 0")
    scenarios = select(args.scenario)

    doc: dict[str, Any] = {
        "schema": SCHEMA,
        "metadata": metadata_block(settings),
        "scenarios": {},
    }
    with tempfile.TemporaryDirectory(prefix="dead-letter-perf-") as td:
        for scenario in scenarios:
            print(f"{scenario.name} ...", file=sys.stderr)
            doc["scenarios"][scenario.name] = run_scenario(scenario, Path(td), settings)

    if args.json:
        json_path = args.json
    else:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        json_path = (
            Path(tempfile.gettempdir()) / "dead-letter-perf" / f"perf-{stamp}.json"
        )
    json_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    print(render(doc))
    print(f"\nJSON: {json_path}", file=sys.stderr)


if __name__ == "__main__":
    main()
