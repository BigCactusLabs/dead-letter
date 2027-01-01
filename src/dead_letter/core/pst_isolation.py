"""The parent side of a PST conversion: worker processes, their receipts and publication.

This process never imports ``dead_letter_pst`` and never opens the archive beyond
its header. Workers write only in a private temporary directory; the parent takes
file contents from it after a clean exit, and never a path. Process containment is
not an OS security sandbox.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import stat
import subprocess
import sys
import threading
from collections import Counter
from collections.abc import Callable, Generator, Iterator, Sequence
from contextlib import ExitStack, closing, contextmanager, suppress
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from threading import Event
from typing import Any

from dead_letter import _pst_worker
from dead_letter._mbox_worker import EXIT_STORAGE_ERROR
from dead_letter._pst_worker import ARTIFACTS_DIRECTORY, MAX_MANIFEST_BYTES, RECEIPT_FILE
from dead_letter.core import mbox_isolation
from dead_letter.core._pipeline import _MAX_OUTPUT_SLUG_LENGTH, _device_safe_name
from dead_letter.core.apple_mail import AppleMailMboxError, PinnedBundle, SourceReplacedError, StoreOutput, StoreOutputError
from dead_letter.core.mbox import MboxCancelled, _raise_if_cancelled
from dead_letter.core.mbox_isolation import (
    MAX_RECEIPT_BYTES, MboxBudgetError, WorkerBudgets, _budget_outcome, _directory, _exceeded_limit, _json_float,
    _json_object, _private_workspace, _regular, _signals_held, _WorkerResourceLimit,
)
from dead_letter.core.pst import (
    DEFAULT_PST_BATCH_SIZE, DEFAULT_PST_TIMEOUT_SECONDS, MAX_PST_BATCH_SIZE, MAX_PST_FOLDERS, MAX_PST_ITEMS, PstError,
    PstFormat, PstItemResult, PstOptionError, PstResult, PstSkippedSummary, PstWorkerItem, SourceSignature, _admit_pst,
    _directory_key, _require_pst_backend, is_mail_message_class, item_locator, mirrored_folders, source_signature,
)
from dead_letter.core.slugs import slugify_subject
from dead_letter.core.types import ConvertOptions

# Listing an archive can take longer than converting one batch of its items. Only
# the time limit allows for that: the budgets are those that the caller set.
ENUMERATE_TIMEOUT_FACTOR = 10
_MAX_NODE_ID = 2**32 - 1
_JOIN_SECONDS = 0.05

_MESSAGES = {
    "ost_unsupported": "The archive is an Outlook .ost file, which is not supported",
    "pst_backend_unavailable": "The native package dead-letter-pst is installed but cannot be loaded in a worker",
    "pst_invalid_format": "The archive is not a .pst file that can be read",
    "pst_unreadable": "The folders of the archive are damaged and cannot be listed",
    "pst_source_changed": "The archive changed during the conversion; close Outlook and run again",
    "pst_cancelled": "The conversion was cancelled",
    "pst_enumerate_timeout": "Listing the archive exceeded its time budget",
    "pst_enumerate_resource_limit": "Listing the archive exceeded a resource budget",
    "pst_message_timeout": "Message worker exceeded its configured time budget",
    "pst_message_resource_limit": "Message worker exceeded a resource budget; no output published",
    "pst_message_unreadable": "The message is damaged and cannot be read from the archive",
    "pst_budget_exceeded": "The message exceeds the limits on its size or number of parts",
    "pst_worker_crashed": "PST worker exited abnormally; no output published",
    "pst_worker_invalid_result": "PST worker returned an invalid or oversized result",
    "pst_storage_error": "PST worker exhausted available storage",
    "pst_publish_failed": "Completed worker output could not be published",
    "conversion_error": "Message conversion failed in worker",
    "html_markdown_failed": "HTML-to-Markdown conversion failed in worker",
}
# What a worker may report for a whole request, and for one item.
_REQUEST_CODES = {
    "enumerate": frozenset({
        "ost_unsupported", "pst_backend_unavailable", "pst_invalid_format", "pst_unreadable", "pst_source_changed",
    }),
    "convert": frozenset({"pst_backend_unavailable", "pst_source_changed"}),
}
_ITEM_CODES = frozenset({
    "pst_message_unreadable", "pst_budget_exceeded", "conversion_error", "html_markdown_failed",
})


class _ArchiveFailure(Exception):
    """An error that ends the whole run."""

    def __init__(self, code: str, message: str | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.message = message or _MESSAGES[code]


class _WorkerFailure(Exception):
    """One worker gave no usable result. Alone with an item, this is the item's error."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _worker_command(mode: str, request: Path, *budget_args: str) -> list[str]:
    # Like the MBOX worker: -I keeps PYTHONPATH and the working directory off
    # sys.path, so only installed packages are imported, and -B writes no bytecode.
    script = str(Path(_pst_worker.__file__).resolve())
    return [sys.executable, "-I", "-B", script, mode, str(request), *budget_args]


