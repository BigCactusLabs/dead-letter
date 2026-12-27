from __future__ import annotations

import importlib
import json
import os
import tomllib
from pathlib import Path
from types import ModuleType

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

import dead_letter.backend.doctor as doctor_mod
from dead_letter.backend.doctor import (
    check_cabinet_path,
    check_core_dependencies,
    check_inbox_path,
    check_python_version,
    check_typesafe_analysis,
    check_ui_extras,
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
UI_DISTRIBUTIONS = {"fastapi": "fastapi", "uvicorn": "uvicorn", "httpx": "httpx"}
UI_UNPROBED = {
    "dead-letter",  # recursive dead-letter[cli] reference, covered by CLI_EXTRAS
    "python-multipart",  # already installed by the core mcp dependency
    "starlette",  # already installed by the core mcp dependency
}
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


def _names(requirements: list[str]) -> set[str]:
    return {canonicalize_name(Requirement(item).name) for item in requirements}


def _project() -> dict:
    return tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]


def _set_importable_ui_modules(monkeypatch: pytest.MonkeyPatch, importable: set[str]) -> None:
    original_import = importlib.import_module

    def fake_import(name: str, package: str | None = None) -> ModuleType:
        if name in doctor_mod.UI_EXTRAS:
            if name in importable:
                return ModuleType(name)
            raise ModuleNotFoundError(f"No module named {name!r}", name=name)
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


@pytest.mark.parametrize("importable", [set(), {"uvicorn"}, {"httpx"}, {"uvicorn", "httpx"}])
def test_check_ui_extras_skips_without_fastapi(
    monkeypatch: pytest.MonkeyPatch, importable: set[str]
) -> None:
    _set_importable_ui_modules(monkeypatch, importable)
    result = check_ui_extras()
    assert result.status == "skip"
    assert result.message == "Ui Extras: not installed"
    assert result.fix is None


