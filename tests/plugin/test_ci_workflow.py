"""Confirm CI delegates plugin checks to the same commands used locally."""
from pathlib import Path
import re
import sys
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[2]
CI_PATH = ROOT / ".github/workflows/ci.yml"
with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
    import verify


def plugin_commands():
    jobs = yaml.safe_load(CI_PATH.read_text(encoding="utf-8"))["jobs"]
    assert "needs" not in jobs["plugin"], "plugin CI must run independently"
    step = next(step for step in jobs["plugin"]["steps"] if step.get("run") == "python scripts/verify.py full --suite plugin")
    assert step.get("env", {}).get("GH_TOKEN") == "${{ github.token }}"
    return dict(verify.source_commands("full", ["plugin"]))


def test_ci_includes_plugin_tests_step():
    assert plugin_commands()["plugin-tests"] == [
        "uv", "run", "--locked", "--no-sync", "pytest", "-n", "auto", "--dist=worksteal", "-q", "tests/plugin",
    ]


def test_ci_deduplicates_ubuntu_mbox_matrix_and_uses_pr_concurrency():
    ci = yaml.safe_load(CI_PATH.read_text(encoding="utf-8"))
    assert ci["concurrency"]["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"
    mcpb = ci["jobs"]["mcpb"]
    mbox_step = next(step for step in mcpb["steps"] if step.get("name") == "MBOX and streamed-report contracts")
    assert mbox_step.get("if") == "matrix.os != 'ubuntu-latest'"
    assert "-n auto" in mbox_step["run"]
    assert "--dist=worksteal" in mbox_step["run"]
    assert "tests/backend/test_plugin_environments.py" in mbox_step["run"].split()


def test_ci_runs_core_and_backend_on_the_oldest_homebrew_and_newest_pythons():
    jobs = yaml.safe_load(CI_PATH.read_text(encoding="utf-8"))["jobs"]
    for name in ("core", "backend"):
        assert jobs[name]["strategy"] == {"fail-fast": False, "matrix": {"python-version": ["3.12", "3.14", "3.15"]}}
        (setup,) = [step for step in jobs[name]["steps"] if step.get("name") == "Setup Python"]
        assert setup["with"] == {"python-version": "${{ matrix.python-version }}"}


def test_ci_includes_agent_skill_validation_step():
    assert plugin_commands()["agent-skills"] == ["gh", "skill", "publish", "--dry-run"]


def test_ci_pins_claude_code_plugin_validator():
    commands = plugin_commands()
    assert commands["plugin-schema"] == ["npx", "--yes", "@anthropic-ai/claude-code@2.1.295", "plugin", "validate", "plugin/"]
    text = CI_PATH.read_text(encoding="utf-8") + "\n" + "\n".join(" ".join(command) for command in commands.values())
    unpinned_global_install = re.compile(r"npm\s+(?:install|i)\s+-g\s+@anthropic-ai/claude-code(?:\s|$)")
    assert not unpinned_global_install.search(text)


CHECKOUT = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
SETUP_PYTHON = "actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0"


def test_email_bench_windows_job_checks_byte_exact_artifacts_offline():
    jobs = yaml.safe_load(CI_PATH.read_text(encoding="utf-8"))["jobs"]
    job = jobs["email-bench-windows"]
    assert job["runs-on"] == "windows-latest"
    assert job["timeout-minutes"] == 10
    assert job["permissions"] == {"contents": "read"}
    assert job["env"] == {"PYTHONUTF8": "1"}
    assert "needs" not in job
    steps = job["steps"]
    uses = [step["uses"] for step in steps if "uses" in step]
    assert uses == [CHECKOUT, SETUP_PYTHON], "pure-stdlib job: same pinned checkout/setup-python as other jobs, nothing else"
    assert steps[0]["with"] == {"persist-credentials": False}
    assert steps[1]["with"] == {"python-version": "3.12"}
    scripts = [step.get("run", "") for step in steps]
    joined = "\n".join(scripts)
    assert "uv " not in joined and "pip install" not in joined
    attrs = next(step for step in steps if step.get("shell") == "python")
    assert "core.autocrlf" in attrs["run"] and "ls-files" in attrs["run"] and "eol=lf" in attrs["run"]
    assert '"benchmarks/email_bench/qa/"' in attrs["run"], "QA track artifacts must be checked as byte-exact"
    assert [s for s in scripts if s.startswith("python -m benchmarks.email_bench")] == [
        "python -m benchmarks.email_bench generate --check",
        "python -m benchmarks.email_bench rescore --check",
        "python -m benchmarks.email_bench render --check --update-readme",
        "python -m benchmarks.email_bench external check",
        "python -m benchmarks.email_bench qa check",
    ]
    assert "benchmarks/email_bench/external/" in attrs["run"]
    assert '"benchmarks/fixtures"' in attrs["run"] and "token_checked" in attrs["run"], (
        "token-cost fixtures must be checked as byte-exact"
    )
    assert "python benchmarks/fixtures/generate.py --check" in scripts


def test_email_bench_windows_job_is_a_required_gate():
    gate = yaml.safe_load(CI_PATH.read_text(encoding="utf-8"))["jobs"]["test"]
    assert "email-bench-windows" in gate["needs"]
    step = gate["steps"][0]
    assert step["env"]["EMAIL_BENCH_WINDOWS"] == "${{ needs.email-bench-windows.result }}"
    assert '"$EMAIL_BENCH_WINDOWS"' in step["run"]


def test_ci_caches_uv_downloads_for_plugin_launcher_smoke():
    steps = yaml.safe_load(CI_PATH.read_text(encoding="utf-8"))["jobs"]["plugin"]["steps"]
    cache_step = next(step for step in steps if step.get("name") == "Restore uv cache for the plugin launcher smoke")
    smoke_step = next(step for step in steps if step.get("run") == "python3 scripts/smoke_plugin_launcher.py")
    assert steps.index(cache_step) < steps.index(smoke_step)
    assert cache_step["uses"] == "actions/cache@55cc8345863c7cc4c66a329aec7e433d2d1c52a9"
    assert cache_step["with"] == {
        "path": "${{ runner.temp }}/plugin-smoke-uv-cache",
        "key": "plugin-smoke-uv-${{ runner.os }}-${{ hashFiles('plugin/uv.lock') }}",
    }
    assert "restore-keys" not in cache_step["with"]
    assert smoke_step.get("env", {}).get("DEAD_LETTER_SMOKE_UV_CACHE_DIR") == "${{ runner.temp }}/plugin-smoke-uv-cache"
