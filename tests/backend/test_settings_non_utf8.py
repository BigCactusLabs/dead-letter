"""Settings refuse a folder that resolves to a name that is not valid UTF-8 (#407)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from dead_letter.backend import settings as settings_module
from dead_letter.backend.api import create_app
from dead_letter.backend.filesystem import FilesystemBrowser
from dead_letter.backend.settings import SettingsStore

from .helpers import csrf_headers


async def _assert_save_is_refused(tmp_path: Path, field: str, alias: Path) -> None:
    label = {"inbox_path": "Inbox", "cabinet_path": "Cabinet"}[field]
    settings_path = tmp_path / "settings.json"
    old = SettingsStore(settings_path).save(inbox_path=tmp_path / "old-in", cabinet_path=tmp_path / "old-cab")
    saved = settings_path.read_bytes()
    before = sorted(os.listdir(os.fsencode(tmp_path)))
    app = create_app(browser=FilesystemBrowser(root=tmp_path), settings_path=settings_path, worker_count=1)
    body = {"inbox_path": str(tmp_path / "new-in"), "cabinet_path": str(tmp_path / "new-cab")}
    body[field] = str(alias)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        refused = await client.put("/api/settings", headers=await csrf_headers(client), json=body)
        current = await client.get("/api/settings")

    assert refused.status_code == 400
    assert refused.json() == {"errors": [{
        "path": field,
        "code": "invalid_request",
        "message": f"{label} path resolves to a name that is not valid UTF-8 and cannot be saved.",
        "stage": "validation",
    }]}
    assert sorted(os.listdir(os.fsencode(tmp_path))) == before
    assert settings_path.read_bytes() == saved
    assert current.json() == {
        "configured": True, "inbox_path": str(old.inbox_path), "cabinet_path": str(old.cabinet_path),
    }


@pytest.mark.anyio
@pytest.mark.parametrize("field", ["inbox_path", "cabinet_path"])
async def test_folder_resolving_to_a_non_utf8_name_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str,
) -> None:
    alias = tmp_path / "alias"
    real = settings_module.resolve_path

    def resolve(path: str | Path) -> Path:
        # What a symlink to a directory named b"caf\xe9" resolves to on POSIX.
        return tmp_path / "caf\udce9" if Path(path) == alias else real(path)

    monkeypatch.setattr(settings_module, "resolve_path", resolve)

    await _assert_save_is_refused(tmp_path, field, alias)


@pytest.mark.anyio
@pytest.mark.parametrize("field", ["inbox_path", "cabinet_path"])
async def test_real_symlink_to_a_non_utf8_directory_is_refused(tmp_path: Path, field: str) -> None:
    raw_path = os.path.join(os.fsencode(tmp_path), b"caf\xe9")
    try:
        os.mkdir(raw_path)
    except (OSError, UnicodeDecodeError) as exc:
        pytest.skip(f"this filesystem refuses a name that is not valid UTF-8: {exc}")
    if b"caf\xe9" not in os.listdir(os.fsencode(tmp_path)):
        pytest.skip("this filesystem rewrites a name that is not valid UTF-8")
    alias = tmp_path / "alias"
    os.symlink(raw_path, os.fsencode(alias))

    await _assert_save_is_refused(tmp_path, field, alias)


def test_a_valid_non_ascii_folder_is_still_saved(tmp_path: Path) -> None:
    store = SettingsStore(tmp_path / "settings.json")

    saved = store.save(inbox_path=tmp_path / "caf\u00e9", cabinet_path=tmp_path / "\U0001f4e7")

    assert store.load() == saved
