"""Bundle destination handling for MCP servers launched outside the home directory."""

import json
from pathlib import Path

from dead_letter.backend.mcp_server import convert_eml_to_bundle


def test_bundle_root_expands_home_before_creating_directories(tmp_path, monkeypatch):
    original = b"From: Sender <sender@example.com>\r\nTo: bob@example.com\r\nSubject: Bundle root\r\n\r\nHello\r\n"
    source = tmp_path / "message.eml"
    source.write_bytes(original)
    home = tmp_path / "home"
    cwd = tmp_path / "cwd"
    home.mkdir()
    cwd.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.chdir(cwd)

    result = json.loads(convert_eml_to_bundle(str(source), "~/bundles"))

    bundle = Path(result["bundle_path"])
    assert bundle.parent == home.resolve() / "bundles"
    assert (bundle / source.name).read_bytes() == original
    assert source.read_bytes() == original
    assert list(cwd.iterdir()) == []
