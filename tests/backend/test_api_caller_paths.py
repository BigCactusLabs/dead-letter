"""Caller paths with lone surrogates or an unknown ~user get a 400 envelope (#402)."""

from __future__ import annotations

import errno
import json
import os
import sys
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from dead_letter.backend import cli
from dead_letter.backend.api import create_app
from dead_letter.backend.filesystem import FilesystemBrowser, resolve_path
from dead_letter.backend.watch import WatchManager

from .helpers import UNKNOWN_USER, csrf_headers, make_home_indeterminate

# A name no POSIX system has; only the POSIX-only test looks it up for real.
REAL_UNKNOWN_USER = "~dead_letter_real_unknown_user_402"


@pytest.fixture(autouse=True)
def _indeterminate_home(monkeypatch: pytest.MonkeyPatch) -> None:
    make_home_indeterminate(monkeypatch)
EML = b"From: alice@example.com\r\nTo: bob@example.com\r\nSubject: hi\r\nMessage-ID: <1@example.com>\r\n\r\nhello\r\n"


def _app(tmp_path: Path):
    app = create_app(browser=FilesystemBrowser(root=tmp_path), settings_path=tmp_path / "settings.json", worker_count=1)
    app.state.settings.save(inbox_path=tmp_path / "Inbox", cabinet_path=tmp_path / "Cabinet")
    return app


async def _send(app, method: str, url: str, body: object) -> tuple[int, str, bytes]:
    # Raw JSON: httpx's json= cannot encode a lone surrogate.
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://127.0.0.1:8765",
    ) as client:
        headers = {**await csrf_headers(client), "content-type": "application/json"}
        response = await client.request(method, url, headers=headers, content=json.dumps(body))
    return response.status_code, response.headers["content-type"], response.content


def _envelope(content: bytes) -> dict[str, object]:
    payload = json.loads(content.decode("utf-8"))
    (error,) = payload["errors"]
    return error


SURROGATE_CASES = [
    ("POST", "/api/jobs", {"mode": "file", "input_path": "/nonexistent/\ud800.eml", "options": {"dry_run": True}},
     "input_path"),
    ("POST", "/api/jobs", {"mode": "directory", "input_path": "a\ud800"}, "input_path"),
    ("POST", "/api/jobs", {"mode": "file", "input_path": "/nonexistent/\udcff.eml"}, "input_path"),
    ("POST", "/api/watch", {"path": "a\ud800", "options": {"dry_run": True}}, "path"),
    ("POST", "/api/watch", {"path": "/tmp/\udcff"}, "path"),
    ("PUT", "/api/settings", {"inbox_path": "/tmp/\ud800", "cabinet_path": "/tmp/c"}, "inbox_path"),
    ("PUT", "/api/settings", {"inbox_path": "/tmp/i", "cabinet_path": "/tmp/\udfff"}, "cabinet_path"),
    ("POST", "/api/mbox/jobs", {"input_path": "\ud800.mbox"}, "input_path"),
    ("POST", "/api/mbox/jobs", {"input_path": "a.zip", "options": {"member": "\ud800.mbox"}}, "options.member"),
]


@pytest.mark.anyio
@pytest.mark.parametrize(("method", "url", "body", "field"), SURROGATE_CASES)
async def test_lone_surrogate_in_request_text_is_a_400_validation_error(
    tmp_path: Path, method: str, url: str, body: dict, field: str,
) -> None:
    status, content_type, content = await _send(_app(tmp_path), method, url, body)

    assert (status, content_type) == (400, "application/json")
    error = _envelope(content)
    assert error["code"] == "validation_error"
    assert error["path"] == field
    assert error["stage"] == "validation"
    assert "\\ud8" not in content.decode("utf-8") and "\\udf" not in content.decode("utf-8")


@pytest.mark.anyio
async def test_key_with_lone_surrogate_is_a_400_validation_error(tmp_path: Path) -> None:
    body = {"mode": "file", "input_path": "/nonexistent/a.eml", "\ud800": 1}

    status, content_type, content = await _send(_app(tmp_path), "POST", "/api/jobs", body)

    assert (status, content_type) == (400, "application/json")
    assert _envelope(content)["code"] == "validation_error"


