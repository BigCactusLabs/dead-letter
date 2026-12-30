"""Lightweight console entry point for the dead-letter-mcp server.

Keeps ``mcp`` and ``anyio`` imports out of module top level so invoking
``dead-letter-mcp`` without the optional ``[mcp]`` extra exits nonzero with a
concise stderr installation hint instead of a traceback, while letting
unrelated import failures surface normally.
"""

from __future__ import annotations

import importlib.util
import sys

_MCP_REQUIRED_MODULES = ("mcp", "anyio")
_MISSING_EXTRA_MESSAGE = (
    "dead-letter-mcp requires the optional MCP extra; install with: "
    "pip install 'dead-letter[mcp]' "
    "(or run: uvx --python 3.12 --from 'dead-letter[mcp]' dead-letter-mcp)\n"
)


def _find_missing_mcp_modules() -> list[str]:
    missing: list[str] = []
    for name in _MCP_REQUIRED_MODULES:
        try:
            spec = importlib.util.find_spec(name)
        except ValueError:
            spec = None
        if spec is None:
            missing.append(name)
    return missing


def main() -> None:
    """Entry point for the dead-letter-mcp console script."""
    if _find_missing_mcp_modules():
        sys.stderr.write(_MISSING_EXTRA_MESSAGE)
        raise SystemExit(1)

    try:
        from dead_letter.backend.mcp_server import main as server_main
    except ModuleNotFoundError as exc:
        top = (exc.name or "").split(".", 1)[0]
        if top in _MCP_REQUIRED_MODULES:
            if exc.name and "." in exc.name:
                sys.stderr.write(
                    f"dead-letter-mcp: failed to import {exc.name!r} "
                    "(incompatible or incomplete MCP install); reinstall with: "
                    "pip install --upgrade 'dead-letter[mcp]'\n"
                )
            else:
                sys.stderr.write(_MISSING_EXTRA_MESSAGE)
            raise SystemExit(1) from None
        raise

    server_main()
