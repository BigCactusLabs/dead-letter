from __future__ import annotations

from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from dead_letter.backend.api import create_app
from dead_letter.backend.filesystem import FilesystemBrowser
from dead_letter.backend.schemas import JobCreateRequest, JobCreateResponse, OutputLocation

from .helpers import csrf_headers


class _StubJobManager:
    def __init__(self) -> None:
        self.requests: list[JobCreateRequest] = []

    async def create_job(self, request: JobCreateRequest, *, origin: str = "manual") -> JobCreateResponse:
        _ = origin
        self.requests.append(request)
        return JobCreateResponse(
            id="job-123",
            status="queued",
            output_location=OutputLocation(
                strategy="cabinet",
                cabinet_path="/tmp/Cabinet",
                bundle_path="/tmp/Cabinet/uploaded",
            ),
        )


@pytest.mark.anyio
async def test_api_session_rejects_untrusted_host(tmp_path: Path) -> None:
    app = create_app(
        browser=FilesystemBrowser(root=tmp_path),
        settings_path=tmp_path / "settings.json",
        worker_count=1,
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://attacker.example:8765") as client:
        response = await client.get("/api/session")

    assert response.status_code == 403
    payload = response.json()
    assert payload["errors"][0]["code"] == "host_validation_failed"
    assert "csrf_token" not in payload


@pytest.mark.anyio
async def test_untrusted_host_mutation_is_rejected_before_write(tmp_path: Path) -> None:
    app = create_app(
        browser=FilesystemBrowser(root=tmp_path),
        settings_path=tmp_path / "settings.json",
        worker_count=1,
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://attacker.example:8765") as client:
        response = await client.put(
            "/api/settings",
            headers={
                "Origin": "http://attacker.example:8765",
                "X-Dead-Letter-CSRF": app.state.csrf_token,
            },
            json={
                "inbox_path": str(tmp_path / "Inbox"),
                "cabinet_path": str(tmp_path / "Cabinet"),
            },
        )

    assert response.status_code == 403
    assert response.json()["errors"][0]["code"] == "host_validation_failed"
    assert app.state.settings.load() is None


@pytest.mark.anyio
async def test_get_routes_remain_ungated(tmp_path: Path) -> None:
    app = create_app(
        browser=FilesystemBrowser(root=tmp_path),
        settings_path=tmp_path / "settings.json",
        worker_count=1,
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        session = await client.get("/api/session")
        settings = await client.get("/api/settings")

    assert session.status_code == 200
    assert isinstance(session.json()["csrf_token"], str)
    assert settings.status_code == 200


@pytest.mark.anyio
async def test_mutating_json_route_requires_csrf_token(tmp_path: Path) -> None:
    app = create_app(
        browser=FilesystemBrowser(root=tmp_path),
        settings_path=tmp_path / "settings.json",
        worker_count=1,
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        response = await client.put(
            "/api/settings",
            json={
                "inbox_path": str(tmp_path / "Inbox"),
                "cabinet_path": str(tmp_path / "Cabinet"),
            },
        )

    assert response.status_code == 403
    assert response.json()["errors"][0]["code"] == "csrf_validation_failed"


@pytest.mark.anyio
async def test_mutating_json_route_rejects_invalid_csrf_token(tmp_path: Path) -> None:
    app = create_app(
        browser=FilesystemBrowser(root=tmp_path),
        settings_path=tmp_path / "settings.json",
        worker_count=1,
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        response = await client.put(
            "/api/settings",
            headers={"X-Dead-Letter-CSRF": "not-the-token"},
            json={
                "inbox_path": str(tmp_path / "Inbox"),
                "cabinet_path": str(tmp_path / "Cabinet"),
            },
        )

    assert response.status_code == 403
    assert response.json()["errors"][0]["code"] == "csrf_validation_failed"


@pytest.mark.anyio
async def test_mutating_json_route_accepts_session_token(tmp_path: Path) -> None:
    app = create_app(
        browser=FilesystemBrowser(root=tmp_path),
        settings_path=tmp_path / "settings.json",
        worker_count=1,
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        response = await client.put(
            "/api/settings",
            headers=await csrf_headers(client),
            json={
                "inbox_path": str(tmp_path / "Inbox"),
                "cabinet_path": str(tmp_path / "Cabinet"),
            },
        )

    assert response.status_code == 200


@pytest.mark.anyio
async def test_hostile_origin_import_is_rejected_before_write(tmp_path: Path) -> None:
    manager = _StubJobManager()
    inbox = tmp_path / "Inbox"
    app = create_app(
        browser=FilesystemBrowser(root=tmp_path),
        settings_path=tmp_path / "settings.json",
        manager=manager,
        worker_count=1,
    )
    app.state.settings.save(inbox_path=inbox, cabinet_path=tmp_path / "Cabinet")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        response = await client.post(
            "/api/import",
            headers={"Origin": "https://attacker.test"},
            files={"file": ("hello.eml", b"From: a@b\n\nHello\n", "message/rfc822")},
        )

    assert response.status_code == 403
    assert response.json()["errors"][0]["code"] == "csrf_validation_failed"
    assert manager.requests == []
    assert sorted(inbox.iterdir()) == []


@pytest.mark.anyio
async def test_cross_site_fetch_metadata_is_rejected(tmp_path: Path) -> None:
    app = create_app(
        browser=FilesystemBrowser(root=tmp_path),
        settings_path=tmp_path / "settings.json",
        manager=_StubJobManager(),
        worker_count=1,
    )
    app.state.settings.save(inbox_path=tmp_path / "Inbox", cabinet_path=tmp_path / "Cabinet")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        headers = await csrf_headers(client)
        headers["Sec-Fetch-Site"] = "cross-site"
        response = await client.post(
            "/api/import",
            headers=headers,
            files={"file": ("hello.eml", b"From: a@b\n\nHello\n", "message/rfc822")},
        )

    assert response.status_code == 403
    assert response.json()["errors"][0]["code"] == "csrf_validation_failed"


@pytest.mark.anyio
async def test_same_origin_import_accepts_session_token(tmp_path: Path) -> None:
    manager = _StubJobManager()
    app = create_app(
        browser=FilesystemBrowser(root=tmp_path),
        settings_path=tmp_path / "settings.json",
        manager=manager,
        worker_count=1,
    )
    app.state.settings.save(inbox_path=tmp_path / "Inbox", cabinet_path=tmp_path / "Cabinet")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        headers = await csrf_headers(client)
        headers["Origin"] = "http://127.0.0.1:8765"
        response = await client.post(
            "/api/import",
            headers=headers,
            files={"file": ("hello.eml", b"From: a@b\n\nHello\n", "message/rfc822")},
        )

    assert response.status_code == 202
    assert len(manager.requests) == 1


async def _raw_http_get(app, path: str, raw_headers: list[tuple[bytes, bytes]]) -> tuple[int, dict[str, list[str]], bytes]:
    status = 0
    response_headers: dict[str, list[str]] = {}
    body = bytearray()

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        nonlocal status
        if message["type"] == "http.response.start":
            status = message["status"]
            for key, value in message.get("headers", []):
                response_headers.setdefault(key.decode("latin-1").lower(), []).append(value.decode("latin-1"))
        elif message["type"] == "http.response.body":
            body.extend(message.get("body", b""))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": raw_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 8765),
    }
    await app(scope, receive, send)
    return status, response_headers, bytes(body)


@pytest.mark.anyio
async def test_api_rejects_userinfo_host_header(tmp_path: Path) -> None:
    app = create_app(
        browser=FilesystemBrowser(root=tmp_path),
        settings_path=tmp_path / "settings.json",
        worker_count=1,
    )
    status, _headers, body = await _raw_http_get(
        app, "/api/session", [(b"host", b"evil.com@127.0.0.1:8765")],
    )
    assert status == 403
    assert b"host_validation_failed" in body


@pytest.mark.anyio
async def test_api_rejects_duplicate_and_missing_host_headers(tmp_path: Path) -> None:
    app = create_app(
        browser=FilesystemBrowser(root=tmp_path),
        settings_path=tmp_path / "settings.json",
        worker_count=1,
    )
    dup_status, _headers, dup_body = await _raw_http_get(
        app,
        "/api/session",
        [(b"host", b"127.0.0.1:8765"), (b"host", b"evil.example:8765")],
    )
    missing_status, _headers, missing_body = await _raw_http_get(app, "/api/session", [])

    assert dup_status == 403
    assert b"host_validation_failed" in dup_body
    assert missing_status == 403
    assert b"host_validation_failed" in missing_body


@pytest.mark.anyio
async def test_root_rejects_untrusted_host() -> None:
    from dead_letter.backend.ui_server import create_ui_app

    app = create_ui_app(frontend_root=Path("src/dead_letter/frontend"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://attacker.example:8765") as client:
        response = await client.get("/")

    assert response.status_code == 403
    assert response.json()["errors"][0]["code"] == "host_validation_failed"


@pytest.mark.anyio
async def test_security_headers_present_without_duplicates() -> None:
    from dead_letter.backend.ui_server import create_ui_app

    expected = {
        "x-content-type-options": "nosniff",
        "x-frame-options": "DENY",
        "referrer-policy": "no-referrer",
        "permissions-policy": "camera=(), microphone=(), geolocation=(), usb=(), payment=()",
        "content-security-policy": (
            "default-src 'self'; script-src 'self' 'unsafe-eval'; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "font-src 'self'; connect-src 'self'; frame-ancestors 'none'; "
            "object-src 'none'; base-uri 'self'"
        ),
    }
    app = create_ui_app(frontend_root=Path("src/dead_letter/frontend"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        for path in ("/", "/api/about"):
            response = await client.get(path)
            assert response.status_code == 200
            for header, value in expected.items():
                assert response.headers.get_list(header) == [value]
