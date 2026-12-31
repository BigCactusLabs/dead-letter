"""Run with the isolated installed interpreter, never with the source environment."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
import hashlib
import importlib
import importlib.metadata
import importlib.resources
import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from unittest.mock import patch

BODY = "Packaged installation preserves this synthetic message."
TOOLS = {"convert_eml", "convert_eml_to_bundle", "convert_directory", "get_diagnostics", "convert_mbox"}
SKILLS_EXTENSION = "io.modelcontextprotocol/skills"
SKILL_URI = "skill://dead-letter/SKILL.md"
DISABLE_SKILLS = "DEAD_LETTER_MCP_DISABLE_SKILLS"
MODERN = {"_meta": {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientInfo": {"name": "dead-letter-package-smoke", "version": "1"},
    "io.modelcontextprotocol/clientCapabilities": {},
}}


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def executable(name: str) -> str:
    return str(Path(sys.executable).with_name(name + (".exe" if sys.platform == "win32" else "")))


def offline_conversion_probe(fixture: Path) -> None:
    """Convert with the installed package while patched socket entry points raise."""
    attempts: list[None] = []

    def forbidden(*args, **kwargs):
        # Recorded too: conversion turns most exceptions into a failed output.
        attempts.append(None)
        raise RuntimeError("conversion attempted network access")

    # Patch the class methods before replacing the class itself.
    with (patch.object(socket.socket, "connect", forbidden),
          patch.object(socket.socket, "connect_ex", forbidden),
          patch.object(socket.socket, "sendto", forbidden),
          patch.object(socket, "socket", forbidden),
          patch.object(socket, "create_connection", forbidden),
          patch.object(socket, "getaddrinfo", forbidden)):
        import dead_letter
        out = dead_letter.convert_bytes(fixture.read_bytes(), source_name=fixture.name)
    require(not attempts, "conversion attempted network access")
    require(out.success is True, f"offline conversion failed: {out.error}")
    require(out.markdown is not None, "offline conversion returned no Markdown")
    require(BODY in out.markdown, "offline conversion lost the body")


def doctor_probe(expected_statuses: dict[str, str]) -> None:
    """Verify `dead-letter doctor --json` succeeds and reports expected extra states."""
    result = subprocess.run(
        [executable("dead-letter"), "doctor", "--json"],
        capture_output=True, text=True, timeout=30, check=False,
    )
    require(result.returncode == 0, f"doctor --json exited {result.returncode}: {result.stderr}")
    data = json.loads(result.stdout)
    observed = {item["name"]: item["status"] for item in data["checks"]}
    for name, expected in expected_statuses.items():
        require(observed.get(name) == expected, f"doctor check {name} was {observed.get(name)!r}, expected {expected!r}")


def missing_mcp_probe() -> None:
    """Launching `dead-letter-mcp` without `[mcp]` must fail closed on stderr only."""
    result = subprocess.run(
        [executable("dead-letter-mcp")],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30, check=False,
    )
    require(result.returncode == 1, f"dead-letter-mcp without [mcp] exited {result.returncode}, expected 1")
    require(result.stdout == "", f"dead-letter-mcp wrote to stdout without [mcp]: {result.stdout!r}")
    require("dead-letter[mcp]" in result.stderr, f"dead-letter-mcp stderr missing install hint: {result.stderr!r}")
    require("Traceback" not in result.stderr, f"dead-letter-mcp leaked a traceback: {result.stderr!r}")


def mbox_resume_probe() -> None:
    """Run resumable MBOX conversion twice on clean core to guard `_engine_fingerprint()`."""
    from dead_letter.core.mbox_import import convert_mbox

    work = Path.cwd() / "mbox-resume-probe"
    work.mkdir()
    archive = work / "synthetic.mbox"
    postmark = b"From sender@example.invalid Thu Jun 11 00:38:38 2020\n"
    archive.write_bytes(b"".join(
        postmark + (
            f"From: sender@example.invalid\nTo: recipient@example.invalid\n"
            f"Subject: Synthetic Resume {n}\nMIME-Version: 1.0\n"
            f"Content-Type: text/plain; charset=utf-8\n\n{BODY} ({n})\n\n"
        ).encode("utf-8")
        for n in (1, 2)
    ))
    out_dir = work / "out"
    first = list(convert_mbox(archive, output=out_dir, resume=True))
    require(len(first) == 2 and all(row.success for row in first), f"initial mbox resume failed: {first!r}")
    require([row.recovery for row in first] == [{"status": "new", "attempt": 1}] * 2,
            f"unexpected initial recovery metadata: {[row.recovery for row in first]!r}")
    second = list(convert_mbox(archive, output=out_dir, resume=True))
    require(len(second) == 2 and all(row.success for row in second), f"resumed mbox run failed: {second!r}")
    require([row.recovery for row in second] == [{"status": "reused", "attempt": 1}] * 2,
            f"unexpected resumed recovery metadata: {[row.recovery for row in second]!r}")


def cli_probe(fixture: Path) -> None:
    help_result = subprocess.run([executable("dead-letter"), "--help"], capture_output=True, text=True, timeout=30, check=True)
    require("convert" in help_result.stdout, "CLI help is missing convert")
    require("watch" in help_result.stdout, "CLI help is missing watch")
    require("analyze" not in help_result.stdout, "CLI help still lists analyze")
    subprocess.run([executable("dead-letter"), "watch", "--help"], capture_output=True, text=True, timeout=30, check=True)
    # Default output naming may use the message subject. Choose the destination
    # explicitly rather than assuming the source stem is the output contract.
    output = fixture.with_suffix(".md")
    require(not output.exists(), "CLI probe destination must be fresh")
    subprocess.run([executable("dead-letter"), "convert", str(fixture), "--output", str(output)], check=True, timeout=60)
    require(BODY in output.read_text(encoding="utf-8"), "CLI conversion lost the body")


def packaged_skill(expected_sha256: str | None = None) -> bytes:
    """Return the skill bytes shipped inside the installed package, never a checkout copy.

    ``expected_sha256`` is the digest of the canonical source file, so a stale copy fails.
    """
    resource = importlib.resources.files("dead_letter.backend").joinpath("assets/skills/dead-letter/SKILL.md")
    require(resource.is_file(), "package is missing the portable SKILL.md")
    content = resource.read_bytes()
    text = content.decode("utf-8")
    require(text.splitlines()[:2] == ["---", "name: dead-letter"], "packaged SKILL.md has the wrong front matter")
    require("/dead-letter:" not in text, "packaged SKILL.md is the Claude plugin skill")
    require(expected_sha256 is None or hashlib.sha256(content).hexdigest() == expected_sha256,
            "packaged SKILL.md differs from skills/dead-letter/SKILL.md")
    return content


@asynccontextmanager
async def mcp_server(**variables: str):
    """Start the installed server; yield ``send`` and a ``request`` that returns the raw reply."""
    env = {key: value for key, value in os.environ.items() if key != DISABLE_SKILLS}
    process = await asyncio.create_subprocess_exec(
        executable("dead-letter-mcp"), stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=None, env={**env, **variables},
    )
    try:
        async def send(message: dict) -> None:
            assert process.stdin is not None
            process.stdin.write((json.dumps(message) + "\n").encode())
            await process.stdin.drain()

        async def request(identifier: int, method: str, params: dict) -> dict:
            await send({"jsonrpc": "2.0", "id": identifier, "method": method, "params": params})
            assert process.stdout is not None
            for _ in range(30):
                raw = await process.stdout.readline()
                require(bool(raw), "MCP closed stdout before replying")
                message = json.loads(raw)
                require(message.get("jsonrpc") == "2.0", "non-JSON-RPC stdout")
                if message.get("id") == identifier:
                    return message
            raise RuntimeError("MCP response exceeded notification budget")

        async with asyncio.timeout(90):
            yield send, request
    finally:
        if process.stdin is not None:
            process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), timeout=5)
        except TimeoutError:
            if process.returncode is None:
                process.kill()
            await process.wait()


def successful(reply: dict, method: str) -> dict:
    require("error" not in reply, f"MCP {method} failed")
    return reply["result"]


async def mcp_probe(fixture: Path) -> None:
    async with mcp_server() as (send, request):
        initialized = successful(await request(1, "initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "dead-letter-package-smoke", "version": "1"},
        }), "initialize")
        require(bool(initialized.get("protocolVersion")), "missing MCP protocol version")
        await send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        listing = successful(await request(2, "tools/list", {}), "tools/list")
        require({tool["name"] for tool in listing["tools"]} == TOOLS, "unexpected MCP tools")
        await convert_probe(request, 3, {}, fixture)
    await skills_probe(packaged_skill())
    await disabled_skills_probe(fixture)


async def convert_probe(request, identifier: int, envelope: dict, fixture: Path) -> None:
    result = successful(await request(identifier, "tools/call", {
        "name": "convert_eml", "arguments": {"eml_path": str(fixture)}, **envelope}), "tools/call")
    require(not result.get("isError"), "MCP conversion failed")
    text = "".join(block.get("text", "") for block in result.get("content", []))
    require(BODY in text, "MCP conversion lost the message body")


async def skills_probe(content: bytes) -> None:
    """The installed server must serve exactly the packaged skill bytes."""
    async with mcp_server() as (_, request):
        discovered = successful(await request(1, "server/discover", MODERN), "server/discover")
        require(SKILLS_EXTENSION in discovered["capabilities"].get("extensions", {}), "skills extension is not advertised")
        skills = successful(await request(2, "skills/list", MODERN), "skills/list")["skills"]
        require([skill["uri"] for skill in skills] == [SKILL_URI], "unexpected MCP skills")
        require(skills[0]["resources"] == [{
            "uri": SKILL_URI, "digest": "sha256:" + hashlib.sha256(content).hexdigest(), "size": len(content),
        }], "MCP skill manifest does not match the packaged SKILL.md")
        fetched = successful(await request(3, "skills/get", {"uri": SKILL_URI, **MODERN}), "skills/get")
        require(fetched["skill"] == skills[0], "skills/get disagrees with skills/list")
        read = successful(await request(4, "resources/read", {"uri": SKILL_URI, **MODERN}), "resources/read")
        require([item["text"].encode("utf-8") for item in read["contents"]] == [content],
                "MCP resource does not match the packaged SKILL.md")


async def disabled_skills_probe(fixture: Path) -> None:
    """The Claude plugin's opt-out must remove the extension and leave every tool."""
    async with mcp_server(**{DISABLE_SKILLS: "1"}) as (_, request):
        discovered = successful(await request(1, "server/discover", MODERN), "server/discover")
        require(SKILLS_EXTENSION not in discovered["capabilities"].get("extensions", {}), "opt-out still advertises skills")
        refused = await request(2, "skills/list", MODERN)
        require(refused.get("error", {}).get("code") == -32601, "opt-out still answers skills/list")
        listing = successful(await request(3, "tools/list", MODERN), "tools/list")
        require({tool["name"] for tool in listing["tools"]} == TOOLS, "opt-out changed the MCP tools")
        await convert_probe(request, 4, MODERN, fixture)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version")
    parser.add_argument("--extra", choices=("core", "cli", "mcp", "benchmark"))
    parser.add_argument("--artifact-url")
    parser.add_argument("--expected-skill-sha256", help="hex digest the packaged SKILL.md must have")
    args = parser.parse_args()
    if not all((args.version, args.extra, args.artifact_url)):
        parser.error("--version, --extra and --artifact-url are required for an artifact probe")
    import dead_letter

    location = Path(dead_letter.__file__).resolve()
    require(location.is_relative_to(Path(sys.prefix).resolve()), f"not importing the venv installation: {location}")
    require(importlib.metadata.version("dead-letter") == args.version, "wrong installed version")
    distribution = importlib.metadata.distribution("dead-letter")
    direct = json.loads(distribution.read_text("direct_url.json") or "{}")
    require(direct.get("url") == args.artifact_url, "installation did not use the exact local artifact")
    require(not direct.get("dir_info", {}).get("editable"), "editable installation is not a packaging test")
    for point in ("dead-letter", "dead-letter-mcp"):
        require(any(ep.group == "console_scripts" and ep.name == point for ep in distribution.entry_points),
                f"missing entry point: {point}")
    require(any(ep.group == "markitdown.plugin" and ep.name == "dead_letter"
                and ep.value == "dead_letter.integrations.markitdown" for ep in distribution.entry_points),
            "missing entry point: markitdown.plugin dead_letter")
    require(not any(ep.name == "dead-letter-ui" for ep in distribution.entry_points), "unexpected dead-letter-ui entry point")

    packaged_skill(args.expected_skill_sha256)

    fixture = Path.cwd() / "synthetic.eml"
    content = ("From: sender@example.invalid\nTo: recipient@example.invalid\n"
               "Subject: Packaged smoke test\nMIME-Version: 1.0\n"
               "Content-Type: text/plain; charset=utf-8\n\n" + BODY + "\n").encode()
    fixture.write_bytes(content)
    cli_probe(fixture)

    if args.extra == "core":
        offline_conversion_probe(fixture)
        require("dead_letter.integrations" not in sys.modules, "conversion loaded the framework adapters")
        mbox_resume_probe()
        missing_mcp_probe()
        doctor_probe({
            "python_version": "ok",
            "core_dependencies": "ok",
            "cli_extras": "skip",
            "mcp_extras": "skip",
        })
        for module in ("mcp", "anyio", "yaml", "watchfiles", "fastapi", "tiktoken", "typesafe_sdk",
                       "markitdown", "langchain_core", "llama_index"):
            require(importlib.util.find_spec(module) is None, f"core unexpectedly includes {module}")
        for module in ("dead_letter.analysis", "dead_letter.core.snapshot"):
            require(importlib.util.find_spec(module) is None, f"package still ships {module}")
        missing_watch = subprocess.run(
            [executable("dead-letter"), "watch", str(Path.cwd()), "--output", str(Path.cwd() / "out"), "--json"],
            capture_output=True, text=True, timeout=30, check=False,
        )
        require(missing_watch.returncode == 1, "watch without watchfiles did not fail closed")
        require(json.loads(missing_watch.stderr).get("error_code") == "watch_dependency_missing",
                "watch without watchfiles returned the wrong error_code")
    elif args.extra == "cli":
        import watchfiles
        from dead_letter.backend.watch import WatchManager
        require(callable(watchfiles.watch), "watchfiles surface missing")
        require(callable(WatchManager), "WatchManager surface missing")
        require(importlib.util.find_spec("mcp") is None, "cli extra unexpectedly includes mcp")
        # watchfiles brings in anyio; doctor must still skip mcp_extras cleanly,
        # and dead-letter-mcp must still fail closed with an install hint.
        doctor_probe({
            "python_version": "ok",
            "core_dependencies": "ok",
            "cli_extras": "ok",
            "mcp_extras": "skip",
        })
        missing_mcp_probe()
    elif args.extra == "mcp":
        asyncio.run(mcp_probe(fixture))
        require(importlib.util.find_spec("watchfiles") is None, "mcp extra unexpectedly includes watchfiles")
        doctor_probe({
            "python_version": "ok",
            "core_dependencies": "ok",
            "cli_extras": "skip",
            "mcp_extras": "ok",
        })
    elif args.extra == "benchmark":
        import tiktoken
        # No downloaded tokenizer data or network access is needed for the probe.
        encoding = tiktoken.Encoding(name="package-smoke", pat_str=r".", mergeable_ranks={bytes([i]): i for i in range(256)}, special_tokens={})
        require(len(encoding.encode("smoke")) == 5, "tokenizer surface failed")
    require(fixture.read_bytes() == content, "packaged conversion modified its source")
    print(json.dumps({"extra": args.extra, "version": args.version, "import_path": str(location), "artifact_url": args.artifact_url}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
