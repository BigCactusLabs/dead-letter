"""Paths the OS refuses at the point of use are invalid input, not a 500 or a traceback (#402).

``resolve_path`` returns a path for a symlink loop or an overlong component on
every supported Python, so the refusal shows up only when the folder is
created, examined or written. These tests use real paths on the running Python
and assert only the message prefix the code owns, not the OS's reason text.
"""

from __future__ import annotations

import errno
import json
import os
import sys
import zipfile
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from mcp.server.mcpserver.exceptions import ToolError

from dead_letter.backend import cli, mcp_server
from dead_letter.backend.api import create_app
from dead_letter.backend.filesystem import (
    FilesystemBrowser,
    check_directory_destination,
    path_exists,
    path_is_dir,
    path_is_file,
)

from .helpers import csrf_headers

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink loop and NAME_MAX semantics")

EML = b"From: alice@example.com\r\nTo: bob@example.com\r\nSubject: hi\r\nMessage-ID: <1@example.com>\r\n\r\nhello\r\n"
MBOX = b"From x Mon Jan  1 00:00:00 2024\nFrom: a@example.com\nSubject: s\n\nbody\n"
OVERLONG = "x" * 300  # longer than any common NAME_MAX


@pytest.fixture
def root(tmp_path: Path) -> Path:
    root = tmp_path.resolve()
    (root / "loop").symlink_to(root / "loop")
    (root / "afile").write_text("x")
    return root


def _app(root: Path):
    app = create_app(browser=FilesystemBrowser(root=root), settings_path=root / "settings.json", worker_count=1)
    app.state.settings.save(inbox_path=root / "Inbox", cabinet_path=root / "Cabinet")
    return app


async def _send(app, method: str, url: str, body: dict) -> tuple[int, dict]:
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://127.0.0.1:8765",
    ) as client:
        response = await client.request(method, url, headers=await csrf_headers(client), json=body)
    assert response.headers["content-type"] == "application/json"
    return response.status_code, response.json()


# --- PUT /api/settings ----------------------------------------------------

SETTINGS_CASES = [
    ("loop", "inbox_path"),
    ("loop/child", "inbox_path"),
    (OVERLONG, "inbox_path"),
    ("afile/child", "inbox_path"),
    ("afile", "inbox_path"),
    ("loop", "cabinet_path"),
    (OVERLONG, "cabinet_path"),
    ("afile", "cabinet_path"),
]


@pytest.mark.anyio
@pytest.mark.parametrize(("name", "field"), SETTINGS_CASES)
async def test_settings_path_the_os_refuses_is_a_400_and_keeps_settings(
    root: Path, name: str, field: str,
) -> None:
    app = _app(root)
    saved = (root / "settings.json").read_text()
    body = {"inbox_path": str(root / "NewInbox"), "cabinet_path": str(root / "NewCabinet")}
    body[field] = str(root / name)

    status, payload = await _send(app, "PUT", "/api/settings", body)

    (error,) = payload["errors"]
    assert status == 400
    assert (error["code"], error["path"], error["stage"]) == ("invalid_request", field, "validation")
    label = "Inbox" if field == "inbox_path" else "Cabinet"
    # The reason is the OS's text, which varies by platform; the prefix is ours.
    assert error["message"].startswith(f"{label} path cannot be used as a folder: ")
    assert len(error["message"]) > len(f"{label} path cannot be used as a folder: ")
    assert (root / "settings.json").read_text() == saved
    # Both folders are checked before either is created.
    assert not (root / "NewInbox").exists() and not (root / "NewCabinet").exists()