# --- Source and output ---------------------------------------------------------

def _source_signature(source: Path) -> SourceSignature:
    info = os.lstat(source)
    if not stat.S_ISREG(info.st_mode):
        raise OSError(f"Expected a regular file: {source}")
    return source_signature(info)


class PstOutput(StoreOutput):
    """The pinned output directory of one archive, which is a file and not a directory."""

    def check_source(self) -> tuple[int, int]:
        try:
            identity = _source_signature(self.store)[:2]
        except OSError as exc:
            raise SourceReplacedError("The archive was replaced or cannot be read") from exc
        if self._store_identity is not None and identity != self._store_identity:
            raise SourceReplacedError("The archive was replaced")
        return identity


def default_pst_output(source: Path) -> Path:
    return source.with_suffix(".markdown")


def open_pst_output(source: Path, output: str | Path, signature: SourceSignature) -> PstOutput:
    """Check ``output`` for the archive ``source`` that was admitted as ``signature``; nothing is created yet."""
    try:
        return PstOutput(source, output, label=".pst archive", expected_store_identity=signature[:2])
    except SourceReplacedError:
        raise PstError("pst_source_changed", _MESSAGES["pst_source_changed"]) from None
    except AppleMailMboxError:
        raise PstOptionError(
            "pst_output_inside_source", "--output must be a directory, and not the .pst file or a path inside it",
        ) from None
    except (StoreOutputError, ValueError) as exc:
        raise PstOptionError("pst_output_unusable", f"--output cannot be used as a directory: {exc}") from exc


# --- Running one worker ---------------------------------------------------------


@dataclass(slots=True)
class _Archive:
    """What every worker of one run shares; none of it is chosen by the archive."""

    source: Path
    name: str
    signature: SourceSignature
    options: ConvertOptions
    bundle: bool
    timeout: float
    budgets: WorkerBudgets

    def require_unchanged(self) -> None:
        try:
            unchanged = _source_signature(self.source) == self.signature
        except OSError:
            unchanged = False
        if not unchanged:
            raise _ArchiveFailure("pst_source_changed")


@contextmanager
def _workspace() -> Iterator[Path]:
    """A private directory for one worker; that it cannot be used or removed ends the run."""
    try:
        with _private_workspace("dead-letter-pst-") as name:
            yield Path(name)
    except OSError as exc:
        raise _ArchiveFailure(
            "pst_storage_error", f"Temporary storage for the conversion failed ({exc.strerror or type(exc).__name__})",
        ) from exc


