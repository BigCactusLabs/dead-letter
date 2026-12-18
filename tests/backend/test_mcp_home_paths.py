"""An unknown ~user in an MCP tool path is an ordinary ToolError (#402)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from dead_letter.backend import mcp_server

from .helpers import UNKNOWN_USER, make_home_indeterminate

REAL_UNKNOWN_USER = "~dead_letter_real_unknown_user_402"
EML = b"From: alice@example.com\r\nTo: bob@example.com\r\nSubject: hi\r\nMessage-ID: <1@example.com>\r\n\r\nhello\r\n"
MBOX = b"From x Mon Jan  1 00:00:00 2024\nSubject: s\n\nbody\n"


@pytest.fixture
def sources(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    make_home_indeterminate(monkeypatch)
    (tmp_path / "a.eml").write_bytes(EML)
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "b.eml").write_bytes(EML)
    (tmp_path / "a.mbox").write_bytes(MBOX)
    return tmp_path


def _cases(root: Path) -> list[tuple[str, dict[str, str], str]]:
    return [
        ("convert_eml", {"eml_path": f"{UNKNOWN_USER}/a.eml"}, "eml_path"),
        ("get_diagnostics", {"eml_path": f"{UNKNOWN_USER}/a.eml"}, "eml_path"),
        ("convert_eml_to_bundle", {"eml_path": f"{UNKNOWN_USER}/a.eml", "bundle_root": str(root / "b")}, "eml_path"),
        ("convert_eml_to_bundle", {"eml_path": str(root / "a.eml"), "bundle_root": f"{UNKNOWN_USER}/b"},
         "bundle_root"),
        ("convert_directory", {"directory": f"{UNKNOWN_USER}/d", "output_directory": str(root / "o")}, "directory"),
        ("convert_directory", {"directory": str(root / "d"), "output_directory": f"{UNKNOWN_USER}/o"},
         "output_directory"),
        ("convert_mbox", {"path": f"{UNKNOWN_USER}/a.mbox", "output_directory": str(root / "o")}, "path"),
        ("convert_mbox", {"path": str(root / "a.mbox"), "output_directory": f"{UNKNOWN_USER}/o"}, "output_directory"),
    ]


@pytest.mark.parametrize("index", range(8))
def test_unknown_home_in_tool_path_raises_tool_error(sources: Path, index: int) -> None:
    tool, arguments, name = _cases(sources)[index]

    with pytest.raises(ToolError, match=f"^{name} names a home directory that cannot be determined: "):
        getattr(mcp_server, tool)(**arguments)

    assert not (sources / "o").exists() and not (sources / "b").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows guesses a sibling profile for any ~user")
def test_real_unknown_user_lookup_raises_tool_error(sources: Path) -> None:
    with pytest.raises(ToolError, match="^directory names a home directory that cannot be determined: "):
        mcp_server.convert_directory(f"{REAL_UNKNOWN_USER}/d", output_directory=str(sources / "o"))


@pytest.mark.anyio
async def test_unknown_home_reaches_the_client_as_the_tool_error_text(sources: Path) -> None:
    from mcp import Client

    async with Client(mcp_server.mcp) as client:
        for tool, arguments, name in _cases(sources):
            result = await client.call_tool(tool, arguments)
            assert result.is_error is True
            assert f"{name} names a home directory that cannot be determined" in result.content[0].text


@pytest.mark.parametrize("call", ["directory", "mbox_path", "mbox_output"])
def test_symlink_loop_on_python_3_12_is_a_tool_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, call: str,
) -> None:
    # Python 3.12 raises RuntimeError from resolve() on a symlink loop.
    original = Path.resolve

    def resolve(self: Path, strict: bool = False) -> Path:
        if "loop-402" in str(self):
            raise RuntimeError("Symlink loop")
        return original(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", resolve)
    loop = str(tmp_path / "loop-402")
    mbox = tmp_path / "a.mbox"
    mbox.write_bytes(b"")
    with pytest.raises(ToolError, match=r"contains a symlink loop: "):
        if call == "directory":
            mcp_server.convert_directory(loop, output_directory=str(tmp_path / "out"))
        elif call == "mbox_path":
            mcp_server.convert_mbox(loop + ".mbox", output_directory=str(tmp_path / "out"))
        else:
            mcp_server.convert_mbox(str(mbox), output_directory=loop)
