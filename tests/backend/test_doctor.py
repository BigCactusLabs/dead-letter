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
    check_mcp_extras,
    check_python_version,
    run_doctor,
)

PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"

# Distribution name -> import name probed by doctor. A new or removed dependency
# in pyproject.toml fails the coverage tests below until it is reviewed here.
CORE_DISTRIBUTIONS = {
    "icalendar": "icalendar",
    "idna": "idna",
    "mail-parser": "mailparser",
    "nh3": "nh3",
    "html-to-markdown": "html_to_markdown",
    "selectolax": "selectolax",
}
CLI_DISTRIBUTIONS = {"watchfiles": "watchfiles"}
MCP_DISTRIBUTIONS = {"mcp": "mcp", "anyio": "anyio"}
# Extras doctor deliberately does not probe: non-runtime tooling.
UNPROBED_EXTRAS = {
    "benchmark": {"tiktoken"},
    "dev": {
        "dead-letter",
        "hypothesis",
        "markdown-it-py",
        "pyyaml",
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


@pytest.mark.parametrize("missing", ["nh3", "idna", "selectolax"])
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


def test_check_mcp_extras_ok() -> None:
    result = check_mcp_extras()
    assert (result.name, result.status) == ("mcp_extras", "ok")
    assert result.message == "MCP extras: mcp, anyio available"
    assert result.fix is None


def test_check_mcp_extras_skips_when_mcp_not_installed_even_if_anyio_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Simulates a healthy dead-letter[cli] install: watchfiles pulls in anyio,
    # while mcp is not installed.
    _fail_import(monkeypatch, "mcp", ModuleNotFoundError("No module named 'mcp'", name="mcp"))
    result = check_mcp_extras()
    assert result.status == "skip"
    assert result.message == "MCP extras: not installed"
    assert result.fix is None


def test_check_mcp_extras_errors_when_mcp_present_but_anyio_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fail_import(monkeypatch, "anyio", ModuleNotFoundError("No module named 'anyio'", name="anyio"))
    result = check_mcp_extras()
    assert result.status == "err"
    assert result.message == "MCP extras: anyio missing"
    assert result.fix == "pip install 'dead-letter[mcp]'"


@pytest.mark.parametrize(
    ("error", "fragment"),
    [
        (ModuleNotFoundError("No module named 'pydantic'", name="pydantic"), "missing pydantic"),
        (ImportError("cannot import name 'MCPServer'"), "cannot import name 'MCPServer'"),
    ],
)
def test_check_mcp_extras_errors_on_broken_mcp_install(
    monkeypatch: pytest.MonkeyPatch, error: ImportError, fragment: str,
) -> None:
    _fail_import(monkeypatch, "mcp", error)
    result = check_mcp_extras()
    assert result.status == "err"
    assert fragment in result.message
    assert result.fix == "pip install 'dead-letter[mcp]'"


@pytest.mark.parametrize(
    "error",
    [
        ModuleNotFoundError("No module named 'mcp.server.mcpserver'", name="mcp.server.mcpserver"),
        ImportError("cannot import name 'Context' from 'mcp.server.mcpserver'"),
    ],
)
def test_check_mcp_extras_errors_on_incompatible_mcp_version(
    monkeypatch: pytest.MonkeyPatch, error: ImportError,
) -> None:
    # Simulates an environment with mcp 1.x + anyio installed alongside bare dead-letter.
    _fail_import(monkeypatch, "mcp.server.mcpserver", error)
    result = check_mcp_extras()
    assert result.status == "err"
    assert "incompatible or incomplete mcp install" in result.message
    assert result.fix == "pip install --upgrade 'dead-letter[mcp]'"


def test_check_mcp_extras_errors_when_skills_pyyaml_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Simulates `pip install dead-letter mcp` without `[skills]` (PyYAML missing).
    _fail_import(monkeypatch, "yaml", ModuleNotFoundError("No module named 'yaml'", name="yaml"))
    result = check_mcp_extras()
    assert result.status == "err"
    assert "pyyaml missing" in result.message
    assert result.fix == "pip install 'dead-letter[mcp]'"


def test_core_imports_cover_pyproject_dependencies() -> None:
    assert _names(_project()["dependencies"]) == set(CORE_DISTRIBUTIONS)
    assert sorted(doctor_mod.CORE_IMPORTS) == sorted(CORE_DISTRIBUTIONS.values())


def test_every_optional_extra_is_accounted_for() -> None:
    extras = {name: _names(items) for name, items in _project()["optional-dependencies"].items()}

    assert extras == {
        "cli": set(CLI_DISTRIBUTIONS),
        "mcp": set(MCP_DISTRIBUTIONS),
        **UNPROBED_EXTRAS,
    }
    assert sorted(doctor_mod.CLI_EXTRAS) == sorted(CLI_DISTRIBUTIONS.values())
    assert sorted(doctor_mod.MCP_EXTRAS) == sorted(MCP_DISTRIBUTIONS.values())


def test_run_doctor_exit_zero() -> None:
    rc = run_doctor()
    assert rc == 0


def _fail_imports(monkeypatch: pytest.MonkeyPatch, failures: dict[str, ImportError]) -> None:
    original_import = importlib.import_module

    def fake_import(name: str, package: str | None = None) -> ModuleType:
        if name in failures:
            raise failures[name]
        return original_import(name, package)

    monkeypatch.setattr(importlib, "import_module", fake_import)


@pytest.mark.parametrize(
    ("label", "missing_modules", "expected_cli", "expected_mcp", "expected_rc"),
    [
        (
            "core_only",
            {
                "watchfiles": ModuleNotFoundError("No module named 'watchfiles'", name="watchfiles"),
                "mcp": ModuleNotFoundError("No module named 'mcp'", name="mcp"),
                "anyio": ModuleNotFoundError("No module named 'anyio'", name="anyio"),
            },
            "skip",
            "skip",
            0,
        ),
        (
            "cli_only_with_anyio",
            {
                "mcp": ModuleNotFoundError("No module named 'mcp'", name="mcp"),
            },
            "ok",
            "skip",
            0,
        ),
        (
            "mcp_only",
            {
                "watchfiles": ModuleNotFoundError("No module named 'watchfiles'", name="watchfiles"),
            },
            "skip",
            "ok",
            0,
        ),
        (
            "combined",
            {},
            "ok",
            "ok",
            0,
        ),
        (
            "broken_mcp_missing_anyio",
            {
                "watchfiles": ModuleNotFoundError("No module named 'watchfiles'", name="watchfiles"),
                "anyio": ModuleNotFoundError("No module named 'anyio'", name="anyio"),
            },
            "skip",
            "err",
            1,
        ),
    ],
)
def test_run_doctor_install_profiles(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    label: str,
    missing_modules: dict[str, ImportError],
    expected_cli: str,
    expected_mcp: str,
    expected_rc: int,
) -> None:
    _fail_imports(monkeypatch, missing_modules)
    rc = run_doctor(json_output=True)
    checks = {c["name"]: c for c in json.loads(capsys.readouterr().out)["checks"]}
    assert rc == expected_rc, label
    assert checks["core_dependencies"]["status"] == "ok", label
    assert checks["cli_extras"]["status"] == expected_cli, label
    assert checks["mcp_extras"]["status"] == expected_mcp, label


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
        "python_version", "core_dependencies", "cli_extras", "mcp_extras",
    ]
    assert "version" in data
    assert "python" in data
    assert "platform" in data
    assert all(c["status"] in ("ok", "err", "skip") for c in data["checks"])