def _run_request(
    mode: str, workspace: Path, archive: _Archive, payload: dict[str, Any], *, timeout: float,
    budgets: WorkerBudgets, cancel_requested: Callable[[], bool] | None,
) -> dict[str, Any]:
    """Run one worker in ``workspace`` and return its checked receipt."""
    nonce = secrets.token_hex(16)
    request = workspace / "request.json"
    request.write_text(json.dumps({
        "nonce": nonce, "source": str(archive.source), "signature": list(archive.signature), **payload,
    }, ensure_ascii=True), encoding="utf-8")
    budget_args = (*budgets.worker_args(), f"nonce={nonce}") if budgets.requested() else ()
    try:
        returncode = mbox_isolation._run_worker(
            request, timeout, budget_args, cancel_requested=cancel_requested,
            command=_worker_command(mode, request, *budget_args),
        )
    except subprocess.TimeoutExpired:
        raise _WorkerFailure("pst_message_timeout") from None
    except _WorkerResourceLimit:
        raise _WorkerFailure("pst_message_resource_limit") from None
    except MboxBudgetError as exc:
        raise _ArchiveFailure("pst_budget_apply_failed", _as_pst(exc.message)) from exc
    except OSError as exc:
        # No interpreter to start: every other item would fail in the same way.
        raise _ArchiveFailure(
            "pst_worker_unavailable", f"A PST worker process could not be started ({type(exc).__name__})",
        ) from exc
    outcome = _budget_outcome(workspace, returncode, nonce) if budget_args else None
    if outcome == "apply_failed":
        raise _ArchiveFailure("pst_budget_apply_failed", "A PST worker could not apply the requested resource budgets")
    if _exceeded_limit(returncode, budgets, outcome) is not None:
        raise _WorkerFailure("pst_message_resource_limit")
    if returncode == EXIT_STORAGE_ERROR:
        raise _WorkerFailure("pst_storage_error")
    if returncode != 0:
        raise _WorkerFailure("pst_worker_crashed")
    try:
        receipt = _read_receipt(
            workspace / RECEIPT_FILE, nonce, MAX_MANIFEST_BYTES if mode == "enumerate" else MAX_RECEIPT_BYTES,
        )
        if "error_code" in receipt:
            if set(receipt) != {"error_code"} or receipt["error_code"] not in _REQUEST_CODES[mode]:
                raise ValueError("Invalid worker error")
            raise _ArchiveFailure(receipt["error_code"])
        return receipt
    except (OSError, ValueError, TypeError, RecursionError):
        raise _WorkerFailure("pst_worker_invalid_result") from None


def _read_receipt(path: Path, nonce: str, limit: int) -> dict[str, Any]:
    """The fields of a receipt that this launch wrote, without its version and nonce."""
    _regular(path)
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("Oversized worker receipt")
    data = json.loads(raw, object_pairs_hook=_json_object, parse_float=_json_float, parse_constant=_json_float)
    if not isinstance(data, dict) or type(data.get("schema_version")) is not int or data.pop("schema_version") != 1:
        raise ValueError("Invalid worker receipt")
    found = data.pop("nonce", None)
    if not isinstance(found, str) or not found.isascii() or not secrets.compare_digest(found, nonce):
        raise ValueError("The worker receipt is not from this launch")
    return data


def _is_integer(value: object, maximum: int) -> bool:
    return type(value) is int and 0 <= value <= maximum


# --- Listing -------------------------------------------------------------------


@dataclass(slots=True)
class _Manifest:
    """The listing of an archive, checked and split into mail and everything else."""

    format: PstFormat
    store_name: str
    folders: list[str]
    directories: list[tuple[str, ...]]
    mail: list[tuple[PstWorkerItem, int]]
    skipped: PstSkippedSummary
    truncated: bool
    unreadable_folders: int


def _list_archive(archive: _Archive, cancel_requested: Callable[[], bool] | None) -> _Manifest:
    try:
        with _workspace() as workspace:
            receipt = _run_request(
                "enumerate", workspace, archive,
                {"max_folders": MAX_PST_FOLDERS, "max_items": MAX_PST_ITEMS},
                timeout=archive.timeout * ENUMERATE_TIMEOUT_FACTOR, budgets=archive.budgets,
                cancel_requested=cancel_requested,
            )
        return _check_manifest(receipt)
    except (KeyError, IndexError, TypeError, ValueError):
        raise _ArchiveFailure("pst_worker_invalid_result") from None
    except _WorkerFailure as exc:
        raise _ArchiveFailure(exc.code.replace("pst_message_", "pst_enumerate_")) from None


