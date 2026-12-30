from __future__ import annotations

import importlib.util
import sys
import types

import pytest

import dead_letter.backend.mcp_cli as mcp_cli


def test_mcp_cli_delegates_to_mcp_server_main(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[bool] = []
    fake_server = types.ModuleType("dead_letter.backend.mcp_server")
    fake_server.main = lambda: called.append(True)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "dead_letter.backend.mcp_server", fake_server)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())

    mcp_cli.main()
    assert called == [True]


@pytest.mark.parametrize("missing", ["mcp", "anyio"])
def test_mcp_cli_exits_nonzero_with_stderr_hint_when_mcp_extra_missing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    missing: str,
) -> None:
    real_find_spec = importlib.util.find_spec

    def fake_find_spec(name: str, package: str | None = None):
        if name == missing:
            return None
        return real_find_spec(name, package)

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)

    with pytest.raises(SystemExit) as caught:
        mcp_cli.main()

    assert caught.value.code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "dead-letter[mcp]" in captured.err
    assert "Traceback" not in captured.err


def test_mcp_cli_handles_blocked_sys_modules_entry(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setitem(sys.modules, "mcp", None)  # type: ignore[arg-type]

    with pytest.raises(SystemExit) as caught:
        mcp_cli.main()

    assert caught.value.code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "dead-letter[mcp]" in captured.err


def test_mcp_cli_does_not_mask_unrelated_import_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
    monkeypatch.delitem(sys.modules, "dead_letter.backend.mcp_server", raising=False)

    real_import = __import__

    def fake_import(name: str, *args, **kwargs):
        if name == "dead_letter.backend.mcp_server":
            raise ModuleNotFoundError("No module named 'nh3'", name="nh3")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", fake_import)

    with pytest.raises(ModuleNotFoundError, match="nh3"):
        mcp_cli.main()

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


def test_mcp_cli_handles_late_mcp_submodule_missing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
    monkeypatch.delitem(sys.modules, "dead_letter.backend.mcp_server", raising=False)

    real_import = __import__

    def fake_import(name: str, *args, **kwargs):
        if name == "dead_letter.backend.mcp_server":
            raise ModuleNotFoundError("No module named 'mcp.server'", name="mcp.server")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", fake_import)

    with pytest.raises(SystemExit) as caught:
        mcp_cli.main()

    assert caught.value.code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "mcp.server" in captured.err
    assert "dead-letter[mcp]" in captured.err