UNKNOWN_USER_CASES = [
    ("POST", "/api/jobs", {"mode": "file", "input_path": f"{UNKNOWN_USER}/x.eml", "options": {"dry_run": True}},
     f"{UNKNOWN_USER}/x.eml"),
    ("POST", "/api/jobs", {"mode": "directory", "input_path": f"{UNKNOWN_USER}/mail"}, f"{UNKNOWN_USER}/mail"),
    ("POST", "/api/watch", {"path": f"{UNKNOWN_USER}/x", "options": {"dry_run": True}}, f"{UNKNOWN_USER}/x"),
    ("PUT", "/api/settings", {"inbox_path": f"{UNKNOWN_USER}/x", "cabinet_path": "<tmp>/c"}, "inbox_path"),
    ("PUT", "/api/settings", {"inbox_path": "<tmp>/i", "cabinet_path": f"{UNKNOWN_USER}/x"}, "cabinet_path"),
    ("POST", "/api/mbox/jobs", {"input_path": f"{UNKNOWN_USER}/x.mbox"}, f"{UNKNOWN_USER}/x.mbox"),
]


@pytest.mark.anyio
@pytest.mark.parametrize(("method", "url", "body", "path"), UNKNOWN_USER_CASES)
async def test_unknown_home_directory_is_a_400_envelope(
    tmp_path: Path, method: str, url: str, body: dict, path: str,
) -> None:
    body = {key: value.replace("<tmp>", str(tmp_path)) if isinstance(value, str) else value
            for key, value in body.items()}
    status, content_type, content = await _send(_app(tmp_path), method, url, body)

    assert (status, content_type) == (400, "application/json")
    error = _envelope(content)
    assert error["code"] == "invalid_request"
    assert error["path"] == path
    assert error["stage"] == "validation"


@pytest.mark.anyio
@pytest.mark.skipif(sys.platform == "win32", reason="Windows guesses a sibling profile for any ~user")
async def test_real_unknown_user_lookup_is_a_400_envelope(tmp_path: Path) -> None:
    status, _content_type, content = await _send(
        _app(tmp_path), "POST", "/api/jobs", {"mode": "directory", "input_path": f"{REAL_UNKNOWN_USER}/mail"},
    )

    assert status == 400
    assert _envelope(content)["message"] == "path names a home directory that cannot be determined"


@pytest.mark.anyio
async def test_settings_unknown_home_keeps_saved_settings(tmp_path: Path) -> None:
    app = _app(tmp_path)
    before = app.state.settings.load()

    status, _content_type, _content = await _send(
        app, "PUT", "/api/settings", {"inbox_path": f"{UNKNOWN_USER}/x", "cabinet_path": str(tmp_path / "C2")},
    )

    assert status == 400
    assert app.state.settings.load() == before


@pytest.mark.anyio
async def test_filesystem_browse_treats_tilde_as_a_relative_name(tmp_path: Path) -> None:
    async with AsyncClient(transport=ASGITransport(app=_app(tmp_path)), base_url="http://127.0.0.1:8765") as client:
        response = await client.get("/api/fs/list", params={"path": f"{UNKNOWN_USER}/x"})

    assert (response.status_code, response.headers["content-type"]) == (404, "application/json")
    assert response.json()["errors"][0]["code"] == "invalid_request"


@pytest.mark.anyio
async def test_watch_manager_start_reports_unknown_home_as_value_error(tmp_path: Path) -> None:
    watcher = WatchManager(browser=FilesystemBrowser(root=tmp_path))

    with pytest.raises(ValueError, match="home directory"):
        await watcher.start(f"{UNKNOWN_USER}/x", {}, object())  # type: ignore[arg-type]
    assert watcher.status().active is False


