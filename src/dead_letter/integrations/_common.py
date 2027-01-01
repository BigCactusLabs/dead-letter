"""Shared foundation of the framework adapters.

Standard library and light dead-letter modules only at import time: the
conversion pipeline is loaded by the first conversion. Everything taken from a
message (Markdown, metadata, error text) is untrusted email content.
"""

from __future__ import annotations

import codecs
import hashlib
import json
import os
import re
from collections.abc import Callable, Generator, Iterable, Mapping
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, BinaryIO, Literal, get_args

from dead_letter.core._mime_source import (
    _SYMLINK_NOFOLLOW_ERRNOS,
    CandidateChangedError,
    NotRegularFileError,
    _open_regular_file,
)
from dead_letter.core._paths import resolve_path
from dead_letter.core.mbox import _ENVELOPE, MboxLimits, MboxRecord, UnescapeMode, iter_mbox
from dead_letter.core.types import (
    DEFAULT_MAX_MESSAGE_BYTES,
    AddressEntry,
    ConversionOutput,
    ConvertOptions,
)

InputFormat = Literal["auto", "eml", "mbox"]
OnError = Literal["raise", "skip"]
SourceFormat = Literal["eml", "mbox"]

DEFAULT_SOURCE_NAME = "message.eml"
MAX_SOURCE_NAME_CHARS = 255
MAX_METADATA_LIST_CHARS = 1024
MAX_METADATA_SCALAR_CHARS = 512

_SAFETY_KEYS = (
    "dead_letter_converter",
    "dead_letter_source_format",
    "dead_letter_untrusted_content",
    "dead_letter_hidden_text_stripped",
    "dead_letter_stripped_hidden_text_count",
    "dead_letter_state",
    "dead_letter_confidence",
    "dead_letter_fallback_used",
    "dead_letter_warning_count",
    "dead_letter_warning_codes",
)
_EMAIL_KEYS = (
    "email_subject",
    "email_from",
    "email_from_address",
    "email_to",
    "email_cc",
    "email_date",
    "email_message_id",
    "email_in_reply_to",
    "email_references",
    "email_attachments",
    "email_attachment_count",
    "email_metadata_truncated",
    "email_gmail_labels",
    "email_gmail_thread_id",
)
_MBOX_KEYS = ("mbox_index", "mbox_sha256", "mbox_offset")

# Set by the adapter alone: a caller's value for one of these is always dropped,
# also when the adapter has no value of its own to put there.
ADAPTER_SAFETY_METADATA_KEYS: frozenset[str] = frozenset(_SAFETY_KEYS)
# Front matter already shows this to the model; repeating it on every chunk
# costs tokens and can exceed a splitter's chunk size.
DEFAULT_EXCLUDED_LLM_METADATA_KEYS: tuple[str, ...] = ("source", *_SAFETY_KEYS, *_EMAIL_KEYS, *_MBOX_KEYS)
DEFAULT_EXCLUDED_EMBED_METADATA_KEYS: tuple[str, ...] = DEFAULT_EXCLUDED_LLM_METADATA_KEYS

_URL_OR_NETPATH_RE = re.compile(r"^(?:[A-Za-z][A-Za-z0-9+.-]*:)?//[^/?#]*(?P<path>[^?#]*)")
_UNSAFE_NAME_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff:]")
_LINE_BREAKING_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")
_MAX_KEPT_SUFFIX_CHARS = 16
_MAX_POSTMARK_LINE_BYTES = MboxLimits().max_line_bytes
_TEXT_ENCODE_CHUNK_CHARS = 16384
# Codecs whose incremental encoder emits byte-identical output to ``str.encode``
# across arbitrary chunk boundaries with O(1) internal state.
_BOUNDED_INCREMENTAL_CODECS = frozenset({
    "ascii",
    "utf-8",
    "utf-8-sig",
    "utf-16",
    "utf-16-le",
    "utf-16-be",
    "utf-32",
    "utf-32-le",
    "utf-32-be",
    "iso8859-1",
    "cp1252",
})


