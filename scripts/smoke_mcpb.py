"""Smoke-test a packed .mcpb bundle by speaking MCP over its stdio server.

Unpacks the archive to a temp directory, launches `uv run --directory <dir>
server/main.py`, then runs initialize / tools/list / tools/call and checks the
results. Prints PASS or FAIL and exits non-zero on failure.

Usage: uv run python scripts/smoke_mcpb.py dist/dead-letter-mcp-<version>.mcpb
"""

import argparse
from collections import deque
from collections.abc import Collection
import json
import queue
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FIXTURE = REPO_ROOT / "tests" / "core" / "fixtures" / "forwarded.eml"
# The tools of the current release; 0.4.5 added convert_mbox (#145). Checks
# that launch a published package compare against PUBLISHED_TOOLS. A tool on
# main but not yet released belongs in EXPECTED_TOOLS only. The bundle smoke
# itself compares the live runtime against the bundle's manifest.
PUBLISHED_TOOLS = frozenset({
    "convert_eml",
    "convert_eml_to_bundle",
    "convert_directory",
    "convert_mbox",
    "get_diagnostics",
})
EXPECTED_TOOLS = {*PUBLISHED_TOOLS}
# First launch resolves and downloads dependencies, so reads need a generous budget.
READ_TIMEOUT_SECONDS = 60.0


class SmokeFailure(RuntimeError):
    """Raised when the bundle does not behave as expected."""


def _is_jsonrpc_id(value: object) -> bool:
    """JSON-RPC 2.0 / MCP request or success-response id: string or integer (not bool)."""
    return isinstance(value, str) or (isinstance(value, int) and not isinstance(value, bool))


def _reject_json_constant(constant: str) -> None:
    raise ValueError(f"non-standard JSON constant {constant!r}")


def _is_valid_jsonrpc_message(message: dict) -> bool:
    """Validate JSON-RPC 2.0 request, notification, success response, or error response shapes."""
    if message.get("jsonrpc") != "2.0":
        return False
    has_method = "method" in message
    has_result = "result" in message
    has_error = "error" in message
    if sum((has_method, has_result, has_error)) != 1:
        return False
    if has_method:
        method = message["method"]
        if not isinstance(method, str) or not method:
            return False
        if "params" in message and not isinstance(message["params"], dict):
            return False
        return "id" not in message or _is_jsonrpc_id(message["id"])
    if has_result:
        return "id" in message and _is_jsonrpc_id(message["id"]) and isinstance(message["result"], dict)
    if "id" not in message:
        return False
    if message["id"] is not None and not _is_jsonrpc_id(message["id"]):
        return False
    error = message["error"]
    if not isinstance(error, dict):
        return False
    code = error.get("code")
    return (
        isinstance(code, int)
        and not isinstance(code, bool)
        and isinstance(error.get("message"), str)
    )


def _parse_strict_jsonrpc(line: str) -> dict:
    """Parse one server stdout line that must be a valid JSON-RPC 2.0 message object."""
    try:
        message = json.loads(line, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError):
        raise SmokeFailure(f"non-JSON line on server stdout: {line[:200]!r}") from None
    if not isinstance(message, dict):
        raise SmokeFailure(f"non-object JSON on server stdout: {line[:200]!r}")
    if not _is_valid_jsonrpc_message(message):
        raise SmokeFailure(f"JSON object on server stdout is not JSON-RPC 2.0: {line[:200]!r}")
    return message


def _parse_strict_jsonrpc_frame(raw: str) -> dict:
    """Parse one newline-terminated, non-blank stdout line as a JSON-RPC 2.0 message."""
    if not raw.endswith("\n"):
        raise SmokeFailure(f"unterminated line on server stdout: {raw[:200]!r}")
    line = raw[:-1]
    if not line.strip():
        raise SmokeFailure(f"blank line on server stdout: {raw[:200]!r}")
    return _parse_strict_jsonrpc(line)


class _StreamError:
    """Queued by the reader thread when reading server stdout raised."""

    def __init__(self, exc: BaseException) -> None:
        self.exc = exc