def _check_manifest(data: dict[str, Any]) -> _Manifest:
    """Check every value of a listing; any surprise is a ``ValueError``."""
    if set(data) != {"format", "store_name", "folders", "classes", "items", "truncated", "unreadable_folders"}:
        raise ValueError("Invalid listing fields")
    folders, classes, items = data["folders"], data["classes"], data["items"]
    if (
        data["format"] not in ("unicode", "ansi") or not _is_text(data["store_name"], _pst_worker.MAX_NAME_CHARS)
        or type(data["truncated"]) is not bool or not _is_integer(data["unreadable_folders"], _MAX_NODE_ID)
        or not all(isinstance(values, list) for values in (folders, classes, items))
        or len(folders) > MAX_PST_FOLDERS or len(items) > MAX_PST_ITEMS
        or not all(name is None or _is_text(name, _pst_worker.MAX_CLASS_CHARS) for name in classes)
    ):
        raise ValueError("Invalid listing")
    paths: list[tuple[int, int | None, tuple[str, ...]]] = []
    for node_id, parent_id, names in folders:
        if (
            not _is_integer(node_id, _MAX_NODE_ID) or not isinstance(names, list)
            or not (parent_id is None or _is_integer(parent_id, _MAX_NODE_ID)) or (parent_id is not None and not names)
            or not all(_is_text(name, _pst_worker.MAX_NAME_CHARS) for name in names)
        ):
            raise ValueError("Invalid listing folder")
        paths.append((node_id, parent_id, tuple(names)))
    displays = ["/".join(names) for _node_id, _parent_id, names in paths]

    # A class that cannot be read there may still be that of mail: the worker that
    # opens the item decides then, as it does for every item.
    classes = ["" if name is None else name for name in classes]
    is_mail = [is_mail_message_class(name) for name in classes]
    counts: Counter[int] = Counter()
    mail: list[tuple[PstWorkerItem, int]] = []
    seen: set[int] = set()
    for node_id, folder, kind in items:
        if (
            not _is_integer(node_id, _MAX_NODE_ID) or node_id in seen
            or not _is_integer(folder, len(paths) - 1) or not _is_integer(kind, len(classes) - 1)
        ):
            raise ValueError("Invalid listing item")
        seen.add(node_id)
        if is_mail[kind]:
            mail.append((PstWorkerItem(node_id, displays[folder], classes[kind]), folder))
        else:
            counts[kind] += 1
    skipped = PstSkippedSummary()
    for kind, count in counts.most_common():
        skipped.add(classes[kind], count)
    return _Manifest(
        data["format"], data["store_name"], displays, mirrored_folders(paths), mail, skipped, data["truncated"],
        data["unreadable_folders"],
    )


def _is_text(value: object, limit: int) -> bool:
    return isinstance(value, str) and len(value) <= limit


# --- Converting ----------------------------------------------------------------


@dataclass(slots=True)
class _Outcome:
    """What a worker did with one item. ``staged`` is an unpublished success.

    ``skipped_non_mail`` is the class of an item that the worker found not to be mail.
    """

    item: PstWorkerItem
    directory: int
    subject: str = ""
    diagnostics: dict[str, Any] | None = None
    error_code: str | None = None
    skipped_non_mail: str | None = None
    staged: Path | None = None


@dataclass(slots=True)
class _Run:
    """The outcomes of one worker and the workspace that holds its staged files."""

    outcomes: list[_Outcome]
    workspace: ExitStack = field(default_factory=ExitStack)


type _Batch = Sequence[tuple[PstWorkerItem, int]]


def _convert_batch(
    archive: _Archive, batch: _Batch, cancel_requested: Callable[[], bool] | None,
) -> list[_Run]:
    """Convert ``batch`` in one worker, or after any failure of it, each item in its own.

    Nothing that a failed worker left behind is used, not even for the items it
    had finished. Every item gets a fresh worker, so that only an item whose own
    worker fails is reported as failed.
    """
    runs: list[_Run] = []
    try:
        try:
            runs.append(_run_batch(archive, batch, cancel_requested))
        except _WorkerFailure as failure:
            if len(batch) == 1:
                item, directory = batch[0]
                return [_Run([_Outcome(item, directory, error_code=failure.code)])]
            for entry in batch:
                runs.extend(_convert_batch(archive, [entry], cancel_requested))
        return runs
    except BaseException:
        _discard(runs)
        raise