class DeadLetterConversionError(ValueError):
    """One message could not be converted. ``error`` can quote email content."""

    def __init__(
        self, source: str, error_code: str | None, error: str, mbox_index: int | None = None,
    ) -> None:
        self.source = source
        self.error_code = error_code
        self.error = error
        self.mbox_index = mbox_index
        where = source if mbox_index is None else f"{source} (message {mbox_index})"
        super().__init__(f"{where}: {error}" + (f" [{error_code}]" if error_code else ""))

    def __reduce__(self) -> tuple[Any, ...]:
        # The default replays only the message, so a worker process could not return this error.
        return type(self), (self.source, self.error_code, self.error, self.mbox_index)


@dataclass(frozen=True, slots=True)
class ConversionFailure:
    """A message that was not converted. ``error`` can quote email content."""

    source: str
    error_code: str | None
    error: str
    mbox_index: int | None = None


FailureCallback = Callable[[ConversionFailure], object]


# Arguments ------------------------------------------------------------------


def resolve_options(*, options: ConvertOptions | None = None, preset: str | None = None) -> ConvertOptions:
    """Detached conversion options from either ``options`` or a named ``preset``."""
    if options is not None and preset is not None:
        raise ValueError(
            "Pass either options or preset, not both; use ConvertOptions.from_preset(preset, ...) "
            "to combine a preset with overrides."
        )
    if options is not None and not isinstance(options, ConvertOptions):
        raise TypeError("options must be a ConvertOptions instance")
    if preset is not None:
        return ConvertOptions.from_preset(preset)
    return replace(options or ConvertOptions())


def validate_max_bytes(max_bytes: Any) -> int:
    if type(max_bytes) is not int or max_bytes < 1:
        raise ValueError("max_bytes must be a positive integer")
    return max_bytes


def validate_choice(name: str, value: Any, allowed: tuple[str, ...]) -> Any:
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(f"{name} must be one of {', '.join(map(repr, allowed))}, not {value!r}")
    return value


def validate_callback(callback: Any) -> Any:
    if callback is not None and not callable(callback):
        raise TypeError("on_error_callback must be callable")
    return callback


@dataclass(frozen=True, slots=True)
class LoadSettings:
    """Validated settings of a path-based adapter; ``options`` must already be detached."""

    options: ConvertOptions
    max_bytes: int = DEFAULT_MAX_MESSAGE_BYTES
    mbox_limits: MboxLimits | None = None
    mbox_unescape: UnescapeMode = "preserve"
    input_format: InputFormat = "auto"
    include_full_path: bool = False

    def __post_init__(self) -> None:
        validate_max_bytes(self.max_bytes)
        if self.mbox_limits is not None and not isinstance(self.mbox_limits, MboxLimits):
            raise TypeError("mbox_limits must be an MboxLimits instance")
        validate_choice("mbox_unescape", self.mbox_unescape, get_args(UnescapeMode))
        validate_choice("input_format", self.input_format, get_args(InputFormat))


@dataclass(frozen=True, slots=True)
class FailurePolicy:
    """Record a failed message, then raise it or let the caller go on to the next one."""

    failures: list[ConversionFailure]
    on_error: OnError = "raise"
    callback: FailureCallback | None = None

    def report(self, failure: ConversionFailure) -> None:
        self.failures.append(failure)
        if self.callback is not None:
            self.callback(failure)
        if self.on_error == "raise":
            raise DeadLetterConversionError(
                failure.source, failure.error_code, failure.error, failure.mbox_index,
            ) from None


# Names ----------------------------------------------------------------------


def utf8_safe(text: str) -> str:
    """``text`` with "?" for each lone surrogate, so a vector store can always encode it."""
    return text.encode("utf-8", "replace").decode("utf-8")


def extract_url_path(text: str) -> str | None:
    """Return the path portion of a URL or network-path reference, or ``None``.

    Handles leading whitespace, scheme-relative references (``//host/path``),
    and malformed authorities (such as ``https://[bad/m.eml``) without raising
    or retaining host, credentials, query strings, or fragments.
    """
    match = _URL_OR_NETPATH_RE.match(text.strip())
    return None if match is None else match["path"]


