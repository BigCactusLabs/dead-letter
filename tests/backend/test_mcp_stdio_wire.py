"""Wire contract of the real stdio server, read as raw JSON-RPC.

The SDK client falls back from ``server/discover`` to ``initialize`` and parses
results into models, so it can hide both a missing handshake and an extra key.
"""

from __future__ import annotations

import json
import queue
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from mcp_types import CLIENT_CAPABILITIES_META_KEY, CLIENT_INFO_META_KEY, PROTOCOL_VERSION_META_KEY
from mcp_types.version import LATEST_HANDSHAKE_VERSION

from dead_letter.backend.mcp_server import SERVER_INSTRUCTIONS

MODERN_VERSION = "2026-07-28"
TOOLS = {"convert_eml", "convert_eml_to_bundle", "convert_directory", "convert_mbox", "get_diagnostics"}
RESPONSE_TIMEOUT = 60
EML = (
    b"From: alice@example.test\nSubject: Wire\nMessage-ID: <1@example.test>\n"
    b"MIME-Version: 1.0\nContent-Type: text/html; charset=utf-8\n\n"
    b'<p>Body text</p><img src="https://t.example.test/WIRE-TOKEN.gif" width="1" height="1">\n'
)


class WireServer:
    """One server process; requests go out and responses come back as plain dicts."""

    def __init__(self) -> None:
        self.process = subprocess.Popen(
            [sys.executable, "-c", "from dead_letter.backend.mcp_server import main; main()"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, encoding="utf-8",
        )
        self.sent: list[str] = []
        self._lines: queue.Queue[str] = queue.Queue()
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            self._lines.put(line)
        self._lines.put("")

    def _send(self, message: dict[str, Any]) -> None:
        assert self.process.stdin is not None
        self.sent.append(message["method"])
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        self.process.stdin.flush()

    def notify(self, method: str) -> None:
        self._send({"method": method})

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """Return the ``result`` object exactly as it was on the wire."""
        request_id = len(self.sent) + 1
        self._send({"id": request_id, "method": method, "params": params})
        while True:
            line = self._lines.get(timeout=RESPONSE_TIMEOUT)
            assert line, "the server closed stdout before answering"
            message = json.loads(line)
            if message.get("id") == request_id:
                assert "error" not in message, message
                return message["result"]

    def close(self) -> None:
        assert self.process.stdin is not None and self.process.stdout is not None
        try:
            self.process.stdin.close()
            self.process.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            self.process.kill()
            self.process.wait(timeout=10)
        self._reader.join(timeout=10)
        self.process.stdout.close()


@pytest.fixture
def server() -> Iterator[WireServer]:
    wire = WireServer()
    try:
        yield wire
    finally:
        wire.close()


def modern(params: dict[str, Any] | None = None) -> dict[str, Any]:
    """Add the per-request envelope that replaces the handshake in 2026-07-28."""
    return {**(params or {}), "_meta": {
        PROTOCOL_VERSION_META_KEY: MODERN_VERSION,
        CLIENT_INFO_META_KEY: {"name": "wire-test", "version": "0"},
        CLIENT_CAPABILITIES_META_KEY: {},
    }}


def handshake(server: WireServer) -> dict[str, Any]:
    result = server.request("initialize", {
        "protocolVersion": LATEST_HANDSHAKE_VERSION,
        "capabilities": {},
        "clientInfo": {"name": "wire-test", "version": "0"},
    })
    server.notify("notifications/initialized")
    return result


def assert_tool_contract(listing: dict[str, Any]) -> None:
    assert "nextCursor" not in listing
    tools = {tool["name"]: tool for tool in listing["tools"]}
    assert set(tools) == TOOLS
    assert [name for name, tool in tools.items() if "outputSchema" in tool] == []
    source_handling = tools["convert_eml_to_bundle"]["inputSchema"]["properties"]["source_handling"]
    assert source_handling["const"] == "copy"
    assert source_handling["default"] == "copy"
    assert "enum" not in source_handling


def test_discover_without_initialize_serves_the_modern_protocol(server: WireServer) -> None:
    discovered = server.request("server/discover", modern())

    assert discovered["supportedVersions"] == [MODERN_VERSION]
    assert discovered["resultType"] == "complete"
    assert discovered["instructions"] == SERVER_INSTRUCTIONS
    assert "tools" in discovered["capabilities"]
    # Fields that only an `initialize` result carries.
    assert "protocolVersion" not in discovered and "serverInfo" not in discovered

    assert_tool_contract(server.request("tools/list", modern()))
    assert server.sent == ["server/discover", "tools/list"]


@pytest.mark.parametrize("era", ["handshake", "modern"])
def test_every_tool_returns_text_without_structured_content(server: WireServer, tmp_path: Path, era: str) -> None:
    if era == "handshake":
        initialized = handshake(server)
        assert initialized["protocolVersion"] == LATEST_HANDSHAKE_VERSION
        assert initialized["serverInfo"]["name"] == "dead-letter"

    def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
        return server.request(method, modern(params) if era == "modern" else params)

    source = tmp_path / "in" / "wire.eml"
    source.parent.mkdir()
    source.write_bytes(EML)
    archive = tmp_path / "mail.mbox"
    archive.write_bytes(b"From x Mon Jan  1 00:00:00 2024\n" + EML)
    out = tmp_path / "out"
    calls = {
        "convert_eml": {"eml_path": str(source)},
        "convert_eml_to_bundle": {"eml_path": str(source), "bundle_root": str(out / "bundles")},
        "convert_directory": {"directory": str(source.parent), "output_directory": str(out / "batch")},
        "convert_mbox": {"path": str(archive), "output_directory": str(out / "mbox")},
        "get_diagnostics": {"eml_path": str(source)},
    }
    assert set(calls) == TOOLS

    assert_tool_contract(request("tools/list", {}))
    texts = {}
    for name, arguments in calls.items():
        result = request("tools/call", {"name": name, "arguments": arguments})
        assert result.get("isError", False) is False, result
        assert "structuredContent" not in result, name
        (block,) = result["content"]
        assert block["type"] == "text"
        texts[name] = block["text"]

    assert texts["convert_eml"].startswith("---") and "Body text" in texts["convert_eml"]
    assert json.loads(texts["convert_directory"])["successes"] == 1
    assert json.loads(texts["convert_mbox"])["converted"] == 1
    bundle = json.loads(texts["convert_eml_to_bundle"])
    assert Path(bundle["markdown_path"]).is_file()
    diagnostics = json.loads(texts["get_diagnostics"])
    assert diagnostics == bundle["diagnostics"]
    assert diagnostics["stripped_images"] == [{"category": "tracking_pixel", "reason": "dimension_heuristic"}]
    assert "WIRE-TOKEN" not in texts["get_diagnostics"] + texts["convert_eml_to_bundle"]
    assert source.read_bytes() == EML


def test_move_is_refused_by_wire_validation_as_a_tool_error(server: WireServer, tmp_path: Path) -> None:
    source = tmp_path / "wire.eml"
    source.write_bytes(EML)
    cabinet = tmp_path / "cabinet"
    handshake(server)

    result = server.request("tools/call", {"name": "convert_eml_to_bundle", "arguments": {
        "eml_path": str(source), "bundle_root": str(cabinet), "source_handling": "move",
    }})

    assert result["isError"] is True
    assert "'copy'" in result["content"][0]["text"]
    assert "structuredContent" not in result
    assert source.read_bytes() == EML
    assert not cabinet.exists()
