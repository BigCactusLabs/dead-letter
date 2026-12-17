"""Unreadable persisted settings behave like unconfigured settings."""

import logging

import pytest
from fastapi.testclient import TestClient

from dead_letter.backend.api import create_app


@pytest.mark.parametrize("unreadable_at_startup", [True, False])
def test_unreadable_settings_are_unconfigured(tmp_path, caplog, unreadable_at_startup):
    path = tmp_path / "settings.json"
    if unreadable_at_startup:
        path.mkdir()
    with caplog.at_level(logging.WARNING, logger="dead_letter.backend.settings"):
        app = create_app(settings_path=path)
        if unreadable_at_startup:
            assert len(caplog.records) == 1
        else:
            path.mkdir()
        caplog.clear()

        with TestClient(app, base_url="http://127.0.0.1") as client:
            response = client.get("/api/settings")

    assert response.status_code == 200
    assert response.json() == {
        "configured": False,
        "inbox_path": None,
        "cabinet_path": None,
        "load_error": {
            "code": "settings_unreadable",
            "message": "Saved workflow settings could not be read. Choose Inbox and Cabinet folders again.",
        },
    }
    assert len(caplog.records) == 1
    assert str(path) in caplog.records[0].message