def derive_source_name(label: str | os.PathLike[str] | None) -> str:
    """A display name ``convert_bytes`` always accepts, from any path, URL or subject line.

    Only the last path component is kept. For a URL or network-path reference
    that excludes its host, credentials, query, and fragment.
    """
    if not label:
        return DEFAULT_SOURCE_NAME
    text = os.fspath(label) if isinstance(label, os.PathLike) else label
    if not isinstance(text, str) or not text:
        return DEFAULT_SOURCE_NAME
    # Imported here because it loads the HTML parser.
    from dead_letter.core._unicode_hidden import clean_header_value

    url_path = extract_url_path(text)
    location = text if url_path is None else url_path
    name = _UNSAFE_NAME_CHARS_RE.sub("_", re.split(r"[/\\]", location)[-1])
    # Conversion cleans the name again, so what is left here must not change then.
    # Cutting can split a sequence that was visible as a whole: clean once more after it.
    name = clean_header_value("subject", name).strip()
    if len(name) > MAX_SOURCE_NAME_CHARS:
        stem, dot, suffix = name.rpartition(".")
        suffix = dot + suffix if stem and len(suffix) < _MAX_KEPT_SUFFIX_CHARS else ""
        name = name[: MAX_SOURCE_NAME_CHARS - len(suffix)] + suffix
        name = clean_header_value("subject", name).strip()
    return DEFAULT_SOURCE_NAME if name in {"", ".", ".."} else name


# Metadata -------------------------------------------------------------------


class _MetadataText:
    """Bounded text values; remembers whether anything was left out."""

    def __init__(self) -> None:
        self.truncated = False

    def scalar(self, value: str | None) -> str:
        """One line of text: a header cannot start a line that looks like another key."""
        text = _LINE_BREAKING_CHARS_RE.sub(" ", utf8_safe(value or "")).strip()
        if len(text) > MAX_METADATA_SCALAR_CHARS:
            self.truncated = True
            text = text[:MAX_METADATA_SCALAR_CHARS]
        return text

    def array(self, items: Iterable[str]) -> str:
        """A JSON array of the items that fit, or "" for none.

        Never a comma-joined list: a display name or file name can hold a comma
        and would then forge an entry.
        """
        kept: list[str] = []
        size = 2  # The brackets.
        for item in items:
            # Escape Unicode line separators so serialized arrays never split a
            # line-based metadata renderer while remaining lossless JSON.
            encoded = (
                json.dumps(utf8_safe(item), ensure_ascii=False)
                .replace("\u2028", "\\u2028")
                .replace("\u2029", "\\u2029")
                .replace("\u0085", "\\u0085")
            )
            cost = len(encoded) + bool(kept)
            if size + cost > MAX_METADATA_LIST_CHARS:
                self.truncated = True
                continue
            kept.append(encoded)
            size += cost
        return f"[{','.join(kept)}]" if kept else ""


def _format_address(entry: AddressEntry) -> str:
    name, address = entry["name"], entry["address"]
    return f"{name} <{address}>" if name and address else address or name


def _safety_metadata(output: ConversionOutput, source_format: SourceFormat, text: _MetadataText) -> dict[str, Any]:
    diagnostics = output.diagnostics or {}
    warnings = output.warnings
    hidden = diagnostics.get("stripped_hidden_text") or {}
    safety: dict[str, Any] = {
        "dead_letter_converter": "dead-letter",
        "dead_letter_source_format": source_format,
        "dead_letter_untrusted_content": True,
        "dead_letter_hidden_text_stripped": bool(output.hidden_text_stripped),
        "dead_letter_stripped_hidden_text_count": int(hidden.get("count") or 0),
        "dead_letter_warning_count": len(warnings),
    }
    optional = {
        "dead_letter_state": diagnostics.get("state"),
        "dead_letter_confidence": diagnostics.get("confidence"),
        "dead_letter_fallback_used": diagnostics.get("fallback_used"),
        "dead_letter_warning_codes": text.array(sorted({w["code"] for w in warnings if w.get("code")})),
    }
    safety.update({key: str(value) for key, value in optional.items() if value})
    return safety


