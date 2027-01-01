"""Outlook ``.pst`` archives: what is accepted, and the conversion of one extracted item.

The archive itself is read only by the optional native package ``dead_letter_pst``,
and only inside a worker process (``dead_letter._pst_worker``). Nothing here
imports that package. Everything that comes out of an archive is untrusted.
"""

from __future__ import annotations

import importlib.util
import os
import re
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, Any, Literal

from dead_letter.core._paths import resolve_path

if TYPE_CHECKING:
    from dead_letter.core._cfb import CompoundBudget
    from dead_letter.core._mapi import MapiAttachment, MapiMessage
    from dead_letter.core.mbox_isolation import WorkerBudgets
    from dead_letter.core.types import ConvertOptions

PST_BACKEND_MODULE = "dead_letter_pst"
DEFAULT_PST_TIMEOUT_SECONDS = 30.0
DEFAULT_PST_BATCH_SIZE = 32
MAX_PST_BATCH_SIZE = 256
# Limits of one listing. An archive over them converts up to the limit and is
# reported as truncated.
MAX_PST_FOLDERS = 20_000
MAX_PST_ITEMS = 1_000_000
# Message classes counted one by one. Any others share one entry, so that a
# crafted archive cannot fill the result with names.
MAX_SKIPPED_CLASSES = 256
OTHER_CLASSES = "(other)"

type PstFormat = Literal["unicode", "ansi"]
# Device, inode, size and modification time of an archive.
type SourceSignature = tuple[int, int, int, int]

# A complete file header; an ANSI one is shorter than a Unicode one ([MS-PST] 2.2.2.6).
_ANSI_HEADER_BYTES, _UNICODE_HEADER_BYTES = 512, 564
_OST_MESSAGE = (
    "Outlook .ost files are offline Exchange caches and are not supported; export to .pst or .msg instead"
)


