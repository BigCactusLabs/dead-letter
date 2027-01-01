"""Internal PST worker: the only code that imports the native ``dead_letter_pst`` package.

Not a public command or a security sandbox. Usage::

    python -I -B _pst_worker.py enumerate|convert REQUEST.json [budget arguments]

Like ``_mbox_worker``, this module's top level imports only the standard library.
``_mbox_worker.main`` applies the lifetime bounds, core-dump limits and resource
budgets before the request is read and before any parser or the native package is
imported. The parent process creates the request in a fresh private directory and
reads back only the files that ``core/pst_isolation.py`` expects there.
"""

from __future__ import annotations

import errno
import json
import os
import sys
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from dead_letter._mbox_worker import _MemoryErrorWatch

MODES = ("enumerate", "convert")
RECEIPT_FILE = "receipt.json"
ARTIFACTS_DIRECTORY = "artifacts"
# The listing of a large archive; the parent reads at most this much of it.
MAX_MANIFEST_BYTES = 64 * 1024 * 1024
MAX_CLASS_CHARS = 128
MAX_NAME_CHARS = 512
MAX_SUBJECT_CHARS = 2_000
# What the native reader reports for a whole archive, and for one message.
_ARCHIVE_CODES = frozenset({"ost_unsupported", "pst_invalid_format", "pst_unreadable"})


