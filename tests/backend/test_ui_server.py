from __future__ import annotations

from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from dead_letter.backend.ui_server import create_ui_app


@pytest.mark.anyio
async def test_ui_server_serves_index_and_static_assets() -> None:
    app = create_ui_app(frontend_root=Path("src/dead_letter/frontend"))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        index = await client.get("/")
        script = await client.get("/static/app.js")

    assert index.status_code == 200
    assert "dead-letter" in index.text
    assert "Drop .eml files to convert" in index.text
    assert '<script type="module" src="/static/app.js"></script>' in index.text
    assert "/static/vendor/alpine.min.js" not in index.text
    assert "/static/vendor/htmx.min.js" not in index.text
    assert script.status_code == 200
    assert "deadLetterApp" in script.text


def test_ui_server_warns_on_non_loopback_host(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    import dead_letter.backend.ui_server as ui_server_mod

    called: list[str] = []
    monkeypatch.setattr(ui_server_mod.uvicorn, "run", lambda _app, *, host, port: called.append(f"{host}:{port}"))

    rc = ui_server_mod.main(["--host", "0.0.0.0", "--port", "9999"])

    assert rc == 0
    assert called == ["0.0.0.0:9999"]
    stderr = capsys.readouterr().err
    assert "non-loopback" in stderr
    assert "Host" in stderr