def _run_batch(archive: _Archive, batch: _Batch, cancel_requested: Callable[[], bool] | None) -> _Run:
    with ExitStack() as stack:
        workspace = stack.enter_context(_workspace())
        receipt = _run_request(
            "convert", workspace, archive, {
                "archive_name": archive.name, "bundle": archive.bundle, "options": asdict(archive.options),
                "items": [[item.node_id, item.folder, item.message_class] for item, _directory_index in batch],
            },
            timeout=archive.timeout, budgets=archive.budgets, cancel_requested=cancel_requested,
        )
        entries = receipt.get("items")
        if set(receipt) != {"items"} or not isinstance(entries, list) or len(entries) != len(batch):
            raise _WorkerFailure("pst_worker_invalid_result")
        outcomes: list[_Outcome] = []
        for index, ((item, directory), entry) in enumerate(zip(batch, entries, strict=True)):
            if not _is_item_receipt(entry, item.node_id):
                raise _WorkerFailure("pst_worker_invalid_result")
            outcome = _Outcome(
                item, directory, entry["subject"], entry["diagnostics"], entry["error_code"], entry["skipped_non_mail"],
            )
            if entry["success"] and not archive.options.dry_run:
                # The name is ours: the worker never says where its files are.
                outcome.staged = workspace / ARTIFACTS_DIRECTORY / (f"{index:04d}" + ("" if archive.bundle else ".md"))
                if not _is_staged(outcome.staged, bundle=archive.bundle):
                    raise _WorkerFailure("pst_worker_invalid_result")
            outcomes.append(outcome)
        return _Run(outcomes, stack.pop_all())
    raise AssertionError("unreachable")  # ExitStack never suppresses here.


_ITEM_FIELDS = {"node_id", "success", "subject", "diagnostics", "error_code", "skipped_non_mail"}


def _is_item_receipt(entry: object, node_id: int) -> bool:
    """Whether ``entry`` is the receipt of this item: a success, an error or an item that is not mail.

    The type of every value is checked before the value, which can be anything that JSON can say.
    """
    if not isinstance(entry, dict) or set(entry) != _ITEM_FIELDS:
        return False
    if type(entry["node_id"]) is not int or entry["node_id"] != node_id or type(entry["success"]) is not bool:
        return False
    if not _is_text(entry["subject"], _pst_worker.MAX_SUBJECT_CHARS):
        return False
    if entry["diagnostics"] is not None and not isinstance(entry["diagnostics"], dict):
        return False
    code, skipped = entry["error_code"], entry["skipped_non_mail"]
    if entry["success"]:
        return code is None and skipped is None
    if entry["subject"] or entry["diagnostics"] is not None:
        return False
    if skipped is not None:
        return code is None and _is_text(skipped, _pst_worker.MAX_CLASS_CHARS) and not is_mail_message_class(skipped)
    return isinstance(code, str) and code in _ITEM_CODES


def _is_staged(staged: Path, *, bundle: bool) -> bool:
    """Whether ``staged`` has exactly the files of one note, without links or special files."""
    try:
        _directory(staged.parent)
        if not bundle:
            _regular(staged)
            return True
        _directory(staged)
        names = {entry.name for entry in staged.iterdir()}
        if not {"message.md"} <= names <= {"message.md", "attachments"}:
            return False
        _regular(staged / "message.md")
        if "attachments" in names:
            _directory(staged / "attachments")
            for attachment in (staged / "attachments").iterdir():
                _regular(attachment)
        return True
    except (OSError, ValueError):
        return False


def _discard(runs: list[_Run]) -> None:
    """Remove what is left of ``runs`` after another error, which matters more than one of this."""
    for run in runs:
        with suppress(_ArchiveFailure):
            run.workspace.close()


