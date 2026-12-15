"""Bundle destination handling for MCP servers launched outside the home directory."""

import json
from pathlib import Path

from dead_letter.backend.mcp_server import convert_eml_to_bundle
from tests.backend.test_analysis_eml import email_file


def test_bundle_root_expands_home_before_creating_directories(tmp_path, monkeypatch):
    source = email_file(tmp_path)
    original = source.read_bytes()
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