def build_document_metadata(
    output: ConversionOutput,
    *,
    source: str,
    source_format: SourceFormat,
    record: MboxRecord | None = None,
    extra_metadata: Mapping[Any, Any] | None = None,
) -> dict[str, Any]:
    """Metadata of a converted message, with flat scalar adapter-generated keys.

    Every adapter-generated value is a ``str``, ``int`` or ``bool``; a key
    without a value is left out. ``extra_metadata`` wins over the source, email
    and MBOX keys, except for its ``None`` values, which are skipped. It never
    sets one of ``ADAPTER_SAFETY_METADATA_KEYS``. Its other values pass through
    unchanged.
    """
    text = _MetadataText()
    email = output.metadata
    sender: AddressEntry = email["from"][0] if email["from"] else {"name": "", "address": ""}
    fields = {
        "email_subject": text.scalar(email["subject"]),
        "email_from": text.scalar(_format_address(sender)),
        "email_from_address": text.scalar(sender["address"]),
        "email_to": text.array(map(_format_address, email["to"])),
        "email_cc": text.array(map(_format_address, email["cc"])),
        "email_date": text.scalar(email["date"]),
        "email_message_id": text.scalar(email["message_id"]),
        "email_in_reply_to": text.array(email["in_reply_to"]),
        "email_references": text.array(email["references"]),
        "email_attachments": text.array(output.attachments),
    }
    if source_format == "mbox":
        # Takeout writes these before the message's own headers. In a standalone
        # message only the sender can have written them.
        fields["email_gmail_labels"] = text.scalar(email["gmail_labels"])
        fields["email_gmail_thread_id"] = text.scalar(email["gmail_thread_id"])
    safety = _safety_metadata(output, source_format, text)

    metadata: dict[str, Any] = {"source": utf8_safe(source)}
    metadata.update({key: value for key, value in fields.items() if value})
    metadata["email_attachment_count"] = len(output.attachments)
    if text.truncated or any(warning.get("code") == "metadata_truncated" for warning in output.warnings):
        metadata["email_metadata_truncated"] = True
    if record is not None:
        # The offset of the first byte that mbox_sha256 covers, after the postmark.
        metadata.update(mbox_index=record.index, mbox_sha256=record.sha256, mbox_offset=record.message_offset)
    metadata.update({
        key: value for key, value in (extra_metadata or {}).items()
        if value is not None and key not in ADAPTER_SAFETY_METADATA_KEYS
    })
    metadata.update(safety)
    return metadata


# Conversion -----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ConvertedMessage:
    """A successful conversion with what an adapter needs to build its document."""

    output: ConversionOutput
    markdown: str
    source: str
    source_format: SourceFormat
    doc_id: str
    record: MboxRecord | None = None

    def metadata(self, extra_metadata: Mapping[Any, Any] | None = None) -> dict[str, Any]:
        return build_document_metadata(
            self.output, source=self.source, source_format=self.source_format,
            record=self.record, extra_metadata=extra_metadata,
        )


def has_mbox_postmark(raw: bytes) -> bool:
    """Whether ``raw`` begins with an MBOX ``From `` postmark within core's line limit."""
    if not raw.startswith(b"From "):
        return False
    head = raw[: _MAX_POSTMARK_LINE_BYTES + 1]
    line, newline, _rest = head.partition(b"\n")
    candidate = line + newline
    if len(candidate) > _MAX_POSTMARK_LINE_BYTES:
        return False
    return bool(_ENVELOPE.fullmatch(candidate))


def _mbox_postmark_output(options: ConvertOptions) -> ConversionOutput:
    from dead_letter.core._pipeline import _failed_output

    return _failed_output(
        options,
        "mbox_not_supported",
        "Input starts with an MBOX postmark; load MBOX archives with DeadLetterLoader or DeadLetterReader",
    )