class PstError(ValueError):
    """A PST request that is refused before any worker starts. The text never quotes the archive."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class PstFormatError(PstError):
    """The file is not a PST archive that can be read, or it is an OST file."""


class PstOptionError(PstError):
    """The options or the output directory cannot be used for a PST archive."""


class PstBackendUnavailableError(PstError):
    """The optional native package that reads PST archives is not installed."""

    def __init__(self) -> None:
        super().__init__(
            "pst_backend_unavailable",
            "Converting .pst files needs the optional native package dead-letter-pst, which is not installed; "
            "build it from a dead-letter source checkout with: uv pip install ./packages/dead-letter-pst",
        )


# --- Admission ----------------------------------------------------------------


def is_pst_path(path: Path) -> bool:
    return path.suffix.lower() == ".pst"


def is_ost_path(path: Path) -> bool:
    return path.suffix.lower() == ".ost"


def inspect_pst_header(source: str | Path | bytes) -> PstFormat:
    """The format of a PST archive, from its file header alone.

    Raises ``PstFormatError``: ``ost_unsupported`` for an OST file, by its name or
    by its header whatever its name is, else ``pst_invalid_format``,
    ``pst_unsupported_version`` or ``pst_unsupported_encryption``. A path that is
    no regular file raises OSError, and is never waited on.
    """
    if isinstance(source, bytes):
        return _header_format(source[:_UNICODE_HEADER_BYTES])
    return _admit_pst(source)[1]


def _admit_pst(source: str | Path) -> tuple[Path, PstFormat, SourceSignature]:
    """The resolved path, the format and the signature of an archive, like ``inspect_pst_header``.

    All three are of one opened file: the signature comes from the descriptor that
    the header was read from, so no other file that the path names later has it.
    """
    from dead_letter.core._mime_source import _open_regular_file

    path = Path(source).expanduser()
    resolved = resolve_path(path)
    # Also through a link that has another name.
    if is_ost_path(path) or is_ost_path(resolved):
        raise PstFormatError("ost_unsupported", _OST_MESSAGE)
    with _open_regular_file(resolved) as (handle, opened):
        found = _header_format(handle.read(_UNICODE_HEADER_BYTES))
    return resolved, found, source_signature(opened)


def source_signature(info: os.stat_result) -> SourceSignature:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _header_format(data: bytes) -> PstFormat:
    # [MS-PST] 2.2.2.6: dwMagic, dwCRCPartial, wMagicClient, wVer.
    invalid = PstFormatError("pst_invalid_format", "The file is not an Outlook .pst archive")
    if data[:4] != b"!BDN" or len(data) < 10:
        raise invalid
    client = data[8:10]
    if client == b"SO":
        raise PstFormatError("ost_unsupported", _OST_MESSAGE)
    if len(data) < 12:
        raise invalid
    version = int.from_bytes(data[10:12], "little")
    if version in (21, 36):
        raise PstFormatError("ost_unsupported", _OST_MESSAGE)
    if client != b"SM":
        raise invalid
    if version in (14, 15):
        found, size, crypt_offset = "ansi", _ANSI_HEADER_BYTES, 461
    elif version == 23:
        found, size, crypt_offset = "unicode", _UNICODE_HEADER_BYTES, 513
    else:
        raise PstFormatError("pst_unsupported_version", "This version of the .pst format is not supported")
    if len(data) > crypt_offset and data[crypt_offset] == 0x10:
        raise PstFormatError("ost_unsupported", _OST_MESSAGE)
    if len(data) < size:
        raise invalid
    if data[crypt_offset] not in (0, 1, 2):
        raise PstFormatError("pst_unsupported_encryption", "The encryption of this .pst archive is not supported")
    return found


def is_pst_backend_available() -> bool:
    """Whether the native package is installed. It is only looked up, never imported here."""
    try:
        return importlib.util.find_spec(PST_BACKEND_MODULE) is not None
    except (ImportError, ValueError):
        return False


def _require_pst_backend() -> None:
    if not is_pst_backend_available():
        raise PstBackendUnavailableError


_MAIL_CLASSES = ("IPM.NOTE", "IPM.POST", "IPM.SCHEDULE.MEETING")


def is_mail_message_class(message_class: str) -> bool:
    """Whether an item of this class is mail, and so converted.

    Mail is ``IPM.Note``, ``IPM.Post`` and ``IPM.Schedule.Meeting`` (an invitation
    or reply as it arrives in a mailbox) with everything below them, a report
    (``REPORT.IPM.*``), and an item without a class. Calendar entries, contacts,
    tasks, sticky notes, journal entries and every other class are not.
    """
    name = message_class.strip().upper()
    return (
        not name
        or name in _MAIL_CLASSES
        or name.startswith(tuple(f"{mail}." for mail in _MAIL_CLASSES))
        or name.startswith("REPORT.IPM.")
    )


def extracted_message_class(raw: dict[str, Any]) -> str:
    """The class that an item of ``dead_letter_pst.extract_message`` has itself; empty for none."""
    if "message_class" not in raw or raw["message_class"] is None:
        return ""
    value = raw["message_class"]
    if isinstance(value, bytes):
        value = value.decode("latin-1")
    if not isinstance(value, str):
        raise ValueError("PST message class must be text")
    return value.replace("\x00", "").strip()


# --- Results ------------------------------------------------------------------


@dataclass(slots=True)
class PstSkippedSummary:
    """Items that are not mail. ``by_class`` counts them by message class."""

    total: int = 0
    by_class: dict[str, int] = field(default_factory=dict)

    def add(self, name: str, count: int = 1) -> None:
        self.total += count
        if name not in self.by_class and len(self.by_class.keys() - {OTHER_CLASSES}) >= MAX_SKIPPED_CLASSES:
            name = OTHER_CLASSES
        self.by_class[name] = self.by_class.get(name, 0) + count


@dataclass(slots=True)
class PstItemResult:
    """One mail item of an archive. ``folder``, ``message_class`` and ``subject`` are untrusted text."""

    source: str
    node_id: int
    folder: str
    message_class: str
    success: bool
    output: Path | None = None
    subject: str = ""
    diagnostics: dict[str, Any] | None = None
    error_code: str | None = None
    error: str | None = None


@dataclass(slots=True)
class PstResult:
    """The result of ``convert_pst``.

    ``error_code`` is set when the run ended early; ``items`` then holds what was
    done until then. ``truncated`` means that a limit left items out, and
    ``unreadable_folders`` counts folders that could not be listed completely.
    """

    source: Path
    output: Path
    format: PstFormat
    store_name: str = ""
    converted: int = 0
    failed: int = 0
    skipped_non_mail: PstSkippedSummary = field(default_factory=PstSkippedSummary)
    items: list[PstItemResult] = field(default_factory=list)
    error_code: str | None = None
    error: str | None = None
    dry_run: bool = False
    truncated: bool = False
    unreadable_folders: int = 0

    @property
    def success(self) -> bool:
        """Whether every mail item that was listed is converted and no folder is missing."""
        return self.error_code is None and not self.failed and not self.unreadable_folders


# --- Output names -------------------------------------------------------------

_SEPARATORS_RE = re.compile(r"[\\/]+")
_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")
# Deeper or longer folder paths are replaced by one short directory name.
_MAX_FOLDER_PATH_BYTES = 400


def _folder_component(name: str) -> str:
    """One folder name as a directory name that is safe on POSIX and Windows.

    No name starts with a dot, so a folder can never become a configuration
    directory such as ``.git`` in the output.
    """
    from dead_letter.core._pipeline import _is_plain_child_name
    from dead_letter.core.attachments import _sanitize_attachment_filename

    flat = _SEPARATORS_RE.sub("_", _SURROGATE_RE.sub("_", name))
    safe = _sanitize_attachment_filename(flat, fallback="")
    if safe.startswith("."):
        safe = f"_{safe}"
    return safe if _is_plain_child_name(safe) else "folder"


def _directory_key(parts: tuple[str, ...]) -> tuple[str, ...]:
    """What two directory paths share when a file system can take them for the same one."""
    return tuple(unicodedata.normalize("NFC", part).casefold() for part in parts)


def mirrored_folders(folders: Iterable[tuple[int, int | None, tuple[str, ...]]]) -> list[tuple[str, ...]]:
    """The output directory of each ``(node id, node id of the parent, folder names)``, as relative parts.

    Every folder gets its own directory, also when its name is unusable or equal
    to that of another folder once it is made safe. It is in the directory of its
    parent, which has to come before it; names alone cannot tell the parent, as two
    folders beside each other can have the same one. Only the top folder has no
    parent. Any other folder without one goes where its names lead. Raises
    ``ValueError`` for a parent that is not listed before its folder.
    """
    assigned: dict[int, tuple[str, ...]] = {}
    taken: set[tuple[str, ...]] = {()}
    result: list[tuple[str, ...]] = []
    for node_id, parent_id, names in folders:
        if node_id in assigned or (parent_id is not None and parent_id not in assigned):
            raise ValueError("Invalid folder tree")
        if parent_id is not None:
            parent = assigned[parent_id]
        else:
            parent = tuple(_folder_component(name) for name in names[:-1])
        parts = (*parent, _folder_component(names[-1])) if names else ()
        if sum(len(os.fsencode(part)) + 1 for part in parts) > _MAX_FOLDER_PATH_BYTES:
            parts = (f"folder-{node_id:x}",)
        if parts and _directory_key(parts) in taken:
            base, suffix = f"{parts[-1][:60]}-{node_id:x}", 2
            parts = (*parts[:-1], base)
            while _directory_key(parts) in taken:
                parts = (*parts[:-1], f"{base}-{suffix}")
                suffix += 1
        taken.add(_directory_key(parts))
        assigned[node_id] = parts
        result.append(parts)
    return result


def item_locator(archive_name: str, node_id: int) -> str:
    return f"{archive_name}#message-{node_id:08x}"


# --- One extracted item --------------------------------------------------------


def _pst_dict_to_mapi_message(
    raw: dict[str, Any], budget: CompoundBudget, parent_codepage: int | None = None,
) -> MapiMessage:
    """Build the message that ``dead_letter_pst.extract_message`` describes, within ``budget``.

    Like a ``.msg`` file, the body comes before every part that can be left out.
    A value of another type than expected counts as missing. Raises
    ``CompoundBudgetError`` when the message itself is over the limits.
    """
    from dead_letter.core._cfb import CompoundBudgetError, MsgFormatError
    from dead_letter.core._mapi import (
        ATTACH_EMBEDDED_MESSAGE, MapiMessage, MapiRecipient, add_defects, codepage_codec, decode_codepage,
        mapi_defect, resolve_body,
    )
    from dead_letter.core._msg import MAX_MESSAGE_CLASS_CHARS

    def number(values: dict[str, Any], name: str) -> int | None:
        value = values.get(name)
        return value if type(value) is int else None

    declared, internet = number(raw, "codepage"), number(raw, "internet_codepage")
    codepage = next((
        page for page in (declared, internet, parent_codepage)
        if page not in (1200, 1201) and codepage_codec(page) is not None
    ), None)

    def text(values: dict[str, Any], name: str) -> str:
        value = values.get(name)
        if isinstance(value, bytes):
            budget.consume_bytes(len(value))
            value = decode_codepage(value, codepage)
        elif isinstance(value, str):
            budget.consume_bytes(len(value))
        else:
            return ""
        return value.replace("\x00", "")

    budget.consume_node()
    message = MapiMessage(
        message_class=text(raw, "message_class").strip()[:MAX_MESSAGE_CLASS_CHARS],
        codepage=codepage,
        internet_codepage=internet,
        submit_time=number(raw, "submit_time"),
        delivery_time=number(raw, "delivery_time"),
    )
    for name in (
        "subject", "sender_name", "sender_address_type", "sender_address", "sender_smtp_address",
        "representing_name", "representing_address_type", "representing_address", "representing_smtp_address",
        "message_id", "in_reply_to", "references", "display_to", "display_cc", "display_bcc", "transport_headers",
    ):
        setattr(message, name, text(raw, name))
    if message.subject.startswith("\x01"):
        # A mark and the length of the prefix, such as "RE: ", come first ([MS-PST] 2.5.3.1.1.1).
        message.subject = message.subject[2:]
    html = raw.get("html_body")
    if isinstance(html, bytes):
        # Undecoded: the HTML can declare its own character set.
        budget.consume_bytes(len(html))
        message.html_body = html
    else:
        message.html_body = text(raw, "html_body")
    message.text_body = text(raw, "text_body")
    rtf = raw.get("rtf_compressed")
    if isinstance(rtf, bytes):
        budget.consume_bytes(len(rtf))
        message.rtf_compressed = rtf
    resolve_body(message, budget)

    for flag, code in (
        ("embedded_limit_exceeded", "msg_embedded_limit_exceeded"),
        ("budget_exceeded", "msg_budget_exceeded"),
        ("unreadable_parts", "msg_part_unreadable"),
    ):
        if raw.get(flag):
            add_defects(message.defects, [mapi_defect(code)])

    embedded: list[dict[str, Any]] = []
    for row in raw.get("attachments") or ():
        try:
            budget.consume_node()
            if number(row, "method") != ATTACH_EMBEDDED_MESSAGE:
                message.attachments.append(
                    _mapi_attachment(row, budget, text, is_over_budget=bool(raw.get("budget_exceeded"))),
                )
            elif isinstance(inner := row.get("embedded"), dict):
                embedded.append(inner)
            else:
                add_defects(message.defects, [mapi_defect("msg_part_unreadable")])
        except CompoundBudgetError:
            add_defects(message.defects, [mapi_defect("msg_budget_exceeded")])
            break
    for inner in embedded:
        try:
            with budget.enter_depth():
                budget.consume_embedded()
                message.embedded_messages.append(_pst_dict_to_mapi_message(inner, budget, codepage))
        except CompoundBudgetError as exc:
            code = "msg_embedded_limit_exceeded" if exc.limit in ("depth", "embedded") else "msg_budget_exceeded"
            add_defects(message.defects, [mapi_defect(code)])
        except MsgFormatError:
            add_defects(message.defects, [mapi_defect("msg_part_unreadable")])

    for row in raw.get("recipients") or ():
        try:
            budget.consume_node()
            message.recipients.append(MapiRecipient(
                kind=number(row, "kind") or 0,
                name=text(row, "name"),
                address_type=text(row, "address_type"),
                address=text(row, "address"),
                smtp_address=text(row, "smtp_address"),
            ))
        except CompoundBudgetError:
            # Part of a list would pass for all of it; the headers and display names are complete.
            message.recipients.clear()
            add_defects(message.defects, [mapi_defect("msg_budget_exceeded")])
            break
    return message


def _mapi_attachment(
    row: dict[str, Any], budget: CompoundBudget, text: Callable[[dict[str, Any], str], str], *, is_over_budget: bool,
) -> MapiAttachment:
    from dead_letter.core._cfb import CompoundBudgetError
    from dead_letter.core._mapi import ATTACH_BY_VALUE, ATTACH_NONE, MapiAttachment

    def over_budget() -> bytes:
        raise CompoundBudgetError("bytes")

    method, size = row.get("method"), row.get("size")
    attachment = MapiAttachment(
        method=method if type(method) is int else ATTACH_NONE,
        filename=text(row, "long_filename") or text(row, "short_filename"),
        display_name=text(row, "display_name"),
        extension=text(row, "extension"),
        content_type=text(row, "mime_tag"),
        content_id=text(row, "content_id"),
        hidden=row.get("hidden") is True,
        size=size if type(size) is int and size > 0 else 0,
    )
    data = row.get("data")
    # Nothing but a file stored in the message has contents, whatever the reader gives.
    if attachment.method == ATTACH_BY_VALUE:
        if isinstance(data, bytes):
            try:
                budget.consume_bytes(len(data))
                attachment.data, attachment.size = data, len(data)
            except CompoundBudgetError:
                attachment.data = over_budget
        elif is_over_budget:
            attachment.data = over_budget
    return attachment


@dataclass(frozen=True, slots=True)
class PstWorkerItem:
    """One mail item as the parent process describes it to a worker."""

    node_id: int
    folder: str
    message_class: str


def convert_extracted_item(
    raw: dict[str, Any], item: PstWorkerItem, *, archive_name: str, options: ConvertOptions, bundle: bool,
    target: Path,
) -> tuple[str, dict[str, Any] | None]:
    """Render one extracted item to ``target`` and return its subject and diagnostics.

    ``target`` is a new Markdown file, or with ``bundle`` a new directory for
    ``message.md`` and ``attachments/``. A dry run writes nothing.
    """
    from dead_letter.core._cfb import CompoundBudget
    from dead_letter.core._mapi import mapi_to_parsed_email
    from dead_letter.core._pipeline import _build_rendered_markdown, _parse_options, _write_attachment_parts
    from dead_letter.core.render import serialize_markdown

    budget = CompoundBudget()
    message = _pst_dict_to_mapi_message(raw, budget)
    label = Path("message")  # Never looked up: an item is no file.
    parsed = mapi_to_parsed_email(message, source=label, budget=budget, **_parse_options(options, bundle))
    parsed.source_metadata = {"source_pst": {
        "archive": archive_name,
        "folder": item.folder,
        "message_class": message.message_class or item.message_class,
        "node_id": item.node_id,
    }}
    result, parsed, rendered, diagnostics = _build_rendered_markdown(
        label, options, include_attachment_payloads=bundle, parsed=parsed,
        _source_display_name=item_locator(archive_name, item.node_id),
    )
    if bundle and not options.dry_run:
        target.mkdir()
        files = _write_attachment_parts(parsed.attachment_parts, target / "attachments")
        if files:
            rendered.front_matter["attachment_files"] = [path.relative_to(target).as_posix() for path in files]
    data = serialize_markdown(rendered).encode("utf-8")  # Fails also in a dry run.
    if not options.dry_run:
        (target / "message.md" if bundle else target).write_bytes(data)
    return result.subject, diagnostics


# --- Public conversion ---------------------------------------------------------


def convert_pst(
    pst_path: Path | str,
    *,
    output: Path | str | None = None,
    options: ConvertOptions | None = None,
    bundle: bool = False,
    timeout_seconds: float = DEFAULT_PST_TIMEOUT_SECONDS,
    workers: int | str = 1,
    budgets: WorkerBudgets | None = None,
    max_items: int | None = None,
    batch_size: int = DEFAULT_PST_BATCH_SIZE,
    cancel_event: Event | None = None,
    on_item: Callable[[PstItemResult], None] | None = None,
) -> PstResult:
    """Convert the mail items of an Outlook ``.pst`` archive; the archive is only read.

    Notes go to ``output``, by default ``<name>.markdown`` beside the archive, in
    directories that mirror its folders. With ``bundle`` each item becomes a
    directory with ``message.md`` and ``attachments/``. Items that are not mail
    are counted in ``skipped_non_mail``.

    The archive is read only in worker processes, never in this one. Up to
    ``batch_size`` items share a worker and its ``timeout_seconds``. If it crashes
    or runs out of time or of ``budgets``, its output is discarded and each item
    gets a worker of its own, so only an item that fails alone is reported as
    failed. Listing the archive may take ten times ``timeout_seconds``, but gets
    no more of ``budgets`` than any other worker.
    ``workers`` runs that many at once (1 to 32, or ``"auto"`` for at most 4).

    ``max_items`` converts only the first mail items. ``on_item`` is called in
    this thread after each item. Setting ``cancel_event`` ends the run with the
    error ``pst_cancelled``.

    Raises ``PstError``, whose ``code`` says why, when the archive, options or
    output are refused before any worker starts, ``ValueError`` for another
    invalid argument and ``OSError`` when the file cannot be opened. An error
    after that is in the result.
    """
    from dead_letter.core.pst_isolation import PstRun

    with PstRun(
        pst_path, output=output, options=options, bundle=bundle, timeout_seconds=timeout_seconds, workers=workers,
        budgets=budgets, max_items=max_items, batch_size=batch_size, cancel_event=cancel_event,
    ) as run:
        return run.convert(on_item)