@dataclass(slots=True)
class _Slot:
    batch: _Batch
    runs: list[_Run] = field(default_factory=list)
    error: BaseException | None = None
    finished: bool = False
    thread: threading.Thread | None = None


def _convert_round(
    archive: _Archive, batches: list[_Batch], cancel_requested: Callable[[], bool] | None,
) -> list[_Run]:
    """Convert the batches at the same time; no worker is alive when this ends."""
    if len(batches) == 1:
        return _convert_batch(archive, batches[0], cancel_requested)
    stop = Event()

    def stopped() -> bool:
        return stop.is_set() or (cancel_requested is not None and cancel_requested())

    def work(slot: _Slot) -> None:
        try:
            slot.runs = _convert_batch(archive, slot.batch, stopped)
        except BaseException as exc:
            slot.error = exc
            stop.set()
        finally:
            slot.finished = True

    def wait(slot: _Slot) -> None:
        # Short joins with signals held: see mbox_isolation._join_slot.
        while slot.thread is not None and (not slot.finished or slot.thread.is_alive()):
            with _signals_held():
                slot.thread.join(_JOIN_SECONDS)

    slots = [_Slot(batch) for batch in batches]
    interrupt: BaseException | None = None
    try:
        for slot in slots:
            thread = threading.Thread(target=work, args=(slot,), name="dead-letter-pst-worker")
            # An interrupt inside Thread.start() could hide a started thread.
            with _signals_held():
                try:
                    thread.start()
                    slot.thread = thread
                except RuntimeError:
                    break
        for slot in slots:
            if slot.thread is None:
                work(slot)  # No thread to be had: one after the other then.
        for slot in slots:
            wait(slot)
    except BaseException as exc:
        interrupt = exc
        stop.set()
    while True:
        try:
            for slot in slots:
                wait(slot)
            break
        except BaseException as exc:  # Ctrl-C again: the workers are being stopped already.
            interrupt = interrupt or exc
            stop.set()
    runs = [run for slot in slots for run in slot.runs]
    # The others only stopped because of the first real error.
    errors = [slot.error for slot in slots if slot.error is not None]
    error = interrupt or next((exc for exc in errors if not isinstance(exc, MboxCancelled)), None) or (
        errors[0] if errors else None
    )
    if error is not None:
        _discard(runs)
        raise error
    return runs


# --- Publication ---------------------------------------------------------------


def _publish(output: PstOutput, outcome: _Outcome, parts: tuple[str, ...], stem: str, *, bundle: bool) -> Path:
    staged = outcome.staged
    assert staged is not None
    output.pin()
    descriptor = output.open_directory(parts, create=True)
    if descriptor is not None:
        os.close(descriptor)
    directory = output.root.joinpath(*parts)
    if not bundle:
        with staged.open("r", encoding="utf-8", newline="") as source:
            return output.publish_note(
                f"{stem}.md", lambda handle: shutil.copyfileobj(source, handle, length=64 * 1024), directory=directory,
            )

    def fill(pinned: PinnedBundle) -> None:
        pinned.copy(staged / "message.md", "message.md")
        if (staged / "attachments").is_dir():
            for attachment in sorted((staged / "attachments").iterdir()):
                pinned.copy_attachment(attachment)

    return output.publish_bundle(stem, fill, directory=directory) / "message.md"


def _output_stem(outcome: _Outcome, reserved: set[str]) -> str:
    """A name made of the subject and the node id, so that it is unique in the archive."""
    slug = slugify_subject(outcome.subject, fallback="")[:_MAX_OUTPUT_SLUG_LENGTH].rstrip("-") or "message"
    stem = f"{_device_safe_name(slug)}-{outcome.item.node_id:x}"
    while not reserved.isdisjoint({stem.casefold(), f"{stem}.md".casefold()}):
        stem += "-message"  # Left to the directory of a folder with this name.
    return stem


def _folder_names(directories: list[tuple[str, ...]]) -> dict[tuple[str, ...], set[str]]:
    """The directory names that folders need in each output directory, in comparable form."""
    names: dict[tuple[str, ...], set[str]] = {}
    for parts in directories:
        key = _directory_key(parts)
        for depth, name in enumerate(key):
            names.setdefault(key[:depth], set()).add(name)
    return names


