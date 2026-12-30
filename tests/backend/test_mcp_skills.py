"""Skills over MCP: the portable skill as served by the real stdio server."""

from __future__ import annotations

import hashlib
import json
import logging
import queue
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from mcp_types import CLIENT_CAPABILITIES_META_KEY, CLIENT_INFO_META_KEY, PROTOCOL_VERSION_META_KEY
from mcp_types.version import LATEST_HANDSHAKE_VERSION

from dead_letter.backend import mcp_server

ROOT = Path(__file__).resolve().parents[2]
SKILL = (ROOT / "skills" / "dead-letter" / "SKILL.md").read_bytes()
SKILL_URI = "skill://dead-letter/SKILL.md"
EXTENSION = "io.modelcontextprotocol/skills"
MODERN_VERSION = "2026-07-28"
TOOLS = ["convert_eml", "convert_eml_to_bundle", "convert_directory", "convert_mbox", "get_diagnostics"]
RESPONSE_TIMEOUT = 60
ERAS = ["handshake", "modern"]
SKILLS_METHODS = {
    "skills/list": {},
    "skills/get": {"uri": SKILL_URI},
    "resources/directory/read": {"uri": "skill://dead-letter"},
}
EML = b"From: alice@example.test\nSubject: Skills\nMessage-ID: <1@example.test>\n\nBody text\n"