def encode_bounded_text(
    text: str, *, encoding: str, max_bytes: int, options: ConvertOptions,
) -> bytes | ConversionOutput:
    """Encode ``text`` up to ``max_bytes`` with canonical byte output and bounded memory.

    Stateless / fixed-width allowlisted codecs stream incrementally in bounded
    chunks. Stateful codecs (such as ``utf-7``) and buffering codecs (such as
    ``idna``) reject inputs longer than ``max_bytes`` characters up front and
    otherwise encode whole so chunk boundaries never alter the canonical bytes.
    """
    from dead_letter.core._pipeline import _too_large_output

    codec_name = codecs.lookup(encoding).name
    if codec_name not in _BOUNDED_INCREMENTAL_CODECS:
        if len(text) > max_bytes:
            return _too_large_output(options, max_bytes)
        raw = text.encode(codec_name)
        return _too_large_output(options, max_bytes) if len(raw) > max_bytes else raw

    encoder = codecs.getincrementalencoder(codec_name)()
    buffer = bytearray()
    chunk_chars = min(_TEXT_ENCODE_CHUNK_CHARS, max_bytes + 1)
    for start in range(0, len(text), chunk_chars):
        encoded = encoder.encode(text[start : start + chunk_chars], final=False)
        if len(buffer) + len(encoded) > max_bytes:
            return _too_large_output(options, max_bytes)
        buffer += encoded
    tail = encoder.encode("", final=True)
    if len(buffer) + len(tail) > max_bytes:
        return _too_large_output(options, max_bytes)
    buffer += tail
    return bytes(buffer)


def convert_message_bytes(
    raw: bytes,
    *,
    source_name: str,
    options: ConvertOptions,
    max_bytes: int,
    reject_mbox_postmark: bool = False,
) -> tuple[ConversionOutput, str | None]:
    """Convert one message; also return the SHA-256 of its bytes when it was converted."""
    if reject_mbox_postmark and has_mbox_postmark(raw):
        return _mbox_postmark_output(options), None
    from dead_letter.core._pipeline import convert_bytes

    output = convert_bytes(raw, source_name=source_name, options=options, max_bytes=max_bytes)
    return output, hashlib.sha256(raw).hexdigest() if output.success else None


def convert_message_stream(
    stream: BinaryIO,
    *,
    source_name: str,
    options: ConvertOptions,
    max_bytes: int,
    reject_mbox_postmark: bool = False,
) -> tuple[ConversionOutput, str | None]:
    """``convert_stream`` that also returns the SHA-256 of the bytes it converted.

    Never reads more than ``max_bytes + 1`` bytes, and never closes the stream.
    """
    from dead_letter.core._pipeline import _read_bounded_stream

    raw = _read_bounded_stream(stream, options, max_bytes)
    if isinstance(raw, ConversionOutput):
        return raw, None
    return convert_message_bytes(
        raw,
        source_name=source_name,
        options=options,
        max_bytes=max_bytes,
        reject_mbox_postmark=reject_mbox_postmark,
    )


def finish_message(
    converted: tuple[ConversionOutput, str | None],
    *,
    source: str,
    policy: FailurePolicy,
    record: MboxRecord | None = None,
) -> ConvertedMessage | None:
    """The converted message, or None after reporting its failure to ``policy``."""
    output, digest = converted
    if not output.success or output.markdown is None:
        policy.report(ConversionFailure(
            source, output.error_code, output.error or "conversion failed",
            None if record is None else record.index,
        ))
        return None
    # From the stored bytes: a sender chooses the Message-ID and could replace another document.
    if record is None:
        return ConvertedMessage(output, output.markdown, source, "eml", f"eml:{digest}")
    return ConvertedMessage(
        output, output.markdown, source, "mbox", f"mbox:{record.sha256}:{record.index}", record,
    )


def read_failure(source: str, exc: OSError, *, listed: bool = False) -> ConversionFailure:
    """The failure for a file that could not be opened, without its full path.

    With ``listed``, a file that is no longer the one found by the directory
    listing is reported as ``source_changed``.
    """
    if listed and (
        isinstance(exc, (CandidateChangedError, FileNotFoundError, NotRegularFileError))
        or exc.errno in _SYMLINK_NOFOLLOW_ERRNOS
    ):
        return ConversionFailure(source, "source_changed", "source file changed after the directory was listed")
    reason = "not a regular file" if isinstance(exc, NotRegularFileError) else exc.strerror or type(exc).__name__
    return ConversionFailure(source, "stream_read_error", f"source file could not be read: {reason}")


def detect_format(name: str, input_format: InputFormat) -> SourceFormat:
    """The format of one file, from ``input_format`` or else its extension."""
    if input_format != "auto":
        return input_format
    suffix = Path(name).suffix.lower()
    if suffix == ".eml":
        return "eml"
    if suffix == ".mbox":
        return "mbox"
    raise ValueError(
        f"Cannot tell the format of {name!r} from its extension; pass input_format='eml' or "
        "input_format='mbox' (for example for a Thunderbird mailbox file)"
    )