@pytest.mark.anyio
async def test_settings_unrelated_os_error_still_maps_to_500(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app(root)

    def mkdir(self, *args, **kwargs):
        raise OSError(errno.EIO, "Input/output error", str(self))

    monkeypatch.setattr(Path, "mkdir", mkdir)
    status, payload = await _send(
        app, "PUT", "/api/settings", {"inbox_path": str(root / "I"), "cabinet_path": str(root / "C")},
    )

    assert status == 500
    assert payload["errors"][0]["code"] == "backend_error"


# --- other routes that take a caller path ---------------------------------

ROUTE_CASES = [
    ("POST", "/api/jobs", {"mode": "file", "input_path": "{root}/loop/a.eml"}, 400),
    ("POST", "/api/jobs", {"mode": "file", "input_path": "{root}/" + OVERLONG + "/a.eml"}, 400),
    ("POST", "/api/jobs", {"mode": "directory", "input_path": "{root}/loop"}, 400),
    ("POST", "/api/jobs", {"mode": "directory", "input_path": "{root}/" + OVERLONG}, 400),
    ("POST", "/api/watch", {"path": "{root}/loop"}, 404),
    ("POST", "/api/watch", {"path": "{root}/" + OVERLONG}, 404),
    ("POST", "/api/watch", {"path": "loop"}, 404),
    ("POST", "/api/mbox/jobs", {"input_path": "loop/a.mbox"}, 400),
    ("POST", "/api/mbox/jobs", {"input_path": OVERLONG + ".mbox"}, 400),
]


@pytest.mark.anyio
@pytest.mark.parametrize(("method", "url", "body", "expected"), ROUTE_CASES)
async def test_routes_report_refused_caller_paths_without_a_500(
    root: Path, method: str, url: str, body: dict, expected: int,
) -> None:
    body = {key: value.format(root=root) for key, value in body.items()}

    status, payload = await _send(_app(root), method, url, body)

    assert status == expected
    assert payload["errors"][0]["code"] == "invalid_request"


# --- predicates keep permission errors (R3) -------------------------------

@pytest.fixture
def predicates_raise(monkeypatch: pytest.MonkeyPatch):
    """Make the pathlib predicates raise for paths containing "locked", as 3.12/3.13 can."""
    raised: dict[str, OSError] = {}

    for name in ("exists", "is_dir", "is_file"):
        original = getattr(Path, name)

        def predicate(self: Path, *args, _original=original, **kwargs) -> bool:
            if "locked" in str(self):
                raise raised["error"]
            return _original(self, *args, **kwargs)

        monkeypatch.setattr(Path, name, predicate)
    return raised


@pytest.mark.anyio
@pytest.mark.parametrize(("url", "body"), [
    ("/api/fs/list", None),
    ("/api/watch", {"path": "locked/sub"}),
    ("/api/watch", {"path": "{root}/locked/sub"}),
])
async def test_permission_error_from_a_probe_is_still_a_403(
    root: Path, predicates_raise: dict, url: str, body: dict | None,
) -> None:
    (root / "locked" / "sub").mkdir(parents=True)
    app = _app(root)
    predicates_raise["error"] = PermissionError(errno.EACCES, "Permission denied", "locked")
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://127.0.0.1:8765",
    ) as client:
        if body is None:
            response = await client.get(url, params={"path": "locked/sub"})
        else:
            body = {"path": body["path"].format(root=root)}
            response = await client.post(url, headers=await csrf_headers(client), json=body)

    assert response.status_code == 403


@pytest.mark.parametrize("predicate", [path_exists, path_is_dir, path_is_file])
def test_predicates_return_false_only_for_missing_path_errors(
    tmp_path: Path, predicates_raise: dict, predicate,
) -> None:
    target = tmp_path / "locked"
    for code in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.ENAMETOOLONG):
        predicates_raise["error"] = OSError(code, os.strerror(code), str(target))
        assert predicate(target) is False
    for error in (PermissionError(errno.EACCES, "Permission denied"), OSError(errno.EIO, "Input/output error")):
        predicates_raise["error"] = error
        with pytest.raises(type(error)):
            predicate(target)
    predicates_raise["error"] = ValueError("embedded null byte")
    assert predicate(target) is False


def test_check_directory_destination(root: Path) -> None:
    check_directory_destination(root / "new" / "deeper")  # missing is fine
    check_directory_destination(root)
    for path in (root / "loop" / "x", root / OVERLONG / "x", root / "afile" / "x"):
        with pytest.raises(OSError):
            check_directory_destination(path)
    with pytest.raises(FileExistsError):  # raised by the helper itself
        check_directory_destination(root / "afile")
    assert not (root / "new").exists()


# --- CLI destinations (R1) -------------------------------------------------