class StdioClient:
    """Minimal newline-delimited JSON-RPC client over a subprocess's stdio."""

    def __init__(
        self,
        process: subprocess.Popen[str],
        strict_stdout: bool = False,
        *,
        timeout: float = READ_TIMEOUT_SECONDS,
    ) -> None:
        self._process = process
        # Strict mode treats any stdout line that is not JSON-RPC 2.0 as a protocol violation.
        self._strict_stdout = strict_stdout
        self.timeout = timeout
        self.received_jsonrpc = False
        self.capabilities: dict = {}
        self._next_id = 0
        self._eof = False
        self._stream_error: _StreamError | None = None
        self._pending_segments: deque[str] = deque()
        # Preserve wire LF delimiters so a lone CR is never translated into a valid frame boundary.
        if hasattr(process.stdout, "reconfigure"):
            process.stdout.reconfigure(newline="\n")
        # readline() has no portable timeout, so a reader thread feeds a queue instead.
        self._lines: queue.Queue[str | _StreamError | None] = queue.Queue()
        self._reader = threading.Thread(target=self._pump, daemon=True)
        self._reader.start()

    @property
    def process(self) -> subprocess.Popen[str]:
        return self._process

    def close(self, timeout: float = 1.0) -> None:
        """Join the stdout reader thread after the subprocess streams are closed."""
        self._reader.join(timeout=timeout)

    def _pump(self) -> None:
        assert self._process.stdout is not None
        try:
            for line in self._process.stdout:
                self._lines.put(line)
        except Exception as exc:
            # Invalid UTF-8 or a broken pipe must reach the caller, not end as a timeout.
            self._lines.put(_StreamError(exc))
        finally:
            self._lines.put(None)

    def notify(self, method: str, params: dict | None = None) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def request(self, method: str, params: dict | None = None, *,
                timeout: float | None = None) -> dict:
        effective_timeout = self.timeout if timeout is None else timeout
        # One deadline for the whole request: interleaved notifications cannot extend it.
        deadline = time.monotonic() + effective_timeout
        self._next_id += 1
        request_id = self._next_id
        self._send(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
                "params": params or {},
            }
        )
        while True:
            message = self._read(deadline, effective_timeout)
            if "id" not in message and "method" in message:
                continue
            if self._strict_stdout and (message.get("id") != request_id or "method" in message):
                raise SmokeFailure(f"unexpected JSON-RPC message during {method}")
            if message.get("id") == request_id and "method" not in message:
                if "error" in message:
                    raise SmokeFailure(f"{method} returned error: {message['error']}")
                return message.get("result", {})

    def initialize(
        self,
        *,
        client_name: str = "dead-letter-smoke",
        expected_tools: Collection[str] | None = None,
        protocol_version: str = "2025-06-18",
        timeout: float | None = None,
    ) -> dict[str, dict]:
        result = self.request(
            "initialize",
            {
                "protocolVersion": protocol_version,
                "capabilities": {},
                "clientInfo": {"name": client_name, "version": "1"},
            },
            timeout=timeout,
        )
        if not result.get("protocolVersion") or "serverInfo" not in result:
            raise SmokeFailure("initialize did not return protocol/server metadata")
        capabilities = result.get("capabilities")
        self.capabilities = capabilities if isinstance(capabilities, dict) else {}
        self.notify("notifications/initialized")
        tools: dict[str, dict] = {}
        cursor = None
        seen: set[str] = set()
        for _ in range(20):
            page = self.request("tools/list", {"cursor": cursor} if cursor else {}, timeout=timeout)
            entries = page.get("tools")
            if not isinstance(entries, list):
                raise SmokeFailure("tools/list returned no tools array")
            for tool in entries:
                if not isinstance(tool, dict):
                    raise SmokeFailure("tools/list returned a non-object tool")
                name = tool.get("name")
                if not isinstance(name, str) or name in tools:
                    raise SmokeFailure("tools/list returned an invalid or duplicate tool")
                if not isinstance(tool.get("inputSchema"), dict):
                    raise SmokeFailure(f"{name} has no input schema")
                tools[name] = tool
            cursor = page.get("nextCursor")
            if not cursor:
                break
            if not isinstance(cursor, str) or cursor in seen:
                raise SmokeFailure("tools/list repeated or invalid pagination cursor")
            seen.add(cursor)
        else:
            raise SmokeFailure("tools/list exceeded the page limit")
        if expected_tools is not None and set(tools) != set(expected_tools):
            raise SmokeFailure(f"unexpected tools: {sorted(tools)}")
        return tools

    def call(
        self,
        name: str,
        arguments: dict,
        *,
        error: bool = False,
        timeout: float | None = None,
    ) -> dict:
        result = self.request("tools/call", {"name": name, "arguments": arguments}, timeout=timeout)
        if bool(result.get("isError")) != error:
            raise SmokeFailure(f"{name}: expected isError={error}, got {result!r}")
        return result

    def drain_strict(self, timeout: float = 10.0) -> None:
        """Consume server stdout through EOF; every remaining frame must be newline-terminated JSON-RPC 2.0."""
        deadline = time.monotonic() + timeout
        while self._pending_segments:
            _parse_strict_jsonrpc_frame(self._pending_segments.popleft())
        while True:
            try:
                raw = self._next_line(deadline)
            except queue.Empty:
                raise RuntimeError(f"server stdout did not reach EOF within {timeout:g}s") from None
            if raw is None:
                return
            _parse_strict_jsonrpc_frame(raw)

    def _send(self, message: dict) -> None:
        assert self._process.stdin is not None
        try:
            self._process.stdin.write(json.dumps(message) + "\n")
            self._process.stdin.flush()
        except (OSError, ValueError) as error:
            raise SmokeFailure("server closed stdin before the request") from error

    def _next_line(self, deadline: float) -> str | None:
        """The next stdout line, or None at EOF; queue.Empty once the deadline has passed."""
        if self._stream_error is not None:
            raise RuntimeError(f"failed reading server stdout: {self._stream_error.exc}")
        if self._eof:
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise queue.Empty
        item = self._lines.get(timeout=remaining)
        if isinstance(item, _StreamError):
            self._stream_error = item
            raise RuntimeError(f"failed reading server stdout: {item.exc}") from item.exc
        if item is None:
            self._eof = True
        return item

    def _read(self, deadline: float, timeout: float) -> dict:
        while True:
            if not self._strict_stdout and self._pending_segments:
                if time.monotonic() >= deadline:
                    raise SmokeFailure(f"no reply from server within {timeout:g}s deadline")
                line = self._pending_segments.popleft().strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    # Servers may log to stdout; ignore anything that is not JSON-RPC.
                    continue
                if isinstance(message, dict) and message.get("jsonrpc") == "2.0":
                    self.received_jsonrpc = True
                return message
            try:
                raw = self._next_line(deadline)
            except queue.Empty:
                raise SmokeFailure(f"no reply from server within {timeout:g}s deadline") from None
            if raw is None:
                raise SmokeFailure("server closed stdout before replying")
            if self._strict_stdout:
                message = _parse_strict_jsonrpc_frame(raw)
                self.received_jsonrpc = True
                return message
            line = raw.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                # In permissive mode, fall back to splitting on lone CR for progress banners
                # written ahead of an LF-terminated JSON-RPC reply.
                if "\r" in raw:
                    self._pending_segments.extend(raw.split("\r"))
                continue
            if isinstance(message, dict) and message.get("jsonrpc") == "2.0":
                self.received_jsonrpc = True
            return message