@pytest.mark.anyio
async def test_valid_tilde_path_still_expands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / "a.eml").write_bytes(EML)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    app = _app(tmp_path)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        response = await client.post(
            "/api/jobs", headers=await csrf_headers(client),
            json={"mode": "file", "input_path": "~/a.eml", "options": {"dry_run": True}},
        )

    assert response.status_code == 202
    assert response.json()["output_location"]["bundle_path"] == str((tmp_path / "Cabinet" / "a").resolve())


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["file", "directory"])
@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("input_path", ["", " ", " /a.eml", ".", "Projects", "./Projects", "../x", "a.eml", "~nosuchuser/x"])
async def test_job_rejects_nonabsolute_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, dry_run: bool, input_path: str,
) -> None:
    cwd = tmp_path / "server"
    projects = cwd / "Projects"
    sibling = tmp_path / "x"
    projects.mkdir(parents=True)
    sibling.mkdir()
    for directory in (cwd, projects, sibling):
        (directory / "a.eml").write_bytes(EML)
    monkeypatch.chdir(cwd)
    make_home_indeterminate(monkeypatch, "~nosuchuser")
    app = _app(tmp_path)
    before = {entry: entry.read_bytes() if entry.is_file() else None for entry in tmp_path.rglob("*")}

    status, content_type, content = await _send(
        app, "POST", "/api/jobs", {"mode": mode, "input_path": input_path, "options": {"dry_run": dry_run}},
    )

    assert (status, content_type) == (400, "application/json")
    assert _envelope(content) == {
        "code": "invalid_request",
        "path": input_path,
        "stage": "validation",
        "message": (
            "path names a home directory that cannot be determined"
            if input_path == "~nosuchuser/x" else "input_path must be an absolute path"
        ),
    }
    assert not app.state.job_manager._jobs
    assert {entry: entry.read_bytes() if entry.is_file() else None for entry in tmp_path.rglob("*")} == before


@pytest.mark.anyio
@pytest.mark.parametrize("spelling", ["absolute", "~", "~/mail"])
async def test_directory_job_accepts_absolute_and_home_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spelling: str,
) -> None:
    home = tmp_path / "home"
    mail = home / "mail"
    mail.mkdir(parents=True)
    (mail / "a.eml").write_bytes(EML)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    app = _app(tmp_path)

    status, _, content = await _send(
        app, "POST", "/api/jobs",
        {"mode": "directory", "input_path": str(mail) if spelling == "absolute" else spelling,
         "options": {"dry_run": True}},
    )

    assert status == 202
    job = await app.state.job_manager.wait_for_terminal(json.loads(content)["id"])
    assert job.status == "succeeded"
    assert job.progress.total == 1


def test_expand_user_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from dead_letter.backend.filesystem import expand_user_path

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert expand_user_path("~/x") == tmp_path / "x"
    assert expand_user_path("/abs/x") == Path("/abs/x")
    assert expand_user_path("rel/x") == Path("rel/x")
    with pytest.raises(ValueError, match="^Inbox path names a home directory that cannot be determined$"):
        expand_user_path(f"{UNKNOWN_USER}/x", label="Inbox path")


@pytest.mark.anyio
async def test_validation_error_does_not_echo_the_rejected_input(tmp_path: Path) -> None:
    marker = "rejected-value-402"
    status, _content_type, content = await _send(
        _app(tmp_path), "POST", "/api/jobs", {"mode": marker, "input_path": f"/{marker}.eml"},
    )

    assert status == 400
    assert _envelope(content)["path"] == "mode"
    assert marker not in content.decode("utf-8")


@pytest.mark.anyio
async def test_error_envelope_escapes_surrogates_from_exception_text(tmp_path: Path) -> None:
    app = _app(tmp_path)

    async def create_job(_request, **_kwargs):
        # A name read from disk keeps its undecodable byte as a surrogate escape.
        raise ValueError("Input file does not exist: /mail/\udcff.eml")

    app.state.job_manager.create_job = create_job

    status, content_type, content = await _send(app, "POST", "/api/jobs", {"mode": "file", "input_path": "/mail/a.eml"})

    assert (status, content_type) == (400, "application/json")
    assert _envelope(content)["message"] == "Input file does not exist: /mail/\\udcff.eml"


def test_error_item_shows_surrogates_as_escapes() -> None:
    from dead_letter.backend.schemas import ErrorItem

    item = ErrorItem(path="/x/\udcff", code="invalid_request", message="bad \ud800", stage="validation")

    assert (item.path, item.message) == ("/x/\\udcff", "bad \\ud800")
    assert item.model_dump_json().encode("utf-8")


# --- paths the OS refuses: the same answer on every supported Python ------
# These simulate Python 3.12's resolve() RuntimeError for a loop and the
# ENAMETOOLONG that 3.12/3.13 predicates raise; CI also runs real 3.12, 3.14 and 3.15.

LOOP = "loop-402"
LONG = "long-402"


