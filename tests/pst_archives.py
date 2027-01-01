"""Test archives for the PST conversion, and a stand-in for the native reader.

``write_archive`` puts a real ``.pst`` header before a Python literal that
describes the mailbox. ``SHIM`` is a ``dead_letter_pst`` module that reads it. It
is imported only in real worker processes, never in the test process.
"""

from __future__ import annotations

import struct
import sys
from pathlib import Path
from typing import Any

import pytest

from dead_letter.core import pst_isolation

HEADER_BYTES = 564

SHIM = '''
import ast, os, signal, sys, time

def _load(path):
    with open(path, "rb") as handle:
        return ast.literal_eval(handle.read()[564:].decode("utf-8"))

def _trap(spec, path):
    with open(spec["log"], "a") as log:
        log.write(f"{os.getpid()}\\n")
    kind = spec["kind"]
    if kind == "exit139":
        os._exit(139)
    if kind == "abort":
        os.abort()
    if kind == "segv":
        os.kill(os.getpid(), signal.SIGSEGV)
    if kind == "hang":
        time.sleep(600)
    if kind == "memory":
        raise MemoryError
    if kind == "touch":
        with open(path, "ab") as handle:
            handle.write(b" ")
    if kind == "error":
        raise ValueError(spec["code"])

def inspect_pst(path, max_folders, max_items):
    box = _load(path)
    if box.get("trap"):
        _trap(box["trap"], path)
    return box["listing"]

def extract_message(path, node_id, max_bytes, max_parts, max_depth, max_embedded):
    message = _load(path)["messages"][node_id]
    if message.get("trap"):
        _trap(message["trap"], path)
    return message
'''

# Runs the real worker script with the stand-in on sys.path, then ``after``.
_WRAPPER = '''
import runpy, sys
from pathlib import Path
shim, after, script = sys.argv[1:4]
sys.path.insert(0, shim)
sys.argv = sys.argv[3:]
workspace = Path(sys.argv[2]).parent
try:
    runpy.run_path(script, run_name="__main__")
except SystemExit as exc:
    exec(after)
    raise
'''


def header(*, version: int = 23, client: bytes = b"SM", crypt: int = 1, magic: bytes = b"!BDN") -> bytes:
    data = bytearray(HEADER_BYTES)
    data[:12] = magic + bytes(4) + client + struct.pack("<H", version)
    data[461 if version in (14, 15) else 513] = crypt
    return bytes(data)


def mail(subject: str = "Hello", body: str | None = "Body text", **fields: Any) -> dict[str, Any]:
    """One message as ``dead_letter_pst.extract_message`` returns it."""
    return {
        "message_class": "IPM.Note", "codepage": 1252, "internet_codepage": 65001, "subject": subject,
        "submit_time": None, "delivery_time": None, "sender_name": "Ann", "sender_address_type": "SMTP",
        "sender_address": "ann@example.test", "text_body": body, "html_body": None, "rtf_compressed": None,
        "recipients": [], "attachments": [],
        "embedded_limit_exceeded": False, "budget_exceeded": False, "unreadable_parts": False, **fields,
    }


def attachment(name: str, data: bytes | None = b"data", *, method: int = 1, **fields: Any) -> dict[str, Any]:
    return {
        "method": method, "long_filename": name, "short_filename": "", "display_name": name, "extension": "",
        "mime_tag": "", "content_id": "", "hidden": False, "size": len(data or b""), "data": data,
        "embedded": None, **fields,
    }


def write_archive(
    path: Path, entries: list[tuple[list[str], dict[str, Any]]], *, folders: list[list[str]] | None = None,
    store: str = "Test store", trap: dict[str, Any] | None = None, version: int = 23,
    classes: dict[int, str | None] | None = None, tree: list[tuple[int, int | None, list[str]]] | None = None,
    places: list[int] | None = None, **listing: Any,
) -> Path:
    """Write an archive of ``(folder names, message)``; its items have the node ids 0x200004, 0x200024, ...

    ``classes`` is what the folder lists for the items at these positions, instead of their own class.
    ``tree`` has the folders as ``(node id, node id of the parent, names)`` and ``places`` the folder of each item.
    """
    paths = [list(names) for names in folders or []]
    for names, _message in entries:
        if names not in paths:
            paths.append(names)
    items, messages = [], {}
    if tree is None:
        nodes = [0x8002 + 0x20 * index for index in range(len(paths))]
        tree = [
            (node, next((nodes[at] for at in range(index) if names and paths[at] == names[:-1]), None), names)
            for index, (node, names) in enumerate(zip(nodes, paths, strict=True))
        ]
    for index, (names, message) in enumerate(entries):
        node_id = 0x200004 + 0x20 * index
        messages[node_id] = message
        items.append({
            "node_id": node_id, "folder": names,
            "folder_node_id": tree[paths.index(names)][0] if places is None else places[index],
            "message_class": (classes or {}).get(index, message["message_class"]), "subject": message["subject"], "size": 1,
        })
    box = {"trap": trap, "messages": messages, "listing": {
        "format": "ansi" if version < 20 else "unicode", "store_name": store,
        "folders": [
            {"node_id": node, "parent_node_id": parent, "path": names, "content_count": 0} for node, parent, names in tree
        ],
        "items": items, "truncated": False, "unreadable_folders": 0, **listing,
    }}
    path.write_bytes(header(version=version) + repr(box).encode("utf-8"))
    return path


def install_shim(directory: Path, monkeypatch: pytest.MonkeyPatch, *, after: str = "") -> Path:
    """Make the stand-in the installed backend for this process and its workers.

    ``after`` is Python code that a worker runs when it is done, with its private
    directory as ``workspace``.
    """
    shim = directory / "shim"
    shim.mkdir(exist_ok=True)
    (shim / "dead_letter_pst.py").write_text(SHIM, encoding="utf-8")
    wrapper = shim / "run_worker.py"
    wrapper.write_text(_WRAPPER, encoding="utf-8")
    real = pst_isolation._worker_command

    def command(mode: str, request: Path, *budget_args: str) -> list[str]:
        executable, *flags, script, mode, name = real(mode, request)
        return [executable, *flags, str(wrapper), str(shim), after, script, mode, name, *budget_args]

    monkeypatch.syspath_prepend(str(shim))
    monkeypatch.setattr(pst_isolation, "_worker_command", command)
    return shim


def backend_loaded() -> bool:
    return "dead_letter_pst" in sys.modules