def manifest_tools(bundle_dir: Path) -> set[str]:
    manifest = json.loads((bundle_dir / "manifest.json").read_text(encoding="utf-8"))
    return {tool["name"] for tool in manifest.get("tools", [])}


def is_local_source(bundle_dir: Path) -> bool:
    """True for a `build_mcpb.py --local-source` bundle (not releasable)."""
    with (bundle_dir / "pyproject.toml").open("rb") as handle:
        project = tomllib.load(handle)
    return "dead-letter" in project.get("tool", {}).get("uv", {}).get("sources", {})


def compare_tools(runtime: set[str], declared: set[str], *, local_source: bool) -> set[str]:
    """Check the live tool list against the manifest; return undeclared extras.

    A published-package bundle must match its manifest exactly. A local-source
    bundle runs the checkout, which may be ahead of the manifest (unreleased
    tools); it must still expose every declared tool.
    """
    missing = declared - runtime
    extra = runtime - declared
    if missing or (extra and not local_source):
        raise SmokeFailure(
            f"tools/list returned {sorted(runtime)}, manifest declares {sorted(declared)}"
        )
    return extra


def unpack(archive: Path, destination: Path) -> None:
    with zipfile.ZipFile(archive) as bundle:
        bundle.extractall(destination)


def result_text(result: dict) -> str:
    return "".join(
        block.get("text", "")
        for block in result.get("content", [])
        if block.get("type") == "text"
    )


def check(bundle_dir: Path, fixture: Path) -> None:
    process = subprocess.Popen(
        ["uv", "run", "--directory", str(bundle_dir), "server/main.py"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=None,
        text=True,
        encoding="utf-8",
    )
    try:
        client = StdioClient(process)
        client.request(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "dead-letter-mcpb-smoke", "version": "1"},
            },
        )
        client.notify("notifications/initialized")

        tools = {tool["name"] for tool in client.request("tools/list").get("tools", [])}
        extra = compare_tools(
            tools, manifest_tools(bundle_dir), local_source=is_local_source(bundle_dir)
        )
        if extra:
            print(
                f"NOTE: local-source runtime exposes tools not in the manifest: {sorted(extra)}",
                flush=True,
            )

        result = client.request(
            "tools/call",
            {"name": "convert_eml", "arguments": {"eml_path": str(fixture)}},
        )
        if result.get("isError"):
            raise SmokeFailure(
                f"convert_eml reported an error: {result_text(result)!r}"
            )
        text = result_text(result)
        if not text.strip():
            raise SmokeFailure("convert_eml returned empty text")
        if "---" not in text:
            raise SmokeFailure("convert_eml output has no YAML front matter delimiter")
    finally:
        if process.stdin is not None and not process.stdin.closed:
            try:
                process.stdin.close()
            except OSError:
                pass
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, help="path to the packed .mcpb bundle")
    parser.add_argument(
        "--fixture",
        type=Path,
        default=DEFAULT_FIXTURE,
        help=f"'.eml' file to convert (default: {DEFAULT_FIXTURE})",
    )
    args = parser.parse_args()

    archive = args.archive.resolve()
    fixture = args.fixture.resolve()
    if not archive.is_file():
        print(f"FAIL: no such bundle {archive}", file=sys.stderr)
        return 1
    if not fixture.is_file():
        print(f"FAIL: no such fixture {fixture}", file=sys.stderr)
        return 1

    with tempfile.TemporaryDirectory(prefix="dead-letter-mcpb-smoke-") as temp:
        bundle_dir = Path(temp) / "bundle"
        unpack(archive, bundle_dir)
        try:
            check(bundle_dir, fixture)
        except SmokeFailure as error:
            print(f"FAIL: {error}", file=sys.stderr)
            return 1

    print(f"PASS: {archive.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