class Session:
    """A server process spoken to in one protocol era, by a client that declares no capabilities."""

    def __init__(self, era: str) -> None:
        self.era = era
        self.process = subprocess.Popen(
            [sys.executable, "-c", "from dead_letter.backend.mcp_server import main; main()"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, encoding="utf-8",
        )
        self._next_id = 0
        self._lines: queue.Queue[str] = queue.Queue()
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def connect(self) -> dict[str, Any]:
        """Open the session the way this era does and return the advertised capabilities."""
        if self.era == "modern":
            return self.result("server/discover")["capabilities"]
        initialized = self.result("initialize", {
            "protocolVersion": LATEST_HANDSHAKE_VERSION, "capabilities": {},
            "clientInfo": {"name": "skills-test", "version": "0"},
        })
        self._send({"method": "notifications/initialized"})
        return initialized["capabilities"]

    def _read(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            self._lines.put(line)
        self._lines.put("")

    def _send(self, message: dict[str, Any]) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        self.process.stdin.flush()

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Return the whole response message, which holds ``result`` or ``error``."""
        params = dict(params or {})
        if self.era == "modern":
            params["_meta"] = {
                PROTOCOL_VERSION_META_KEY: MODERN_VERSION,
                CLIENT_INFO_META_KEY: {"name": "skills-test", "version": "0"},
                CLIENT_CAPABILITIES_META_KEY: {},
            }
        self._next_id += 1
        self._send({"id": self._next_id, "method": method, "params": params})
        while True:
            line = self._lines.get(timeout=RESPONSE_TIMEOUT)
            assert line, "the server closed stdout before answering"
            message = json.loads(line)
            if message.get("id") == self._next_id:
                return message

    def result(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        message = self.request(method, params)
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


Connect = Callable[..., tuple[Session, dict[str, Any]]]


@pytest.fixture
def connect(monkeypatch: pytest.MonkeyPatch) -> Iterator[Connect]:
    """Start a server with one value of the opt-out variable (None: unset)."""
    opened: list[Session] = []

    def start(era: str, disable: str | None = None) -> tuple[Session, dict[str, Any]]:
        if disable is None:
            monkeypatch.delenv(mcp_server.MCP_DISABLE_SKILLS_ENV, raising=False)
        else:
            monkeypatch.setenv(mcp_server.MCP_DISABLE_SKILLS_ENV, disable)
        session = Session(era)
        opened.append(session)
        return session, session.connect()

    yield start
    for session in opened:
        session.close()


def assert_tools_work(session: Session, tmp_path: Path) -> dict[str, Any]:
    """Every tool is listed and converts; returns the listing for comparison."""
    listing = session.result("tools/list")
    assert [tool["name"] for tool in listing["tools"]] == TOOLS
    source = tmp_path / "in" / "skills.eml"
    source.parent.mkdir(parents=True)
    source.write_bytes(EML)
    archive = tmp_path / "mail.mbox"
    archive.write_bytes(b"From x Mon Jan  1 00:00:00 2024\n" + EML)
    calls = {
        "convert_eml": {"eml_path": str(source)},
        "convert_eml_to_bundle": {"eml_path": str(source), "bundle_root": str(tmp_path / "bundles")},
        "convert_directory": {"directory": str(source.parent), "output_directory": str(tmp_path / "batch")},
        "convert_mbox": {"path": str(archive), "output_directory": str(tmp_path / "mbox")},
        "get_diagnostics": {"eml_path": str(source)},
    }
    assert list(calls) == TOOLS
    texts = {}
    for name, arguments in calls.items():
        result = session.result("tools/call", {"name": name, "arguments": arguments})
        assert result.get("isError", False) is False, result
        (block,) = result["content"]
        texts[name] = block["text"]
    assert "Body text" in texts["convert_eml"]
    assert json.loads(texts["convert_directory"])["successes"] == 1
    assert json.loads(texts["convert_mbox"])["converted"] == 1
    assert source.read_bytes() == EML
    return listing


@pytest.mark.parametrize("era", ERAS)
def test_portable_skill_is_served_byte_for_byte(connect: Connect, era: str) -> None:
    session, capabilities = connect(era)
    assert capabilities["extensions"] == {EXTENSION: {"directoryRead": True}}
    assert "resources" in capabilities

    (skill,) = session.result("skills/list")["skills"]
    assert skill["uri"] == SKILL_URI
    assert skill["frontmatter"] == yaml.safe_load(SKILL.decode("utf-8").split("---", 2)[1])
    assert skill["resources"] == [
        {"uri": SKILL_URI, "digest": "sha256:" + hashlib.sha256(SKILL).hexdigest(), "size": len(SKILL)}
    ]
    assert session.result("skills/get", {"uri": SKILL_URI})["skill"] == skill

    (resource,) = session.result("resources/list")["resources"]
    assert (resource["uri"], resource["mimeType"]) == (SKILL_URI, "text/markdown")
    (content,) = session.result("resources/read", {"uri": SKILL_URI})["contents"]
    assert content["mimeType"] == "text/markdown"
    assert content["text"].encode("utf-8") == SKILL
    for marker in ("/dead-letter:", "Cowork"):
        assert marker not in content["text"]

    (entry,) = session.result("resources/directory/read", {"uri": "skill://dead-letter"})["resources"]
    assert entry["uri"] == SKILL_URI


@pytest.mark.parametrize("era", ERAS)
@pytest.mark.parametrize("uri", [
    "skill://missing/SKILL.md",
    "skill://dead-letter-context/SKILL.md",
    "skill://dead-letter/../dead-letter-context/SKILL.md",
])
def test_no_other_skill_is_served(connect: Connect, era: str, uri: str) -> None:
    session, _ = connect(era)
    assert session.request("skills/get", {"uri": uri})["error"]["code"] == -32602
    assert "error" in session.request("resources/read", {"uri": uri})


@pytest.mark.parametrize("era", ERAS)
def test_opt_out_removes_skills_and_leaves_every_tool_unchanged(
    connect: Connect, tmp_path: Path, era: str
) -> None:
    enabled, _ = connect(era)
    disabled, capabilities = connect(era, "1")

    assert "extensions" not in capabilities
    for method, params in SKILLS_METHODS.items():
        assert disabled.request(method, params)["error"]["code"] == -32601, method
    # MCPServer advertises `resources` with or without the extension; nothing is behind it.
    assert disabled.result("resources/list")["resources"] == []
    assert "error" in disabled.request("resources/read", {"uri": SKILL_URI})

    # Session declares no client capabilities, so this also covers clients without skills support.
    assert assert_tools_work(disabled, tmp_path / "off") == assert_tools_work(enabled, tmp_path / "on")


@pytest.mark.parametrize(("value", "served"), [("true", False), ("0", True)])
def test_opt_out_value_is_read_by_the_real_server(connect: Connect, value: str, served: bool) -> None:
    _, capabilities = connect("modern", value)
    assert (EXTENSION in capabilities.get("extensions", {})) is served


@pytest.mark.parametrize("value", ["1", "true", "TRUE", " yes ", "on"])
def test_truthy_values_disable_skills(value: str) -> None:
    assert mcp_server._skills_disabled_by_env({"DEAD_LETTER_MCP_DISABLE_SKILLS": value}) is True


@pytest.mark.parametrize("environ", [
    {}, *({"DEAD_LETTER_MCP_DISABLE_SKILLS": value} for value in ("", " ", "0", "false", "no", "off", "2")),
])
def test_other_values_keep_skills(environ: dict[str, str]) -> None:
    assert mcp_server._skills_disabled_by_env(environ) is False


def test_explicit_argument_overrides_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(mcp_server.MCP_DISABLE_SKILLS_ENV, "1")
    assert dict(mcp_server.create_server().extensions) == {}
    assert EXTENSION in mcp_server.create_server(enable_skills=True).extensions
    monkeypatch.delenv(mcp_server.MCP_DISABLE_SKILLS_ENV)
    assert EXTENSION in mcp_server.create_server().extensions
    assert dict(mcp_server.create_server(enable_skills=False).extensions) == {}


def _break_import(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "mcp.extensions.skills.server", None)


def _break_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    # Import server before patching catalog so server.SkillCatalog binds the real class.
    import mcp.extensions.skills.server  # noqa: F401

    def fail(*_: object, **__: object) -> None:
        raise RuntimeError("provisional API changed")
    monkeypatch.setattr("mcp.extensions.skills.catalog.SkillCatalog", fail)


def _break_extension(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_: object, **__: object) -> None:
        raise RuntimeError("provisional API changed")
    monkeypatch.setattr("mcp.extensions.skills.server.Skills", fail)


def _remove_skill(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_server, "_load_portable_skill_bytes", lambda: None)


@pytest.mark.parametrize("damage", [_break_import, _break_catalog, _break_extension, _remove_skill])
@pytest.mark.anyio
async def test_unavailable_skills_never_stop_the_server(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, damage: Callable[[pytest.MonkeyPatch], None],
) -> None:
    damage(monkeypatch)
    with caplog.at_level(logging.WARNING, logger=mcp_server.logger.name):
        server = mcp_server.create_server(enable_skills=True)

    assert [record.levelname for record in caplog.records] == ["WARNING"]
    assert "Skills over MCP is off" in caplog.text
    assert dict(server.extensions) == {}
    assert [tool.name for tool in await server.list_tools()] == TOOLS


@pytest.mark.parametrize("hook", ["resources", "methods", "settings"])
@pytest.mark.anyio
async def test_failing_extension_hook_falls_back_to_tools_only(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, hook: str
) -> None:
    """MCPServer calls these hooks itself, after the extension was built without error."""
    calls: list[str] = []

    def fail(_: object) -> None:
        calls.append(hook)
        raise RuntimeError("provisional API changed")

    monkeypatch.setattr(f"mcp.extensions.skills.server.Skills.{hook}", fail)
    with caplog.at_level(logging.WARNING, logger=mcp_server.logger.name):
        server = mcp_server.create_server(enable_skills=True)

    assert calls == [hook]
    assert [record.getMessage() for record in caplog.records] == [
        "Skills over MCP is off: RuntimeError: provisional API changed"
    ]
    assert dict(server.extensions) == {}
    assert await server.list_resources() == []
    assert [tool.name for tool in await server.list_tools()] == TOOLS


def test_tool_registration_failure_is_not_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[object] = []

    def fail(server: object) -> None:
        calls.append(server)
        raise RuntimeError("broken tool")

    monkeypatch.setattr(mcp_server, "_register_tools", fail)
    with pytest.raises(RuntimeError, match="broken tool"):
        mcp_server.create_server(enable_skills=True)
    assert len(calls) == 1


def test_packaged_copy_is_preferred_over_the_checkout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """An editable install reads the checkout; a wheel reads the copy that setup.py added."""
    assert mcp_server._load_portable_skill_bytes() == SKILL

    packaged = tmp_path / "assets" / "skills" / "dead-letter" / "SKILL.md"
    packaged.parent.mkdir(parents=True)
    packaged.write_bytes(b"packaged")
    monkeypatch.setattr(mcp_server, "files", lambda _: tmp_path)
    assert mcp_server._load_portable_skill_bytes() == b"packaged"


def _checkout(root: Path, *, package_root: str = "src", name: str = "dead-letter") -> Path:
    """Lay out a synthetic checkout with a valid skill; return its server module path."""
    module = root / package_root / "dead_letter" / "backend" / "mcp_server.py"
    module.parent.mkdir(parents=True)
    (module.parents[1] / "__init__.py").touch()
    (root / "pyproject.toml").write_text(f'[project]\nname = "{name}"\n')
    skill = root / "skills" / "dead-letter" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_bytes(b"checkout")
    return module


@pytest.fixture
def checkout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[..., Path]:
    """Run the loader as if from a synthetic checkout whose package has no skill copy."""
    def build(**layout: str) -> Path:
        root = tmp_path / "repo"
        monkeypatch.setattr(mcp_server, "__file__", str(_checkout(root, **layout)))
        monkeypatch.setattr(mcp_server, "files", lambda _: tmp_path / "no-package-data")
        return root
    return build


def test_verified_checkout_supplies_the_skill(checkout: Callable[..., Path]) -> None:
    checkout()
    assert mcp_server._load_portable_skill_bytes() == b"checkout"


def test_skill_beside_a_vendored_copy_is_not_trusted(checkout: Callable[..., Path]) -> None:
    root = checkout(package_root="vendor")
    assert (root / "skills" / "dead-letter" / "SKILL.md").is_file()
    assert mcp_server._load_portable_skill_bytes() is None


@pytest.mark.parametrize("pyproject", [
    None, "not = [toml", "", 'project = "dead-letter"', '[project]\nname = "other"\n',
])
def test_checkout_must_be_the_dead_letter_project(checkout: Callable[..., Path], pyproject: str | None) -> None:
    path = checkout() / "pyproject.toml"
    if pyproject is None:
        path.unlink()
    else:
        path.write_text(pyproject)
    assert mcp_server._load_portable_skill_bytes() is None


def test_checkout_must_contain_the_package(checkout: Callable[..., Path]) -> None:
    (checkout() / "src" / "dead_letter" / "__init__.py").unlink()
    assert mcp_server._load_portable_skill_bytes() is None


@pytest.mark.parametrize("linked", ["skills", "skills/dead-letter", "skills/dead-letter/SKILL.md"])
def test_checkout_skill_must_not_escape_through_a_symlink(
    checkout: Callable[..., Path], tmp_path: Path, linked: str
) -> None:
    path = checkout() / linked
    outside = tmp_path / "outside"
    path.rename(outside)
    try:
        path.symlink_to(outside, target_is_directory=outside.is_dir())
    except OSError:
        pytest.skip("symlink creation unavailable")
    assert mcp_server._load_portable_skill_bytes() is None


def test_directory_named_like_the_skill_is_not_a_skill(checkout: Callable[..., Path]) -> None:
    skill = checkout() / "skills" / "dead-letter" / "SKILL.md"
    skill.unlink()
    skill.mkdir()
    assert mcp_server._load_portable_skill_bytes() is None


def test_unreadable_packaged_copy_never_falls_back(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, checkout: Callable[..., Path]
) -> None:
    checkout()
    assert mcp_server._load_portable_skill_bytes() == b"checkout"

    class Unreadable:
        def joinpath(self, *_: str) -> Unreadable:
            return self

        def read_bytes(self) -> bytes:
            raise PermissionError("packaged skill is unreadable")

    monkeypatch.setattr(mcp_server, "files", lambda _: Unreadable())
    with pytest.raises(PermissionError):
        mcp_server._load_portable_skill_bytes()
    with caplog.at_level(logging.WARNING, logger=mcp_server.logger.name):
        assert mcp_server._build_skills_extension() is None
    assert "Skills over MCP is off: PermissionError" in caplog.text


def test_shallow_module_path_has_no_checkout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    shallow = Path(tmp_path.anchor) / "dead_letter" / "mcp_server.py"
    assert len(shallow.parents) <= 3
    monkeypatch.setattr(mcp_server, "__file__", str(shallow))
    monkeypatch.setattr(mcp_server, "files", lambda _: tmp_path)
    assert mcp_server._load_portable_skill_bytes() is None