@pytest.fixture
def workdir(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (root / "a.eml").write_bytes(EML)
    (root / "d").mkdir()
    (root / "d" / "b.eml").write_bytes(EML)
    (root / "a.mbox").write_bytes(MBOX)
    with zipfile.ZipFile(root / "a.zip", "w") as archive:
        archive.writestr("x.mbox", MBOX)
    monkeypatch.chdir(root)
    return root


REPORT_CASES = [
    (["a.eml", "--output", "loop/out"], "a.eml"),
    (["a.eml", "--output", "loop/out.md"], "a.eml"),
    (["a.eml", "--output", OVERLONG + "/out"], "a.eml"),
    (["a.eml", "--output", "afile/out"], "a.eml"),
    (["a.eml", "--output", "afile"], "a.eml"),
    (["d", "--output", "loop/out"], "d"),
]


@pytest.mark.parametrize(("argv", "name"), REPORT_CASES)
def test_cli_report_output_the_os_refuses_is_one_line_before_conversion(
    workdir: Path, capsys: pytest.CaptureFixture[str], argv: list[str], name: str,
) -> None:
    before = sorted(p.relative_to(workdir) for p in workdir.rglob("*"))

    assert cli.main(["convert", *argv, "--report"]) == 1

    captured = capsys.readouterr()
    (line,) = captured.err.splitlines()
    assert line.startswith(f"{name}: conversion_error: --output cannot be used as a directory: ")
    assert sorted(p.relative_to(workdir) for p in workdir.rglob("*")) == before


@pytest.mark.parametrize("argv", [
    ["a.eml", "--output", "loop/out"],
    ["a.mbox", "--output", "loop/out"],
    ["a.mbox", "--output", "loop/out", "--report"],
    ["a.mbox", "--output", OVERLONG + "/out"],
    ["a.zip", "--output", "zout", "--mbox-staging-dir", "loop/stage"],
])
def test_cli_refused_destination_without_eml_report_keeps_existing_error_lines(
    workdir: Path, capsys: pytest.CaptureFixture[str], argv: list[str],
) -> None:
    # The existing per-file and MBOX handling already reports these; no traceback.
    assert cli.main(["convert", *argv]) == 1

    err = capsys.readouterr().err
    assert err and "Traceback" not in err
    assert all(": " in line for line in err.splitlines())


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores directory permissions")
@pytest.mark.parametrize("source", ["a.eml", "d"])
def test_cli_unwritable_report_destination_is_one_line(
    workdir: Path, capsys: pytest.CaptureFixture[str], source: str,
) -> None:
    locked = workdir / "locked"
    locked.mkdir()
    locked.chmod(0o500)
    try:
        assert cli.main(["convert", source, "--output", "locked/out", "--report"]) == 1
    finally:
        locked.chmod(0o700)

    (line,) = capsys.readouterr().err.splitlines()
    assert line.startswith(f"{source}: conversion_error: --output cannot be used as a directory: ")


def test_cli_report_write_failure_is_one_line(
    workdir: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    def write_report(_report, _directory):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(cli, "write_report", write_report)

    assert cli.main(["convert", "a.eml", "--output", "out", "--report"]) == 1

    (line,) = capsys.readouterr().err.splitlines()
    assert line.startswith("a.eml: conversion_error: cannot write report: ")


def test_cli_dry_run_does_not_check_an_unused_output(workdir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # Accepted: a dry run writes nothing, so its destination is not examined.
    assert cli.main(["convert", "a.eml", "--output", "loop/out", "--dry-run"]) == 0
    assert capsys.readouterr().err == ""


# --- MCP convert_directory (R5) -------------------------------------------

MCP_CASES = [
    ("d", "loop/out", False),
    ("empty", "loop/out", False),
    ("d", "loop/out", True),
    ("d", OVERLONG + "/out", False),
    ("d", "afile/out", False),
    ("d", "afile", False),
]


@pytest.mark.parametrize(("source", "output", "dry_run"), MCP_CASES)
def test_mcp_directory_refused_output_is_a_tool_error_before_reading_sources(
    root: Path, monkeypatch: pytest.MonkeyPatch, source: str, output: str, dry_run: bool,
) -> None:
    (root / "d").mkdir()
    (root / "d" / "a.eml").write_bytes(EML)
    (root / "empty").mkdir()

    def admit(*_args, **_kwargs):
        raise AssertionError("sources were read before output_directory was checked")

    monkeypatch.setattr(mcp_server, "_admit_source_eml_files", admit)
    destination = str(root / output)

    with pytest.raises(ToolError) as caught:
        mcp_server.convert_directory(str(root / source), output_directory=destination, dry_run=dry_run)

    assert str(caught.value).startswith(f"Cannot create output_directory {destination}: ")


MCP_MBOX_OUTPUTS = ["loop/out", OVERLONG + "/out", "afile/out", "afile"]


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("output", MCP_MBOX_OUTPUTS)
def test_mcp_mbox_refused_output_is_a_tool_error_before_reading_the_source(
    root: Path, monkeypatch: pytest.MonkeyPatch, output: str, dry_run: bool,
) -> None:
    (root / "a.mbox").write_bytes(MBOX)

    def run(*_args, **_kwargs):
        raise AssertionError("the source was read before output_directory was checked")

    monkeypatch.setattr(mcp_server, "_run_mcp_mbox", run)
    monkeypatch.chdir(root)
    before = sorted(root.rglob("*"))

    # The message names the argument as the caller wrote it, not the resolved path.
    with pytest.raises(ToolError) as caught:
        mcp_server.convert_mbox("a.mbox", output_directory=output, dry_run=dry_run)

    message = str(caught.value)
    assert message.startswith(f"Cannot create output_directory {output}: ")
    assert str(root) not in message and "a.mbox" not in message
    assert sorted(root.rglob("*")) == before


def test_mcp_mbox_missing_output_is_created_only_by_a_real_run(root: Path) -> None:
    (root / "a.mbox").write_bytes(MBOX)
    destination = root / "new" / "out"

    planned = json.loads(
        mcp_server.convert_mbox(str(root / "a.mbox"), output_directory=str(destination), dry_run=True)
    )
    assert planned["skipped"] == 1 and not (root / "new").exists()

    assert json.loads(mcp_server.convert_mbox(str(root / "a.mbox"), output_directory=str(destination)))["converted"] == 1
    assert destination.is_dir()


def test_mcp_directory_missing_output_is_still_created(root: Path) -> None:
    (root / "d").mkdir()
    (root / "d" / "a.eml").write_bytes(EML)

    summary = json.loads(mcp_server.convert_directory(str(root / "d"), output_directory=str(root / "new" / "out")))

    assert summary["successes"] == 1
    assert (root / "new" / "out").is_dir()