def iter_path(
    path: str | Path, settings: LoadSettings, policy: FailurePolicy,
) -> Generator[ConvertedMessage, None, None]:
    """Convert a message file, a directory tree of them, or a mailbox, one message at a time.

    A missing ``path`` and an unknown format raise whatever the policy: only a
    failure of one message is given to it. Close the generator when stopping
    early to remove the private staging of a mailbox at once.
    """
    given = Path(path).expanduser()
    source = resolve_path(given)
    if not source.exists():
        raise FileNotFoundError(str(source))
    name = given.name or source.name
    other_format = settings.input_format == "auto" and source.suffix.lower() in {".emlx", ".msg"}
    detect_name = source.name if other_format else name
    if source.is_dir() and settings.input_format != "mbox":
        messages = _iter_directory(source, settings, policy)
    elif detect_format(detect_name, settings.input_format) == "mbox":
        messages = _iter_mailbox(source, name, settings, policy)
    else:
        messages = _iter_file(source, name, settings, policy)
    with closing(messages):
        yield from messages


def _iter_file(
    source: Path, name: str, settings: LoadSettings, policy: FailurePolicy,
) -> Generator[ConvertedMessage, None, None]:
    label = str(source) if settings.include_full_path else name
    try:
        # Nonblocking, and a regular file only: a FIFO must not hang the caller.
        with _open_regular_file(source) as (stream, _opened):
            converted = convert_message_stream(
                stream,
                source_name=derive_source_name(name),
                options=settings.options,
                max_bytes=settings.max_bytes,
                reject_mbox_postmark=settings.input_format == "auto",
            )
    except OSError as exc:
        policy.report(read_failure(label, exc))
        return
    message = finish_message(converted, source=label, policy=policy)
    if message is not None:
        yield message


def _iter_directory(
    source_dir: Path, settings: LoadSettings, policy: FailurePolicy,
) -> Generator[ConvertedMessage, None, None]:
    from dead_letter.core._pipeline import _open_admitted_eml, _snapshot_eml_files

    for listed, admitted, identity in _snapshot_eml_files(source_dir):
        label = str(admitted) if settings.include_full_path else listed.relative_to(source_dir).as_posix()
        if admitted.suffix.lower() != ".eml":
            policy.report(ConversionFailure(
                label, "unsupported_source_suffix", "source path resolves to a non-.eml file",
            ))
            continue
        try:
            with _open_admitted_eml(source_dir, listed, admitted, identity) as stream:
                converted = convert_message_stream(
                    stream,
                    source_name=derive_source_name(listed.name),
                    options=settings.options,
                    max_bytes=settings.max_bytes,
                    reject_mbox_postmark=settings.input_format == "auto",
                )
        except OSError as exc:
            policy.report(read_failure(label, exc, listed=True))
            continue
        message = finish_message(converted, source=label, policy=policy)
        if message is not None:
            yield message


def _iter_mailbox(
    source: Path, name: str, settings: LoadSettings, policy: FailurePolicy,
) -> Generator[ConvertedMessage, None, None]:
    """Archive-level errors (``MboxFormatError``, ``MboxCancelled``) always propagate."""
    label = str(source) if settings.include_full_path else name
    archive = derive_source_name(name)[:MAX_SOURCE_NAME_CHARS // 2]
    with closing(iter_mbox(source, limits=settings.mbox_limits, unescape=settings.mbox_unescape)) as records:
        for record in records:
            if record.path is None:
                policy.report(ConversionFailure(
                    label, record.error_code, "Stored message is empty or exceeds configured resource limits",
                    record.index,
                ))
                continue
            with _open_regular_file(record.path) as (stream, _opened):
                converted = convert_message_stream(
                    # The locator convert_mbox writes to front matter.
                    stream, source_name=derive_source_name(f"{archive}#message-{record.index:08d}"),
                    options=settings.options, max_bytes=settings.max_bytes,
                )
            message = finish_message(converted, source=label, policy=policy, record=record)
            if message is not None:
                yield message
