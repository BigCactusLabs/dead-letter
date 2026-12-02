"""Smoke test for the manual runtime/memory benchmark (benchmarks/perf.py).

Runs the harness at its smallest settings on one tiny scenario. It checks the
JSON schema and the rendered tables, never timing thresholds.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "benchmarks" / "perf.py"


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_perf_harness_writes_json_and_renders_tables(tmp_path: Path) -> None:
    out = tmp_path / "perf.json"
    proc = _run(
        "--scenario",
        "convert/plain",
        "--processes",
        "2",
        "--values",
        "1",
        "--warmups",
        "0",
        "--loops",
        "1",
        "--memory-processes",
        "1",
        "--json",
        str(out),
    )
    assert proc.returncode == 0, proc.stderr

    doc = json.loads(out.read_text(encoding="utf-8"))
    assert doc["schema"] == "dead-letter-perf/1"
    meta = doc["metadata"]
    for key in (
        "timestamp",
        "python",
        "platform",
        "cpu",
        "git_sha",
        "git_dirty",
        "versions",
        "settings",
    ):
        assert key in meta
    assert meta["settings"]["processes"] == 2
    assert meta["settings"]["timer"] == "time.perf_counter_ns"
    assert "dead-letter" in meta["versions"]

    assert list(doc["scenarios"]) == ["convert/plain"]
    scenario = doc["scenarios"]["convert/plain"]
    assert scenario["loops"] == 1
    assert scenario["gc_enabled"] is True
    assert [len(values) for values in scenario["raw_ns_per_op"]] == [1, 1]
    stats = scenario["time_ns_per_op"]
    assert stats["n"] == 2
    assert (
        stats["min"] <= stats["p10"] <= stats["median"] <= stats["p90"] <= stats["max"]
    )
    assert all(value > 0 for values in scenario["raw_ns_per_op"] for value in values)
    assert scenario["throughput_msg_per_s"]["median"] > 0
    memory = scenario["memory"]
    assert (
        len(memory["tracemalloc_peak_bytes"]) == 1
        and memory["tracemalloc_peak_bytes"][0] > 0
    )
    # ru_maxrss is unavailable on Windows and reported as null there.
    if sys.platform != "win32":
        assert memory["rss_peak_bytes"][0] >= memory["rss_before_call_bytes"][0] > 0

    lines = proc.stdout.splitlines()
    assert lines[0].startswith("| Scenario | Median | p10–p90 |")
    assert any(line.startswith("| convert/plain |") for line in lines)

    compare = _run("--compare", str(out), str(out))
    assert compare.returncode == 0, compare.stderr
    row = next(
        line
        for line in compare.stdout.splitlines()
        if line.startswith("| convert/plain |")
    )
    # Identical inputs: ratio 1.00x and no significant difference.
    assert "| 1.00× | no |" in row


def test_perf_harness_rejects_unknown_scenario() -> None:
    proc = _run("--scenario", "no-such-scenario", "--loops", "1")
    assert proc.returncode != 0
    assert "No scenario matches" in proc.stderr


def _load_perf():
    import importlib.util

    spec = importlib.util.spec_from_file_location("dead_letter_perf_bench", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_resume_rerun_timed_operation_is_only_the_public_call(
    tmp_path: Path, monkeypatch
) -> None:
    perf = _load_perf()
    scenario = perf.SCENARIOS["mbox/resume-rerun"]
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    source = scenario.build(inputs)
    parts = perf._operation(scenario, source)
    setup, op = parts[0], parts[1]

    target = tmp_path / "run"
    target.mkdir()
    setup(target)

    scans: list[Path] = []
    real_tree_bytes = perf._tree_bytes
    monkeypatch.setattr(
        perf, "_tree_bytes", lambda root: scans.append(root) or real_tree_bytes(root)
    )
    # The timed and traced callable must not scan the output tree.
    observed = op(target)
    assert scans == []
    assert observed["recovery_status"] == {"reused": scenario.messages}


def test_resume_rerun_reports_tree_bytes_from_untimed_observation(
    tmp_path: Path,
) -> None:
    perf = _load_perf()
    scenario = perf.SCENARIOS["mbox/resume-rerun"]
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    source = scenario.build(inputs)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    observed = perf._observation(*perf._operation(scenario, source), scratch)
    assert observed["recovery_status"] == {"reused": scenario.messages}
    assert observed["output_tree_bytes_before"] > 0
    assert observed["output_tree_bytes_after"] >= observed["output_tree_bytes_before"]