class _WorkerError(Exception):
    """An error that ends the request and is reported to the parent by its code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _load_backend() -> Any:
    try:
        import dead_letter_pst  # pyright: ignore[reportMissingImports]  # Optional native package.
    except ImportError:
        # Found by the parent, but not importable in an isolated interpreter.
        raise _WorkerError("pst_backend_unavailable") from None
    return dead_letter_pst


def _signature(path: str) -> list[int]:
    info = os.stat(path)
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def _require_same_source(request: dict[str, Any]) -> None:
    """Refuse an archive that is no longer the file the parent checked."""
    try:
        unchanged = _signature(request["source"]) == request["signature"]
    except OSError:
        unchanged = False
    if not unchanged:
        raise _WorkerError("pst_source_changed")


def _text(value: object, limit: int) -> str:
    return value.replace("\x00", "")[:limit] if isinstance(value, str) else ""


def _enumerate(request: dict[str, Any]) -> dict[str, Any]:
    backend = _load_backend()
    _require_same_source(request)
    try:
        listing = backend.inspect_pst(request["source"], request["max_folders"], request["max_items"])
    except MemoryError:
        raise
    except Exception as exc:
        code = exc.args[0] if exc.args else None
        raise _WorkerError(code if code in _ARCHIVE_CODES else "pst_unreadable") from None
    _require_same_source(request)

    folders: list[list[Any]] = []
    by_node: dict[int, int] = {}
    for folder in listing["folders"]:
        by_node[folder["node_id"]] = len(folders)
        names = [_text(name, MAX_NAME_CHARS) for name in folder["path"]]
        folders.append([folder["node_id"], folder["parent_node_id"], names])
    # None for a class that the list of the folder has but that cannot be read.
    classes: dict[str | None, int] = {}
    items: list[list[int]] = []
    for item in listing["items"]:
        name = None if item["message_class"] is None else _text(item["message_class"], MAX_CLASS_CHARS)
        items.append([item["node_id"], by_node[item["folder_node_id"]], classes.setdefault(name, len(classes))])
    return {
        "format": listing["format"],
        "store_name": _text(listing["store_name"], MAX_NAME_CHARS),
        "folders": folders,
        "classes": list(classes),
        "items": items,
        "truncated": bool(listing["truncated"]),
        "unreadable_folders": int(listing.get("unreadable_folders", 0)),
    }


def _convert(request: dict[str, Any], workspace: Path) -> dict[str, Any]:
    from dead_letter.core._cfb import (
        MAX_COMPOUND_BYTES, MAX_COMPOUND_NODES, MAX_EMBEDDED_MESSAGE_DEPTH, MAX_EMBEDDED_MESSAGES, MsgFormatError,
    )
    from dead_letter.core._pipeline import _convert_error_metadata
    from dead_letter.core.pst import PstWorkerItem, convert_extracted_item, extracted_message_class, is_mail_message_class
    from dead_letter.core.types import ConvertOptions

    options = ConvertOptions(**request["options"])
    if options.delete_eml:
        raise ValueError("A worker must never delete its input")
    bundle: bool = request["bundle"]
    backend = _load_backend()
    _require_same_source(request)

    def convert(index: int, item: PstWorkerItem) -> dict[str, Any]:
        receipt: dict[str, Any] = {
            "node_id": item.node_id, "success": False, "subject": "", "diagnostics": None, "error_code": None,
            "skipped_non_mail": None,
        }
        try:
            raw = backend.extract_message(
                request["source"], item.node_id, MAX_COMPOUND_BYTES, MAX_COMPOUND_NODES, MAX_EMBEDDED_MESSAGE_DEPTH,
                MAX_EMBEDDED_MESSAGES,
            )
        except (MemoryError, ImportError):
            raise
        except Exception as exc:
            over_budget = exc.args[:1] == ("pst_budget_exceeded",)
            return {**receipt, "error_code": "pst_budget_exceeded" if over_budget else "pst_message_unreadable"}
        # The list of a folder can lack the class, or have another one than the item.
        try:
            message_class = extracted_message_class(raw)
        except ValueError:
            return {**receipt, "error_code": "pst_message_unreadable"}
        if not is_mail_message_class(message_class):
            return {**receipt, "skipped_non_mail": message_class[:MAX_CLASS_CHARS]}
        name = f"{index:04d}"
        try:
            subject, diagnostics = convert_extracted_item(
                raw, item, archive_name=request["archive_name"], options=options, bundle=bundle,
                target=workspace / ARTIFACTS_DIRECTORY / (name if bundle else f"{name}.md"),
            )
        except (MemoryError, ImportError):
            # A limit or a broken installation, and no fault of this message.
            raise
        except MsgFormatError:
            return {**receipt, "error_code": "pst_budget_exceeded"}
        except Exception as exc:
            if isinstance(exc, OSError) and exc.errno in (
                errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC), errno.ENOMEM,
            ):
                raise
            code, _fallback, _repair = _convert_error_metadata(exc)
            return {**receipt, "error_code": code or "conversion_error"}
        return {**receipt, "success": True, "subject": subject[:MAX_SUBJECT_CHARS], "diagnostics": diagnostics}

    (workspace / ARTIFACTS_DIRECTORY).mkdir()
    results = [convert(index, PstWorkerItem(*fields)) for index, fields in enumerate(request["items"])]
    _require_same_source(request)
    return {"items": results}


def run(
    mode: str, request_path: Path, budgets: dict[str, int] | None, watch: _MemoryErrorWatch | None,
) -> int:
    from dead_letter._mbox_worker import MAX_RECEIPT_BYTES, _MemoryLimit
    from dead_letter.core.report import _sanitize_value

    request = json.loads(request_path.read_text(encoding="utf-8"))
    workspace = request_path.parent
    try:
        receipt = _enumerate(request) if mode == "enumerate" else _convert(request, workspace)
    except _WorkerError as exc:
        receipt = {"error_code": exc.code}
    if budgets and "memory_mib" in budgets and (watch is None or watch.seen):
        # Also a MemoryError that the pipeline recovered from: the output is then incomplete.
        raise _MemoryLimit
    receipt = {"schema_version": 1, "nonce": request["nonce"], **receipt}
    raw = json.dumps(
        _sanitize_value(receipt), ensure_ascii=True, allow_nan=False, separators=(",", ":"),
    ).encode("ascii")
    # Without a receipt the parent discards everything else that is here.
    if len(raw) <= (MAX_MANIFEST_BYTES if mode == "enumerate" else MAX_RECEIPT_BYTES):
        (workspace / RECEIPT_FILE).write_bytes(raw)
    return 0


def main() -> int:
    if len(sys.argv) < 3 or sys.argv[1] not in MODES:
        return 2
    mode = sys.argv.pop(1)
    # This module and the package's own __init__ need only the standard library.
    from dead_letter import _mbox_worker

    return _mbox_worker.main(partial(run, mode))


if __name__ == "__main__":
    raise SystemExit(main())