@pytest.fixture
def older_python_path_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """Python 3.12 resolve() raises RuntimeError on a symlink loop; 3.12/3.13
    exists()/is_dir()/is_file() raise ENAMETOOLONG. Simulate both for marked paths.
    The routes must answer as they do on 3.14, where neither raises."""
    original_resolve = Path.resolve

    def resolve(self: Path, strict: bool = False) -> Path:
        if LOOP in str(self):
            raise RuntimeError(f"Symlink loop from {str(self)!r}")
        return original_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", resolve)
    for name in ("exists", "is_dir", "is_file"):
        original = getattr(Path, name)

        def predicate(self: Path, *args, _original=original, **kwargs) -> bool:
            if LONG in str(self):
                raise OSError(errno.ENAMETOOLONG, "File name too long", str(self))
            return _original(self, *args, **kwargs)

        monkeypatch.setattr(Path, name, predicate)


def _refused_cases(root: Path) -> list[tuple[str, str, dict, set[int]]]:
    cases = []
    for marker in (LOOP, LONG):
        absolute = str(root / marker / "x")
        cases += [
            ("POST", "/api/jobs", {"mode": "file", "input_path": absolute + ".eml"}, {400}),
            ("POST", "/api/jobs", {"mode": "directory", "input_path": absolute}, {400}),
            ("POST", "/api/watch", {"path": absolute}, {404}),
            ("POST", "/api/watch", {"path": f"{marker}/x"}, {404}),
            ("POST", "/api/mbox/jobs", {"input_path": f"{marker}/x.mbox"}, {400}),
        ]
    return cases


@pytest.mark.anyio
@pytest.mark.parametrize("index", range(10))
async def test_paths_older_pythons_refuse_are_never_a_500(
    tmp_path: Path, older_python_path_errors: None, index: int,
) -> None:
    method, url, body, expected = _refused_cases(tmp_path)[index]

    status, content_type, content = await _send(_app(tmp_path), method, url, body)

    assert status in expected
    assert content_type == "application/json"
    assert _envelope(content)["code"] == "invalid_request"


@pytest.mark.anyio
@pytest.mark.parametrize(("marker", "status"), [(LOOP, 404), (LONG, 404)])
async def test_filesystem_browse_refused_paths_keep_their_mapping(
    tmp_path: Path, older_python_path_errors: None, marker: str, status: int,
) -> None:
    async with AsyncClient(transport=ASGITransport(app=_app(tmp_path)), base_url="http://127.0.0.1:8765") as client:
        response = await client.get("/api/fs/list", params={"path": f"{marker}/x"})

    assert (response.status_code, response.headers["content-type"]) == (status, "application/json")


@pytest.mark.anyio
async def test_real_symlink_loop_and_overlong_name_are_not_a_500(tmp_path: Path) -> None:
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    overlong = str(tmp_path / ("x" * 5000))
    app = _app(tmp_path)
    for body in (
        {"mode": "file", "input_path": str(loop / "a.eml")},
        {"mode": "directory", "input_path": str(loop)},
        {"mode": "directory", "input_path": overlong},
    ):
        status, content_type, _content = await _send(app, "POST", "/api/jobs", body)
        assert (status, content_type) == (400, "application/json")
    for path in (str(loop), overlong):
        status, content_type, _content = await _send(app, "POST", "/api/watch", {"path": path})
        assert (status, content_type) == (404, "application/json")


@pytest.mark.parametrize("marker", [LOOP, LONG])
def test_cli_refused_input_path_is_one_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    older_python_path_errors: None, marker: str,
) -> None:
    monkeypatch.chdir(tmp_path)

    assert cli.main(["convert", f"{marker}/x.eml"]) == 1

    (line,) = capsys.readouterr().err.splitlines()
    assert line.startswith("x.eml: conversion_error: ")


def test_resolve_path_falls_back_to_realpath_on_a_resolve_runtime_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, older_python_path_errors: None,
) -> None:
    monkeypatch.chdir(tmp_path)
    for path in (Path(LOOP), Path(LOOP) / "child", tmp_path / LOOP / "child"):
        assert resolve_path(path) == Path(os.path.realpath(path))


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink loop")
def test_resolve_path_returns_the_realpath_of_a_real_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "loop").symlink_to(tmp_path / "loop")
    monkeypatch.chdir(tmp_path)
    for path in (Path("loop"), Path("loop/child"), tmp_path / "loop", tmp_path / "loop" / "child"):
        assert resolve_path(path) == Path(os.path.realpath(path))
