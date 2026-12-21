"""Saved settings that cannot be used report a fixed-code reason (issue #382)."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dead_letter.backend import settings as settings_module
from dead_letter.backend.api import create_app
from dead_letter.backend.filesystem import FilesystemBrowser
from dead_letter.backend.settings import SettingsStore

SECRET = "zz-secret-marker"


def _get(tmp_path: Path, settings_path: Path, caplog: pytest.LogCaptureFixture) -> dict:
    app = create_app(settings_path=settings_path, browser=FilesystemBrowser(root=tmp_path))
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="dead_letter.backend.settings"):
        with TestClient(app, base_url="http://127.0.0.1") as client:
            response = client.get("/api/settings")
    assert response.status_code == 200
    return response.json()


def _assert_one_private_warning(caplog: pytest.LogCaptureFixture, settings_path: Path, code: str, *private: str) -> None:
    records = [r for r in caplog.records if r.name == "dead_letter.backend.settings"]
    assert len(records) == 1
    message = records[0].getMessage()
    assert message == f"Ignoring workflow settings at {settings_path.resolve()} ({code})"
    for value in private:
        assert value not in message


def _assert_load_error(payload: dict, code: str, *private: str) -> None:
    assert set(payload) == {"configured", "inbox_path", "cabinet_path", "load_error"}
    assert payload["configured"] is False
    assert payload["inbox_path"] is None
    assert payload["cabinet_path"] is None
    assert set(payload["load_error"]) == {"code", "message"}
    assert payload["load_error"]["code"] == code
    assert payload["load_error"]["message"]
    for value in private:
        assert value not in payload["load_error"]["message"]


def _write_folders(settings_path: Path, inbox: object, cabinet: object) -> None:
    settings_path.write_text(json.dumps({"inbox_path": inbox, "cabinet_path": cabinet}), encoding="utf-8")


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(b"\xff\xfe" + SECRET.encode(), id="invalid-utf8"),
        pytest.param(("{" + SECRET).encode(), id="invalid-json"),
        pytest.param(json.dumps([SECRET]).encode(), id="non-object"),
        pytest.param(json.dumps({"inbox_path": "/" + SECRET}).encode(), id="missing-key"),
        pytest.param(json.dumps({"inbox_path": "/" + SECRET, "cabinet_path": 123}).encode(), id="int"),
        pytest.param(json.dumps({"inbox_path": "/" + SECRET, "cabinet_path": None}).encode(), id="null"),
        pytest.param(json.dumps({"inbox_path": True, "cabinet_path": "/" + SECRET}).encode(), id="bool"),
        pytest.param(json.dumps({"inbox_path": ["/a"], "cabinet_path": "/" + SECRET}).encode(), id="list"),
        pytest.param(json.dumps({"inbox_path": {"p": 1}, "cabinet_path": "/" + SECRET}).encode(), id="dict"),
    ],
)
def test_malformed_settings_report_fixed_code(tmp_path, caplog, raw):
    settings_path = tmp_path / "settings.json"
    settings_path.write_bytes(raw)
    payload = _get(tmp_path, settings_path, caplog)
    _assert_load_error(payload, "settings_malformed", SECRET, str(tmp_path))
    _assert_one_private_warning(caplog, settings_path, "settings_malformed", SECRET)


@pytest.mark.parametrize("direction", ["cabinet_in_inbox", "inbox_in_cabinet"])
def test_nested_folders_report_rejected(tmp_path, caplog, direction):
    outer = tmp_path / f"Outer-{SECRET}"
    inner = outer / "Inner"
    inner.mkdir(parents=True)
    # Spell the outer folder under another letter case when the volume allows it.
    swapped = tmp_path / f"outer-{SECRET}"
    outer_spelling = swapped if swapped.exists() else outer
    settings_path = tmp_path / "settings.json"
    if direction == "cabinet_in_inbox":
        _write_folders(settings_path, str(outer_spelling), str(inner))
    else:
        _write_folders(settings_path, str(inner), str(outer_spelling))
    payload = _get(tmp_path, settings_path, caplog)
    _assert_load_error(payload, "settings_rejected", SECRET, str(tmp_path))
    _assert_one_private_warning(caplog, settings_path, "settings_rejected", SECRET)


def _regular_file(tmp_path: Path) -> tuple[str, str]:
    target = tmp_path / f"file-{SECRET}"
    target.write_text("x", encoding="utf-8")
    return str(target), str(tmp_path / "Cabinet")


def _under_regular_file(tmp_path: Path) -> tuple[str, str]:
    parent = tmp_path / f"file-{SECRET}"
    parent.write_text("x", encoding="utf-8")
    return str(tmp_path / "Inbox"), str(parent / "Cabinet")


def _embedded_nul(tmp_path: Path) -> tuple[str, str]:
    return str(tmp_path / f"In\x00{SECRET}"), str(tmp_path / "Cabinet")


def _unknown_user(tmp_path: Path) -> tuple[str, str]:
    return f"~{SECRET}-no-such-user/Inbox", str(tmp_path / "Cabinet")


def _relative(tmp_path: Path) -> tuple[str, str]:
    return f"relative/{SECRET}", str(tmp_path / "Cabinet")


@pytest.mark.parametrize(
    "folders",
    [_regular_file, _under_regular_file, _embedded_nul, _unknown_user, _relative],
    ids=["regular-file", "unreachable-under-file", "embedded-nul", "unknown-user", "relative"],
)
def test_unusable_folder_reports_folder_missing(tmp_path, caplog, folders):
    inbox, cabinet = folders(tmp_path)
    settings_path = tmp_path / "settings.json"
    _write_folders(settings_path, inbox, cabinet)
    payload = _get(tmp_path, settings_path, caplog)
    _assert_load_error(payload, "settings_folder_missing", SECRET, str(tmp_path))
    _assert_one_private_warning(caplog, settings_path, "settings_folder_missing", SECRET)


@pytest.mark.parametrize("field", ["inbox", "cabinet"])
def test_saved_folder_resolving_to_a_non_utf8_name_reports_folder_missing(tmp_path, caplog, monkeypatch, field):
    alias = tmp_path / f"alias-{SECRET}"
    folders = {"inbox": str(tmp_path / "Inbox"), "cabinet": str(tmp_path / "Cabinet"), field: str(alias)}
    settings_path = tmp_path / "settings.json"
    _write_folders(settings_path, folders["inbox"], folders["cabinet"])
    real = settings_module.resolve_path

    def resolve(path: Path) -> Path:
        # What a symlink to a directory named b"caf\xe9" resolves to on POSIX.
        return tmp_path / "caf\udce9" if Path(path) == alias else real(path)

    monkeypatch.setattr(settings_module, "resolve_path", resolve)

    payload = _get(tmp_path, settings_path, caplog)
    _assert_load_error(payload, "settings_folder_missing", SECRET, str(tmp_path), "caf")
    _assert_one_private_warning(caplog, settings_path, "settings_folder_missing", SECRET, "caf")


@pytest.mark.parametrize("field", ["inbox", "cabinet"])
def test_saved_folder_replaced_by_a_real_non_utf8_symlink_reports_folder_missing(tmp_path, caplog, field):
    raw_path = os.path.join(os.fsencode(tmp_path), b"caf\xe9")
    try:
        os.mkdir(raw_path)
    except (OSError, UnicodeDecodeError) as exc:
        pytest.skip(f"this filesystem refuses a name that is not valid UTF-8: {exc}")
    if b"caf\xe9" not in os.listdir(os.fsencode(tmp_path)):
        pytest.skip("this filesystem rewrites a name that is not valid UTF-8")
    settings_path = tmp_path / "settings.json"
    folders = {"inbox": tmp_path / "Inbox", "cabinet": tmp_path / "Cabinet"}
    SettingsStore(settings_path).save(inbox_path=folders["inbox"], cabinet_path=folders["cabinet"])
    folders[field].rmdir()
    os.symlink(raw_path, os.fsencode(folders[field]))

    payload = _get(tmp_path, settings_path, caplog)
    _assert_load_error(payload, "settings_folder_missing", str(tmp_path), "caf")
    _assert_one_private_warning(caplog, settings_path, "settings_folder_missing", "caf")


def test_saved_folders_with_valid_non_ascii_names_still_load(tmp_path, caplog):
    inbox, cabinet = tmp_path / "caf\u00e9", tmp_path / "\U0001f4e7"
    inbox.mkdir()
    cabinet.mkdir()
    settings_path = tmp_path / "settings.json"
    _write_folders(settings_path, str(inbox), str(cabinet))
    assert _get(tmp_path, settings_path, caplog) == {
        "configured": True,
        "inbox_path": str(inbox.resolve()),
        "cabinet_path": str(cabinet.resolve()),
    }
    assert caplog.records == []


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), reason="needs POSIX perms")
def test_unreadable_settings_keep_existing_warning(tmp_path, caplog):
    settings_path = tmp_path / "settings.json"
    _write_folders(settings_path, str(tmp_path / SECRET), str(tmp_path / "Cabinet"))
    settings_path.chmod(0)
    try:
        payload = _get(tmp_path, settings_path, caplog)
    finally:
        settings_path.chmod(0o600)
    _assert_load_error(payload, "settings_unreadable", SECRET, str(tmp_path))
    assert len(caplog.records) == 1
    assert caplog.records[0].getMessage().startswith(f"Cannot read workflow settings at {settings_path}: ")


def test_missing_and_valid_settings_omit_load_error(tmp_path, caplog):
    settings_path = tmp_path / "settings.json"
    assert _get(tmp_path, settings_path, caplog) == {"configured": False, "inbox_path": None, "cabinet_path": None}
    assert caplog.records == []

    inbox, cabinet = tmp_path / "Inbox", tmp_path / "Cabinet"
    inbox.mkdir()
    cabinet.mkdir()
    _write_folders(settings_path, str(inbox), str(cabinet))
    assert _get(tmp_path, settings_path, caplog) == {
        "configured": True,
        "inbox_path": str(inbox.resolve()),
        "cabinet_path": str(cabinet.resolve()),
    }
    assert caplog.records == []


def test_deleted_saved_folders_still_load(tmp_path, caplog):
    settings_path = tmp_path / "settings.json"
    _write_folders(settings_path, str(tmp_path / "gone-inbox"), str(tmp_path / "gone-cabinet"))
    assert _get(tmp_path, settings_path, caplog)["configured"] is True
    assert caplog.records == []


def test_correcting_saved_file_clears_load_error(tmp_path, caplog):
    settings_path = tmp_path / "settings.json"
    settings_path.write_text("{bad", encoding="utf-8")
    app = create_app(settings_path=settings_path, browser=FilesystemBrowser(root=tmp_path))
    inbox, cabinet = tmp_path / "Inbox", tmp_path / "Cabinet"
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.get("/api/settings").json()["load_error"]["code"] == "settings_malformed"
        inbox.mkdir()
        cabinet.mkdir()
        _write_folders(settings_path, str(inbox), str(cabinet))
        assert client.get("/api/settings").json() == {
            "configured": True,
            "inbox_path": str(inbox.resolve()),
            "cabinet_path": str(cabinet.resolve()),
        }


def test_put_settings_omits_load_error_after_failed_load(tmp_path):
    settings_path = tmp_path / "settings.json"
    settings_path.write_text("[]", encoding="utf-8")
    app = create_app(settings_path=settings_path, browser=FilesystemBrowser(root=tmp_path))
    with TestClient(app, base_url="http://127.0.0.1") as client:
        client.headers["x-dead-letter-csrf"] = client.get("/api/session").json()["csrf_token"]
        response = client.put(
            "/api/settings",
            json={"inbox_path": str(tmp_path / "Inbox"), "cabinet_path": str(tmp_path / "Cabinet")},
        )
        assert response.status_code == 200
        assert "load_error" not in response.json()
        assert "load_error" not in client.get("/api/settings").json()


def test_get_settings_reads_file_once_per_request(tmp_path, caplog, monkeypatch):
    settings_path = tmp_path / "settings.json"
    settings_path.write_text("[]", encoding="utf-8")
    app = create_app(settings_path=settings_path, browser=FilesystemBrowser(root=tmp_path))
    calls = []
    real = SettingsStore.load_result

    def counting(self):
        calls.append(1)
        return real(self)

    monkeypatch.setattr(SettingsStore, "load_result", counting)
    with caplog.at_level(logging.WARNING, logger="dead_letter.backend.settings"):
        with TestClient(app, base_url="http://127.0.0.1") as client:
            caplog.clear()
            client.get("/api/settings")
    assert len(calls) == 1
    assert len(caplog.records) == 1


def test_load_keeps_optional_return(tmp_path):
    store = SettingsStore(tmp_path / "settings.json")
    store.path.write_text("[]", encoding="utf-8")
    assert store.load() is None


def test_direct_read_distinguishes_missing_from_permission_denied(tmp_path, monkeypatch, caplog):
    """F1: missing file is silent first run; stat/open PermissionError is settings_unreadable."""
    import errno
    from pathlib import Path

    path = tmp_path / "settings.json"
    store = SettingsStore(path)

    # Disappeared file -> silent first run even if exists() were stale.
    with caplog.at_level("WARNING", logger="dead_letter.backend.settings"):
        res_missing = store.load_result()
    assert res_missing.settings is None and res_missing.error is None
    assert caplog.records == []

    # PermissionError on read_text -> settings_unreadable with existing warning text.
    original_read_text = Path.read_text

    def denied_read(self, *args, **kwargs):
        if self == path.resolve():
            raise PermissionError(errno.EACCES, "Permission denied", str(self))
        return original_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", denied_read)
    with caplog.at_level("WARNING", logger="dead_letter.backend.settings"):
        res_denied = store.load_result()
    assert res_denied.settings is None
    assert res_denied.error is not None and res_denied.error.code == "settings_unreadable"
    assert len(caplog.records) == 1
    assert "Cannot read workflow settings" in caplog.records[0].getMessage()


def test_huge_integer_in_json_returns_settings_malformed_not_500(tmp_path):
    """F2: oversized integer exceeding int-string limit yields settings_malformed, not 500."""
    from fastapi.testclient import TestClient
    from dead_letter.backend.api import create_app

    settings_path = tmp_path / "settings.json"
    huge = "9" * 5000
    settings_path.write_text(f'{{"inbox_path": {huge}, "cabinet_path": "/tmp/cab"}}', encoding="utf-8")

    app = create_app(settings_path=settings_path)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        resp = client.get("/api/settings")
    assert resp.status_code == 200
    body = resp.json()
    assert body["configured"] is False
    assert body["load_error"]["code"] == "settings_malformed"


def test_unpaired_surrogate_in_json_path_returns_settings_malformed_not_500(tmp_path):
    """F3: escaped lone surrogate in JSON path yields settings_malformed, not UTF-8 500."""
    from fastapi.testclient import TestClient
    from dead_letter.backend.api import create_app

    settings_path = tmp_path / "settings.json"
    settings_path.write_text(
        '{"inbox_path": "/tmp/in\\udc80", "cabinet_path": "/tmp/cab"}',
        encoding="utf-8",
    )

    app = create_app(settings_path=settings_path)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        resp = client.get("/api/settings")
    assert resp.status_code == 200
    body = resp.json()
    assert body["configured"] is False
    assert body["inbox_path"] is None and body["cabinet_path"] is None
    assert body["load_error"]["code"] == "settings_malformed"