# --- The whole run --------------------------------------------------------------


def _as_pst(message: str) -> str:
    return message.replace("--mbox-", "--pst-").replace("MBOX", "PST").replace("import aborted", "conversion aborted")


def _check_limits(
    timeout: float, workers: int | str, budgets: WorkerBudgets, max_items: int | None, batch_size: int,
) -> int:
    """Refuse invalid limits before anything runs; return the number of workers."""
    try:
        if timeout is None:
            raise ValueError("PST timeout must be a finite positive number of seconds")
        mbox_isolation.validate_timeout(timeout)
        mbox_isolation.validate_timeout(timeout * ENUMERATE_TIMEOUT_FACTOR)
        mbox_isolation.validate_budgets(budgets, worker_mode=True)
        count = mbox_isolation.resolve_workers(workers, worker_mode=True)
    except MboxBudgetError as exc:
        raise PstOptionError("pst_budget_unsupported", _as_pst(exc.message)) from None
    except ValueError as exc:
        raise ValueError(_as_pst(str(exc))) from None
    if max_items is not None and (type(max_items) is not int or max_items < 1):
        raise ValueError("PST max_items must be a positive integer")
    if type(batch_size) is not int or not 1 <= batch_size <= MAX_PST_BATCH_SIZE:
        raise ValueError(f"PST batch_size must be an integer between 1 and {MAX_PST_BATCH_SIZE}")
    return count


class PstRun:
    """One conversion, from the checks on its arguments to its report.

    Everything that can refuse the archive, the options or the output is checked
    here, before any worker starts; see ``core.pst.convert_pst`` for what is raised.
    ``result`` always says what is done so far, also after ``convert`` raised.

    The output directory stays pinned until the ``with`` block ends, so a report
    goes to the same directory as the notes or nowhere.
    """

    def __init__(
        self, pst_path: Path | str, *, output: Path | str | None = None, options: ConvertOptions | None = None,
        bundle: bool = False, timeout_seconds: float = DEFAULT_PST_TIMEOUT_SECONDS, workers: int | str = 1,
        budgets: WorkerBudgets | None = None, max_items: int | None = None, batch_size: int = DEFAULT_PST_BATCH_SIZE,
        cancel_event: Event | None = None,
    ) -> None:
        source, found_format, signature = _admit_pst(pst_path)
        opts = replace(options or ConvertOptions(), report=False)
        if opts.delete_eml:
            raise PstOptionError(
                "delete_eml_unsupported", "--delete-eml is not supported for .pst; the archive is always preserved",
            )
        budgets = budgets or WorkerBudgets()
        self._workers = _check_limits(timeout_seconds, workers, budgets, max_items, batch_size)
        self._max_items, self._batch_size = max_items, batch_size
        self._cancel_requested = None if cancel_event is None else cancel_event.is_set
        self._archive = _Archive(
            source, Path(pst_path).expanduser().name, signature, opts, bundle, float(timeout_seconds), budgets,
        )
        self._output = open_pst_output(source, default_pst_output(source) if output is None else output, signature)
        try:
            try:
                self._archive.require_unchanged()
            except _ArchiveFailure as exc:
                raise PstError(exc.code, exc.message) from None
            _require_pst_backend()
        except BaseException:
            self._output.__exit__()
            raise
        self.result = PstResult(source, self._output.root, found_format, dry_run=opts.dry_run)

    def __enter__(self) -> PstRun:
        return self

    def __exit__(self, *_: object) -> None:
        self._output.__exit__()

    def check_report(self) -> None:
        """Refuse a report that would replace the archive or a non-regular entry; any refusal is an OSError."""
        self._output.require_replaceable()

    def write_report(self, report: dict[str, Any]) -> Path:
        """Write the report to the output directory; any refusal is an OSError."""
        return self._output.write_report(report)

    def convert(self, on_item: Callable[[PstItemResult], None] | None = None) -> PstResult:
        """Convert the archive, once. What ``on_item`` raises ends the run and is raised here."""
        result = self.result
        with closing(_convert_items(
            self._archive, self._output, result, self._workers, self._max_items, self._batch_size,
            self._cancel_requested,
        )) as items:
            while True:
                try:
                    item = next(items)
                except StopIteration:
                    break
                except MboxCancelled:
                    result.error_code, result.error = "pst_cancelled", _MESSAGES["pst_cancelled"]
                    break
                except _ArchiveFailure as exc:
                    result.error_code, result.error = exc.code, exc.message
                    break
                if on_item is not None:
                    on_item(item)
        return result


