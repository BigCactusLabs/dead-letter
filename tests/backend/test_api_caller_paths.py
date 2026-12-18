"""Caller paths with lone surrogates or an unknown ~user get a 400 envelope (#402)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from dead_letter.backend.api import create_app
from dead_letter.backend.filesystem import FilesystemBrowser
from dead_letter.backend.watch import WatchManager

from .helpers import csrf_headers

UNKNOWN_USER = "~dead_letter_no_such_user_402"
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
    ("POST", "/api/watch", {"path": "a\ud800", "options": {"dry_run": True}}, "path"),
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
    ("PUT", "/api/settings", {"inbox_path": f"{UNKNOWN_USER}/x", "cabinet_path": "/tmp/c"}, "inbox_path"),
    ("PUT", "/api/settings", {"inbox_path": "/tmp/i", "cabinet_path": f"{UNKNOWN_USER}/x"}, "cabinet_path"),
    ("POST", "/api/mbox/jobs", {"input_path": f"{UNKNOWN_USER}/x.mbox"}, f"{UNKNOWN_USER}/x.mbox"),
]


@pytest.mark.anyio
@pytest.mark.parametrize(("method", "url", "body", "path"), UNKNOWN_USER_CASES)
async def test_unknown_home_directory_is_a_400_envelope(
    tmp_path: Path, method: str, url: str, body: dict, path: str,
) -> None:
    status, content_type, content = await _send(_app(tmp_path), method, url, body)

    assert (status, content_type) == (400, "application/json")
    error = _envelope(content)
    assert error["code"] == "invalid_request"
    assert error["path"] == path
    assert error["stage"] == "validation"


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
    app = _app(tmp_path)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        response = await client.post(
            "/api/jobs", headers=await csrf_headers(client),
            json={"mode": "file", "input_path": "~/a.eml", "options": {"dry_run": True}},
        )

    assert response.status_code == 202
    assert response.json()["output_location"]["bundle_path"] == str((tmp_path / "Cabinet" / "a").resolve())


def test_expand_user_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from dead_letter.backend.filesystem import expand_user_path

    monkeypatch.setenv("HOME", str(tmp_path))
    assert expand_user_path("~/x") == tmp_path / "x"
    assert expand_user_path("/abs/x") == Path("/abs/x")
    assert expand_user_path("rel/x") == Path("rel/x")
    with pytest.raises(ValueError, match="^Inbox path names a home directory that cannot be determined$"):
        expand_user_path(f"{UNKNOWN_USER}/x", label="Inbox path")
