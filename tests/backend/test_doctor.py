from __future__ import annotations

import importlib
import json
import tomllib
from operator import itemgetter
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

import dead_letter.backend.doctor as doctor_mod
from dead_letter.backend.doctor import (
    check_cli_extras,
    check_core_dependencies,
    check_python_version,
    check_typesafe_analysis,
    run_doctor,
)

PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"

# Distribution name -> import name probed by doctor. A new or removed dependency
# in pyproject.toml fails the coverage tests below until it is reviewed here.
CORE_DISTRIBUTIONS = {
    "icalendar": "icalendar",
    "idna": "idna",
    "mail-parser": "mailparser",
    "mail-parser-reply": "mailparser_reply",
    "nh3": "nh3",
    "html-to-markdown": "html_to_markdown",
    "selectolax": "selectolax",
    "pyyaml": "yaml",
    "mcp": "mcp",
    "anyio": "anyio",
}
CLI_DISTRIBUTIONS = {"watchfiles": "watchfiles"}
# Extras doctor deliberately does not probe: a compatibility alias and
# non-runtime tooling.
UNPROBED_EXTRAS = {
    "mcp": set(),
    "benchmark": {"tiktoken"},
    "dev": {
        "dead-letter",
        "hypothesis",
        "markdown-it-py",
        "pytest",
        "pytest-cov",
        "pytest-xdist",
        "ruff",
        "pyright",
    },
}


class _VersionInfo(tuple):
    """A ``sys.version_info`` stand-in that compares and names its parts."""

    major, minor, micro = (property(itemgetter(index)) for index in range(3))


def _names(requirements: list[str]) -> set[str]:
    return {canonicalize_name(Requirement(item).name) for item in requirements}


def _project() -> dict:
    return tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]


def _fail_import(monkeypatch: pytest.MonkeyPatch, module: str, error: ImportError) -> None:
    original_import = importlib.import_module

    def fake_import(name: str, package: str | None = None) -> ModuleType:
        if name == module:
            raise error
        return original_import(name, package)

    monkeypatch.setattr(importlib, "import_module", fake_import)


def test_check_python_version_ok() -> None:
    result = check_python_version()
    assert result.status == "ok"
    assert ">= 3.12 required" in result.message


def test_check_core_dependencies_ok() -> None:
    result = check_core_dependencies()
    assert result.status == "ok"
    assert "importable" in result.message


@pytest.mark.parametrize("missing", ["nh3", "mcp", "idna", "anyio"])
def test_check_core_dependencies_missing(monkeypatch: pytest.MonkeyPatch, missing: str) -> None:
    original_import = importlib.import_module

    def fail_missing(name):
        if name == missing:
            raise ImportError(f"no module named {missing}")
        return original_import(name)

    monkeypatch.setattr(importlib, "import_module", fail_missing)
    result = check_core_dependencies()
    assert result.status == "err"
    assert result.message == f"Core dependency missing: {missing}"


def test_check_python_version_too_old(monkeypatch: pytest.MonkeyPatch) -> None:
    # A stand-in module: changing the real sys.version_info would affect every import.
    monkeypatch.setattr(doctor_mod, "sys", SimpleNamespace(version_info=_VersionInfo((3, 11, 9))))
    result = check_python_version()
    assert result.status == "err"
    assert result.message == "Python 3.11.9 — requires >= 3.12"
    assert result.fix is not None


def test_check_cli_extras_ok() -> None:
    result = check_cli_extras()
    assert (result.name, result.status) == ("cli_extras", "ok")
    assert result.message == "Cli Extras: watchfiles available"
    assert result.fix is None


@pytest.mark.parametrize("error", [
    ModuleNotFoundError("No module named 'watchfiles'", name="watchfiles"),
    ImportError("cannot import name 'RustNotify'"),
])
def test_check_cli_extras_skips_without_watchfiles(monkeypatch: pytest.MonkeyPatch, error: ImportError) -> None:
    _fail_import(monkeypatch, "watchfiles", error)
    result = check_cli_extras()
    assert result.status == "skip"
    assert result.message == "Cli Extras: not installed"
    assert result.fix is None


def test_core_imports_cover_pyproject_dependencies() -> None:
    assert _names(_project()["dependencies"]) == set(CORE_DISTRIBUTIONS)
    assert sorted(doctor_mod.CORE_IMPORTS) == sorted(CORE_DISTRIBUTIONS.values())


def test_every_optional_extra_is_accounted_for(monkeypatch: pytest.MonkeyPatch) -> None:
    extras = {name: _names(items) for name, items in _project()["optional-dependencies"].items()}

    assert extras == {
        "cli": set(CLI_DISTRIBUTIONS),
        "typesafe": {"typesafe-sdk"},
        **UNPROBED_EXTRAS,
    }
    assert sorted(doctor_mod.CLI_EXTRAS) == sorted(CLI_DISTRIBUTIONS.values())

    probed: list[str] = []

    def record_find_spec(name: str) -> None:
        probed.append(name)

    monkeypatch.setattr(doctor_mod.importlib.util, "find_spec", record_find_spec)
    check_typesafe_analysis()
    assert probed == ["typesafe_sdk"]


def test_run_doctor_exit_zero() -> None:
    rc = run_doctor()
    assert rc == 0


def test_run_doctor_base_install_exits_zero(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fail_import(monkeypatch, "watchfiles", ModuleNotFoundError("No module named 'watchfiles'", name="watchfiles"))
    rc = run_doctor(json_output=True)
    checks = {c["name"]: c for c in json.loads(capsys.readouterr().out)["checks"]}
    assert rc == 0
    assert checks["cli_extras"]["status"] == "skip"


@pytest.mark.parametrize("json_output", [False, True])
def test_run_doctor_broken_core_dependency_exits_one(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], json_output: bool,
) -> None:
    _fail_import(monkeypatch, "nh3", ModuleNotFoundError("No module named 'nh3'", name="nh3"))
    assert run_doctor(json_output=json_output) == 1
    out = capsys.readouterr().out
    if json_output:
        checks = {c["name"]: c for c in json.loads(out)["checks"]}
        assert checks["core_dependencies"]["status"] == "err"
        assert checks["core_dependencies"]["fix"] == "pip install dead-letter"
    else:
        assert "[err]  Core dependency missing: nh3\n         -> Fix: pip install dead-letter\n" in out
        assert out.endswith("\n1 issue found.\n")


def test_run_doctor_json_output(capsys) -> None:
    rc = run_doctor(json_output=True)
    assert rc == 0
    output = capsys.readouterr().out
    assert output.isascii()
    data = json.loads(output)
    assert data["schema_version"] == 1
    assert list(data.keys()) == sorted(data.keys())
    assert [c["name"] for c in data["checks"]] == [
        "python_version", "core_dependencies", "cli_extras", "typesafe_analysis",
    ]
    assert "version" in data
    assert "python" in data
    assert "platform" in data
    assert all(c["status"] in ("ok", "err", "skip") for c in data["checks"])