def _finish_and_record(
    archive: _Archive, output: PstOutput, result: PstResult, outcome: _Outcome,
    parts: tuple[str, ...], reserved: set[str],
) -> PstItemResult:
    # As one step: after Ctrl-C a published file must appear in items and counts.
    with _signals_held():
        item = _finish(archive, output, outcome, parts, reserved)
        result.items.append(item)
        if item.success:
            result.converted += 1
        else:
            result.failed += 1
        return item


def _convert_items(
    archive: _Archive, output: PstOutput, result: PstResult, workers: int, max_items: int | None, batch_size: int,
    cancel_requested: Callable[[], bool] | None,
) -> Generator[PstItemResult, None, None]:
    """List the archive into ``result``, then convert and publish its mail in order.

    The caller can do anything with an item that it gets, and that takes time, so
    the archive is checked again before each publication and at the end.
    """
    manifest = _list_archive(archive, cancel_requested)
    archive.require_unchanged()
    result.format, result.store_name = manifest.format, manifest.store_name
    result.skipped_non_mail, result.unreadable_folders = manifest.skipped, manifest.unreadable_folders
    result.truncated = manifest.truncated
    reserved = _folder_names(manifest.directories)

    cursor, admitted_mail = 0, 0
    total_candidates = len(manifest.mail)
    while cursor < total_candidates and (max_items is None or admitted_mail < max_items):
        _raise_if_cancelled(cancel_requested)
        archive.require_unchanged()
        round_limit = workers * batch_size
        if max_items is not None:
            round_limit = min(round_limit, max_items - admitted_mail)
        chunk = manifest.mail[cursor:cursor + round_limit]
        cursor += len(chunk)
        batches: list[_Batch] = [chunk[start:start + batch_size] for start in range(0, len(chunk), batch_size)]
        runs = _convert_round(archive, batches, cancel_requested)
        try:
            for run in runs:
                for outcome in run.outcomes:
                    _raise_if_cancelled(cancel_requested)
                    archive.require_unchanged()
                    if outcome.skipped_non_mail is not None:
                        result.skipped_non_mail.add(outcome.skipped_non_mail)
                        continue
                    parts = manifest.directories[outcome.directory]
                    item = _finish_and_record(
                        archive, output, result, outcome, parts, reserved.get(_directory_key(parts), set()),
                    )
                    admitted_mail += 1
                    if max_items is not None and admitted_mail == max_items and cursor < total_candidates:
                        result.truncated = True
                    yield item
                run.workspace.close()
        finally:
            _discard(runs)
    if cursor < total_candidates:
        result.truncated = True
    archive.require_unchanged()


def _finish(
    archive: _Archive, output: PstOutput, outcome: _Outcome, parts: tuple[str, ...], reserved: set[str],
) -> PstItemResult:
    """Publish one outcome, which makes it the final result of its item."""
    item = outcome.item
    published, code = None, outcome.error_code
    if outcome.staged is not None:
        try:
            published = _publish(
                output, outcome, parts, _output_stem(outcome, reserved), bundle=archive.bundle,
            )
        except (OSError, ValueError, RuntimeError):
            code = "pst_publish_failed"
    return PstItemResult(
        source=item_locator(archive.name, item.node_id), node_id=item.node_id, folder=item.folder,
        message_class=item.message_class, success=code is None, output=published, subject=outcome.subject,
        diagnostics=outcome.diagnostics if code is None else None, error_code=code,
        error=None if code is None else _MESSAGES[code],
    )