@pytest.mark.parametrize("missing", ["uvicorn", "httpx"])
def test_check_ui_extras_reports_partial_install(
    monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    _set_importable_ui_modules(monkeypatch, set(doctor_mod.UI_EXTRAS) - {missing})
    result = check_ui_extras()
    assert result.status == "err"
    assert result.message == f"Ui Extras: {missing} missing"
    assert result.fix == "pip install dead-letter[ui]"


def test_check_ui_extras_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_importable_ui_modules(monkeypatch, set(doctor_mod.UI_EXTRAS))
    result = check_ui_extras()
    assert result.status == "ok"
    assert result.fix is None


def test_check_ui_extras_reports_broken_fastapi_transitive_dependency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_import = importlib.import_module

    def broken_fastapi(name: str, package: str | None = None) -> ModuleType:
        if name == "fastapi":
            raise ModuleNotFoundError("No module named 'annotated_doc'", name="annotated_doc")
        return original_import(name, package)

    monkeypatch.setattr(importlib, "import_module", broken_fastapi)
    result = check_ui_extras()
    assert result.status == "err"
    assert result.message == "Ui Extras: annotated_doc missing"
    assert result.fix == "pip install dead-letter[ui]"


def test_check_ui_extras_reports_broken_fastapi_import_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_import = importlib.import_module

    def broken_fastapi(name: str, package: str | None = None) -> ModuleType:
        if name == "fastapi":
            raise ImportError("cannot import name 'FastAPI'")
        return original_import(name, package)

    monkeypatch.setattr(importlib, "import_module", broken_fastapi)
    result = check_ui_extras()
    assert result.status == "err"
    assert result.message == "Ui Extras: fastapi failed to import"
    assert result.fix == "pip install dead-letter[ui]"


def test_core_imports_cover_pyproject_dependencies() -> None:
    assert _names(_project()["dependencies"]) == set(CORE_DISTRIBUTIONS)
    assert sorted(doctor_mod.CORE_IMPORTS) == sorted(CORE_DISTRIBUTIONS.values())


def test_every_optional_extra_is_accounted_for(monkeypatch: pytest.MonkeyPatch) -> None:
    extras = {name: _names(items) for name, items in _project()["optional-dependencies"].items()}

    assert extras == {
        "cli": set(CLI_DISTRIBUTIONS),
        "ui": set(UI_DISTRIBUTIONS) | UI_UNPROBED,
        "typesafe": {"typesafe-sdk"},
        **UNPROBED_EXTRAS,
    }
    assert sorted(doctor_mod.CLI_EXTRAS) == sorted(CLI_DISTRIBUTIONS.values())
    assert sorted(doctor_mod.UI_EXTRAS) == sorted(UI_DISTRIBUTIONS.values())

    probed: list[str] = []

    def record_find_spec(name: str) -> None:
        probed.append(name)

    monkeypatch.setattr(doctor_mod.importlib.util, "find_spec", record_find_spec)
    check_typesafe_analysis()
    assert probed == ["typesafe_sdk"]


def test_check_inbox_path_ok(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    result = check_inbox_path(inbox)
    assert result.status == "ok"
    assert "readable" in result.message


def test_check_inbox_path_not_configured() -> None:
    result = check_inbox_path(None)
    assert result.status == "skip"
    assert "not configured" in result.message


def test_check_inbox_path_not_readable(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist"
    result = check_inbox_path(missing)
    assert result.status == "err"
    assert result.fix is not None


def test_check_inbox_path_requires_directory_execute_permission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    original_access = os.access

    def fake_access(path: os.PathLike[str] | str, mode: int, *args: object, **kwargs: object) -> bool:
        if Path(path) == inbox:
            if mode & os.X_OK:
                return False
            if mode & os.R_OK:
                return True
        return original_access(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "access", fake_access)

    result = check_inbox_path(inbox)

    assert result.status == "err"
    assert result.fix is not None


def test_check_cabinet_path_ok(tmp_path: Path) -> None:
    cabinet = tmp_path / "cabinet"
    cabinet.mkdir()
    result = check_cabinet_path(cabinet)
    assert result.status == "ok"
    assert "writable" in result.message


def test_check_cabinet_path_not_writable(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist"
    result = check_cabinet_path(missing)
    assert result.status == "err"
    assert result.fix is not None


def test_check_cabinet_path_uses_real_write_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cabinet = tmp_path / "cabinet"
    cabinet.mkdir()

    def fail_mkstemp(*args: object, **kwargs: object) -> tuple[int, str]:
        raise PermissionError("denied")

    monkeypatch.setattr(doctor_mod.tempfile, "mkstemp", fail_mkstemp)

    result = check_cabinet_path(cabinet)

    assert result.status == "err"
    assert result.fix is not None


@pytest.fixture
def isolated_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Resolve settings to an empty tmp location so run_doctor does not read the
    developer's real machine config, which may point at paths that no longer
    exist (making these tests pass or fail based on the host)."""
    monkeypatch.setattr(
        "dead_letter.backend.settings.default_settings_path",
        lambda: tmp_path / "settings.json",
    )


@pytest.mark.usefixtures("isolated_settings")
def test_run_doctor_exit_zero() -> None:
    rc = run_doctor()
    assert rc == 0


@pytest.mark.usefixtures("isolated_settings")
def test_run_doctor_base_install_exits_zero(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A base install has uvicorn through mcp, but neither fastapi nor httpx.
    _set_importable_ui_modules(monkeypatch, {"uvicorn"})
    rc = run_doctor(json_output=True)
    checks = {c["name"]: c for c in json.loads(capsys.readouterr().out)["checks"]}
    assert rc == 0
    assert checks["ui_extras"]["status"] == "skip"


@pytest.mark.usefixtures("isolated_settings")
def test_run_doctor_json_output(capsys) -> None:
    rc = run_doctor(json_output=True)
    assert rc == 0
    output = capsys.readouterr().out
    assert output.isascii()
    data = json.loads(output)
    assert data["schema_version"] == 1
    assert list(data.keys()) == sorted(data.keys())
    assert "checks" in data
    assert "version" in data
    assert "python" in data
    assert "platform" in data
    assert all(c["status"] in ("ok", "err", "skip") for c in data["checks"])
