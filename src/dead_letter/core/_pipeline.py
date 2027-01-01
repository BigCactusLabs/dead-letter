"""Public conversion API orchestration for dead-letter core."""

from __future__ import annotations

import errno
import hashlib
import os
import re
import sys
import shutil
import stat
import unicodedata
from collections import Counter, deque
from collections.abc import Callable, Collection, Container, Generator, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from html import unescape
from pathlib import Path, PurePath, PureWindowsPath
from typing import TYPE_CHECKING, Any, BinaryIO, Literal, cast
from urllib.parse import unquote

from dead_letter.core._cfb import MsgFormatError, is_msg_path, read_compound_file
from dead_letter.core._emlx import EmlxFormatError, is_emlx_path, is_partial_emlx_path, unwrap_emlx
from dead_letter.core._flowed import FlowedText, keep_literal_quotes, mark_literal_quotes
from dead_letter.core._hidden_stats import HiddenTextStats
from dead_letter.core._html_parser import drop_foreign_raw_text, parse_html
from dead_letter.core._mime_security import is_inline_pgp_message, resolved_amp, resolved_scopes
from dead_letter.core._paths import resolve_path
from dead_letter.core.attachments import (
    MAX_EMBEDDED_INLINE_IMAGE_BYTES,
    MAX_EMBEDDED_INLINE_IMAGE_OCCURRENCES,
    MAX_EMBEDDED_INLINE_IMAGE_REPEATS,
    has_reserved_device_stem,
)
from dead_letter.core.attribution import annotate_quoted_zones
from dead_letter.core.calendar import (
    MAX_CALENDAR_AGGREGATE_TEXT_CHARS,
    MAX_CALENDAR_DESCRIPTION_CHARS,
    MAX_CALENDAR_PARSE_BYTES,
    CalendarExtraction,
    extract_calendar_events,
)
from dead_letter.core.code_fences import CodeFenceVault, may_contain_fence
from dead_letter.core.forwarding import split_forward_marker
from dead_letter.core._unicode_hidden import (
    clean_header_value,
    clean_headers,
    clean_html,
    clean_identifier,
    clean_reference,
    clean_text,
    has_invisible_candidates,
    isolate_annotation_groups,
)
from dead_letter.core.mime import (
    CandidateChangedError,
    _UNADDRESSABLE_RE,
    _comparable_text,
    _join_other_texts,
    _plain_text_as_html,
    NotRegularFileError,
    _open_regular_file,
    is_appledouble_sidecar,
    parse_eml_bytes,
)
from dead_letter.core.render import (
    ReportBudget,
    attached_message_header,
    render_calendar_sections,
    render_markdown,
    render_report_section,
    serialize_markdown,
)
from dead_letter.core.slugs import slugify_subject
from dead_letter.core.text_conversation import parse_email_replies
from dead_letter.core.threads import build_zones
from dead_letter.core.types import (
    DEFAULT_MAX_MESSAGE_BYTES,
    MAX_METADATA_ADDRESSES,
    MAX_METADATA_MESSAGE_IDS,
    AddressEntry,
    AttachmentPart,
    AttachmentRef,
    BodyCandidate,
    BundleResult,
    ConversationZone,
    ConversionOutput,
    ConvertOptions,
    ConvertResult,
    EmailMetadata,
    OmissionNotice,
    OutlineLeaf,
    ParsedEmail,
    PartDefect,
    RenderedMarkdown,
    ReportPart,
    SecurityPart,
    SequentialBodySegment,
    SequentialFallbackCandidate,
    SequentialFallbackPart,
    StrippedImage,
    ThreadedContent,
    ThreadMode,
    Zone,
    ZoneKind,
    _empty_metadata,
    clone_metadata_value,
)
from dead_letter.core.zone_cleanup import cleanup_zones

if TYPE_CHECKING:
    from selectolax.lexbor import LexborHTMLParser

    from dead_letter.core.attachment_extract import AttachmentExtractor
    from dead_letter.core.conversation import ConversationResult
    from dead_letter.core.html import HtmlConversionResult


# HTML helpers, loaded on first use: a plain-text message needs none of them, and
# an MBOX worker starts a new interpreter per message. The names stay module
# attributes with the signatures of their targets, because the pipeline, tests and
# benchmarks/profile_stages.py look them up, compare and replace them here.


def sanitize_html(html: str) -> str:
    from dead_letter.core import sanitize

    return sanitize.sanitize_html(html)


def may_contain_hidden_html(html: str) -> bool:
    from dead_letter.core import hidden_text

    return hidden_text.may_contain_hidden_html(html)


def strip_hidden_html(html: str, stats: HiddenTextStats) -> str:
    from dead_letter.core import hidden_text

    return hidden_text.strip_hidden_html(html, stats)


def cid_url_target(url: str) -> str | None:
    from dead_letter.core import image_filter

    return image_filter.cid_url_target(url)


def filter_images_with_remaining_cids(
    html: str,
    *,
    strip_signature_images: bool,
    strip_tracking_pixels: bool,
    hidden_text_stats: HiddenTextStats | None = None,
    preserve_cid_images: bool = False,
) -> tuple[str, list[StrippedImage], set[str]]:
    from dead_letter.core import image_filter

    return image_filter.filter_images_with_remaining_cids(
        html,
        strip_signature_images=strip_signature_images,
        strip_tracking_pixels=strip_tracking_pixels,
        hidden_text_stats=hidden_text_stats,
        preserve_cid_images=preserve_cid_images,
    )


def segment_html_conversation(
    html: str, *, client_hint: str | None = None, already_sanitized: bool = False
) -> ConversationResult:
    from dead_letter.core import html_conversation

    return html_conversation.segment_html_conversation(
        html, client_hint=client_hint, already_sanitized=already_sanitized
    )


def html_to_markdown(
    html: str,
    *,
    include_raw_html: bool = False,
    already_sanitized: bool = False,
    detect_quotes: bool = True,
) -> HtmlConversionResult:
    from dead_letter.core import html as html_module

    return html_module.html_to_markdown(
        html,
        include_raw_html=include_raw_html,
        already_sanitized=already_sanitized,
        detect_quotes=detect_quotes,
    )


def html_has_italic_nodes(html: str, *, already_sanitized: bool = False) -> bool:
    from dead_letter.core import html as html_module

    return html_module.html_has_italic_nodes(html, already_sanitized=already_sanitized)


def unwrap_italic_tags(html: str, *, already_sanitized: bool = False) -> str:
    from dead_letter.core import html as html_module

    return html_module.unwrap_italic_tags(html, already_sanitized=already_sanitized)


def pre_only_text(html: str) -> str | None:
    from dead_letter.core import html as html_module

    return html_module.pre_only_text(html)


def _serialize_tree(tree: LexborHTMLParser, html: str) -> str:
    from dead_letter.core import html_to_markdown_adapter

    return html_to_markdown_adapter._serialize_tree(tree, html)


_MAX_COLLISION_INDEX = 10_000
_MAX_OUTPUT_SLUG_LENGTH = 100
# Lowercase wording that says a file comes with this message. Shorter forms such
# as "siehe Anhang", "zie bijlage", "ver anexo" or "见附件" also name an
# appendix or occur inside other words, so they are left out.
_MISSING_ATTACHMENT_REFERENCE_PHRASES = (
    "please find attached",
    "see attached",
    "attached is",
    "attached are",
    # German
    "im anhang finden sie",
    "im anhang findest du",
    "anbei finden sie",
    "anbei erhalten sie",
    "siehe angehängte",
    # French
    "veuillez trouver ci-joint",
    "vous trouverez ci-joint",
    "voir ci-joint",
    "voir la pièce jointe",
    # Spanish
    "adjunto encontrará",
    "encontrará adjunto",
    "adjunto le envío",
    "adjunto te envío",
    "ver el archivo adjunto",
    # Dutch
    "in de bijlage vindt u",
    "in de bijlage vind je",
    "bijgevoegd vindt u",
    "bijgaand vindt u",
    "zie de bijlage",
    # Italian
    "in allegato trova",
    "in allegato trovi",
    "trova in allegato",
    "in allegato invio",
    "vedi allegato",
    # Japanese
    "添付ファイルをご確認",
    "添付ファイルをご覧",
    "添付ファイルをご参照",
    "添付いたしました",
    # Simplified Chinese
    "请见附件",
    "详见附件",
    "请查收附件",
    "请查看附件",
    "附件请查收",
    # Russian
    "во вложении",
    "см. вложение",
    "смотрите вложение",
    "прикрепляю файл",
)


class HtmlMarkdownFailure(RuntimeError):
    """Structured HTML-to-Markdown conversion failure."""

    def __init__(
        self,
        message: str,
        *,
        plain_text_fallback_available: bool,
        html_repair_available: bool,
    ) -> None:
        super().__init__(message)
        self.plain_text_fallback_available = plain_text_fallback_available
        self.html_repair_available = html_repair_available


# The message files the Python and CLI conversions read.
_SOURCE_FILE_SUFFIXES = (".eml", ".emlx", ".msg")
# MCP, the framework integrations and watch mode read nothing else.
_EML_ONLY_SUFFIXES = (".eml",)
_ALLOWED_SOURCE_SUFFIXES: ContextVar[tuple[str, ...]] = ContextVar(
    "_ALLOWED_SOURCE_SUFFIXES", default=_SOURCE_FILE_SUFFIXES,
)
_STRICT_OPEN_SUFFIXES: ContextVar[tuple[str, ...] | None] = ContextVar(
    "_STRICT_OPEN_SUFFIXES", default=None,
)


class _UnsupportedSuffixError(ValueError):
    """Raised when a resolved source file does not have an allowed extension."""

    def __init__(self, source: Path, allowed_suffixes: tuple[str, ...]) -> None:
        *others, last = allowed_suffixes
        names = f"{', '.join(others)} or {last}" if others else last
        super().__init__(f"Expected a {names} file: {source}")


@contextmanager
def _restrict_source_suffixes(suffixes: tuple[str, ...]) -> Generator[None, None, None]:
    """Restrict core single-file source validation and open checks to ``suffixes``."""
    token = _ALLOWED_SOURCE_SUFFIXES.set(suffixes)
    strict_token = _STRICT_OPEN_SUFFIXES.set(suffixes)
    try:
        yield
    finally:
        _STRICT_OPEN_SUFFIXES.reset(strict_token)
        _ALLOWED_SOURCE_SUFFIXES.reset(token)


def _verify_strict_open(source: Path, opened: os.stat_result, strict_suffixes: tuple[str, ...]) -> None:
    """Confirm an opened descriptor still matches a resolved path with an allowed suffix."""
    try:
        resolved_after = resolve_path(source)
    except (OSError, RuntimeError) as exc:
        raise _UnsupportedSuffixError(source, strict_suffixes) from exc
    _require_suffix(resolved_after, strict_suffixes)
    if opened.st_ino != 0:
        try:
            current = os.stat(resolved_after)
        except OSError as exc:
            raise _UnsupportedSuffixError(source, strict_suffixes) from exc
        if not os.path.samestat(current, opened):
            raise _UnsupportedSuffixError(source, strict_suffixes)


def _require_suffix(source: Path, allowed_suffixes: tuple[str, ...]) -> None:
    if source.suffix.lower() not in allowed_suffixes:
        raise _UnsupportedSuffixError(source, allowed_suffixes)


def _validate_source(path: str | Path, *, allowed_suffixes: tuple[str, ...] | None = None) -> Path:
    source = resolve_path(Path(path).expanduser())
    if not source.exists():
        raise FileNotFoundError(str(source))
    effective_suffixes = _ALLOWED_SOURCE_SUFFIXES.get() if allowed_suffixes is None else allowed_suffixes
    _require_suffix(source, effective_suffixes)
    return source


def _source_hint(path: str | Path) -> Path:
    try:
        return resolve_path(Path(path).expanduser())
    except OSError:
        return Path(path).expanduser()


def _slug_for_output(subject: str, source: Path) -> str:
    # Prefer normalized subject; fall back to source stem when its slug is empty.
    slug = slugify_subject(subject, fallback="") or slugify_subject(source.stem, fallback="")
    return _device_safe_name(slug[:_MAX_OUTPUT_SLUG_LENGTH].rstrip("-") or "email")


def _device_safe_name(name: str) -> str:
    """``name``, with the prefix attachments get when Windows would read it as a device."""
    return f"_{name}" if has_reserved_device_stem(name) else name


def _resolve_output_target(source: Path, subject: str, output: str | Path | None) -> Path:
    slug = _slug_for_output(subject, source)

    if output is None:
        return source.parent / f"{slug}.md"

    output_path = Path(output).expanduser()
    # A directory may itself end in .md. Keep an explicit trailing separator
    # before Path normalizes it away, including for directories not yet created.
    directory_intent = str(output).endswith(("/", os.sep)) or output_path.is_dir()
    if output_path.suffix.lower() == ".md" and not directory_intent:
        return output_path
    return output_path / f"{slug}.md"


def _collision_safe_target(target: Path) -> Path:
    candidate = target
    stem = target.stem
    suffix = target.suffix
    index = 2

    while candidate.exists():
        if index > _MAX_COLLISION_INDEX:
            raise RuntimeError(f"collision-safe output naming exhausted for {target}")
        candidate = target.with_name(f"{stem}-{index}{suffix}")
        index += 1

    return candidate


_CREATE_FLAGS = (
    os.O_WRONLY | os.O_CREAT | os.O_EXCL
    | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)
)


def _create_at(name: str, dir_fd: int, *, reserved: Collection[str] = ()) -> tuple[int, str]:
    """Create ``name``, or its first free ``-N`` variant, in the open directory ``dir_fd``.

    ``reserved`` holds case-folded names that are never used, even when they are free.
    """
    path = PurePath(name)
    candidate = name
    index = 2

    while True:
        if candidate.casefold() not in reserved:
            try:
                return os.open(candidate, _CREATE_FLAGS, 0o666, dir_fd=dir_fd), candidate
            except FileExistsError:
                pass
        if index > _MAX_COLLISION_INDEX:
            raise RuntimeError(f"collision-safe output naming exhausted for {name}")
        candidate = f"{path.stem}-{index}{path.suffix}"
        index += 1


def _open_collision_safe_output(target: Path, *, dir_fd: int | None = None, reserved: Collection[str] = ()):
    """Create ``target`` or a free variant; with ``dir_fd``, in that directory instead of by path.

    ``reserved`` is as for ``_create_at``.
    """
    if dir_fd is not None:
        descriptor, name = _create_at(target.name, dir_fd, reserved=reserved)
        return os.fdopen(descriptor, "w", encoding="utf-8", newline="\n"), target.with_name(name)
    target.parent.mkdir(parents=True, exist_ok=True)
    candidate = target
    stem = target.stem
    suffix = target.suffix
    index = 2

    while True:
        if candidate.name.casefold() not in reserved:
            try:
                return candidate.open("x", encoding="utf-8", newline="\n"), candidate
            except FileExistsError:
                pass
        if index > _MAX_COLLISION_INDEX:
            raise RuntimeError(f"collision-safe output naming exhausted for {target}")
        candidate = target.with_name(f"{stem}-{index}{suffix}")
        index += 1


def _planned_collision_safe_bundle_dir(target: Path) -> Path:
    candidate = target
    index = 2

    while candidate.exists():
        if index > _MAX_COLLISION_INDEX:
            raise RuntimeError(f"collision-safe output naming exhausted for {target}")
        candidate = target.with_name(f"{target.name}-{index}")
        index += 1

    return candidate


def _collision_safe_bundle_dir(target: Path) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    candidate = target
    index = 2

    while True:
        try:
            candidate.mkdir(parents=False, exist_ok=False)
            return candidate
        except FileExistsError:
            if index > _MAX_COLLISION_INDEX:
                raise RuntimeError(f"collision-safe output naming exhausted for {target}") from None
            candidate = target.with_name(f"{target.name}-{index}")
            index += 1


def _open_bundle_dir_at(target: Path, root_fd: int) -> tuple[Path, int]:
    """Create ``target`` or a free variant in the open bundle root; return its path and descriptor."""
    candidate = target
    index = 2

    while True:
        try:
            os.mkdir(candidate.name, dir_fd=root_fd)
            break
        except FileExistsError:
            if index > _MAX_COLLISION_INDEX:
                raise RuntimeError(f"collision-safe output naming exhausted for {target}") from None
            candidate = target.with_name(f"{target.name}-{index}")
            index += 1
    try:
        return candidate, _open_dir_at(candidate.name, root_fd)
    except OSError:
        os.rmdir(candidate.name, dir_fd=root_fd)
        raise


def _open_dir_at(name: str, dir_fd: int) -> int:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    return os.open(name, flags, dir_fd=dir_fd)


def _remove_bundle_dir_at(bundle_dir: Path, bundle_fd: int, root_fd: int) -> None:
    """Remove a partial bundle, unless its name now belongs to something else."""
    try:
        current = os.stat(bundle_dir.name, dir_fd=root_fd, follow_symlinks=False)
        if os.path.samestat(current, os.fstat(bundle_fd)):
            shutil.rmtree(bundle_dir.name, ignore_errors=True, dir_fd=root_fd)
    except OSError:
        pass


# A CID capture stops at whitespace and parentheses, so one match covers one
# link destination: unrelated literal "(cid:" text cannot swallow a later
# reference. The converter escapes parentheses and angle-wraps whitespace in
# destinations, so a real image target never contains them. URL schemes are
# case-insensitive (RFC 3986), so "CID:" is matched too, but only in ASCII:
# re.IGNORECASE would also take a dotless "\u0131" for an "i".
_CID_SCHEME = "[Cc][Ii][Dd]"
_CID_TITLE = r'(?:[ ]"(?:\\.|[^"\\])*+")?'
_CID_TARGET_RE = re.compile(rf"\({_CID_SCHEME}:(?P<cid>[^()\s]*)(?P<title>{_CID_TITLE})\)")
_CID_REFERENCE_RE = re.compile(
    rf"(?P<image>!\[(?:\\.|[^\]\\])*+\]\({_CID_SCHEME}:(?P<image_cid>[^()\s]*){_CID_TITLE}\)\s*)"
    rf"|\({_CID_SCHEME}:(?P<cid>[^()\s]*)(?P<title>{_CID_TITLE})\)"
)
# The places where a _CID_REFERENCE_RE match can start, and the "]" that
# decides whether an image match does.
_CID_REFERENCE_START_RE = re.compile(rf"!\[|(?<!\\)(?:\\\\)*+\]|\({_CID_SCHEME}:")
_CID_URL_START_RE = re.compile(rf"^\s*(?P<scheme>{_CID_SCHEME}):(?P<target>.*)$", re.DOTALL)
_CID_TAG_RE = re.compile(r"dlcid([0-9]+)-", re.IGNORECASE | re.ASCII)


def _content_id_for(target: str, content_ids: Container[str]) -> str:
    """The Content-ID among ``content_ids`` that a ``cid:`` URL target names.

    RFC 2392 maps ``cid:photo%40phone`` to ``Content-ID: <photo@phone>``, and
    senders also write the Content-ID unescaped. The target as written wins
    when it names a part, then its ``%``-decoded form; a target that names
    neither is returned as written and matches nothing.
    """
    if target in content_ids or "%" not in target:
        return target
    decoded = unquote(target)
    return decoded if decoded in content_ids else target


def _message_content_ids(parsed: ParsedEmail) -> set[str]:
    """Every outer-scope Content-ID a ``cid:`` reference in this message can name."""
    content_ids = {
        part.content_id
        for part in parsed.attachment_parts
        if part.content_id and not part.from_attached_message
    }
    content_ids.update(
        parsed.inline_cid_to_filename,
        parsed.inline_cid_to_data_uri,
        parsed.inline_cid_skip_reasons,
        parsed.ambiguous_inline_cids,
        parsed.outer_body_cids,
    )
    return content_ids


def _data_uri_decoded_size(data_uri: str) -> int:
    """Exact decoded byte count for a canonical base64 data URI, or URI length."""
    comma = data_uri.find(",")
    if comma == -1:
        return len(data_uri)
    b64_len = len(data_uri) - comma - 1
    padding = (
        2 if b64_len >= 2 and data_uri.endswith("==")
        else (1 if b64_len >= 1 and data_uri.endswith("=") else 0)
    )
    return max(0, (b64_len * 3) // 4 - padding)


@dataclass(slots=True)
class _InlineEmbedBudget:
    """Per-message budget and omission tracker for ``embed_inline_images=True``."""

    max_bytes: int = MAX_EMBEDDED_INLINE_IMAGE_BYTES
    max_occurrences: int = MAX_EMBEDDED_INLINE_IMAGE_OCCURRENCES
    max_repeats: int = MAX_EMBEDDED_INLINE_IMAGE_REPEATS
    embedded_bytes: int = 0
    embedded_occurrences: int = 0
    per_cid_counts: Counter[str] = field(default_factory=Counter)
    skipped_reasons: Counter[str] = field(default_factory=Counter)

    def record_skip(self, reason: str) -> None:
        self.skipped_reasons[reason] += 1

    def try_embed(self, cid: str, data_uri: str) -> bool:
        if self.embedded_occurrences >= self.max_occurrences:
            self.skipped_reasons["occurrence_limit_exceeded"] += 1
            return False
        if self.per_cid_counts[cid] >= self.max_repeats:
            self.skipped_reasons["repeat_limit_exceeded"] += 1
            return False
        size = _data_uri_decoded_size(data_uri)
        if self.embedded_bytes + size > self.max_bytes:
            self.skipped_reasons["payload_budget_exceeded"] += 1
            return False
        self.embedded_occurrences += 1
        self.per_cid_counts[cid] += 1
        self.embedded_bytes += size
        return True


def _cid_reference_matches(
    markdown: str,
    *,
    reference_re: re.Pattern[str] = _CID_REFERENCE_RE,
    start_re: re.Pattern[str] = _CID_REFERENCE_START_RE,
) -> Iterator[re.Match[str]]:
    """The matches ``reference_re.finditer`` yields, in linear time.

    The pattern alone retries its image branch from every ``![`` up to the
    next ``]``, which is quadratic for a run of openers. An image match from
    an opener depends only on that next ``]``, so every opener before the
    same ``]`` succeeds or fails with the earliest one: the pattern is
    applied once per ``]``, at that earliest opener, and once at each
    ``(cid:`` that no earlier match covers. Each application reads text that
    no other one reads.
    """
    position = 0
    opener: int | None = None
    pending: list[int] = []

    def flush() -> Iterator[re.Match[str]]:
        nonlocal position
        for start in pending:
            if start >= position:
                match = reference_re.match(markdown, start)
                if match is not None:
                    position = match.end()
                    yield match
        pending.clear()

    for token in start_re.finditer(markdown):
        start = token.start()
        if start < position:
            continue
        kind = token.group()
        if kind == "![":
            if opener is None:
                opener = start
        elif kind.endswith("]"):
            if opener is None:
                continue
            match = reference_re.match(markdown, opener)
            opener = None
            if match is not None:
                position = match.end()
                pending.clear()
                yield match
            else:
                yield from flush()
        elif opener is None:
            pending.append(start)
            yield from flush()
        else:
            # An image match from the open "![" would start earlier.
            pending.append(start)
    yield from flush()


def _follows_escape(text: str, start: int) -> bool:
    """Whether the character at *start* is escaped by a backslash before it."""
    run = start
    while run and text[run - 1] == "\\":
        run -= 1
    return (start - run) % 2 == 1


def _rewrite_inline_image_refs(
    markdown: str,
    parsed: ParsedEmail | None,
    *,
    embed_inline_images: bool,
    stripped_cids: set[str] | None = None,
    cid_tag: str = "",
    slot_map: dict[str, str] | None = None,
    embed_budget: _InlineEmbedBudget | None = None,
    preserve_unrewritten_tags: bool = False,
) -> str:
    _stripped = stripped_cids or set()
    data_uris = (
        {
            cid: data_uri
            for cid, data_uri in parsed.inline_cid_to_data_uri.items()
            if cid not in _stripped
        }
        if embed_inline_images and parsed is not None
        else {}
    )
    skip_map = (
        {
            cid: reason
            for cid, reason in parsed.inline_cid_skip_reasons.items()
            if cid not in _stripped and cid not in data_uris
        }
        if embed_inline_images and parsed is not None
        else {}
    )
    if not (data_uris or _stripped or (skip_map and cid_tag)):
        return markdown
    if cid_tag:
        if slot_map is not None:
            tag_pat = rf"{re.escape(cid_tag)}(?P<slot>[0-9]+)-"
            img_tag_pat = rf"{re.escape(cid_tag)}(?P<image_slot>[0-9]+)-"
        else:
            tag_pat = re.escape(cid_tag)
            img_tag_pat = re.escape(cid_tag)
        prefix = rf"(?P<scheme>{_CID_SCHEME}):{tag_pat}"
        target_re = re.compile(rf"\({prefix}(?P<cid>[^()\s]*)(?P<title>{_CID_TITLE})\)")
        reference_re = re.compile(
            rf"(?P<image>!\[(?:\\.|[^\]\\])*+\]\({_CID_SCHEME}:{img_tag_pat}(?P<image_cid>[^()\s]*){_CID_TITLE}\)\s*)"
            rf"|\({prefix}(?P<cid>[^()\s]*)(?P<title>{_CID_TITLE})\)"
        )
        start_re = re.compile(rf"!\[|(?<!\\)(?:\\\\)*+\]|\({_CID_SCHEME}:{re.escape(cid_tag)}")
    else:
        target_re = _CID_TARGET_RE
        reference_re = _CID_REFERENCE_RE
        start_re = _CID_REFERENCE_START_RE
    if not target_re.search(markdown):
        return markdown
    # Legacy untagged callers resolve against the complete outer CID inventory
    # before percent-decoding; tagged callers use pre-resolved per-slot IDs.
    content_ids = data_uris.keys() | _stripped | skip_map.keys()

    def _resolve(match: re.Match[str], *, is_image: bool) -> str | None:
        if slot_map is not None:
            slot = match.group("image_slot" if is_image else "slot")
            return slot_map.get(slot)
        cid_raw = match.group("image_cid" if is_image else "cid")
        return _content_id_for(cid_raw, content_ids)

    def _preserve_match(match: re.Match[str]) -> str:
        if cid_tag and not preserve_unrewritten_tags:
            return f"({match.group('scheme')}:{match.group('cid')}{match.group('title')})"
        return match.group(0)

    def embed(match: re.Match[str]) -> str:
        resolved = _resolve(match, is_image=False)
        if resolved is None:
            return _preserve_match(match)
        data_uri = data_uris.get(resolved)
        if data_uri is not None:
            if embed_budget is not None and not embed_budget.try_embed(resolved, data_uri):
                return _preserve_match(match)
            return f"({data_uri}{match.group('title')})"
        if embed_inline_images and resolved in skip_map:
            if embed_budget is not None:
                embed_budget.record_skip(skip_map[resolved])
            return _preserve_match(match)
        return _preserve_match(match)

    def substitute(match: re.Match[str]) -> str:
        image = match.group("image")
        if image is None:
            return embed(match)
        # "\![x](cid:a)" is a "!" and a link: only an image is removed.
        if (
            _resolve(match, is_image=True) in _stripped
            and not _follows_escape(markdown, match.start())
        ):
            return ""
        # Not stripped: its alt text and target are still embedding/skip candidates.
        if preserve_unrewritten_tags and not (data_uris or skip_map):
            return image
        return target_re.sub(embed, image) if (data_uris or skip_map or cid_tag) else image

    # One pass over the original text with dict lookups: a spliced data URI is
    # never searched again, so a value containing ``(cid:`` cannot cascade.
    parts: list[str] = []
    copied = 0
    for match in _cid_reference_matches(markdown, reference_re=reference_re, start_re=start_re):
        parts += (markdown[copied:match.start()], substitute(match))
        copied = match.end()
    parts.append(markdown[copied:])
    return "".join(parts)


def _tag_cid_elements(
    html: str,
    *,
    data_uris: dict[str, str],
    stripped_cids: set[str],
    skipped_cids: dict[str, str] | None = None,
    all_outer_cids: set[str] | None = None,
) -> tuple[str, str, dict[str, str]]:
    """Tag real ``img[src]`` and ``a[href]`` ``cid:`` destinations before Markdown conversion.

    Inserts a pure-ASCII per-element token (unused anywhere in *html*, its
    decoded text, or any embedded data URI) immediately after ``cid:`` on
    matching elements and binds each slot to its pre-resolved outer Content-ID.
    Rewriting and skip accounting therefore operate only on real destinations
    that survive Markdown conversion, without re-resolving renderer-encoded URLs.
    """
    img_cids = data_uris.keys() | stripped_cids
    skip_map = skipped_cids or {}
    all_cids = img_cids | skip_map.keys() | (all_outer_cids or set())
    if not (img_cids or skip_map):
        return html, "", {}
    tree = parse_html(html)
    root = tree.root
    if root is None:
        return html, "", {}
    targets: list[tuple[Any, str, str, str, str]] = []
    text_only_parts: list[str] = []
    attr_parts: list[str] = []
    for node in root.traverse(include_text=True):
        if node.tag == "-text":
            if node.text_content:
                text_only_parts.append(node.text_content)
        elif node.tag in ("img", "a"):
            for value in node.attributes.values():
                if value:
                    attr_parts.append(value)
            url_attr = "src" if node.tag == "img" else "href"
            url_value = node.attributes.get(url_attr) or ""
            match = _CID_URL_START_RE.match(url_value)
            if match is None:
                continue
            target_raw = match.group("target").strip()
            # Resolve once against the complete outer CID inventory so an exact
            # skipped CID (for example ``a%40b``) is never percent-decoded onto
            # a different eligible part (``a@b``), and later URL percent-encoding
            # by the Markdown converter cannot retarget a different sibling CID.
            resolved = _content_id_for(target_raw, all_cids)
            valid_cids = (
                img_cids | skip_map.keys()
                if node.tag == "img"
                else data_uris.keys() | skip_map.keys()
            )
            if resolved in valid_cids:
                targets.append((node, url_attr, match.group("scheme"), target_raw, resolved))
    if not targets:
        return html, "", {}
    # Scan concatenated text-only nodes separately from attributes so dropped
    # empty elements (e.g. ``dlcid0<a title="noise"></a>-``) cannot hide a
    # token collision behind an attribute value.
    used: set[str] = set()
    for haystack in (
        html,
        unescape(html),
        "".join("".join(text_only_parts).split()),
        "".join("".join(attr_parts).split()),
        *data_uris.values(),
    ):
        used.update(_CID_TAG_RE.findall(haystack))
    index = 0
    while str(index) in used:
        index += 1
    tag = f"dlcid{index}-"
    slot_map: dict[str, str] = {}
    for slot_idx, (node, url_attr, scheme, rest, resolved) in enumerate(targets):
        slot_id = str(slot_idx)
        slot_map[slot_id] = resolved
        node.attrs[url_attr] = f"{scheme}:{tag}{slot_id}-{rest}"
    return _serialize_tree(tree, html), tag, slot_map


def _cid_tag_prefix_re(tag: str) -> re.Pattern[str]:
    return re.compile(rf"(?P<scheme>{_CID_SCHEME}):{re.escape(tag)}(?:[0-9]+-)?")


def _convert_html_with_tagged_cids(
    html: str,
    parsed: ParsedEmail,
    options: ConvertOptions,
    stripped_cids: set[str],
    *,
    include_raw_html: bool,
    already_sanitized: bool,
    detect_quotes: bool,
) -> tuple[Any, str, dict[str, str]]:
    """Convert HTML to Markdown with real ``cid:`` destinations tagged by slot."""
    data_uris = (
        {
            cid: data_uri
            for cid, data_uri in parsed.inline_cid_to_data_uri.items()
            if cid not in stripped_cids
        }
        if options.embed_inline_images
        else {}
    )
    skipped_cids = (
        {
            cid: reason
            for cid, reason in parsed.inline_cid_skip_reasons.items()
            if cid not in stripped_cids and cid not in data_uris
        }
        if options.embed_inline_images
        else {}
    )
    needs_cid_scan = bool(data_uris or stripped_cids or (skipped_cids and "cid:" in html.lower()))
    source, tag, slot_map = (
        _tag_cid_elements(
            html,
            data_uris=data_uris,
            stripped_cids=stripped_cids,
            skipped_cids=skipped_cids,
            all_outer_cids=_message_content_ids(parsed),
        )
        if needs_cid_scan
        else (html, "", {})
    )
    result = _call_with_optional_flags(
        html_to_markdown,
        _DEFAULT_HTML_TO_MARKDOWN,
        source,
        fixed_kwargs={"include_raw_html": include_raw_html},
        already_sanitized=already_sanitized,
        detect_quotes=detect_quotes,
    )
    if tag and result.raw_html is not None:
        tag_prefix_re = _cid_tag_prefix_re(tag)
        result.raw_html = html if already_sanitized else tag_prefix_re.sub(r"\g<scheme>:", result.raw_html)
    if getattr(result, "used_text_fallback", False):
        # Text-preserving fallback emits escaped text only (never genuine
        # Markdown image/link destinations), so never rewrite or strip tags in it.
        return result, "", {}
    return result, tag, slot_map


def _html_to_markdown_with_cids(
    html: str,
    parsed: ParsedEmail,
    options: ConvertOptions,
    stripped_cids: set[str],
    *,
    include_raw_html: bool,
    already_sanitized: bool,
    detect_quotes: bool,
    embed_budget: _InlineEmbedBudget | None = None,
    deferred_cid_state: dict[str, Any] | None = None,
) -> Any:
    """Convert HTML to Markdown and rewrite the inline references of its elements."""
    active_budget = (
        embed_budget
        if embed_budget is not None
        else (_InlineEmbedBudget() if options.embed_inline_images else None)
    )
    result, tag, slot_map = _convert_html_with_tagged_cids(
        html,
        parsed,
        options,
        stripped_cids,
        include_raw_html=include_raw_html,
        already_sanitized=already_sanitized,
        detect_quotes=detect_quotes,
    )
    if deferred_cid_state is not None:
        if tag and stripped_cids:
            result.markdown = _rewrite_inline_image_refs(
                result.markdown,
                parsed,
                embed_inline_images=False,
                stripped_cids=stripped_cids,
                cid_tag=tag,
                slot_map=slot_map,
                preserve_unrewritten_tags=options.embed_inline_images,
            )
            if not options.embed_inline_images:
                result.markdown = _cid_tag_prefix_re(tag).sub(r"\g<scheme>:", result.markdown)
                tag, slot_map = "", {}
        deferred_cid_state["tag"] = tag
        deferred_cid_state["slot_map"] = slot_map
        return result
    if tag:
        tag_prefix_re = _cid_tag_prefix_re(tag)
        rewritten = _rewrite_inline_image_refs(
            result.markdown,
            parsed,
            embed_inline_images=options.embed_inline_images,
            stripped_cids=stripped_cids,
            cid_tag=tag,
            slot_map=slot_map,
            embed_budget=active_budget,
        )
        # Strip any remaining marker only directly after a ``cid:`` scheme so
        # literal prose outside destinations is never altered.
        result.markdown = tag_prefix_re.sub(r"\g<scheme>:", rewritten)
    return result


def _rewrite_threaded_cids(
    threaded: ThreadedContent,
    parsed: ParsedEmail,
    options: ConvertOptions,
    *,
    cid_tag: str,
    slot_map: dict[str, str],
) -> tuple[ThreadedContent, Counter[str]]:
    """Apply Path B CID embedding and skip accounting after zoning selects kept zones."""
    if not cid_tag:
        return threaded, Counter()
    tag_prefix_re = _cid_tag_prefix_re(cid_tag)

    def _strip_only(text: str) -> str:
        return tag_prefix_re.sub(r"\g<scheme>:", text)

    def _apply(text: str, budget: _InlineEmbedBudget | None) -> str:
        rewritten = _rewrite_inline_image_refs(
            text,
            parsed,
            embed_inline_images=options.embed_inline_images,
            stripped_cids=set(),
            cid_tag=cid_tag,
            slot_map=slot_map,
            embed_budget=budget,
        )
        return _strip_only(rewritten)

    def _is_head_zone(zone: Zone) -> bool:
        return zone.kind is not ZoneKind.QUOTED or bool(zone.metadata.get("inline_quote"))

    has_head = any(zone.content.strip() and _is_head_zone(zone) for zone in threaded.zones)
    budget = _InlineEmbedBudget() if options.embed_inline_images else None
    new_zones: list[Zone | None] = [None] * len(threaded.zones)

    if options.thread_mode is ThreadMode.LATEST:
        for idx, zone in enumerate(threaded.zones):
            meta = dict(zone.metadata)
            quoted_orig = meta.get("_quoted_original")
            if has_head:
                if _is_head_zone(zone):
                    content = _apply(zone.content, budget)
                else:
                    content = _strip_only(zone.content)
                if isinstance(quoted_orig, str):
                    meta["_quoted_original"] = _strip_only(quoted_orig)
            else:
                if zone.kind is ZoneKind.QUOTED:
                    if isinstance(quoted_orig, str) and quoted_orig.strip():
                        meta["_quoted_original"] = _apply(quoted_orig, budget)
                        content = _strip_only(zone.content)
                    else:
                        content = _apply(zone.content, budget)
                        if isinstance(quoted_orig, str):
                            meta["_quoted_original"] = _strip_only(quoted_orig)
                else:
                    content = _strip_only(zone.content)
                    if isinstance(quoted_orig, str):
                        meta["_quoted_original"] = _strip_only(quoted_orig)
            new_zones[idx] = Zone(
                kind=zone.kind,
                content=content,
                metadata=meta,
                source_kind=zone.source_kind,
            )
    else:
        if has_head:
            zone_order = (
                [i for i, z in enumerate(threaded.zones) if _is_head_zone(z)]
                + [i for i, z in enumerate(threaded.zones) if not _is_head_zone(z)]
            )
            for idx in zone_order:
                zone = threaded.zones[idx]
                meta = dict(zone.metadata)
                quoted_orig = meta.get("_quoted_original")
                content = _apply(zone.content, budget)
                if isinstance(quoted_orig, str):
                    meta["_quoted_original"] = _strip_only(quoted_orig)
                new_zones[idx] = Zone(
                    kind=zone.kind,
                    content=content,
                    metadata=meta,
                    source_kind=zone.source_kind,
                )
        else:
            for idx, zone in enumerate(threaded.zones):
                meta = dict(zone.metadata)
                quoted_orig = meta.get("_quoted_original")
                if zone.kind is ZoneKind.QUOTED:
                    if isinstance(quoted_orig, str) and quoted_orig.strip():
                        meta["_quoted_original"] = _apply(quoted_orig, budget)
                        content = _strip_only(zone.content)
                    else:
                        content = _apply(zone.content, budget)
                        if isinstance(quoted_orig, str):
                            meta["_quoted_original"] = _strip_only(quoted_orig)
                else:
                    content = _strip_only(zone.content)
                    if isinstance(quoted_orig, str):
                        meta["_quoted_original"] = _strip_only(quoted_orig)
                new_zones[idx] = Zone(
                    kind=zone.kind,
                    content=content,
                    metadata=meta,
                    source_kind=zone.source_kind,
                )

    final_zones = [zone for zone in new_zones if zone is not None]
    return ThreadedContent(zones=final_zones), (budget.skipped_reasons if budget is not None else Counter())


def _removable_cids(parsed: ParsedEmail, stripped_cids: set[str]) -> set[str]:
    """The Content-IDs among those of stripped images whose attachments are removed with them."""
    return stripped_cids - parsed.ambiguous_inline_cids - parsed.protected_cids


def _stripped_content_ids(
    parsed: ParsedEmail, stripped_images: Sequence[StrippedImage], remaining_targets: set[str],
) -> tuple[set[str], set[str]]:
    """The Content-IDs of the parts that stripped images name, and of those that images left in the body name.

    A part can be in both: filtering removes occurrences of an image, not necessarily
    the whole asset.
    """
    content_ids = _message_content_ids(parsed)
    remaining = {
        resolved
        for target in remaining_targets
        if (resolved := _content_id_for(target, content_ids)) in content_ids
    }
    stripped = {
        resolved
        for s in stripped_images
        if (target := cid_url_target(s.reference)) is not None
        and (resolved := _content_id_for(target, content_ids)) in content_ids
    }
    return stripped, remaining


def _exclude_stripped_inline_attachments(
    parsed: ParsedEmail,
    *,
    stripped_cids: set[str],
) -> ParsedEmail:
    removable_cids = _removable_cids(parsed, stripped_cids)
    if not removable_cids:
        return parsed

    stripped_name_counts: Counter[str] = Counter()
    for cid in removable_cids:
        filename = parsed.inline_cid_to_filename.get(cid)
        if filename:
            stripped_name_counts[filename] += 1

    filtered_attachments: list[str] = []
    filtered_slot_kinds: list[str] = []
    if parsed._attachment_slot_kinds and len(parsed._attachment_slot_kinds) == len(parsed.attachments):
        filtered_parts: list[AttachmentPart] = []
        part_iter = iter(parsed.attachment_parts)
        for name, kind in zip(parsed.attachments, parsed._attachment_slot_kinds, strict=True):
            if kind == "part":
                part = next(part_iter, None)
                if part is not None and not part.from_attached_message and part.content_id and part.content_id in removable_cids:
                    continue
                if part is not None:
                    filtered_parts.append(part)
            filtered_attachments.append(name)
            filtered_slot_kinds.append(kind)
        filtered_parts.extend(part_iter)
    else:
        remaining_name_counts = stripped_name_counts.copy()
        for name in parsed.attachments:
            if remaining_name_counts.get(name, 0) > 0:
                remaining_name_counts[name] -= 1
                continue
            filtered_attachments.append(name)
        filtered_parts = [
            part
            for part in parsed.attachment_parts
            if not (
                not part.from_attached_message
                and part.content_id
                and part.content_id in removable_cids
            )
        ]

    tnef_info = parsed.tnef_info
    if tnef_info is not None:
        tnef_info = replace(tnef_info, files=tuple(
            file for file in tnef_info.files
            if file.content_id is None
            or removable_cids.isdisjoint((file.content_id, clean_identifier(file.content_id)))
        ))
    part_refs: list[AttachmentRef | None] = []
    if len(parsed._attachment_part_refs) == len(parsed.attachment_parts):
        ref_of = {
            id(part): ref for part, ref in zip(parsed.attachment_parts, parsed._attachment_part_refs, strict=True)
        }
        part_refs = [ref_of[id(part)] for part in filtered_parts]
    return replace(
        parsed,
        tnef_info=tnef_info,
        attachments=filtered_attachments,
        attachment_parts=filtered_parts,
        _attachment_slot_kinds=filtered_slot_kinds,
        _attachment_part_refs=part_refs,
        inline_cid_to_filename={
            cid: filename
            for cid, filename in parsed.inline_cid_to_filename.items()
            if cid not in removable_cids
        },
        inline_cid_to_data_uri={
            cid: data_uri
            for cid, data_uri in parsed.inline_cid_to_data_uri.items()
            if cid not in removable_cids
        },
        inline_cid_skip_reasons={
            cid: reason
            for cid, reason in parsed.inline_cid_skip_reasons.items()
            if cid not in removable_cids
        },
        _source_resolved=True,
    )


def _names_with_bytes_or_none_expected(parsed: ParsedEmail) -> list[str]:
    """The names of the recovered files, with the metadata-only names in their listed places."""
    if parsed._attachment_slot_kinds and len(parsed._attachment_slot_kinds) == len(parsed.attachments):
        return [
            name
            for name, kind in zip(parsed.attachments, parsed._attachment_slot_kinds, strict=True)
            if kind in ("part", "meta")
        ]
    names = [part.filename for part in parsed.attachment_parts]
    if not parsed.metadata_only_attachments:
        return names
    left = Counter(names) + Counter(parsed.metadata_only_attachments)
    kept: list[str] = []
    for name in parsed.attachments:
        if left[name] > 0:
            left[name] -= 1
            kept.append(name)
    return [*kept, *left.elements()]


def _extract_html_cids(html: str) -> set[str]:
    """Return raw ``cid:`` targets from ``src``/``href`` attributes in ``html``."""
    if not html or "cid:" not in html.lower():
        return set()
    from dead_letter.core import _html_parser

    tree = _html_parser.parse_html(html)
    root = tree.root
    if root is None:
        return set()
    cids: set[str] = set()
    for node in root.traverse():
        attrs = node.attributes
        if not attrs:
            continue
        for attr in ("src", "href"):
            val = attrs.get(attr)
            if not val:
                continue
            match = _CID_URL_START_RE.match(val)
            if match is not None:
                cids.add(match.group("target").strip())
    return cids


def _clean_content_ids(
    parsed: ParsedEmail,
    *,
    raw_html_cids: set[str] | None = None,
) -> ParsedEmail:
    """Content-IDs cleaned as the HTML pass cleans the ``cid:`` references naming them.

    Two different outer Content-IDs (or an unresolved ``cid:`` reference that
    acquires or changes its match after identifier cleaning) become ambiguous:
    neither part is embedded or matched by that ID so the wrong image is never
    substituted.
    """
    raw_part_ids = {
        part.content_id
        for part in parsed.attachment_parts
        if part.content_id and not part.from_attached_message
    }
    raw_part_ids.update(
        parsed.inline_cid_to_filename,
        parsed.inline_cid_to_data_uri,
        parsed.inline_cid_skip_reasons,
        parsed.ambiguous_inline_cids,
        parsed.outer_body_cids,
    )
    cleaned_part_map = {raw: clean_identifier(raw) for raw in raw_part_ids}
    cleaned_part_ids = set(cleaned_part_map.values())
    part_sources = Counter(cleaned_part_map.values())
    ambiguous = {cleaned for cleaned, count in part_sources.items() if count > 1}
    raw_html_changed = False
    if raw_html_cids:
        for raw_cid in raw_html_cids:
            cleaned_cid = clean_identifier(raw_cid)
            if cleaned_cid != raw_cid:
                raw_html_changed = True
            pre_resolved = _content_id_for(raw_cid, raw_part_ids)
            pre_target = cleaned_part_map[pre_resolved] if pre_resolved in raw_part_ids else None
            post_resolved = _content_id_for(cleaned_cid, cleaned_part_ids)
            post_target = post_resolved if post_resolved in cleaned_part_ids else None
            if post_target is not None and post_target != pre_target:
                ambiguous.add(post_target)
    if (
        not raw_html_changed
        and not ambiguous
        and all(cleaned == raw for raw, cleaned in cleaned_part_map.items())
    ):
        return parsed
    cleaned_ambiguous = {cleaned_part_map[cid] for cid in parsed.ambiguous_inline_cids} | ambiguous
    parts = [
        replace(part, content_id=cleaned_part_map[part.content_id])
        if not part.from_attached_message
        and part.content_id
        and cleaned_part_map[part.content_id] != part.content_id
        else part
        for part in parsed.attachment_parts
    ]
    cleaned_data_uris = {
        cleaned_part_map[cid]: uri
        for cid, uri in parsed.inline_cid_to_data_uri.items()
        if cleaned_part_map[cid] not in cleaned_ambiguous
    }
    cleaned_skip_reasons = {
        cleaned_part_map[cid]: reason
        for cid, reason in parsed.inline_cid_skip_reasons.items()
        if cleaned_part_map[cid] not in cleaned_ambiguous
        and cleaned_part_map[cid] not in cleaned_data_uris
    }
    for cid in parsed.inline_cid_to_data_uri.keys() | parsed.inline_cid_skip_reasons.keys():
        cleaned = cleaned_part_map[cid]
        if cleaned in cleaned_ambiguous:
            cleaned_skip_reasons[cleaned] = "ambiguous_content_id"
    return replace(
        parsed,
        protected_cids=frozenset(map(clean_identifier, parsed.protected_cids)),
        attachment_parts=parts,
        inline_cid_to_filename={
            cleaned_part_map[cid]: name
            for cid, name in parsed.inline_cid_to_filename.items()
            if cleaned_part_map[cid] not in cleaned_ambiguous
        },
        inline_cid_to_data_uri=cleaned_data_uris,
        inline_cid_skip_reasons=cleaned_skip_reasons,
        ambiguous_inline_cids=frozenset(cleaned_ambiguous),
        outer_body_cids=frozenset(cleaned_part_map[cid] for cid in parsed.outer_body_cids),
        _source_resolved=True,
    )


_DEFAULT_SEGMENT_HTML_CONVERSATION = segment_html_conversation
_DEFAULT_HTML_TO_MARKDOWN = html_to_markdown
_DEFAULT_HTML_HAS_ITALIC_NODES = html_has_italic_nodes
_DEFAULT_UNWRAP_ITALIC_TAGS = unwrap_italic_tags


def _accepted_optional_kwargs(func: Any, optional_kwargs: dict[str, Any]) -> dict[str, Any]:
    """Filter optional optimization flags when a helper is monkeypatched in tests."""
    import inspect  # not needed unless a helper was replaced

    try:
        params = inspect.signature(func).parameters.values()
    except (TypeError, ValueError):
        return {}
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params):
        return optional_kwargs
    accepted_names = {
        p.name
        for p in params
        if p.kind in (inspect.Parameter.KEYWORD_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    }
    return {k: v for k, v in optional_kwargs.items() if k in accepted_names}


def _call_with_optional_flags(
    func: Any,
    default_func: Any,
    html: str,
    *,
    fixed_kwargs: dict[str, Any] | None = None,
    **optional_kwargs: Any,
) -> Any:
    """Invoke a pipeline helper, filtering optional optimization flags only if monkeypatched."""
    kwargs = dict(fixed_kwargs) if fixed_kwargs else {}
    if func is default_func:
        kwargs.update(optional_kwargs)
        return func(html, **kwargs)
    kwargs.update(_accepted_optional_kwargs(func, optional_kwargs))
    return func(html, **kwargs)


def _threaded_content_from_conversation(
    parsed: ParsedEmail,
    options: ConvertOptions,
    *,
    filtered_html_body: str | None = None,
    stripped_cids: set[str] | None = None,
    html_warnings: list[dict[str, str]] | None = None,
    already_sanitized: bool = False,
) -> tuple[ThreadedContent | None, str | None, dict[str, str] | None]:
    if filtered_html_body is not None:
        html_body = filtered_html_body
        body_already_sanitized = already_sanitized
    else:
        html_body = parsed.html_body
        body_already_sanitized = False
    if not html_body:
        return None, None, None

    sanitized_html_body = html_body if body_already_sanitized else sanitize_html(html_body)
    conversation = _call_with_optional_flags(
        segment_html_conversation,
        _DEFAULT_SEGMENT_HTML_CONVERSATION,
        sanitized_html_body,
        already_sanitized=True,
    )
    if not conversation.rules_triggered:
        return None, None, None

    # Convert HTML zones to markdown text before cleanup so that
    # plaintext-based strip patterns (signatures, disclaimers, etc.) can match.
    render_warnings: list[dict[str, str]] = []
    split_latest_budgets = options.embed_inline_images and options.thread_mode is ThreadMode.LATEST
    body_embed_budget = _InlineEmbedBudget() if options.embed_inline_images else None
    quoted_embed_budget = _InlineEmbedBudget() if split_latest_budgets else body_embed_budget
    converted_slots: list[tuple[ConversationZone, str] | None] = [None] * len(conversation.zones)
    # In LATEST mode convert non-quoted zones before quoted zones so dropped
    # history neither consumes the latest body's embedding budget nor emits
    # skip warnings unless the message falls back to quoted content.
    zone_order = (
        [i for i, z in enumerate(conversation.zones) if z.kind is not ZoneKind.QUOTED]
        + [i for i, z in enumerate(conversation.zones) if z.kind is ZoneKind.QUOTED]
        if split_latest_budgets
        else list(range(len(conversation.zones)))
    )
    for idx in zone_order:
        zone = conversation.zones[idx]
        content = zone.content
        if zone.source_kind == "html":
            zone_budget = quoted_embed_budget if zone.kind is ZoneKind.QUOTED else body_embed_budget
            # Zone fragments were reconstructed via DOM slicing/wrapping; always re-sanitize.
            # Quote patterns are discarded by Path A, so skip quote-pattern traversal.
            html_result = _html_to_markdown_with_cids(
                zone.content,
                parsed,
                options,
                stripped_cids or set(),
                include_raw_html=False,
                already_sanitized=False,
                detect_quotes=False,
                embed_budget=zone_budget,
            )
            content = html_result.markdown
            render_warnings.extend(html_result.warnings)
        converted_slots[idx] = (zone, content)
    converted = [slot for slot in converted_slots if slot is not None]

    # Fenced code in converted zones is hidden from every splitting and
    # cleanup pass below and restored afterwards. A message whose code cannot
    # be hidden safely goes to the whole-body path instead.
    vault: CodeFenceVault | None = None
    if any(zone.source_kind == "html" and may_contain_fence(content) for zone, content in converted):
        vault = CodeFenceVault.for_texts([
            *(content for _zone, content in converted),
            *(value for zone, _content in converted for value in zone.metadata.values() if isinstance(value, str)),
        ])
        if vault is None:
            return None, None, None

    text_zones: list[ConversationZone] = []
    for zone, content in converted:
        if zone.source_kind == "html":
            if vault is not None:
                protected = vault.protect(content)
                if protected is None:
                    return None, None, None
                content = protected
        content = content.strip()
        if not content:
            continue
        if zone.kind is ZoneKind.FORWARDED_BODY:
            # Mirror the plain-text shape: the marker line becomes its own
            # FORWARD_HEADER zone ahead of the forwarded headers and body.
            marker, content = split_forward_marker(content)
            content = content.strip()
            if marker is not None:
                text_zones.append(ConversationZone(
                    kind=ZoneKind.FORWARD_HEADER,
                    content=marker,
                    source_kind=zone.source_kind,
                    client_hint=zone.client_hint,
                    confidence=zone.confidence,
                    metadata=zone.metadata,
                ))
            if not content:
                continue
        text_zones.append(ConversationZone(
            kind=zone.kind,
            content=content,
            source_kind=zone.source_kind,
            client_hint=zone.client_hint,
            confidence=zone.confidence,
            metadata=zone.metadata,
        ))

    if options.thread_mode is ThreadMode.STRUCTURED:
        # Mirror the fallback-safety guard inside ``annotate_quoted_zones``:
        # if there is no latest-message content, skip splitting so the QUOTED
        # zone reaches render unmutated and the QUOTED-fallback path stays
        # byte-identical to LATEST. Without this guard the splitter would
        # strip leading ``---`` projections and ``.strip()`` the content
        # without leaving a ``_quoted_original`` snapshot.
        has_non_quoted_content = any(
            zone.kind is not ZoneKind.QUOTED and zone.content.strip()
            for zone in text_zones
        )
        if has_non_quoted_content:
            text_zones = _split_path_b_quoted_zone(text_zones)

    annotated = annotate_quoted_zones(text_zones, options)
    cleaned = cleanup_zones(annotated, options)
    if vault is not None:
        restored = vault.restore_zones(cleaned)
        if restored is None:
            return None, None, None
        cleaned = restored

    zones: list[Zone] = []
    for zone in cleaned:
        rendered = zone.content.strip()
        if not rendered:
            continue
        metadata = dict(zone.metadata)
        if zone.client_hint:
            metadata["client_hint"] = zone.client_hint
        zones.append(
            Zone(
                kind=zone.kind,
                content=rendered,
                source_kind=zone.source_kind,
                metadata=metadata,
            )
        )

    if not zones:
        return None, None, None

    if body_embed_budget is not None:
        if split_latest_budgets:
            has_rendered_non_quoted = any(
                zone.kind is not ZoneKind.QUOTED or bool(zone.metadata.get("inline_quote"))
                for zone in zones
            )
            active_reasons = (
                body_embed_budget.skipped_reasons
                if has_rendered_non_quoted
                else (quoted_embed_budget.skipped_reasons if quoted_embed_budget is not None else Counter())
            )
        else:
            active_reasons = body_embed_budget.skipped_reasons
        if active_reasons:
            render_warnings.append(_inline_image_embed_skipped_warning(active_reasons))
    if html_warnings is not None:
        html_warnings.extend(render_warnings)
    raw_html = sanitized_html_body if options.include_raw_html else None
    return (
        ThreadedContent(zones=zones),
        raw_html,
        {
            "client_hint": conversation.client_hint or "generic",
            "confidence": "high",
            "segmentation_path": "html",
        },
    )


# Matches the start of an Outlook attribution block, in either plain or
# markdown-bold projection. Used to split a multi-block QUOTED zone when
# the plain-text reply parser can't (it doesn't recognize bold From:/Sent: headers).
_OUTLOOK_BLOCK_BOUNDARY_RE = re.compile(
    r"(?m)^(?=\*{0,2}From:\*{0,2}\s+\S.*\n\*{0,2}Sent:\*{0,2}\s)",
)


def _strip_leading_hr_projections(text: str) -> str:
    """Drop leading markdown ``---`` horizontal-rule projections.

    Outlook's ``<hr>`` becomes ``---`` after ``html_to_markdown``. Those rules
    sit between the latest body and the prior thread but carry no semantic
    value once we are inside the QUOTED zone.
    """
    stripped = text.lstrip()
    while stripped.startswith("---"):
        newline = stripped.find("\n")
        if newline == -1:
            return ""
        stripped = stripped[newline + 1:].lstrip()
    return stripped


def _split_outlook_blocks(text: str) -> list[str]:
    """Split markdown text on Outlook-block header boundaries.

    Returns one string per detected Outlook block. Any preamble before the
    first boundary (e.g. an external-sender warning banner) is discarded.
    """
    first = _OUTLOOK_BLOCK_BOUNDARY_RE.search(text)
    if first is None:
        return []
    sliced = text[first.start():]
    parts = _OUTLOOK_BLOCK_BOUNDARY_RE.split(sliced)
    return [p.strip() for p in parts if p.strip()]


def _split_path_b_quoted_zone(zones: list[ConversationZone]) -> list[ConversationZone]:
    """Split the single Path B QUOTED zone into N per-reply zones.

    Tries the plain-text reply parser first, then an Outlook block splitter. If both
    yield ≤1 piece, the zone is tagged ``thread_render='degenerate'``.
    """
    quoted_indices = [i for i, z in enumerate(zones) if z.kind is ZoneKind.QUOTED]
    if len(quoted_indices) != 1:
        return zones

    idx = quoted_indices[0]
    original = zones[idx]
    if not original.content.strip():
        return zones

    cleaned_content = _strip_leading_hr_projections(original.content)

    def _make_quoted(content: str) -> ConversationZone:
        return ConversationZone(
            kind=ZoneKind.QUOTED,
            content=content.strip(),
            source_kind=original.source_kind,
            client_hint=original.client_hint,
            confidence=original.confidence,
            metadata=dict(original.metadata),
        )

    def _tag_degenerate() -> ConversationZone:
        new_meta = dict(original.metadata)
        new_meta["thread_render"] = "degenerate"
        return ConversationZone(
            kind=original.kind,
            content=original.content,
            source_kind=original.source_kind,
            client_hint=original.client_hint,
            confidence=original.confidence,
            metadata=new_meta,
        )

    try:
        replies = parse_email_replies(cleaned_content)
    except Exception:
        replies = []
    reply_blocks = [str(r.content or "").strip() for r in replies]
    reply_blocks = [b for b in reply_blocks if b]
    if len(reply_blocks) >= 2:
        split_zones = [_make_quoted(b) for b in reply_blocks]
        return [*zones[:idx], *split_zones, *zones[idx + 1:]]

    outlook_blocks = _split_outlook_blocks(cleaned_content)
    if len(outlook_blocks) >= 2:
        split_zones = [_make_quoted(b) for b in outlook_blocks]
        return [*zones[:idx], *split_zones, *zones[idx + 1:]]

    if len(outlook_blocks) == 1:
        return [*zones[:idx], _make_quoted(outlook_blocks[0]), *zones[idx + 1:]]
    if len(reply_blocks) == 1:
        return [*zones[:idx], _make_quoted(reply_blocks[0]), *zones[idx + 1:]]

    return [*zones[:idx], _tag_degenerate(), *zones[idx + 1:]]


def _clean_plain_body(text: str, stats: HiddenTextStats | None = None) -> str:
    """Plain body text without hidden characters, still knowing its literal ``>`` lines."""
    cleaned = clean_text(text, stats, context="body")
    if cleaned is text or not isinstance(text, FlowedText):
        return cleaned
    return keep_literal_quotes(lambda texts: clean_text(texts[0], context="body"), [text])


def _plain_text_zones(text: str, options: ConvertOptions, *, quote_patterns: set[str]) -> ThreadedContent:
    """Zones of a plain-text body.

    A ``>`` that the sender typed in a ``format=flowed`` part is marked while
    the text is split and cleaned, so it is never read as a quote marker.
    """
    marked, token = mark_literal_quotes(text)
    threaded = build_zones(marked, quote_patterns=quote_patterns, options=options, source_kind="plain")
    if not token:
        return threaded
    return replace(threaded, zones=[
        replace(
            zone,
            content=zone.content.replace(token, ""),
            metadata={key: value.replace(token, "") for key, value in zone.metadata.items()},
        )
        for zone in threaded.zones
    ])


def _html_markdown_zones(
    markdown: str,
    options: ConvertOptions,
    *,
    quote_patterns: set[str],
) -> ThreadedContent:
    """Zones of a whole HTML-derived body, with its fenced code kept whole.

    Each fenced block is hidden behind a placeholder line while history
    splitting and cleanup run, then restored where its placeholder ended up.
    When the code cannot be hidden or restored safely, the body is one zone
    and no history is split.
    """
    if not may_contain_fence(markdown):
        return build_zones(markdown, quote_patterns=quote_patterns, options=options, source_kind="html")
    vault = CodeFenceVault.for_texts([markdown])
    protected = vault.protect(markdown) if vault is not None else None
    if vault is not None and protected is not None:
        threaded = build_zones(protected, quote_patterns=quote_patterns, options=options, source_kind="html")
        zones = vault.restore_zones(threaded.zones)
        if zones is not None:
            return ThreadedContent(zones=zones)
    metadata = {"quote_patterns": ",".join(sorted(quote_patterns))} if quote_patterns else {}
    return ThreadedContent(
        zones=[Zone(kind=ZoneKind.BODY, content=markdown.strip(), source_kind="html", metadata=metadata)]
    )


def _defect_warnings(parsed: ParsedEmail) -> list[dict[str, str]]:
    warnings: list[dict[str, str]] = []
    for defect in parsed.defects:
        warnings.append(
            {
                "code": defect.code,
                "message": defect.message,
                "severity": "warning",
            }
        )
    return warnings


def _client_hint_from_quote_patterns(patterns: set[str]) -> str:
    if "gmail" in patterns:
        return "gmail"
    if "outlook" in patterns:
        return "outlook"
    return "generic"


def _quality_state(*, confidence: str, warnings: list[dict[str, str]]) -> str:
    if confidence == "low":
        return "review_recommended"
    if warnings:
        return "degraded"
    return "normal"


def _build_diagnostics_summary(
    parsed: ParsedEmail,
    *,
    segmentation_path: str,
    client_hint: str | None,
    confidence: str,
    fallback_used: str | None = None,
    warnings: list[dict[str, str]] | None = None,
    selected_body: str | None = None,
) -> dict[str, Any]:
    summary_warnings = list(warnings or [])
    summary_warnings.extend(_defect_warnings(parsed))
    return {
        "state": _quality_state(confidence=confidence, warnings=summary_warnings),
        "selected_body": selected_body or parsed.selected_body_kind or "plain",
        "segmentation_path": segmentation_path,
        "client_hint": client_hint,
        "confidence": confidence,
        "fallback_used": fallback_used,
        "warnings": summary_warnings,
    }


def _html_failure_warning(message: str) -> dict[str, str]:
    return {
        "code": "html_markdown_failed",
        "message": message,
        "severity": "warning",
    }


def _html_repair_warning(message: str) -> dict[str, str]:
    return {
        "code": "html_markdown_repaired",
        "message": message,
        "severity": "warning",
    }


def _inline_image_embed_skipped_warning(reasons: Counter[str]) -> dict[str, str]:
    total = sum(reasons.values())
    reason_list = ", ".join(sorted(reasons))
    return {
        "code": "inline_image_embed_skipped",
        "message": (
            f"{total} inline cid: reference(s) were not embedded as data URIs "
            f"({reason_list}); cid: references remain unchanged and recoverable attachment bytes are unaffected"
        ),
        "severity": "warning",
    }


def _empty_visible_html_fallback_warning() -> dict[str, str]:
    return {
        "code": "empty_visible_html_plain_text_fallback",
        "message": "selected HTML body or branch produced no visible Markdown; rendered the text/plain alternative instead",
        "severity": "warning",
    }


def _attached_empty_visible_html_fallback_warning(count: int) -> dict[str, str]:
    return {
        "code": "attached_message_empty_visible_html_plain_text_fallback",
        "message": (
            f"{count} attached message(s) had an HTML body or branch with no visible Markdown "
            "and rendered their text/plain alternative instead"
        ),
        "severity": "warning",
    }


def _attachment_reference_without_attachments_warning(body: str) -> dict[str, str] | None:
    lowered_body = body.lower()
    if not lowered_body:
        return None
    if not any(phrase in lowered_body for phrase in _MISSING_ATTACHMENT_REFERENCE_PHRASES):
        return None
    return {
        "code": "attachment_reference_without_attachments",
        "message": "message references attached files but no retained attachments were extracted",
        "severity": "warning",
    }


def _calendar_summary_skipped_warning(count: int) -> dict[str, str]:
    return {
        "code": "calendar_summary_skipped",
        "message": (
            f"{count} calendar part(s) over {MAX_CALENDAR_PARSE_BYTES} decoded bytes "
            "were not summarized; attachment listing is unchanged"
        ),
        "severity": "warning",
    }


def _calendar_date_unreadable_warning(count: int) -> dict[str, str]:
    return {
        "code": "calendar_date_unreadable",
        "message": (
            f"{count} calendar DTSTART/DTEND value(s) could not be read as dates; "
            "an unreadable DTSTART leaves its event summarized without dates, "
            "an unreadable DTEND drops only the end"
        ),
        "severity": "warning",
    }


def _calendar_text_truncated_warning() -> dict[str, str]:
    return {
        "code": "calendar_text_truncated",
        "message": (
            "calendar event text was cut: a description is limited to "
            f"{MAX_CALENDAR_DESCRIPTION_CHARS} characters, other fields to their own limits, and the text of "
            f"all events to {MAX_CALENDAR_AGGREGATE_TEXT_CHARS} characters; the calendar attachment is unchanged"
        ),
        "severity": "warning",
    }


def _attachment_discarded_with_source_deleted_warning() -> dict[str, str]:
    return {
        "code": "attachment_discarded_with_source_deleted",
        "message": "attachment parts were discarded while source handling is set to delete",
        "severity": "warning",
    }


def _metadata_truncated_warning() -> dict[str, str]:
    return {
        "code": "metadata_truncated",
        "message": (
            f"an address header listed more than {MAX_METADATA_ADDRESSES} mailboxes or held overlong text, or a "
            f"message-ID header listed more than {MAX_METADATA_MESSAGE_IDS} identifiers; metadata keeps the first ones"
        ),
        "severity": "warning",
    }


def _convert_error_metadata(exc: Exception) -> tuple[str | None, bool | None, bool | None]:
    if isinstance(exc, HtmlMarkdownFailure):
        return "html_markdown_failed", exc.plain_text_fallback_available, exc.html_repair_available
    if isinstance(exc, (EmlxFormatError, MsgFormatError)):
        return exc.code, None, None
    return None, None, None


def _filter_body_html(
    html: str,
    options: ConvertOptions,
    hidden_text_stats: HiddenTextStats | None,
    *,
    preserve_cid_images: bool,
) -> tuple[str, list[StrippedImage], set[str]]:
    """Remove hidden elements and noise images from raw HTML, before sanitization."""
    if hidden_text_stats is not None:
        # Hidden-element removal, image filtering and sanitization can each
        # drop tags and merge adjacent text nodes; isolate interlinear
        # annotation delimiters to their source text nodes before any filter
        # mutates the tree.
        html = isolate_annotation_groups(html)
    if html and (options.strip_signature_images or options.strip_tracking_pixels):
        # Share the image filter's parse when the cheap pre-check says hidden
        # text may be present; otherwise the hidden-text pass costs no parse.
        share_tree = hidden_text_stats is not None and may_contain_hidden_html(html)
        return filter_images_with_remaining_cids(
            html,
            strip_signature_images=options.strip_signature_images,
            strip_tracking_pixels=options.strip_tracking_pixels,
            hidden_text_stats=hidden_text_stats if share_tree else None,
            preserve_cid_images=preserve_cid_images,
        )
    if html and hidden_text_stats is not None:
        html = strip_hidden_html(html, hidden_text_stats)
    return html, [], set()


def _clean_sanitized_html(sanitized: str, hidden_text_stats: HiddenTextStats | None) -> str:
    """Remove invisible characters from sanitized HTML.

    After sanitization so entity-encoded characters are decoded first; cleaned
    as a tree, so context never crosses a block or a tag and escaped text stays
    text. Re-sanitized whenever that changes the HTML.
    """
    cleaned = clean_html(sanitized, hidden_text_stats)
    return sanitize_html(cleaned) if cleaned != sanitized else sanitized


@dataclass(slots=True)
class _SequentialBody:
    """Consecutive body parts after filtering, each part cleaned on its own.

    ``html`` is ready to render; ``uncleaned_html`` still has the invisible
    characters of its ``cid:`` references. ``plain_text`` is set when the
    resolved body takes the plain-text path (either a plain alternative replaced
    an HTML branch with no visible HTML left, or no visible HTML remains on a
    non-HTML-selected body). ``fallback_plain_text`` holds resolved plain text
    so HTML panic recovery remains available even if ``parsed.text_body`` was empty.
    ``plain_parts`` holds each plain part shown, and ``visible_html`` tells whether
    any HTML beside them is.
    """

    html: str
    uncleaned_html: str
    plain_text: str | None
    branch_fallback: bool
    stripped_images: list[StrippedImage]
    remaining_cids: set[str]
    fallback_plain_text: str = ""
    plain_parts: tuple[str, ...] = ()
    visible_html: bool = False


def _needs_segment_resolution(segments: tuple[SequentialBodySegment, ...], options: ConvertOptions) -> bool:
    """Whether what is shown of the parts depends on filtering each part on its own."""
    if not segments:
        return False
    if options.strip_hidden_text and any(segment.kind == "plain" for segment in segments):
        return True
    return any(segment.fallbacks or segment.fallback_plain for segment in segments)


_NON_VISIBLE_UNICODE_CATEGORIES = frozenset({"Cf", "Cc", "Cs", "Zl", "Zp", "Zs"})
_CODE_IMAGE_DROPPING_TAGS = frozenset({"code", "pre"})


def _has_visible_text(text: str) -> bool:
    """Return True if ``text`` contains any non-whitespace, non-format-control character."""
    return any(
        not ch.isspace() and unicodedata.category(ch) not in _NON_VISIBLE_UNICODE_CATEGORIES
        for ch in text
    )


def _inside_code_or_pre(node: Any) -> bool:
    parent = node.parent
    while parent is not None:
        if parent.tag in _CODE_IMAGE_DROPPING_TAGS:
            return True
        parent = parent.parent
    return False


def _without_title(filtered: str, cleaned: str, *, strip_hidden: bool) -> tuple[str, str]:
    """``cleaned`` without the text of a document title, and the body text of ``filtered``."""
    tree = parse_html(filtered)
    body = tree.body
    source_text = body.text(separator=" ") if body is not None else ""
    if body is not None and tree.head is not None and tree.head.css_first("title") is not None:
        drop_foreign_raw_text(tree, filtered)
        cleaned = sanitize_html(body.html or "")
        if strip_hidden:
            cleaned = _clean_sanitized_html(cleaned, None)
    return cleaned, source_text


def _renders_visibly(cleaned: str) -> bool:
    """Whether the Markdown of sanitized HTML has anything to see, such as a rule or a link without text."""
    if not cleaned.strip():
        return False
    try:
        return _has_visible_text(html_to_markdown(cleaned, already_sanitized=True).markdown)
    except RuntimeError:
        return False


def _visible_html_content(filtered: str, cleaned: str, *, strip_hidden: bool) -> tuple[bool, str, str]:
    """Whether a reader sees anything of one HTML part, and its text in two spellings.

    ``filtered`` is the part before sanitization and ``cleaned`` the part as
    rendered. A document title is no body content, though the sanitizer keeps
    its text. The first text is that of the rendered part, the second that of
    the source, where a tag the sanitizer drops still separates words.
    """
    cleaned, source_text = _without_title(filtered, cleaned, strip_hidden=strip_hidden)
    shown = parse_html(cleaned)
    text = shown.body.text(separator=" ") if shown.body is not None else ""
    visible = _has_visible_text(text) or any(
        _has_visible_text(img.attributes.get("alt") or "")
        or (not _inside_code_or_pre(img) and bool((img.attributes.get("src") or "").strip()))
        for img in shown.css("img")
    )
    return visible, text, source_text


def _resolve_sequential_body(
    parsed: ParsedEmail,
    options: ConvertOptions,
    hidden_text_stats: HiddenTextStats | None,
    *,
    preserve_cid_images: bool,
) -> _SequentialBody:
    """Filter each consecutive body part on its own and choose what is shown, in MIME order.

    A ``multipart/alternative`` branch with nothing visible left is replaced by
    its ``text/plain`` alternative (resolved bottom-up from innermost to
    outermost). A plain part that repeats the visible text of an HTML part is a
    mislabelled alternative and is left out.
    """
    segments = parsed.sequential_body_segments
    counted_parts: set[int] = set()

    def clean_plain(text: str, *, part_id: int | None, in_text_body: bool) -> str:
        if hidden_text_stats is None:
            return text
        found = HiddenTextStats()
        cleaned = _clean_plain_body(text, found)
        # The caller counts what it removes from ``text_body``; count only parts
        # not already present in ``text_body``, and count each part at most once.
        if found.count and not in_text_body:
            if part_id is None or part_id not in counted_parts:
                if part_id is not None:
                    counted_parts.add(part_id)
                hidden_text_stats.count += found.count
                hidden_text_stats.reasons.update(found.reasons)
        return cleaned

    def segment_alternatives(segment: SequentialBodySegment) -> tuple[int, ...]:
        if segment.alternatives:
            return segment.alternatives
        return (segment.alternative,) if segment.alternative is not None else ()

    def segment_candidates(segment: SequentialBodySegment) -> tuple[SequentialFallbackCandidate, ...]:
        if segment.fallbacks:
            return segment.fallbacks
        if segment.fallback_plain:
            alt_id = segment.alternative if segment.alternative is not None else -1
            return (
                SequentialFallbackCandidate(
                    alt_id,
                    ((SequentialFallbackPart(segment.fallback_plain, -1, in_text_body=True),),),
                ),
            )
        return ()

    stripped_images: list[StrippedImage] = []
    plain_parts: dict[int, str] = {}
    html_parts: dict[int, tuple[str, str, bool, set[str]]] = {}
    rendered_texts: set[str] = set()
    source_texts: dict[str, set[str]] = {}
    visible_branches: set[int] = set()
    candidates_by_alt: dict[int, SequentialFallbackCandidate] = {}
    enclosing_by_alt: dict[int, set[int]] = {}

    for index, segment in enumerate(segments):
        alts = segment_alternatives(segment)
        for pos, alt in enumerate(alts):
            if pos + 1 < len(alts):
                enclosing_by_alt.setdefault(alt, set()).update(alts[pos + 1:])
        for candidate in segment_candidates(segment):
            candidates_by_alt.setdefault(candidate.alternative, candidate)
        if segment.kind == "plain":
            plain_parts[index] = clean_plain(
                segment.text, part_id=segment.part_id, in_text_body=segment.in_text_body,
            )
            if _has_visible_text(plain_parts[index]):
                visible_branches.update(alts)
            continue
        if not segment.text.strip():
            html_parts[index] = "", "", False, set()
            continue
        filtered, stripped, cids = _filter_body_html(
            segment.text, options, hidden_text_stats, preserve_cid_images=preserve_cid_images,
        )
        stripped_images.extend(stripped)
        sanitized = sanitize_html(filtered)
        cleaned = _clean_sanitized_html(sanitized, hidden_text_stats) if hidden_text_stats is not None else sanitized
        visible, text, source_text = _visible_html_content(
            filtered, cleaned, strip_hidden=hidden_text_stats is not None,
        )
        html_parts[index] = sanitized, cleaned, visible, cids
        if visible:
            rendered_texts.add(_comparable_text(text))
            source_texts.setdefault(_comparable_text(source_text), set()).add("".join(text.split()).casefold())
            visible_branches.update(alts)

    # Resolve alternatives bottom-up (innermost alternative IDs first), caching
    # each alternative's cleaned fallback once. A resolved inner fallback keeps
    # enclosing alternatives visible; an empty-after-clean inner fallback leaves
    # enclosing alternatives free to substitute.
    replaced_text: dict[int, str] = {}
    replaced_parts: dict[int, list[str]] = {}
    for alt_id in sorted(candidates_by_alt):
        if alt_id in visible_branches:
            continue
        candidate = candidates_by_alt[alt_id]
        resolved = ""
        cleaned_parts: list[str] = []
        for branch_parts in candidate.branches:
            cleaned_parts = [
                cleaned
                for part in branch_parts
                if _has_visible_text(cleaned := clean_plain(
                    part.text, part_id=part.part_id, in_text_body=part.in_text_body,
                ))
            ]
            if cleaned_parts:
                resolved = _join_other_texts(cleaned_parts)
                break
        if _has_visible_text(resolved):
            replaced_text[alt_id] = resolved
            replaced_parts[alt_id] = cleaned_parts
            visible_branches.update(enclosing_by_alt.get(alt_id, ()))

    def repeats_html(text: str) -> bool:
        comparable = _comparable_text(text)
        # The source spelling counts only if all of it is rendered too.
        return comparable in rendered_texts or "".join(text.split()).casefold() in source_texts.get(comparable, ())

    # Each shown part as (kind, text to render, HTML with its cid: references as sent).
    shown: list[tuple[str, str, str]] = []
    remaining_cids: set[str] = set()
    emitted_replacements: set[int] = set()
    branch_fallback = bool(replaced_text)
    any_visible_html = False
    shown_plain_parts: list[str] = []
    for index, segment in enumerate(segments):
        replaced_alt = next((alt for alt in segment_alternatives(segment) if alt in replaced_text), None)
        if replaced_alt is not None:
            if replaced_alt not in emitted_replacements:
                emitted_replacements.add(replaced_alt)
                shown.append(("plain", replaced_text[replaced_alt], ""))
                shown_plain_parts.extend(replaced_parts[replaced_alt])
            continue
        if segment.kind == "plain":
            text = plain_parts[index]
            if text.strip() and not repeats_html(text):
                shown.append(("plain", text, ""))
                shown_plain_parts.append(text)
            continue
        sanitized, cleaned, visible, cids = html_parts[index]
        any_visible_html = any_visible_html or visible
        remaining_cids |= cids
        if cleaned.strip():
            shown.append(("html", cleaned, sanitized))

    shown_plain = _join_other_texts([text for kind, text, _source in shown if kind == "plain"])
    plain_text: str | None
    if branch_fallback and not any_visible_html:
        plain_text = shown_plain
    elif not any_visible_html and parsed.selected_body_kind != "html":
        plain_text = shown_plain
    else:
        plain_text = None

    return _SequentialBody(
        html="\n".join(
            text if kind == "html" else sanitize_html(_plain_text_as_html(text)) for kind, text, _source in shown
        ),
        uncleaned_html="\n".join(source for kind, _text, source in shown if kind == "html"),
        plain_text=plain_text,
        branch_fallback=branch_fallback,
        stripped_images=stripped_images,
        remaining_cids=remaining_cids,
        fallback_plain_text=shown_plain,
        plain_parts=tuple(shown_plain_parts),
        visible_html=any_visible_html,
    )


# The warning for each kind of omission notice.
_OMISSION_WARNINGS = {
    "smime_encrypted": "encrypted_body_unreadable",
    "openpgp_encrypted": "encrypted_body_unreadable",
    "unknown_encrypted": "encrypted_body_unreadable",
    "smime_compressed": "smime_compressed_unreadable",
    "smime_unreadable": "smime_opaque_unreadable",
    "openpgp_inline": "inline_pgp_encrypted",
    "amp_only": "amp_only_no_static_fallback",
    "tnef_unreadable": "tnef_unreadable",
}
_OMISSION_MESSAGES = {
    "encrypted_body_unreadable": (
        "encrypted part(s) were not decrypted; "
        "when recoverable, the original ciphertext is kept as an attachment"
    ),
    "smime_opaque_unreadable": (
        "S/MIME package(s) could not be read as a signed message; "
        "when recoverable, the original bytes are kept as an attachment"
    ),
    "smime_compressed_unreadable": (
        "compressed S/MIME part(s) were not decompressed; "
        "when recoverable, the original bytes are kept as an attachment"
    ),
    "amp_only_no_static_fallback": (
        "AMP HTML part(s) had no static HTML or plain-text body to show; "
        "when recoverable, the original AMP is kept as an attachment"
    ),
    "inline_pgp_encrypted": "plain-text body part(s) hold only an inline OpenPGP message, which was not decrypted",
}


def _leaf_is_visible(leaf: OutlineLeaf, options: ConvertOptions, *, preserve_cid_images: bool) -> bool:
    """Whether anything of a piece of content is shown with these options, were it shown on its own."""
    if leaf.kind == "other":
        return True
    if leaf.kind == "plain":
        return _has_visible_text(clean_text(leaf.text, context="body") if options.strip_hidden_text else leaf.text)
    return _shows_html(leaf.text, options, preserve_cid_images=preserve_cid_images)[0]


def _shows_html(
    html: str, options: ConvertOptions, *, preserve_cid_images: bool, standalone: bool = False,
    hidden_text_stats: HiddenTextStats | None = None,
) -> tuple[bool, list[StrippedImage], set[str]]:
    """Whether a reader sees anything of an HTML body with these options, and what the image filter found."""
    if not html.strip():
        return False, [], set()
    stats = None
    if options.strip_hidden_text:  # Without stats to fill, it is counted where the body is filtered.
        stats = HiddenTextStats() if hidden_text_stats is None else hidden_text_stats
    filtered, stripped, remaining = _filter_body_html(html, options, stats, preserve_cid_images=preserve_cid_images)
    cleaned = sanitize_html(filtered)
    if stats is not None:
        cleaned = _clean_sanitized_html(cleaned, None)
    visible = _visible_html_content(filtered, cleaned, strip_hidden=stats is not None)[0]
    if not visible and standalone:
        visible = _renders_visibly(_without_title(filtered, cleaned, strip_hidden=stats is not None)[0])
    return visible, stripped, remaining


def _with_rendered_security(
    parsed: ParsedEmail,
    options: ConvertOptions,
    *,
    html_visible: bool,
    plain_parts: Sequence[str],
    preserve_cid_images: bool,
    removed_cids: Collection[str] = (),
) -> ParsedEmail:
    """``parsed`` with the scopes, AMP fallback and notices that match the body as rendered.

    ``plain_parts`` holds each plain-text part in the rendered body, and
    ``html_visible`` tells whether it also shows HTML. The attachments with one of
    ``removed_cids`` were removed with the images that named them.
    """
    visible_plain = [part for part in plain_parts if _has_visible_text(part)]
    armored = sum(
        is_inline_pgp_message(clean_text(part, context="body") if options.strip_hidden_text else part)
        for part in visible_plain
    )
    outline = parsed.security_outline
    if outline is None and not armored and not parsed.security_parts:
        return parsed
    amp_info = parsed.amp_info
    # Inline armor is found again below, in the text that was rendered.
    security = [part for part in parsed.security_parts if part.wrapper != "inline_armor"]
    notices = [notice for notice in parsed.omission_notices if notice.kind != "openpgp_inline"]
    if outline is not None:
        leaves = outline.leaves
        seen: dict[int, bool] = {}

        def is_removed(leaf: OutlineLeaf) -> bool:
            return bool(removed_cids and leaf.content_id) and (
                clean_identifier(leaf.content_id) if options.strip_hidden_text else leaf.content_id
            ) in removed_cids

        def visible(index: int) -> bool:
            if index not in seen:
                leaf = leaves[index]
                seen[index] = not is_removed(leaf) and _leaf_is_visible(
                    leaf, options, preserve_cid_images=preserve_cid_images,
                )
            return seen[index]

        scopes = resolved_scopes(outline.covers, len(leaves), visible)
        security = [replace(part, scope=scope) for part, scope in zip(security, scopes, strict=True)]
        notices, fallbacks = resolved_amp(
            outline, visible, "html" if html_visible else "plain" if visible_plain else "none",
        )
        if amp_info is not None and fallbacks:
            amp_info = replace(amp_info, fallback=fallbacks[0])
        other_content = any(leaf.kind == "other" and visible(index) for index, leaf in enumerate(leaves))
    else:
        other_content = bool(parsed.attachments)
    sole = len(visible_plain) == 1 and not html_visible and not other_content
    for _ in range(armored):
        security.append(SecurityPart(
            "openpgp", "encrypted", "message" if sole else "part", wrapper="inline_armor", readable=False,
        ))
        notices.append(OmissionNotice("openpgp_inline"))
    return replace(
        parsed, security_parts=security, amp_info=amp_info, omission_notices=notices, _source_resolved=True,
    )


def _body_as_shown(
    parsed: ParsedEmail, options: ConvertOptions, hidden_text_stats: HiddenTextStats, *, preserve_cid_images: bool,
) -> tuple[bool, Sequence[str], list[StrippedImage], set[str]]:
    """Whether the body shows HTML with these options, and its plain-text parts as sent.

    Then the images that the filter took out of it, and the ``cid:`` targets of those it left.
    """
    all_plain_parts: Sequence[str] = parsed.text_body_parts or (parsed.text_body,)
    fallback_parts: Sequence[str] = all_plain_parts
    if parsed.fallback_text_body is not None:
        fallback_parts = parsed.fallback_text_body_parts or (parsed.fallback_text_body,)
    if _needs_segment_resolution(parsed.sequential_body_segments, options):
        sequential = _resolve_sequential_body(
            parsed, options, hidden_text_stats, preserve_cid_images=preserve_cid_images,
        )
        return (
            sequential.visible_html, sequential.plain_parts, sequential.stripped_images, sequential.remaining_cids,
        )
    if parsed.selected_body_kind == "html":
        html_visible, stripped_images, remaining = _shows_html(
            parsed.html_body or "", options, preserve_cid_images=preserve_cid_images, standalone=True,
            hidden_text_stats=hidden_text_stats,
        )
        return html_visible, () if html_visible else fallback_parts, stripped_images, remaining
    return False, fallback_parts if parsed.empty_html_alternative else all_plain_parts, [], set()


def _with_tnef_body(
    parsed: ParsedEmail, options: ConvertOptions, hidden_text_stats: HiddenTextStats | None, *,
    preserve_cid_images: bool,
) -> tuple[ParsedEmail, list[StrippedImage], list[OmissionNotice]]:
    """``parsed`` with a body from its TNEF containers, when its own shows nothing with these options.

    Then the images taken out of the body that was replaced, and a notice for each
    container whose content is missing. A visible body is never changed. A message
    attached in a container has bodies from it too, but no ``tnef_info``.
    """
    info = parsed.tnef_info
    unreadable = () if info is None else info.unreadable
    if not (parsed.tnef_bodies or unreadable):
        return parsed, [], []
    found = HiddenTextStats()
    html_visible, plain_parts, stripped_images, _remaining = _body_as_shown(
        parsed, options, found, preserve_cid_images=preserve_cid_images,
    )

    def shows_text(text: str, stats: HiddenTextStats | None = None) -> bool:
        return _has_visible_text(clean_text(text, stats, context="body") if options.strip_hidden_text else text)

    if html_visible or any([shows_text(part, found) for part in plain_parts]):
        return parsed, [], []
    if _needs_segment_resolution(parsed.sequential_body_segments, options) and _renders_visibly(
        _resolve_sequential_body(parsed, options, HiddenTextStats(), preserve_cid_images=preserve_cid_images).html,
    ):
        return parsed, [], []

    notices = [OmissionNotice("tnef_unreadable", ref) for ref in unreadable]
    for body in parsed.tnef_bodies:
        for source, content in body.candidates():
            is_html = source in {"html", "rtf_html"}
            if not (
                _shows_html(content, options, preserve_cid_images=preserve_cid_images, standalone=True)[0]
                if is_html else shows_text(content)
            ):
                continue
            if hidden_text_stats is not None:
                hidden_text_stats.count += found.count
                hidden_text_stats.reasons |= found.reasons
            kind = "html" if is_html else "plain"
            return replace(
                parsed,
                html_body=content if is_html else None,
                text_body=next(filter(shows_text, body.texts()), "") if is_html else content,
                text_body_parts=(),
                fallback_text_body=None,
                fallback_text_body_parts=(),
                sequential_body_segments=(),
                empty_html_alternative=False,
                empty_html_only=False,
                selected_body_kind=kind,
                body_candidates=[BodyCandidate(kind, content, "tnef")],
                defects=_with_body_defects(parsed),
                tnef_info=None if info is None else replace(info, body_fallback=source),
                _source_resolved=True,
            ), stripped_images, notices
    if parsed._tnef_smime_fallback is not None and (smime_parsed := parsed._tnef_smime_fallback()) is not None:
        if hidden_text_stats is not None:
            hidden_text_stats.count += found.count
            hidden_text_stats.reasons |= found.reasons
        merged_defects = _with_body_defects(parsed)
        seen_codes = {defect.code for defect in merged_defects}
        merged_defects.extend(defect for defect in smime_parsed.defects if defect.code not in seen_codes)
        return replace(
            smime_parsed,
            source=parsed.source,
            attachment_ref=parsed.attachment_ref,
            defects=merged_defects,
            _source_resolved=True,
        ), stripped_images, notices
    notices += [OmissionNotice("tnef_unreadable", body.attachment) for body in parsed.tnef_bodies if body.damaged]
    return replace(parsed, defects=_with_body_defects(parsed), _source_resolved=True), [], notices


def _with_body_defects(parsed: ParsedEmail) -> list[PartDefect]:
    """The defects of ``parsed`` and those found while its TNEF bodies were read, one for each code."""
    defects = list(parsed.defects)
    codes = {defect.code for defect in defects}
    for defect in (defect for body in parsed.tnef_bodies for defect in body.defects):
        if defect.code not in codes:
            codes.add(defect.code)
            defects.append(defect)
    return defects


def security_as_rendered(parsed: ParsedEmail) -> None:
    """Fill in the security, AMP and omission fields of ``parsed`` as the default options render it.

    A conversion finds them again for its own options. Nothing is rendered here.
    """
    options = ConvertOptions()
    html_visible, plain_parts, stripped_images, remaining = _body_as_shown(
        parsed, options, HiddenTextStats(), preserve_cid_images=False,
    )
    plain_parts = [clean_text(part, context="body") for part in plain_parts]
    stripped_cids, remaining_cids = _stripped_content_ids(parsed, stripped_images, remaining)
    stripped_cids = {clean_identifier(cid) for cid in stripped_cids - remaining_cids}
    as_cleaned = _clean_content_ids(parsed) if stripped_cids else parsed
    if stripped_cids:
        as_cleaned = _exclude_stripped_inline_attachments(as_cleaned, stripped_cids=stripped_cids)
    rendered = _with_rendered_security(
        as_cleaned, options, html_visible=html_visible, plain_parts=plain_parts, preserve_cid_images=False,
        removed_cids=_removable_cids(as_cleaned, stripped_cids),
    )
    parsed.security_parts = rendered.security_parts
    parsed.amp_info = rendered.amp_info
    parsed.omission_notices = rendered.omission_notices


def _omission_codes(parsed: ParsedEmail) -> Counter[str]:
    return Counter(_OMISSION_WARNINGS[notice.kind] for notice in parsed.omission_notices)


def _omission_warnings(codes: Counter[str], *, attached: bool = False) -> list[dict[str, str]]:
    """One warning per code, counting the omissions of the message or of its attached messages."""
    where = "in attached messages: " if attached else ""
    return [
        {"code": code, "message": f"{where}{count} {_OMISSION_MESSAGES[code]}", "severity": "warning"}
        for code, count in codes.items()
        if code in _OMISSION_MESSAGES  # Parsing has reported an unreadable TNEF container already.
    ]


def _build_pipeline_snapshot(
    source: Path,
    options: ConvertOptions,
    *,
    include_attachment_payloads: bool = True,
    parsed: ParsedEmail | None = None,
    _reports: _ReportContext | None = None,
    preserve_stripped_inline_attachments: bool = False,
    preserve_cid_images: bool = False,
    _source_display_name: str | None = None,
    attachment_extractor: AttachmentExtractor | None = None,
    as_bundle_files: bool = False,
) -> tuple[ConvertResult, ParsedEmail, RenderedMarkdown, dict[str, Any] | None, ThreadedContent]:
    """Run normalization once, also returning the pre-render zones.

    A supplied ParsedEmail comes from the shared MIME parser. Conversion callers
    still use the four-value compatibility wrapper below. Neither path writes.
    ``_reports`` is set only for an attached message rendered inside another.

    Two flags protect inline images whose source file the caller deletes:
    ``preserve_stripped_inline_attachments`` keeps the attachment of a stripped
    ``cid:`` image (the image itself is still removed, never embedded), and
    ``preserve_cid_images`` keeps the ``cid:`` images so they can be embedded.

    ``_source_display_name`` replaces the file name as the front matter
    ``source``. It is untrusted, and is cleaned and counted like a header value.

    ``attachment_extractor`` reads ``parsed.attachment_parts``, so ``parsed`` must
    have the payloads of its types, also when ``include_attachment_payloads`` is
    false because no attachment file is written or returned. Its sections name the
    attachments as declared, or with ``as_bundle_files`` as the files of a bundle.
    """
    if parsed is None:
        resolved_source = source.resolve()
        with _open_regular_file(resolved_source) as (handle, opened):
            raw = _read_open_source(resolved_source, handle, opened)
        parsed = _parse_source_bytes(
            raw, source=resolved_source, options=options, include_attachment_payloads=include_attachment_payloads,
        )
        del raw
    referenced_attachments = len(parsed.attachments)
    if include_attachment_payloads and len(parsed.attachment_parts) != referenced_attachments:
        # Keep the original reference count for discard diagnostics, but only
        # list files for which the parser actually recovered bytes, and names
        # that never had any.
        slot_kinds = (
            [kind for kind in parsed._attachment_slot_kinds if kind in ("part", "meta")]
            if len(parsed._attachment_slot_kinds) == referenced_attachments
            else []
        )
        parsed = replace(
            parsed,
            attachments=_names_with_bytes_or_none_expected(parsed),
            _attachment_slot_kinds=slot_kinds,
            _source_resolved=True,
        )

    # Hidden-text stats carry a count and reason labels only, never content.
    hidden_text_stats = HiddenTextStats() if options.strip_hidden_text else None
    parsed, replaced_images, tnef_notices = _with_tnef_body(
        parsed, options, hidden_text_stats, preserve_cid_images=preserve_cid_images,
    )
    stripped_images: list[StrippedImage] = []
    filtered_html_body = parsed.html_body
    remaining_cids: set[str] = set()
    # Consecutive parts are filtered one by one when what is shown depends on it.
    sequential: _SequentialBody | None = None
    if _needs_segment_resolution(parsed.sequential_body_segments, options):
        sequential = _resolve_sequential_body(
            parsed, options, hidden_text_stats, preserve_cid_images=preserve_cid_images,
        )
    if sequential is not None:
        filtered_html_body = sequential.html
        stripped_images = sequential.stripped_images
        remaining_cids = sequential.remaining_cids
    elif filtered_html_body:
        filtered_html_body, stripped_images, remaining_cids = _filter_body_html(
            filtered_html_body, options, hidden_text_stats, preserve_cid_images=preserve_cid_images,
        )
    stripped_images = [*replaced_images, *stripped_images]
    if hidden_text_stats is not None and parsed.text_body:
        if parsed.text_body_parts:
            cleaned_text_body = keep_literal_quotes(
                "\n".join, [_clean_plain_body(part, hidden_text_stats) for part in parsed.text_body_parts],
            )
        else:
            cleaned_text_body = _clean_plain_body(parsed.text_body, hidden_text_stats)
        if parsed.fallback_text_body is None:
            cleaned_fallback_text = None
        elif parsed.fallback_text_body_parts:
            cleaned_fallback_text = keep_literal_quotes(
                "\n".join, [_clean_plain_body(part) for part in parsed.fallback_text_body_parts],
            )
        else:
            cleaned_fallback_text = _clean_plain_body(parsed.fallback_text_body)
        if (
            cleaned_text_body != parsed.text_body
            or cleaned_fallback_text != parsed.fallback_text_body
        ):
            parsed = replace(
                parsed,
                text_body=cleaned_text_body,
                fallback_text_body=cleaned_fallback_text,
                _source_resolved=True,
            )
    if hidden_text_stats is not None:
        # Every reader of subject, sender and headers (front matter, output
        # name, conversion result) reads this parsed object.
        # Runs are counted once, in the headers they were decoded from.
        # Threading keys (Message-ID, In-Reply-To, References) get identifier
        # rules, so a reply and its parent still pair after cleaning.
        cleaned_headers = clean_headers(parsed.headers, hidden_text_stats)
        cleaned_subject = clean_text(parsed.subject, context="header")
        cleaned_sender = clean_text(parsed.sender, context="header")
        if (cleaned_headers, cleaned_subject, cleaned_sender) != (parsed.headers, parsed.subject, parsed.sender):
            parsed = replace(
                parsed,
                headers=cleaned_headers,
                subject=cleaned_subject,
                sender=cleaned_sender,
                _source_resolved=True,
            )
        if any(part.micalg for part in parsed.security_parts):
            parsed = replace(
                parsed,
                security_parts=[
                    replace(part, micalg=clean_text(part.micalg, hidden_text_stats, context="header"))
                    if part.micalg else part
                    for part in parsed.security_parts
                ],
                _source_resolved=True,
            )
        if parsed.source_metadata:
            parsed = replace(
                parsed,
                source_metadata=_clean_source_metadata(parsed.source_metadata, hidden_text_stats),
                _source_resolved=True,
            )
        if _source_display_name is not None:
            _source_display_name = clean_text(_source_display_name, hidden_text_stats, context="header")
    # Name each stripped or surviving reference by the Content-ID it matches
    # in the original inventory, so "CID:" and "%40" spellings remove or keep
    # the right part while unresolved stripped references never acquire a match
    # after identifier cleaning.
    content_ids = _message_content_ids(parsed)
    stripped_cids, remaining_cids = _stripped_content_ids(parsed, stripped_images, remaining_cids)
    if stripped_cids and filtered_html_body:
        # A body image may share a CID with a removed signature image.
        stripped_cids -= remaining_cids

    # Sanitize the filtered HTML once here; downstream helpers that consume this
    # exact unmodified string pass already_sanitized=True. Reconstructed or
    # mutated HTML fragments must keep already_sanitized=False.
    # The parts of a sequential body are already sanitized and cleaned.
    if sequential is not None:
        sanitized_html_body: str | None = sequential.uncleaned_html
    else:
        sanitized_html_body = sanitize_html(filtered_html_body) if filtered_html_body else filtered_html_body
    if hidden_text_stats is not None:
        # Clean outer Content-IDs and establish cleaned-ID ambiguity BEFORE
        # excluding stripped signature attachments so a stripped attachment
        # cannot hide a collision with another outer part.
        needs_cid_clean = bool(sanitized_html_body and has_invisible_candidates(sanitized_html_body)) or any(
            has_invisible_candidates(cid) for cid in content_ids
        )
        if needs_cid_clean:
            raw_html_cids = _extract_html_cids(sanitized_html_body or "")
            parsed = _clean_content_ids(parsed, raw_html_cids=raw_html_cids)
        if stripped_cids:
            stripped_cids = {clean_identifier(cid) for cid in stripped_cids} - {
                clean_identifier(cid) for cid in remaining_cids
            }
    removed_cids: set[str] = set()
    if stripped_cids and not preserve_stripped_inline_attachments:
        removed_cids = _removable_cids(parsed, stripped_cids)
        parsed = _exclude_stripped_inline_attachments(parsed, stripped_cids=stripped_cids)
    if sequential is not None:
        sanitized_html_body = sequential.html
    elif hidden_text_stats is not None and sanitized_html_body:
        sanitized_html_body = _clean_sanitized_html(sanitized_html_body, hidden_text_stats)

    # A plain alternative replaced an HTML branch. Without visible HTML beside it
    # the body takes the plain-text path below.
    branch_fallback = sequential is not None and sequential.branch_fallback
    sequential_plain_text = sequential.plain_text if sequential is not None else None

    raw_html: str | None = None
    threaded: ThreadedContent | None = None
    diagnostics: dict[str, Any] | None = None
    html_failure_message: str | None = None
    html_warnings: list[dict[str, str]] = []

    # A body that is only one pre of text is a plain-text message in an HTML
    # wrapper: it takes the plain-text path below, given the pre text.
    render_html_body = parsed.selected_body_kind == "html" and sequential_plain_text is None
    # Each plain-text part in the rendered body, and whether that shows HTML too.
    all_plain_parts = parsed.text_body_parts or (parsed.text_body,)
    plain_parts: Sequence[str] = ()
    if sequential is not None:
        plain_parts = sequential.plain_parts
    elif render_html_body:
        plain_parts = [segment.text for segment in parsed.sequential_body_segments if segment.kind == "plain"]
    else:
        plain_parts = all_plain_parts
    html_visible = sequential.visible_html if sequential is not None else render_html_body
    if html_visible and sequential is None and plain_parts and (
        parsed.security_outline is not None or any(map(is_inline_pgp_message, plain_parts))
    ):
        # The body was composed of HTML and plain parts, and the plain ones alone may be left of it.
        html_visible = any(
            segment.kind == "html" and _shows_html(
                segment.text, options, preserve_cid_images=preserve_cid_images,
            )[0]
            for segment in parsed.sequential_body_segments
        )
    pre_text = pre_only_text(sanitized_html_body or "") if render_html_body else None

    if render_html_body and pre_text is None:
        try:
            threaded, raw_html, html_context = _threaded_content_from_conversation(
                parsed,
                options,
                filtered_html_body=sanitized_html_body,
                stripped_cids=stripped_cids,
                html_warnings=html_warnings,
                already_sanitized=True,
            )
        except RuntimeError as exc:
            html_context = None
            html_failure_message = str(exc)
        if html_context is not None:
            diagnostics = _build_diagnostics_summary(
                parsed,
                segmentation_path=html_context["segmentation_path"],
                client_hint=html_context["client_hint"],
                confidence="low" if branch_fallback else html_context["confidence"],
                fallback_used="empty_visible_html_plain_text_fallback" if branch_fallback else None,
                warnings=(
                    [_empty_visible_html_fallback_warning(), *html_warnings] if branch_fallback else html_warnings
                ),
            )

    if threaded is None:
        quote_patterns: set[str] = set()
        fallback_plain_text = (
            parsed.fallback_text_body if parsed.fallback_text_body is not None else parsed.text_body
        )
        fallback_plain_parts = (
            parsed.fallback_text_body_parts or (parsed.fallback_text_body,)
            if parsed.fallback_text_body is not None else all_plain_parts
        )
        text_for_threading = parsed.text_body
        threading_source_kind = "plain"
        segmentation_path = "plain_fallback"
        client_hint = "generic"
        confidence = "medium"
        fallback_used = "plain_text_reply_parser" if parsed.selected_body_kind != "html" else None
        diagnostics_selected_body: str | None = None
        diagnostics_warnings: list[dict[str, str]] = []
        html_repair_available = False
        repaired_html_after_panic = False
        path_b_cid_tag = ""
        path_b_slot_map: dict[str, str] = {}

        if sequential_plain_text is not None:
            if branch_fallback:
                diagnostics_selected_body = "html"
            text_for_threading = sequential_plain_text
            if options.include_raw_html and parsed.selected_body_kind == "html":
                raw_html = sanitized_html_body
        elif pre_text is not None:
            text_for_threading = pre_text
            raw_html = sanitized_html_body if options.include_raw_html else None
        elif parsed.selected_body_kind == "html":
            html_result = None
            sanitized_for_fallback = sanitized_html_body or ""
            if filtered_html_body:
                if html_failure_message is None:
                    deferred_cid_state: dict[str, Any] = {}
                    try:
                        html_result = _html_to_markdown_with_cids(
                            sanitized_for_fallback,
                            parsed,
                            options,
                            stripped_cids,
                            include_raw_html=options.include_raw_html,
                            already_sanitized=True,
                            detect_quotes=True,
                            deferred_cid_state=deferred_cid_state,
                        )
                    except RuntimeError as exc:
                        html_failure_message = str(exc)
                    else:
                        path_b_cid_tag = str(deferred_cid_state.get("tag") or "")
                        path_b_slot_map = dict(deferred_cid_state.get("slot_map") or {})
                if html_failure_message is not None:
                    html_repair_available = _call_with_optional_flags(
                        html_has_italic_nodes,
                        _DEFAULT_HTML_HAS_ITALIC_NODES,
                        sanitized_for_fallback,
                        already_sanitized=True,
                    )
                if html_failure_message is not None and options.allow_html_repair_on_panic and html_repair_available:
                    original_failure_message = html_failure_message
                    path_b_cid_tag = ""
                    path_b_slot_map = {}
                    deferred_cid_state = {}
                    try:
                        repaired_html = _call_with_optional_flags(
                            unwrap_italic_tags,
                            _DEFAULT_UNWRAP_ITALIC_TAGS,
                            sanitized_for_fallback,
                            already_sanitized=True,
                        )
                        html_result = _html_to_markdown_with_cids(
                            repaired_html,
                            parsed,
                            options,
                            stripped_cids,
                            include_raw_html=options.include_raw_html,
                            already_sanitized=False,
                            detect_quotes=True,
                            deferred_cid_state=deferred_cid_state,
                        )
                    except RuntimeError:
                        pass
                    else:
                        html_failure_message = None
                        repaired_html_after_panic = True
                        path_b_cid_tag = str(deferred_cid_state.get("tag") or "")
                        path_b_slot_map = dict(deferred_cid_state.get("slot_map") or {})
                        diagnostics_warnings.append(_html_repair_warning(original_failure_message))

            if html_failure_message is not None:
                panic_plain_text = parsed.text_body
                if (
                    not panic_plain_text.strip()
                    and sequential is not None
                    and sequential.fallback_plain_text.strip()
                ):
                    panic_plain_text = sequential.fallback_plain_text
                plain_text_available = bool(panic_plain_text.strip())
                if not options.allow_fallback_on_html_error or not plain_text_available:
                    raise HtmlMarkdownFailure(
                        html_failure_message,
                        plain_text_fallback_available=plain_text_available,
                        html_repair_available=html_repair_available,
                    )
                text_for_threading = panic_plain_text
                html_visible = False
                if panic_plain_text == parsed.text_body:
                    plain_parts = all_plain_parts
                raw_html = sanitized_for_fallback if options.include_raw_html else None
                client_hint = "generic"
                confidence = "low"
                fallback_used = "html_failure_plain_text_fallback"
                diagnostics_warnings.append(_html_failure_warning(html_failure_message))
            else:
                if html_result is not None:
                    diagnostics_warnings.extend(html_result.warnings)
                    raw_html = html_result.raw_html
                elif options.include_raw_html:
                    raw_html = sanitized_for_fallback
                if html_result is not None and html_result.markdown.strip():
                    text_for_threading = html_result.markdown
                    threading_source_kind = "html"
                    quote_patterns = html_result.quote_patterns
                    if quote_patterns:
                        segmentation_path = "plain_fallback"
                        client_hint = _client_hint_from_quote_patterns(quote_patterns)
                        confidence = "medium" if repaired_html_after_panic else "low"
                        fallback_used = (
                            "html_markdown_panic_repaired" if repaired_html_after_panic else "plain_text_reply_parser"
                        )
                    else:
                        segmentation_path = "html"
                        client_hint = "generic"
                        confidence = "medium"
                        fallback_used = "html_markdown_panic_repaired" if repaired_html_after_panic else None
                elif fallback_plain_text.strip():
                    # Selected HTML produced no visible Markdown (blank HTML or
                    # all content hidden/stripped) while a text/plain alternative
                    # exists. Preserve fallback compatibility while explicitly
                    # reporting the rendered-source substitution.
                    text_for_threading = fallback_plain_text
                    html_visible, plain_parts = False, fallback_plain_parts
                    threading_source_kind = "plain"
                    segmentation_path = "plain_fallback"
                    client_hint = "generic"
                    confidence = "low"
                    fallback_used = "empty_visible_html_plain_text_fallback"
                    diagnostics_warnings.append(_empty_visible_html_fallback_warning())
                else:
                    text_for_threading = ""
                    threading_source_kind = "html"
                    segmentation_path = "html"
                    client_hint = "generic"
                    confidence = "medium"
                    fallback_used = "html_markdown_panic_repaired" if repaired_html_after_panic else None
        elif parsed.empty_html_alternative:
            # A multipart/alternative message selected an empty or whitespace-
            # only text/html part; render only the selected branch's plain
            # fallback (never an unselected alternative branch).
            diagnostics_selected_body = "html"
            plain_parts = fallback_plain_parts
            if fallback_plain_text.strip():
                text_for_threading = fallback_plain_text
                segmentation_path = "plain_fallback"
                client_hint = "generic"
                confidence = "low"
                fallback_used = "empty_visible_html_plain_text_fallback"
                diagnostics_warnings.append(_empty_visible_html_fallback_warning())
            else:
                text_for_threading = ""
                threading_source_kind = "html"
                segmentation_path = "html"
                client_hint = "generic"
                confidence = "medium"
                fallback_used = None
        elif parsed.empty_html_only:
            # Selected MIME body was HTML-only and whitespace-only with no
            # non-empty text/plain alternative; keep HTML provenance without
            # claiming a plain-text fallback.
            diagnostics_selected_body = "html"
            text_for_threading = ""
            threading_source_kind = "html"
            segmentation_path = "html"
            client_hint = "generic"
            confidence = "medium"
            fallback_used = None

        if branch_fallback:
            confidence = "low"
            if fallback_used != "html_failure_plain_text_fallback":
                fallback_used = "empty_visible_html_plain_text_fallback"
            warning = _empty_visible_html_fallback_warning()
            if warning not in diagnostics_warnings:
                diagnostics_warnings.append(warning)

        if threading_source_kind == "html":
            threaded = _html_markdown_zones(
                text_for_threading,
                options,
                quote_patterns=quote_patterns,
            )
            if path_b_cid_tag:
                threaded, path_b_skipped = _rewrite_threaded_cids(
                    threaded,
                    parsed,
                    options,
                    cid_tag=path_b_cid_tag,
                    slot_map=path_b_slot_map,
                )
                if path_b_skipped:
                    diagnostics_warnings.append(_inline_image_embed_skipped_warning(path_b_skipped))
        else:
            threaded = _plain_text_zones(text_for_threading, options, quote_patterns=quote_patterns)
        if diagnostics is None:
            diagnostics = _build_diagnostics_summary(
                parsed,
                segmentation_path=segmentation_path,
                client_hint=client_hint,
                confidence=confidence,
                fallback_used=fallback_used,
                warnings=diagnostics_warnings,
                selected_body=diagnostics_selected_body,
            )

    if html_visible and not any(_has_visible_text(zone.content) for zone in threaded.zones):
        html_visible = False
    parsed = _with_rendered_security(
        parsed, options, html_visible=html_visible, plain_parts=plain_parts, preserve_cid_images=preserve_cid_images,
        removed_cids=removed_cids,
    )
    # Every attachment of a message whose only copy is deleted goes with it.
    originals_deleted = (
        options.delete_eml and not options.dry_run and not include_attachment_payloads
        if _reports is None else _reports.originals_deleted
    )
    if originals_deleted:
        tnef_notices = [replace(notice, attachment=None) for notice in tnef_notices]
    if tnef_notices:
        parsed = replace(
            parsed, omission_notices=[*parsed.omission_notices, *tnef_notices], _source_resolved=True,
        )

    calendar = CalendarExtraction()
    if not options.no_calendar_summary:
        calendar = extract_calendar_events(parsed.calendar_parts, hidden_text_stats=hidden_text_stats)
        calendar.oversized_parts += parsed.oversized_calendar_parts

    # The attachments are final here, so the names a rendered text refers to are too.
    is_outer = _reports is None
    if _reports is None:
        names = _AttachmentNames(
            parsed.attachment_parts if include_attachment_payloads else None, listed=parsed.attachments,
            refs=parsed._attachment_part_refs,
        )
        _reports = _ReportContext(ReportBudget(), names, originals_deleted=originals_deleted)
    enclosing, kept_names = _reports.enclosing, _reports.names
    rendered = render_markdown(
        parsed,
        threaded,
        calendar_summaries=[event.line for event in calendar.events],
        calendar_events=[event.front_matter for event in calendar.events],
        include_all_headers=options.include_all_headers,
        include_raw_html=options.include_raw_html,
        raw_html=raw_html,
        options=options,
        attachment_name=_kept_name_reader(
            _reports, hidden_text_stats,
            exact=[notice.attachment for notice in tnef_notices if notice.attachment is not None],
        ),
        container_file_name=lambda ref: enclosing or kept_names(ref),
    )
    calendar_sections, calendar_section_cut = render_calendar_sections(calendar.events, rendered.body)
    added_warnings: list[dict[str, str]] = _omission_warnings(_omission_codes(parsed))
    if parsed.omission_notices and diagnostics is not None:
        diagnostics["confidence"] = "low"
    if calendar.oversized_parts:
        added_warnings.append(_calendar_summary_skipped_warning(calendar.oversized_parts))
    if calendar.unreadable_dates:
        added_warnings.append(_calendar_date_unreadable_warning(calendar.unreadable_dates))
    if calendar.text_truncated or calendar_section_cut:
        added_warnings.append(_calendar_text_truncated_warning())
    # A message attached to a .msg file or .pst item is shown below the body, but is no file to list.
    # One attached to an .eml file is listed, so there the list alone decides.
    shown_unlisted = parsed.embedded_messages and not {"source_msg", "source_pst"}.isdisjoint(
        parsed.source_metadata or {}
    )
    if not parsed.attachments and not shown_unlisted:
        attachment_reference_warning = _attachment_reference_without_attachments_warning(rendered.body)
        if attachment_reference_warning is not None:
            added_warnings.append(attachment_reference_warning)
    if diagnostics is not None and (added_warnings or parsed.omission_notices):
        summary_warnings = list(diagnostics.get("warnings") or [])
        summary_warnings.extend(added_warnings)
        diagnostics["warnings"] = summary_warnings
        diagnostics["state"] = _quality_state(
            confidence=str(diagnostics.get("confidence") or "medium"),
            warnings=summary_warnings,
        )

    # Event descriptions, attached messages and report parts render after
    # everything derived from the outer body, so their text never takes part in the outer message's
    # attachment retention or reference checks.
    if _source_display_name is not None:
        rendered.front_matter["source"] = _source_display_name or "message"
    attached_sections = _attached_message_sections(source, options, parsed, hidden_text_stats, _reports)
    if calendar_sections or attached_sections:
        rendered.body = "\n\n".join([rendered.body, *calendar_sections, *attached_sections]).strip()
    if is_outer and diagnostics is not None and _reports.attached_empty_html_fallbacks[0] > 0:
        summary_warnings = list(diagnostics.get("warnings") or [])
        summary_warnings.append(
            _attached_empty_visible_html_fallback_warning(_reports.attached_empty_html_fallbacks[0])
        )
        diagnostics["warnings"] = summary_warnings
        diagnostics["confidence"] = "low"
        diagnostics["state"] = _quality_state(confidence="low", warnings=summary_warnings)

    if is_outer and diagnostics is not None and _reports.attached_omissions:
        summary_warnings = [
            *(diagnostics.get("warnings") or []),
            *_omission_warnings(_reports.attached_omissions, attached=True),
        ]
        diagnostics["warnings"] = summary_warnings
        diagnostics["confidence"] = "low"
        diagnostics["state"] = _quality_state(confidence="low", warnings=summary_warnings)

    if is_outer and diagnostics is not None and _reports.attached_defects:
        summary_warnings = list(diagnostics.get("warnings") or [])
        known = {warning.get("code") for warning in summary_warnings}
        for defect in _reports.attached_defects:
            if defect.code not in known:
                known.add(defect.code)
                summary_warnings.append({"code": defect.code, "message": defect.message, "severity": "warning"})
        diagnostics["warnings"] = summary_warnings
        diagnostics["state"] = _quality_state(
            confidence=str(diagnostics.get("confidence") or "medium"), warnings=summary_warnings,
        )

    if is_outer and attachment_extractor is not None:
        # Last, so that the text takes no part in anything decided about the message.
        extraction_warnings = _append_extracted_text(
            rendered, parsed, attachment_extractor, options, hidden_text_stats, as_bundle_files=as_bundle_files,
        )
        if diagnostics is not None and extraction_warnings:
            summary_warnings = [*(diagnostics.get("warnings") or []), *extraction_warnings]
            diagnostics["warnings"] = summary_warnings
            diagnostics["state"] = _quality_state(
                confidence=str(diagnostics.get("confidence") or "medium"), warnings=summary_warnings,
            )

    result = ConvertResult(
        source=source,
        output=None,
        subject=parsed.subject,
        sender=parsed.sender,
        date=parsed.date,
        attachments=parsed.attachments,
        success=True,
        error=None,
        dry_run=options.dry_run,
        _source_resolved=source is parsed.source,
    )
    if diagnostics is not None and stripped_images:
        diagnostics["stripped_images"] = [
            {
                "category": s.category.value,
                "reason": s.reason,
                # Removed characters are deleted, never percent-encoded: a
                # diagnostic must not carry them in a recoverable form.
                "reference": clean_reference(s.reference) if options.strip_hidden_text else s.reference,
            }
            for s in stripped_images
        ]
    if diagnostics is not None and hidden_text_stats is not None:
        hidden_text_summary = hidden_text_stats.as_diagnostics()
        if hidden_text_summary is not None:
            diagnostics["stripped_hidden_text"] = hidden_text_summary
    if diagnostics is not None and referenced_attachments:
        diagnostics["attachments"] = {
            "referenced": referenced_attachments,
            "retained": len(parsed.attachments) - len(parsed.metadata_only_attachments),
        }

    return result, parsed, rendered, diagnostics, threaded


def _append_extracted_text(
    rendered: RenderedMarkdown,
    parsed: ParsedEmail,
    extractor: AttachmentExtractor,
    options: ConvertOptions,
    hidden_text_stats: HiddenTextStats | None,
    *,
    as_bundle_files: bool,
) -> list[dict[str, str]]:
    """Append the extracted text of the retained attachments to the body; returns the warnings.

    With ``as_bundle_files``, each one is named as the file ``_write_attachment_parts`` writes for it.
    """
    from dead_letter.core.attachment_extract import ExtractableAttachment, extract_attachments

    parts = parsed.attachment_parts
    names = [part.filename for part in parts]
    if as_bundle_files:
        names = _planned_attachment_names(names)
    extraction = extract_attachments(
        [
            ExtractableAttachment(
                name, part.content_type, part.payload,
                # A part made without a depth is at least directly attached.
                max(part.embedded_depth, int(part.from_attached_message)),
            )
            for part, name in zip(parts, names, strict=True)
        ],
        extractor,
        strip_hidden_text=options.strip_hidden_text,
        hidden_text_stats=hidden_text_stats,
    )
    if extraction.sections:
        rendered.body = "\n\n".join([rendered.body, *extraction.sections]).strip()
    return extraction.warnings


class _AttachmentNames:
    """The name under which each attachment of the outer message is kept.

    With ``parts`` given, that is the file ``_write_attachment_parts`` writes for
    the part in a bundle, collision suffix included, or None when none of them is
    the attachment; otherwise the name among those ``listed``. An entry is matched
    by type, name and content, each one used once; asked for the same reference again,
    it gives the same name. A part that has a reference in ``refs``, which is parallel
    to ``parts``, is found by that one only, never by an equal one.
    """

    def __init__(
        self, parts: list[AttachmentPart] | None, *, listed: Sequence[str] = (),
        refs: Sequence[AttachmentRef | None] = (),
    ) -> None:
        self._parts = parts
        self._files = _planned_attachment_names([part.filename for part in parts]) if parts else []
        self._kept = frozenset(listed if parts is None else self._files)
        self._by_name: dict[tuple[str, str], list[int]] | None = None
        self._unused: dict[tuple[str, str], dict[bytes, deque[int]]] = {}
        # By id(); the refs are held, so no other one gets their id.
        self._found: dict[int, tuple[AttachmentRef, str | None]] = {}
        self._tied: set[int] = set()
        if parts is not None and len(refs) == len(parts):
            for index, ref in enumerate(refs):
                if ref is not None:
                    self._tied.add(index)
                    self._found[id(ref)] = ref, self._files[index]

    def is_kept(self, name: str) -> bool:
        """Whether an attachment of this name is kept, whichever it is."""
        return name in self._kept

    def __call__(self, ref: AttachmentRef) -> str | None:
        if self._parts is None:
            return ref.filename
        if id(ref) not in self._found:
            self._found[id(ref)] = ref, self._take(ref, self._parts)
        return self._found[id(ref)][1]

    def _take(self, ref: AttachmentRef, parts: list[AttachmentPart]) -> str | None:
        if self._by_name is None:
            self._by_name = {}
            for index, part in enumerate(parts):
                if index not in self._tied:
                    self._by_name.setdefault((part.content_type, part.filename), []).append(index)
        key = (ref.content_type, ref.filename)
        unused = self._unused.get(key)
        if unused is None:
            # Only the parts that can be meant are hashed.
            unused = self._unused[key] = {}
            for index in self._by_name.get(key, ()):
                unused.setdefault(hashlib.sha256(parts[index].payload).digest(), deque()).append(index)
        indexes = unused.get(ref.digest)
        return self._files[indexes.popleft()] if indexes else None


@dataclass(slots=True)
class _ReportContext:
    """Shared by the outer message and every attached message rendered inside it.

    ``enclosing`` is set inside an attached message: its own attachments are
    not written, so a report there points to the outer attachment holding it.
    ``originals_deleted`` tells that no attachment is written and the source is deleted.
    """

    budget: ReportBudget
    names: _AttachmentNames
    enclosing: str | None = None
    attached_empty_html_fallbacks: list[int] = field(default_factory=lambda: [0])
    # Warning codes of what the attached messages shown did not show.
    attached_omissions: Counter[str] = field(default_factory=Counter)
    # Damage in the TNEF bodies of attached messages, which is found when they are rendered.
    attached_defects: list[PartDefect] = field(default_factory=list)
    originals_deleted: bool = False


def _kept_name_reader(
    reports: _ReportContext, hidden_text_stats: HiddenTextStats | None, *, exact: Sequence[AttachmentRef] = (),
) -> Callable[[AttachmentRef], str | None]:
    """Reads the name an attachment is kept under, once for each of them, without hidden text.

    Inside an attached message that is the attachment holding the whole message.
    None when it is not kept, or when its name without hidden text is that of
    another file. One of the ``exact`` ones has no name when hidden text is in it.
    """
    known: dict[int, str | None] = {}
    exact_ids = set(map(id, exact))

    def kept_name(ref: AttachmentRef) -> str | None:
        if id(ref) not in known:
            name = reports.enclosing or reports.names(ref)
            if hidden_text_stats is not None and name is not None:
                cleaned = clean_text(name, hidden_text_stats, context="header")
                if cleaned != name:
                    unnamed = not cleaned or id(ref) in exact_ids or reports.names.is_kept(cleaned)
                    name = None if unnamed else cleaned
            known[id(ref)] = name
        return known[id(ref)]

    return kept_name


def _attached_message_sections(
    source: Path,
    options: ConvertOptions,
    parsed: ParsedEmail,
    hidden_text_stats: HiddenTextStats | None,
    reports: _ReportContext,
) -> list[str]:
    """One delimited section per attached message or report part, in MIME order.

    Nested attached messages follow their parent. Each attached message goes
    through the same pipeline as an outer message (image filtering,
    hidden-text stripping, sanitization, threading). One that fails to convert
    is skipped and stays an attachment only. Report parts render as fenced
    field listings; every one of them, at any depth, draws on the single
    ``reports.budget``, in the order the sections appear.
    """
    embedded_messages = parsed.embedded_messages
    by_position: dict[int, list[ReportPart]] = {}
    for part in parsed.report_parts:
        by_position.setdefault(min(part.position, len(embedded_messages)), []).append(part)
    sections: list[str] = []
    for position in range(len(embedded_messages) + 1):
        for part in by_position.get(position, ()):
            if not reports.budget.has_room():
                break
            name = reports.enclosing or reports.names(part.attachment_ref()) or part.filename
            report = render_report_section(
                part, reports.budget, hidden_text_stats=hidden_text_stats, attachment_name=name,
            )
            if report is not None:
                sections.append(report)
        if position == len(embedded_messages):
            break
        embedded = embedded_messages[position]
        enclosing = reports.enclosing
        if enclosing is None:
            enclosing = reports.names(embedded.attachment_ref) if embedded.attachment_ref else None
        section = _attached_message_section(
            source, options, embedded, hidden_text_stats, replace(reports, enclosing=enclosing or None),
        )
        if section is not None:
            sections.append(section)
    return sections


def _attached_message_section(
    source: Path,
    options: ConvertOptions,
    embedded: ParsedEmail,
    hidden_text_stats: HiddenTextStats | None,
    reports: _ReportContext,
) -> str | None:
    budget = reports.budget
    left = budget.sections, budget.text_bytes
    prev_fallbacks = reports.attached_empty_html_fallbacks[0]
    prev_omissions = reports.attached_omissions.copy()
    prev_defects = len(reports.attached_defects)
    try:
        _result, inner, rendered, diagnostics, _threaded = _build_pipeline_snapshot(
            source,
            replace(
                options,
                include_raw_html=False,
                include_all_headers=False,
                embed_inline_images=False,
            ),
            include_attachment_payloads=False,
            parsed=embedded,
            _reports=reports,
            # Never the outer message's: nothing here is embedded or written.
            preserve_stripped_inline_attachments=False,
            preserve_cid_images=False,
        )
    except (RuntimeError, ValueError):
        # Report text and fallback counts of a message that is not shown are not charged.
        budget.sections, budget.text_bytes = left
        reports.attached_empty_html_fallbacks[0] = prev_fallbacks
        reports.attached_omissions.clear()
        reports.attached_omissions.update(prev_omissions)
        del reports.attached_defects[prev_defects:]
        return None
    reports.attached_omissions.update(_omission_codes(inner))
    for body in embedded.tnef_bodies:
        reports.attached_defects.extend(body.defects)
    if diagnostics is not None:
        # An HTML failure can take over fallback_used; the warning still says so.
        code = "empty_visible_html_plain_text_fallback"
        if diagnostics.get("fallback_used") == code or any(
            warning.get("code") == code for warning in diagnostics.get("warnings") or ()
        ):
            reports.attached_empty_html_fallbacks[0] += 1
        if hidden_text_stats is not None:
            stripped = diagnostics.get("stripped_hidden_text")
            if stripped:
                hidden_text_stats.count += int(stripped["count"])
                hidden_text_stats.reasons.update(stripped["reasons"])
    if hidden_text_stats is not None:
        sender = clean_text(_attached_message_sender(embedded), context="header")
        subject = clean_text(inner.subject, context="header")
    else:
        sender, subject = _attached_message_sender(embedded), inner.subject
    header = attached_message_header(sender, inner.date, subject)
    body = rendered.body.strip()
    return f"{header}\n\n{body}" if body else header


def _attached_message_sender(parsed: ParsedEmail) -> str:
    """The attached message's From header as written, else its resolved sender."""
    for name, value in parsed.headers.items():
        if name.lower() == "from" and str(value).strip():
            return str(value)
    return parsed.sender


def _parse_options(options: ConvertOptions, include_attachment_payloads: bool) -> dict[str, Any]:
    return {
        "include_attachment_payloads": include_attachment_payloads,
        "include_inline_data_uris": options.embed_inline_images,
        "include_calendar_parts": not options.no_calendar_summary,
    }


def _parse_source_bytes(
    raw: bytes,
    *,
    source: Path,
    options: ConvertOptions,
    include_attachment_payloads: bool,
    include_header_metadata: bool = False,
    clean_header_metadata: bool = False,
    attachment_payload_types: Collection[str] | None = None,
    _source_resolved: bool = True,
    refuse_ambiguous_emlx_delete: bool = False,
) -> ParsedEmail:
    """Parse the bytes of a source file by the format its name declares.

    Every conversion that reads a file parses through here. ``convert_bytes``
    and ``convert_stream`` do not: their input has no file format to declare.
    Raises EmlxFormatError for an ``.emlx`` file whose message cannot be located,
    or when ``refuse_ambiguous_emlx_delete`` is true and framing is unsafe to delete,
    and MsgFormatError for a ``.msg`` file that cannot be read.
    """
    if is_msg_path(source):
        from dead_letter.core._msg import parse_msg_bytes  # No other format needs these modules.

        return parse_msg_bytes(
            raw,
            source=source,
            include_header_metadata=include_header_metadata,
            clean_header_metadata=clean_header_metadata,
            attachment_payload_types=attachment_payload_types,
            _source_resolved=_source_resolved,
            **_parse_options(options, include_attachment_payloads),
        )
    unwrapped = unwrap_emlx(raw, source_name=source.name) if is_emlx_path(source) else None
    if unwrapped is not None and refuse_ambiguous_emlx_delete and unwrapped.framing_unsafe_to_delete:
        raise EmlxFormatError("delete_ambiguous_emlx_unsupported")
    parsed = parse_eml_bytes(
        raw if unwrapped is None else unwrapped.message_bytes,
        source=source,
        include_header_metadata=include_header_metadata,
        clean_header_metadata=clean_header_metadata,
        attachment_payload_types=attachment_payload_types,
        _source_resolved=_source_resolved,
        **_parse_options(options, include_attachment_payloads),
    )
    if unwrapped is not None:
        parsed.defects.extend(unwrapped.defects)
        parsed.source_metadata = {"source_emlx": clone_metadata_value(unwrapped.metadata)}
    return parsed


def _clean_source_metadata(metadata: dict[str, Any], stats: HiddenTextStats) -> dict[str, Any]:
    """Clean the strings of the container metadata like header values, in new dicts/lists.

    A ``source_emlx``, ``source_msg`` or ``source_pst`` string with nothing left after
    cleaning is dropped, as an empty one is. ``source_maildir`` and ``source_pst`` keep
    their ``folder`` key, also when empty.
    """
    copied = clone_metadata_value(metadata)
    for name in ("source_maildir", "source_pst"):
        container = copied.get(name)
        if isinstance(container, dict) and isinstance(folder := container.get("folder"), str):
            container["folder"] = clean_text(folder, stats, context="header")
    for name, keys in (
        ("source_emlx", ("remote_id", "original_mailbox")),
        ("source_msg", ("message_class",)),
        ("source_pst", ("archive", "message_class")),
    ):
        container = copied.get(name)
        if not isinstance(container, dict):
            continue
        for key in keys:
            if isinstance(value := container.get(key), str):
                container[key] = clean_text(value, stats, context="header")
                if not container[key]:
                    del container[key]
    return copied


def _build_rendered_markdown(
    source: Path,
    options: ConvertOptions,
    *,
    include_attachment_payloads: bool = True,
    parsed: ParsedEmail | None = None,
    preserve_stripped_inline_attachments: bool = False,
    preserve_cid_images: bool = False,
    _source_display_name: str | None = None,
    attachment_extractor: AttachmentExtractor | None = None,
    as_bundle_files: bool = False,
) -> tuple[ConvertResult, ParsedEmail, RenderedMarkdown, dict[str, Any] | None]:
    result, parsed, rendered, diagnostics, _threaded = _build_pipeline_snapshot(
        source, options, include_attachment_payloads=include_attachment_payloads, parsed=parsed,
        preserve_stripped_inline_attachments=preserve_stripped_inline_attachments,
        preserve_cid_images=preserve_cid_images,
        _source_display_name=_source_display_name,
        attachment_extractor=attachment_extractor,
        as_bundle_files=as_bundle_files,
    )
    return result, parsed, rendered, diagnostics


def _run_pipeline(
    source: Path, options: ConvertOptions, parsed: ParsedEmail, *, preserve_cid_images: bool = False,
    attachment_extractor: AttachmentExtractor | None = None,
) -> tuple[ConvertResult, str]:
    result, _parsed, rendered, _diagnostics = _build_rendered_markdown(
        source,
        options,
        include_attachment_payloads=False,
        parsed=parsed,
        preserve_cid_images=preserve_cid_images,
        attachment_extractor=attachment_extractor,
    )
    return result, serialize_markdown(rendered)


class _CommitAborted(Exception):
    """Raised by an internal ``before_commit`` hook to roll back output and abort."""


@dataclass(frozen=True)
class _Admission:
    """The listed path and file identity recorded when a source was admitted.

    ``signature`` (device, inode, size and modification time in ns) also pins
    the admitted version; a mismatch is then reported as ``source_changed``.
    ``verify_resolved`` rechecks that the resolved source still satisfies the
    caller's containment rules right before reading and before removal.
    ``allowed_suffixes`` applies to the resolved source: a caller that lists only
    .eml files must not be led to another format by a symlink.
    """

    source_dir: Path
    listed: Path
    identity: tuple[int, int]
    signature: tuple[int, int, int, int] | None = None
    verify_resolved: Callable[[Path], bool] | None = None
    allowed_suffixes: tuple[str, ...] = _EML_ONLY_SUFFIXES


def _matches_admission(opened: os.stat_result, admission: _Admission) -> bool:
    if admission.identity[1] != 0 and (opened.st_dev, opened.st_ino) != admission.identity:
        return False
    if admission.signature is None:
        return True
    return (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns) == admission.signature


def _verify_admission_path(source: Path, admission: _Admission | None) -> bool:
    """Check that ``source`` and its admitted listing still resolve to an allowed path."""
    if admission is None or admission.verify_resolved is None:
        return True
    try:
        listed_resolved = resolve_path(admission.listed)
        source_resolved = resolve_path(source)
    except (OSError, RuntimeError, ValueError):
        return False
    return (
        listed_resolved == source_resolved
        and source_resolved == source
        and admission.verify_resolved(source_resolved)
    )


def _admission_failure(admission: _Admission, options: ConvertOptions) -> ConvertResult:
    failure = _admitted_file_failure(admission.source_dir, admission.listed, options)
    if admission.signature is not None:
        failure.error_code = "source_changed"
    return failure


def _read_open_source(source: Path, handle: BinaryIO, opened: os.stat_result) -> bytes:
    """All bytes of an open source file; MsgFormatError for a ``.msg`` file over its size limit."""
    return read_compound_file(handle, opened.st_size) if is_msg_path(source) else handle.read()


def _read_source(source: Path, admission: _Admission | None = None) -> tuple[bytes, os.stat_result] | None:
    """Read ``source`` once through one checked descriptor; return its bytes and ``fstat``.

    A FIFO, device or other non-regular file raises NotRegularFileError without
    a read. For an admitted entry, None means the descriptor is not the
    admitted file (or not a regular file) and nothing was read from it.
    """
    strict_suffixes = _STRICT_OPEN_SUFFIXES.get()
    open_kwargs = {"nofollow": True} if strict_suffixes is not None else {}
    try:
        with _open_regular_file(source, **open_kwargs) as (handle, opened):
            if admission is not None and (
                not _matches_admission(opened, admission) or not _verify_admission_path(source, admission)
            ):
                return None
            if strict_suffixes is not None:
                _verify_strict_open(source, opened, strict_suffixes)
            return _read_open_source(source, handle, opened), opened
    except OSError as exc:
        if strict_suffixes is not None and exc.errno in {errno.ELOOP, getattr(errno, "EMLINK", errno.ELOOP)}:
            raise _UnsupportedSuffixError(source, strict_suffixes) from exc
        if isinstance(exc, NotRegularFileError):
            if admission is None:
                raise
            return None
        if isinstance(exc, FileNotFoundError):
            if admission is None or admission.signature is None:
                raise
            return None
        raise


def _require_unchanged_source(source: Path, opened: os.stat_result) -> None:
    """Check identity, size and modification time just before the pathname operation."""
    if not opened.st_ino:
        raise OSError(f"Cannot verify source identity before move or deletion: {source}")
    current = os.stat(source)
    if (
        not os.path.samestat(current, opened)
        or current.st_size != opened.st_size
        or current.st_mtime_ns != opened.st_mtime_ns
    ):
        raise OSError(f"Source changed after it was read; left in place: {source}")


# Match copy2 on Linux: ignore unsupported attributes, disappearing names
# and attributes the caller lacks permission to copy.
_XATTR_UNAVAILABLE = {errno.ENOTSUP, errno.EINVAL, getattr(errno, "ENODATA", errno.ENOTSUP)}
_XATTR_SKIPPABLE = _XATTR_UNAVAILABLE | {errno.EPERM, errno.EACCES}
_XATTR_SET_SKIPPABLE = _XATTR_SKIPPABLE | {
    code for code in (getattr(errno, "E2BIG", None), getattr(errno, "ERANGE", None)) if code is not None
}


def _source_xattrs(fd: int) -> dict[str, bytes]:
    attrs: dict[str, bytes] = {}
    if not hasattr(os, "listxattr"):
        return attrs
    try:
        names = os.listxattr(fd)  # pyright: ignore[reportAttributeAccessIssue]  # Linux xattrs
    except OSError as exc:
        if exc.errno in _XATTR_UNAVAILABLE:
            return attrs
        raise
    for name in names:
        try:
            attrs[name] = os.getxattr(fd, name)  # pyright: ignore[reportAttributeAccessIssue]  # Linux xattrs
        except OSError as exc:
            if exc.errno not in _XATTR_SKIPPABLE:
                raise
    return attrs


def _write_source_artifact(
    raw: bytes, opened: os.stat_result, attrs: dict[str, bytes], target: Path, *, dir_fd: int | None = None,
) -> None:
    """Copy the bytes that were parsed and the read descriptor's metadata to ``target``.

    Keeps the access and modification times, permission bits, platform file
    flags and Linux extended attributes. With ``dir_fd``, creates the file in
    that directory and sets its metadata through the descriptor.
    """
    if dir_fd is None:
        target.write_bytes(raw)
        _copy_source_metadata(opened, attrs, target)
        _copy_source_flags(opened, target)
        return
    with os.fdopen(os.open(target.name, _CREATE_FLAGS, 0o666, dir_fd=dir_fd), "wb") as handle:
        handle.write(raw)
        handle.flush()
        _copy_source_metadata(opened, attrs, handle.fileno())
        # Python has no fchflags: set flags by path only while it names this file.
        try:
            same = os.path.samestat(os.lstat(target), os.fstat(handle.fileno()))
        except OSError:
            same = False
        if same:
            _copy_source_flags(opened, target)


def _copy_source_metadata(opened: os.stat_result, attrs: dict[str, bytes], target: Path | int) -> None:
    os.utime(target, ns=(opened.st_atime_ns, opened.st_mtime_ns))
    # Install attributes, including access ACLs, before making the copy read-only.
    for name, value in attrs.items():
        try:
            os.setxattr(target, name, value)  # pyright: ignore[reportAttributeAccessIssue]  # Linux xattrs
        except OSError as exc:
            if exc.errno not in _XATTR_SET_SKIPPABLE:
                raise
    os.chmod(target, stat.S_IMODE(opened.st_mode))


def _copy_source_flags(opened: os.stat_result, target: Path) -> None:
    flags = getattr(opened, "st_flags", None)
    if flags is not None and hasattr(os, "chflags"):
        try:
            os.chflags(target, flags)  # pyright: ignore[reportAttributeAccessIssue]  # macOS and BSD
        except OSError as exc:
            # As shutil.copystat: file systems without flag support are not an error.
            if exc.errno not in {getattr(errno, "EOPNOTSUPP", None), getattr(errno, "ENOTSUP", None)}:
                raise


def _move_source_at(source: Path, opened: os.stat_result, target: Path, dir_fd: int) -> None:
    """Move the source that was read into the open directory ``dir_fd``."""
    _require_unchanged_source(source, opened)
    try:
        os.rename(source, target.name, dst_dir_fd=dir_fd)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    with _open_regular_file(source) as (handle, current):
        if (
            not os.path.samestat(current, opened)
            or current.st_size != opened.st_size
            or current.st_mtime_ns != opened.st_mtime_ns
        ):
            raise OSError(f"Source changed after it was read; left in place: {source}")
        raw = handle.read()
        attrs = _source_xattrs(handle.fileno())
    _write_source_artifact(raw, opened, attrs, target, dir_fd=dir_fd)
    _require_unchanged_source(source, opened)
    source.unlink()


def _bundle_slug(source: Path) -> str:
    return _device_safe_name(source.stem or "message")


def _is_plain_child_name(name: str) -> bool:
    """True when ``name`` is one plain component under native and Windows rules.

    Defence in depth behind attachment filename sanitizing: no drive, root or
    separator, not ``.`` or ``..``, and no ``:`` (an NTFS alternate data stream).
    """
    if not name or name in {".", ".."} or ":" in name:
        return False
    windows = PureWindowsPath(name)
    native = Path(name)
    return (
        not windows.drive and not windows.root and windows.parts == (name,)
        and not native.drive and not native.root and native.parts == (name,)
    )


def _planned_attachment_names(
    filenames: list[str],
    *,
    case_insensitive: bool | None = None,
) -> list[str]:
    """The name ``_write_attachment_parts`` gives each file in a new, empty directory.

    Mirrors its fallback for a name that is not one plain component and the
    ``-2``, ``-3`` ... suffixes of ``_collision_safe_target``, so a rendered
    note can name a bundle file before the bundle is written.
    """
    if case_insensitive is None:
        case_insensitive = sys.platform in {"darwin", "win32"}
    taken: set[str] = set()
    next_suffix: dict[str, int] = {}
    planned: list[str] = []
    for filename in filenames:
        name = filename if _is_plain_child_name(filename) else "attachment"
        candidate = name
        key = candidate.casefold() if case_insensitive else candidate
        stem_key = name.casefold() if case_insensitive else name
        if key in taken:
            path = PurePath(name)
            index = next_suffix.get(stem_key, 2)
            while key in taken and index <= _MAX_COLLISION_INDEX:
                candidate = f"{path.stem}-{index}{path.suffix}"
                key = candidate.casefold() if case_insensitive else candidate
                index += 1
            next_suffix[stem_key] = index
        taken.add(key)
        planned.append(candidate)
    return planned


def _write_attachment_parts(
    parts: list[AttachmentPart], target_dir: Path, *, dir_fd: int | None = None,
) -> list[Path]:
    """Write ``parts`` to ``target_dir``, created in the open directory ``dir_fd`` when given."""
    written: list[Path] = []
    if not parts:
        return written

    if dir_fd is not None:
        os.mkdir(target_dir.name, dir_fd=dir_fd)
        target_fd = _open_dir_at(target_dir.name, dir_fd)
        try:
            for part in parts:
                name = part.filename if _is_plain_child_name(part.filename) else "attachment"
                descriptor, created = _create_at(name, target_fd)
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(part.payload)
                written.append(target_dir / created)
        finally:
            os.close(target_fd)
        return written

    target_dir.mkdir(parents=True, exist_ok=True)
    for part in parts:
        name = part.filename if _is_plain_child_name(part.filename) else "attachment"
        target = _collision_safe_target(target_dir / name)
        target.write_bytes(part.payload)
        written.append(target)
    return written


def _iter_tree_entries(root: Path) -> Generator[Path, None, None]:
    """Yield every entry below ``root`` lazily, without following directory symlinks or junctions.

    Each directory's entries are read one at a time from an open
    ``os.scandir`` iterator, so a consumer that stops early does not read
    the rest of a large directory; closing the generator closes the iterator.
    Subdirectories are visited depth-first, in the order they were listed.
    Unreadable directories are skipped, as with ``Path.rglob``. A listing
    that fails partway keeps the entries it already yielded, skips the rest of
    that directory, and still visits the subdirectories it had listed.
    """
    pending = [root]
    while pending:
        directory = pending.pop()
        subdirectories: list[Path] = []
        try:
            entries = os.scandir(directory)
        except OSError:
            continue
        with entries:
            while True:
                try:
                    entry = next(entries)
                except (StopIteration, OSError):
                    # The end of the listing, or a listing that failed partway.
                    break
                path = directory / entry.name
                try:
                    # A Windows junction is a directory link that is_dir() reports as a directory.
                    if entry.is_dir(follow_symlinks=False) and not entry.is_junction():
                        subdirectories.append(path)
                except OSError:
                    pass
                yield path
        pending.extend(reversed(subdirectories))


def _resolve_within_root(path: Path, root: Path, *, max_links: int = 40) -> Path | None:
    """Resolve ``path``, below the resolved directory ``root``, without leaving ``root``.

    Returns None as soon as a link leads anywhere else, or after more than
    ``max_links`` links. Nothing outside ``root`` is ever inspected, which
    ``Path.resolve()`` and ``os.path.realpath()`` would do. ``..`` is applied to
    the resolved directory, as the operating system does, not to the spelling of
    the link. A missing component raises FileNotFoundError.
    """
    current = root
    pending = deque(path.relative_to(root).parts)
    while pending:
        part = pending.popleft()
        if part == os.pardir:
            current = current.parent
            continue
        current /= part
        if not current.is_relative_to(root):
            # Above the root only its own ancestors, known to be real, may be passed.
            if root.is_relative_to(current):
                continue
            return None
        if current == root:
            continue
        info = os.lstat(current)
        if stat.S_ISLNK(info.st_mode) or current.is_junction():
            max_links -= 1
            if max_links < 0:
                return None
            target = os.readlink(current)
            if os.name == "nt":  # readlink() returns extended-length absolute targets.
                if target.startswith("\\\\?\\UNC\\"):
                    target = "\\\\" + target[8:]
                elif target.startswith("\\\\?\\"):
                    target = target[4:]
            link = Path(target)
            # An absolute target replaces everything walked so far.
            current = Path(link.anchor) if link.is_absolute() else current.parent
            pending.extendleft(reversed(link.parts[1:] if link.is_absolute() else link.parts))
        elif pending and not stat.S_ISDIR(info.st_mode):
            raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(current))
    return current if current.is_relative_to(root) else None


def _scan_eml_paths(
    source_dir: Path,
    *,
    limit: int | None = None,
    identities: dict[Path, tuple[int, int]] | None = None,
    skip_appledouble: bool = True,
    suffixes: tuple[str, ...] = _EML_ONLY_SUFFIXES,
) -> dict[Path, Path]:
    """Map each resolved target of a file named with one of ``suffixes`` to its path under ``source_dir``.

    When several in-tree paths resolve to one file, the retained path does not
    depend on walk order: it is the file's own path when that is a candidate,
    otherwise the alias that sorts first.

    With ``limit``, the walk stops reading directory entries as soon as
    ``limit + 1`` files are admitted, so a caller can reject an oversized tree
    without enumerating all of it. Both forms share one walk, so a tree at or
    under the limit admits exactly the files the unlimited form does.
    """
    retained: dict[Path, Path] = {}
    entries = _iter_tree_entries(source_dir)
    try:
        for candidate in entries:
            if candidate.suffix.lower() not in suffixes:
                continue
            try:
                # A link out of the tree is skipped without a look at its target.
                resolved_candidate = _resolve_within_root(candidate, source_dir)
                if resolved_candidate is None:
                    continue
                # DirEntry.stat() reports st_ino 0 on Windows.
                info = os.stat(resolved_candidate, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode):
                    continue
            except (OSError, RuntimeError):
                continue
            if (
                skip_appledouble
                and info.st_ino != 0
                and resolved_candidate.suffix.lower() in suffixes
                and (candidate.name.startswith("._") or resolved_candidate.name.startswith("._"))
            ):
                try:
                    if is_appledouble_sidecar(resolved_candidate):
                        continue
                except (FileNotFoundError, CandidateChangedError, NotRegularFileError, RuntimeError):
                    continue
                except OSError:
                    pass
            kept = retained.get(resolved_candidate)
            if kept is None:
                retained[resolved_candidate] = candidate
                if identities is not None:
                    identities[resolved_candidate] = (info.st_dev, info.st_ino)
                if limit is not None and len(retained) > limit:
                    break
            elif kept != resolved_candidate and (candidate == resolved_candidate or candidate < kept):
                retained[resolved_candidate] = candidate
    finally:
        entries.close()

    return retained


def _iter_source_eml_files(
    source_dir: Path, *, skip_appledouble: bool = True, suffixes: tuple[str, ...] = _EML_ONLY_SUFFIXES,
) -> list[Path]:
    return sorted(_scan_eml_paths(source_dir, skip_appledouble=skip_appledouble, suffixes=suffixes).values())


def _admit_source_eml_files(source_dir: Path, *, limit: int) -> dict[Path, tuple[int, int]]:
    """Capture the listed paths and their identities in the same bounded walk."""
    identities: dict[Path, tuple[int, int]] = {}
    retained = _scan_eml_paths(source_dir, limit=limit, identities=identities, suffixes=_EML_ONLY_SUFFIXES)
    return {listed: identities[resolved] for resolved, listed in retained.items()}


def _snapshot_eml_files(
    source_dir: Path, *, suffixes: tuple[str, ...] = _EML_ONLY_SUFFIXES,
) -> list[tuple[Path, Path, tuple[int, int]]]:
    """Every admitted file as ``(listed, resolved, identity)``, in ``convert_dir`` order."""
    identities: dict[Path, tuple[int, int]] = {}
    retained = _scan_eml_paths(source_dir, identities=identities, suffixes=suffixes)
    return sorted((listed, resolved, identities[resolved]) for resolved, listed in retained.items())


@contextmanager
def _open_admitted_eml(
    source_dir: Path, listed: Path, admitted: Path, identity: tuple[int, int],
) -> Generator[BinaryIO, None, None]:
    """Open one ``_snapshot_eml_files`` entry for reading, checking path and identity.

    Raises CandidateChangedError, before any byte is read, unless the opened
    descriptor matches the admitted regular file's ``(st_dev, st_ino)`` (when
    the filesystem reports nonzero inode numbers) and its listed path still
    resolves to it inside ``source_dir``. On filesystems reporting zero inode
    numbers, only the resolved path is verified (matching ``iter_convert_dir``).
    """
    admission = _Admission(
        source_dir, listed, identity, verify_resolved=lambda path: path.is_relative_to(source_dir),
    )
    with _open_regular_file(admitted, nofollow=True) as (handle, opened):
        if not _matches_admission(opened, admission) or not _verify_admission_path(admitted, admission):
            raise CandidateChangedError(f"Cannot verify the admitted source file: {listed}")
        yield handle


def convert(
    path: str | Path,
    *,
    output: str | Path | None = None,
    options: ConvertOptions | None = None,
    attachment_extractor: AttachmentExtractor | None = None,
) -> ConvertResult:
    """Convert one .eml, Apple Mail .emlx or Outlook .msg file into markdown according to the v4 contract.

    ``attachment_extractor`` runs the caller's commands on attachments of the types
    it names and appends their text; a dry run starts none.
    """
    _require_extractor(attachment_extractor)
    return _convert(path, output=output, options=options, attachment_extractor=attachment_extractor)


def _require_extractor(value: object) -> None:
    """Refuse a wrong ``attachment_extractor`` before anything is read; None costs no import."""
    if value is not None:
        from dead_letter.core.attachment_extract import require_extractor

        require_extractor(value)


def convert_with_markdown(
    path: str | Path,
    *,
    output: str | Path | None = None,
    options: ConvertOptions | None = None,
) -> tuple[ConvertResult, str | None]:
    """Convert one .eml, .emlx or .msg file and return ``(result, markdown)`` without re-reading disk.

    ``markdown`` is None when ``result.success`` is false.
    """
    return _convert_with_markdown(path, output=output, options=options)


def render_eml_to_markdown(
    path: str | Path,
    *,
    options: ConvertOptions | None = None,
) -> tuple[ConvertResult, str | None]:
    """Render one .eml, .emlx or .msg file to the Markdown ``convert`` would write, without writing anything.

    Returns ``(result, markdown)``; ``markdown`` is None when ``result.success``
    is false. ``result.output`` is always None. The source is only read, so
    ``delete_eml`` is ignored. Like ``convert``, raises ValueError for an
    existing path that is not an .eml, .emlx or .msg file.
    """
    opts = replace(options or ConvertOptions(), delete_eml=False)
    try:
        source = _validate_source(path)
    except FileNotFoundError as exc:
        return _failed_result(_source_hint(path), opts, exc), None
    try:
        rendered = _render_source(source, opts)
        assert rendered is not None  # Only an admitted source can be refused.
        result, markdown_document, _opened = rendered
        # ``convert`` fails on text its UTF-8 file cannot hold, such as a lone surrogate.
        markdown_document.encode("utf-8")
        return result, markdown_document
    except _UnsupportedSuffixError:
        raise
    except (OSError, ValueError, UnicodeDecodeError, RuntimeError) as exc:
        return _failed_result(source, opts, exc), None


def _render_source(
    source: Path, options: ConvertOptions, admission: _Admission | None = None, *, preserve_cid_images: bool = False,
    attachment_extractor: AttachmentExtractor | None = None,
) -> tuple[ConvertResult, str, os.stat_result] | None:
    """Read, parse and render ``source`` in memory; None if it is not the admitted file."""
    read = _read_source(source, admission)
    if read is None:
        return None
    raw, opened = read
    parsed = _parse_source_bytes(
        raw,
        source=source,
        options=options,
        include_attachment_payloads=False,
        attachment_payload_types=None if attachment_extractor is None else attachment_extractor.commands,
        refuse_ambiguous_emlx_delete=options.delete_eml,
    )
    del raw, read
    result, markdown_document = _run_pipeline(
        source, options, parsed, preserve_cid_images=preserve_cid_images, attachment_extractor=attachment_extractor,
    )
    return result, markdown_document, opened


_STREAM_CHUNK_BYTES = 65_536
_MAX_SOURCE_NAME_LENGTH = 255


def _checked_source_name(name: str) -> str:
    """Refuse a name that is not one plain path component on every platform.

    Checked as a string: a display name must never reach the filesystem.
    """
    if not name.strip():
        raise ValueError("source_name must not be empty")
    if len(name) > _MAX_SOURCE_NAME_LENGTH:
        raise ValueError(f"source_name must be at most {_MAX_SOURCE_NAME_LENGTH} characters")
    if name in {".", ".."} or any(char in name for char in "\x00/\\:\r\n"):
        raise ValueError("source_name must be a plain file name without separators, ':', NUL or line breaks")
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("source_name must not contain surrogates") from None
    return name


def _memory_request(
    source_name: str,
    options: ConvertOptions | None,
    preset: str | None,
    max_bytes: int,
    include_attachment_payloads: bool,
) -> tuple[Path, ConvertOptions]:
    """Check the arguments of an in-memory conversion; return its source label and options."""
    if options is not None and not isinstance(options, ConvertOptions):
        raise TypeError("options must be a ConvertOptions instance")
    if options is not None and preset is not None:
        raise ValueError(
            "Pass either options or preset, not both; use ConvertOptions.from_preset(preset, ...) "
            "to combine a preset with overrides."
        )
    if preset is not None:
        options = ConvertOptions.from_preset(preset)
    # Nothing is written or deleted, whatever the caller's options say.
    effective = replace(options or ConvertOptions(), delete_eml=False, dry_run=False, report=False)
    if type(max_bytes) is not int or max_bytes < 1:
        raise ValueError("max_bytes must be a positive integer")
    if type(include_attachment_payloads) is not bool:
        raise TypeError("include_attachment_payloads must be a bool")
    if type(source_name) is not str:
        raise TypeError("source_name must be a str")
    name = _checked_source_name(source_name)
    if effective.strip_hidden_text:
        # Removing characters can leave nothing, or a name such as "..".
        name = _checked_source_name(clean_text(name, context="header").strip())
    return Path(name), effective


def _utf8_safe(text: str) -> str:
    """``text`` with "?" for each lone surrogate, so it always encodes as UTF-8."""
    return text.encode("utf-8", "replace").decode("utf-8")


def _output_metadata(raw: dict[str, Any], parsed: ParsedEmail, options: ConvertOptions) -> EmailMetadata:
    """Clean the structured headers by the rules front matter uses."""

    def clean(name: str, value: str) -> str:
        if options.strip_hidden_text:
            value = clean_header_value(name, value)
        return _utf8_safe(value).strip()

    def addresses(name: str) -> list[AddressEntry]:
        entries: list[AddressEntry] = []
        for entry in raw[name]:
            display, address = clean(name, entry["name"]), clean(name, entry["address"])
            user, _, domain = address.rpartition("@")
            # Cleaning can empty one side. Only a quoted local part holds white space or "@".
            if (
                not (user and domain)
                or _UNADDRESSABLE_RE.search(domain)
                or not user.startswith('"') and ("@" in user or _UNADDRESSABLE_RE.search(user))
            ):
                address = ""
            if display or address:
                entries.append({"name": display, "address": address})
        return entries

    def identifiers(key: str, name: str) -> list[str]:
        return [token for value in raw[key] if (token := clean(name, value))]

    return {
        "from": addresses("from"),
        "to": addresses("to"),
        "cc": addresses("cc"),
        "date": None if parsed.date is None else _utf8_safe(parsed.date),
        "subject": _utf8_safe(parsed.subject),
        "message_id": clean("message-id", raw["message_id"] or "") or None,
        "in_reply_to": identifiers("in_reply_to", "in-reply-to"),
        "references": identifiers("references", "references"),
        "gmail_labels": clean("x-gmail-labels", raw["gmail_labels"] or "") or None,
        "gmail_thread_id": clean("x-gm-thrid", raw["gmail_thread_id"] or "") or None,
    }


def _output_attachment_parts(parts: list[AttachmentPart], options: ConvertOptions) -> list[AttachmentPart]:
    """Attachments with the names and labels a sender controls cleaned; payloads are exact."""
    if not options.strip_hidden_text:
        return parts
    return [
        replace(
            part,
            filename=_utf8_safe(part.filename),  # Its hidden characters went when the name was made safe.
            content_type=_utf8_safe(clean_text(part.content_type, context="header")),
            disposition=_utf8_safe(clean_text(part.disposition, context="header")),
            # Rendering cleaned only the Content-IDs the outer message can refer to.
            content_id=_utf8_safe(clean_identifier(part.content_id)) if part.content_id else None,
        )
        for part in parts
    ]


def _failed_output(
    options: ConvertOptions, error_code: str, error: str, failure: HtmlMarkdownFailure | None = None,
) -> ConversionOutput:
    return ConversionOutput(
        markdown=None,
        metadata=_empty_metadata(),
        attachments=[],
        attachment_parts=[],
        diagnostics=None,
        hidden_text_stripped=options.strip_hidden_text,
        success=False,
        error=error,
        error_code=error_code,
        plain_text_fallback_available=None if failure is None else failure.plain_text_fallback_available,
        html_repair_available=None if failure is None else failure.html_repair_available,
    )


def _too_large_output(options: ConvertOptions, max_bytes: int) -> ConversionOutput:
    return _failed_output(options, "message_too_large", f"message exceeds max_bytes limit ({max_bytes} bytes)")


def _convert_in_memory(
    raw: bytes, source: Path, options: ConvertOptions, *, max_bytes: int, include_attachment_payloads: bool,
    attachment_extractor: AttachmentExtractor | None,
) -> ConversionOutput:
    """Convert already-checked input without using any message, output or temporary file."""
    if not raw:
        return _failed_output(options, "empty_message", "message input is empty")
    if len(raw) > max_bytes:
        return _too_large_output(options, max_bytes)
    try:
        parsed = parse_eml_bytes(
            raw, source=source, _source_resolved=True, include_header_metadata=True,
            clean_header_metadata=options.strip_hidden_text,
            attachment_payload_types=None if attachment_extractor is None else attachment_extractor.commands,
            **_parse_options(options, include_attachment_payloads),
        )
        raw_metadata = parsed.raw_header_metadata
        assert raw_metadata is not None  # Requested above.
        _result, parsed, rendered, diagnostics = _build_rendered_markdown(
            source, options, include_attachment_payloads=include_attachment_payloads, parsed=parsed,
            attachment_extractor=attachment_extractor,
        )
        markdown = serialize_markdown(rendered)
        # ``convert`` fails on text its UTF-8 file cannot hold, such as a lone surrogate.
        markdown.encode("utf-8")
        metadata = _output_metadata(raw_metadata, parsed, options)
        if raw_metadata["truncated"] and diagnostics is not None:
            warnings = [*(diagnostics.get("warnings") or []), _metadata_truncated_warning()]
            diagnostics["warnings"] = warnings
            diagnostics["state"] = _quality_state(
                confidence=str(diagnostics.get("confidence") or "medium"), warnings=warnings,
            )
        return ConversionOutput(
            markdown=markdown,
            metadata=metadata,
            attachments=parsed.attachments,
            attachment_parts=(
                _output_attachment_parts(parsed.attachment_parts, options) if include_attachment_payloads else []
            ),
            diagnostics=diagnostics,
            hidden_text_stripped=options.strip_hidden_text,
            success=True,
        )
    except HtmlMarkdownFailure as exc:
        return _failed_output(options, "html_markdown_failed", str(exc), exc)
    except Exception as exc:
        # The bytes are untrusted: whatever a parser raises is this message's failure.
        return _failed_output(options, "conversion_failed", str(exc) or type(exc).__name__)


def convert_bytes(
    raw: bytes,
    *,
    source_name: str = "message.eml",
    options: ConvertOptions | None = None,
    preset: str | None = None,
    max_bytes: int = DEFAULT_MAX_MESSAGE_BYTES,
    include_attachment_payloads: bool = False,
    attachment_extractor: AttachmentExtractor | None = None,
) -> ConversionOutput:
    """Convert one message held in memory, without using any message, output or temporary file.

    ``source_name`` is a display name for the front matter, never opened. Wrong
    arguments raise; a message that cannot be converted returns a failed output
    with an ``error_code``. The Markdown and metadata are untrusted email content.

    ``attachment_extractor`` is the exception to "no temporary file": it stages
    each attachment it reads in a private directory for the caller's command.
    """
    _require_extractor(attachment_extractor)
    if type(raw) is not bytes:
        raise TypeError("raw must be bytes")
    source, effective = _memory_request(source_name, options, preset, max_bytes, include_attachment_payloads)
    return _convert_in_memory(
        raw, source, effective, max_bytes=max_bytes, include_attachment_payloads=include_attachment_payloads,
        attachment_extractor=attachment_extractor,
    )


def _read_bounded_stream(
    stream: BinaryIO, options: ConvertOptions, max_bytes: int,
) -> bytes | ConversionOutput:
    """The whole stream, or the failed output for one that is unreadable or over ``max_bytes``."""
    buffer = bytearray()
    while True:
        try:
            chunk: Any = stream.read(min(_STREAM_CHUNK_BYTES, max_bytes + 1 - len(buffer)))
        except (OSError, ValueError) as exc:
            return _failed_output(options, "stream_read_error", str(exc) or type(exc).__name__)
        if chunk is None:
            return _failed_output(options, "stream_read_error", "stream returned no data (would block)")
        if isinstance(chunk, str):
            raise TypeError("stream must yield bytes, not str")
        if not isinstance(chunk, (bytes, bytearray, memoryview)):
            raise TypeError(f"stream must yield bytes, not {type(chunk).__name__}")
        length = chunk.nbytes if isinstance(chunk, memoryview) else len(chunk)
        if not length:
            break
        if len(buffer) + length > max_bytes:
            return _too_large_output(options, max_bytes)
        # Only a C-contiguous view can be appended directly; Fortran-ordered or strided views need tobytes().
        buffer += chunk.tobytes() if isinstance(chunk, memoryview) and not chunk.c_contiguous else chunk
    return bytes(buffer)


def convert_stream(
    stream: BinaryIO,
    *,
    source_name: str = "message.eml",
    options: ConvertOptions | None = None,
    preset: str | None = None,
    max_bytes: int = DEFAULT_MAX_MESSAGE_BYTES,
    include_attachment_payloads: bool = False,
    attachment_extractor: AttachmentExtractor | None = None,
) -> ConversionOutput:
    """Convert one message read from a binary stream, as ``convert_bytes`` does.

    Reads to the end of the stream but never asks for more than ``max_bytes + 1``
    bytes in total, and never seeks or closes it. A larger chunk from a stream
    that ignores the requested size is refused without a copy.
    """
    _require_extractor(attachment_extractor)
    if not callable(getattr(stream, "read", None)):
        raise TypeError("stream must provide a readable binary read() method")
    source, effective = _memory_request(source_name, options, preset, max_bytes, include_attachment_payloads)
    raw = _read_bounded_stream(stream, effective, max_bytes)
    if isinstance(raw, ConversionOutput):
        return raw
    return _convert_in_memory(
        raw, source, effective, max_bytes=max_bytes, include_attachment_payloads=include_attachment_payloads,
        attachment_extractor=attachment_extractor,
    )


def _failed_result(source: Path, options: ConvertOptions, exc: Exception) -> ConvertResult:
    error_code, plain_text_fallback_available, html_repair_available = _convert_error_metadata(exc)
    return ConvertResult(
        source=source,
        output=None,
        subject="",
        sender="unknown",
        date=None,
        attachments=[],
        success=False,
        error=str(exc),
        error_code=error_code,
        plain_text_fallback_available=plain_text_fallback_available,
        html_repair_available=html_repair_available,
        dry_run=options.dry_run,
    )


def _convert_with_markdown(
    path: str | Path,
    *,
    output: str | Path | None,
    options: ConvertOptions | None,
    admission: _Admission | None = None,
    output_dir_fd: int | None = None,
    before_commit: Callable[[], None] | None = None,
    classify_output_errors: bool = False,
    attachment_extractor: AttachmentExtractor | None = None,
) -> tuple[ConvertResult, str | None]:
    """``convert`` returning ``(result, markdown)``, optionally for an admitted source and open dir.

    With ``output_dir_fd``, ``output`` must name that directory; it is used for
    the reported path only, and the note is created through the descriptor.
    """
    opts = options or ConvertOptions()
    try:
        source = _validate_source(path)
        if admission is not None:
            _require_suffix(source, admission.allowed_suffixes)
    except FileNotFoundError as exc:
        if admission is not None:
            return _admission_failure(admission, opts), None
        return _failed_result(_source_hint(path), opts, exc), None
    except ValueError:
        if admission is not None and admission.signature is not None:
            return _admission_failure(admission, opts), None
        raise
    if not _verify_admission_path(source, admission):
        assert admission is not None
        return _admission_failure(admission, opts), None
    if opts.delete_eml and not opts.dry_run and is_partial_emlx_path(source):
        refused = _failed_result(source, opts, ValueError(
            "delete_partial_emlx_unsupported: cannot delete .partial.emlx source file"
        ))
        refused.error_code = "delete_partial_emlx_unsupported"
        return refused, None
    if opts.delete_eml and not opts.dry_run and is_msg_path(source):
        refused = _failed_result(source, opts, ValueError(
            "delete_msg_unsupported: cannot delete .msg source file"
        ))
        refused.error_code = "delete_msg_unsupported"
        return refused, None
    # Deleting the source leaves the note as the only copy of an embedded image.
    # Set before the dry-run reset below, so a dry run previews the same result.
    preserve_cid_images = bool(opts.delete_eml and opts.embed_inline_images)
    if opts.dry_run and opts.delete_eml:
        opts = replace(opts, delete_eml=False)
    created_target: Path | None = None
    created_identity: tuple[int, int] | None = None
    writing_output = False

    def _cleanup_created() -> None:
        if created_target is None:
            return
        try:
            if output_dir_fd is not None:
                os.unlink(created_target.name, dir_fd=output_dir_fd)
                return
            # By path, the name may lead to someone else's file by now. Leave a
            # partial note behind rather than remove a file that is not ours.
            if before_commit is not None:
                before_commit()
            info = created_target.lstat()
            if stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) == created_identity:
                created_target.unlink(missing_ok=True)
        except Exception:
            pass

    try:
        rendered = _render_source(
            source, opts, admission, preserve_cid_images=preserve_cid_images,
            # A dry run shows no Markdown, so there is nothing to run a command for.
            attachment_extractor=None if opts.dry_run else attachment_extractor,
        )
        if rendered is None:
            assert admission is not None
            return _admission_failure(admission, opts), None
        result, markdown_document, opened = rendered

        target = _resolve_output_target(source, result.subject, output)

        if before_commit is not None:
            before_commit()

        if not opts.dry_run:
            writing_output = True
            if output_dir_fd is None:
                handle, created_target = _open_collision_safe_output(target)
            else:
                handle, created_target = _open_collision_safe_output(target, dir_fd=output_dir_fd)
            with handle:
                if output_dir_fd is None:
                    created = os.fstat(handle.fileno())
                    created_identity = created.st_dev, created.st_ino
                handle.write(markdown_document)
            writing_output = False
            if before_commit is not None:
                before_commit()
            if opts.delete_eml:
                if not _verify_admission_path(source, admission):
                    raise OSError(f"Source changed after it was read; left in place: {source}")
                _require_unchanged_source(source, opened)
                source.unlink()
            result.output = created_target

        return result, markdown_document
    except _CommitAborted:
        _cleanup_created()
        raise
    except _UnsupportedSuffixError:
        _cleanup_created()
        raise
    except (OSError, ValueError, UnicodeDecodeError, RuntimeError) as exc:
        _cleanup_created()
        failed = _failed_result(source, opts, exc)
        if classify_output_errors and writing_output and isinstance(exc, OSError):
            failed.error_code = "output_unusable"
        return failed, None


def _convert(
    path: str | Path,
    *,
    output: str | Path | None,
    options: ConvertOptions | None,
    admission: _Admission | None = None,
    output_dir_fd: int | None = None,
    before_commit: Callable[[], None] | None = None,
    classify_output_errors: bool = False,
    attachment_extractor: AttachmentExtractor | None = None,
) -> ConvertResult:
    """``convert``, optionally only for an admitted source and into an open directory.

    With ``output_dir_fd``, ``output`` must name that directory; it is used for
    the reported path only, and the note is created through the descriptor.
    """
    result, _markdown = _convert_with_markdown(
        path,
        output=output,
        options=options,
        admission=admission,
        output_dir_fd=output_dir_fd,
        before_commit=before_commit,
        classify_output_errors=classify_output_errors,
        attachment_extractor=attachment_extractor,
    )
    return result


def convert_to_bundle(
    path: str | Path,
    *,
    bundle_root: str | Path,
    options: ConvertOptions | None = None,
    source_handling: Literal["move", "copy", "delete"] = "move",
    attachment_extractor: AttachmentExtractor | None = None,
) -> BundleResult:
    result, _diagnostics = convert_to_bundle_with_diagnostics(
        path,
        bundle_root=bundle_root,
        options=options,
        source_handling=source_handling,
        attachment_extractor=attachment_extractor,
    )
    return result


def convert_to_bundle_with_diagnostics(
    path: str | Path,
    *,
    bundle_root: str | Path,
    options: ConvertOptions | None = None,
    source_handling: Literal["move", "copy", "delete"] = "move",
    attachment_extractor: AttachmentExtractor | None = None,
) -> tuple[BundleResult, dict[str, Any] | None]:
    """Convert one .eml, .emlx or .msg file into a self-contained bundle directory.

    Raises ValueError for a move or deletion of a ``.partial.emlx`` source, whose
    missing content may exist only in the files Apple Mail keeps beside it, and
    for the deletion of a ``.msg`` source, which holds more than is converted.
    ``attachment_extractor`` runs the caller's commands; a dry run starts none.
    """
    _require_extractor(attachment_extractor)
    return _convert_to_bundle_with_diagnostics(
        path, bundle_root=bundle_root, options=options, source_handling=source_handling,
        attachment_extractor=attachment_extractor,
    )


def _refused_bundle(admission: _Admission, options: ConvertOptions) -> BundleResult:
    failure = _admission_failure(admission, options)
    return BundleResult(
        source=admission.listed,
        bundle=None,
        markdown=None,
        source_artifact=None,
        attachments=[],
        success=False,
        error=failure.error,
        error_code=failure.error_code,
        dry_run=options.dry_run,
    )


def _convert_to_bundle_with_diagnostics(
    path: str | Path,
    *,
    bundle_root: str | Path,
    options: ConvertOptions | None = None,
    source_handling: Literal["move", "copy", "delete"] = "move",
    admission: _Admission | None = None,
    bundle_root_fd: int | None = None,
    before_commit: Callable[[], None] | None = None,
    classify_output_errors: bool = False,
    attachment_extractor: AttachmentExtractor | None = None,
) -> tuple[BundleResult, dict[str, Any] | None]:
    """The public function, optionally only for an admitted source and into an open root.

    With ``bundle_root_fd``, ``bundle_root`` must name that directory; it is
    used for reported paths only, and everything is created through descriptors.
    """
    source_hint = _source_hint(path)
    opts = options or ConvertOptions()
    try:
        source = _validate_source(path)
        if admission is not None:
            _require_suffix(source, admission.allowed_suffixes)
    except FileNotFoundError as exc:
        if admission is not None:
            return _refused_bundle(admission, opts), None
        return (
            BundleResult(
                source=source_hint,
                bundle=None,
                markdown=None,
                source_artifact=None,
                attachments=[],
                success=False,
                error=str(exc),
                dry_run=opts.dry_run,
            ),
            None,
        )
    except ValueError:
        if admission is not None and admission.signature is not None:
            return _refused_bundle(admission, opts), None
        raise
    if not _verify_admission_path(source, admission):
        assert admission is not None
        return _refused_bundle(admission, opts), None
    if opts.dry_run and opts.delete_eml:
        opts = replace(opts, delete_eml=False)
    if source_handling not in {"move", "copy", "delete"}:
        raise ValueError(f"unsupported source_handling: {source_handling}")
    if source_handling != "copy" and is_partial_emlx_path(source):
        raise ValueError(
            "Cannot move or delete a .partial.emlx source file (delete_partial_emlx_unsupported); "
            "use source_handling='copy'"
        )
    if source_handling == "delete" and not opts.dry_run and is_msg_path(source):
        raise ValueError(
            "Cannot delete a .msg source file (delete_msg_unsupported); use source_handling='copy' or 'move'"
        )

    bundle_dir: Path | None = None
    bundle_fd: int | None = None
    markdown_target: Path | None = None
    source_artifact: Path | None = None
    attachment_paths: list[Path] = []
    diagnostics: dict[str, Any] | None = None
    writing_output = False

    def _cleanup_bundle() -> None:
        if bundle_dir is not None and bundle_fd is not None and bundle_root_fd is not None:
            _remove_bundle_dir_at(bundle_dir, bundle_fd, bundle_root_fd)
        elif not opts.dry_run and bundle_dir is not None and bundle_dir.exists():
            shutil.rmtree(bundle_dir, ignore_errors=True)

    try:
        copying = source_handling == "copy" and not opts.dry_run
        strict_suffixes = _STRICT_OPEN_SUFFIXES.get()
        open_kwargs = {"nofollow": True} if strict_suffixes is not None else {}
        try:
            with _open_regular_file(source, **open_kwargs) as (handle, opened):
                if admission is not None and (
                    not _matches_admission(opened, admission) or not _verify_admission_path(source, admission)
                ):
                    return _refused_bundle(admission, opts), None
                if strict_suffixes is not None:
                    _verify_strict_open(source, opened, strict_suffixes)
                raw = _read_open_source(source, handle, opened)
                attrs = _source_xattrs(handle.fileno()) if copying else {}
        except OSError as exc:
            if strict_suffixes is not None and exc.errno in {errno.ELOOP, getattr(errno, "EMLINK", errno.ELOOP)}:
                raise _UnsupportedSuffixError(source, strict_suffixes) from exc
            if isinstance(exc, (FileNotFoundError, NotRegularFileError)):
                if admission is None:
                    raise
                return _refused_bundle(admission, opts), None
            raise
        parsed = _parse_source_bytes(
            raw,
            source=source,
            options=opts,
            include_attachment_payloads=True,
            refuse_ambiguous_emlx_delete=source_handling == "delete",
        )
        # Only a copy keeps the bytes: the artifact is what was parsed, not a re-read.
        source_bytes = raw if copying else None
        del raw
        result, parsed, rendered, diagnostics = _build_rendered_markdown(
            source, opts, parsed=parsed, preserve_stripped_inline_attachments=source_handling == "delete",
            attachment_extractor=None if opts.dry_run else attachment_extractor, as_bundle_files=True,
        )
        attachment_counts = diagnostics.get("attachments") if diagnostics is not None else None
        if (
            source_handling == "delete"
            and not opts.dry_run
            and isinstance(attachment_counts, dict)
            # A name that never had bytes in the message is no loss.
            and attachment_counts.get("retained", 0) + len(parsed.metadata_only_attachments)
            < attachment_counts.get("referenced", 0)
        ):
            diagnostics = cast("dict[str, Any]", diagnostics)
            summary_warnings = list(diagnostics.get("warnings") or [])
            summary_warnings.append(_attachment_discarded_with_source_deleted_warning())
            diagnostics["warnings"] = summary_warnings
            diagnostics["state"] = _quality_state(
                confidence=str(diagnostics.get("confidence") or "medium"),
                warnings=summary_warnings,
            )

        if before_commit is not None:
            before_commit()

        root = Path(bundle_root).expanduser()
        if opts.dry_run:
            bundle_dir = _planned_collision_safe_bundle_dir(root / _bundle_slug(source))
        elif bundle_root_fd is not None:
            writing_output = True
            bundle_dir, bundle_fd = _open_bundle_dir_at(root / _bundle_slug(source), bundle_root_fd)
        else:
            writing_output = True
            bundle_dir = _collision_safe_bundle_dir(root / _bundle_slug(source))
        markdown_target = bundle_dir / "message.md"

        if not opts.dry_run:
            attachments_dir = bundle_dir / "attachments"
            if bundle_fd is None:
                attachment_paths = _write_attachment_parts(parsed.attachment_parts, attachments_dir)
            else:
                attachment_paths = _write_attachment_parts(parsed.attachment_parts, attachments_dir, dir_fd=bundle_fd)
            if attachment_paths:
                rendered.front_matter["attachment_files"] = [
                    path.relative_to(bundle_dir).as_posix() for path in attachment_paths
                ]

            markdown_document = serialize_markdown(rendered)
            if bundle_fd is None:
                markdown_target.write_text(markdown_document, encoding="utf-8", newline="\n")
            else:
                descriptor = os.open(markdown_target.name, _CREATE_FLAGS, 0o666, dir_fd=bundle_fd)
                with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as note:
                    note.write(markdown_document)

            if source_handling == "copy":
                assert source_bytes is not None
                source_artifact = bundle_dir / source.name
                _write_source_artifact(source_bytes, opened, attrs, source_artifact, dir_fd=bundle_fd)
                writing_output = False
                if before_commit is not None:
                    before_commit()
            elif source_handling == "move" and bundle_fd is not None:
                writing_output = False
                if before_commit is not None:
                    before_commit()
                if not _verify_admission_path(source, admission):
                    raise OSError(f"Source changed after it was read; left in place: {source}")
                source_artifact = bundle_dir / source.name
                _move_source_at(source, opened, source_artifact, bundle_fd)
            elif source_handling == "move":
                writing_output = False
                if before_commit is not None:
                    before_commit()
                if not _verify_admission_path(source, admission):
                    raise OSError(f"Source changed after it was read; left in place: {source}")
                _require_unchanged_source(source, opened)
                source_artifact = bundle_dir / source.name
                shutil.move(str(source), str(source_artifact))
            else:
                writing_output = False
                if before_commit is not None:
                    before_commit()
                if not _verify_admission_path(source, admission):
                    raise OSError(f"Source changed after it was read; left in place: {source}")
                _require_unchanged_source(source, opened)
                source.unlink()
                source_artifact = None

        return (
            BundleResult(
                source=source,
                bundle=bundle_dir,
                markdown=markdown_target,
                source_artifact=source_artifact,
                attachments=attachment_paths,
                success=result.success,
                error=result.error,
                error_code=result.error_code,
                plain_text_fallback_available=result.plain_text_fallback_available,
                html_repair_available=result.html_repair_available,
                dry_run=opts.dry_run,
            ),
            diagnostics,
        )
    except _CommitAborted:
        _cleanup_bundle()
        raise
    except _UnsupportedSuffixError:
        _cleanup_bundle()
        raise
    except (OSError, ValueError, UnicodeDecodeError, RuntimeError) as exc:
        _cleanup_bundle()
        error_code, plain_text_fallback_available, html_repair_available = _convert_error_metadata(exc)
        if classify_output_errors and writing_output and isinstance(exc, OSError):
            error_code = "output_unusable"
        return (
            BundleResult(
                source=source,
                bundle=None,
                markdown=None,
                source_artifact=None,
                attachments=[],
                success=False,
                error=str(exc),
                error_code=error_code,
                plain_text_fallback_available=plain_text_fallback_available,
                html_repair_available=html_repair_available,
                dry_run=opts.dry_run,
            ),
            diagnostics,
        )
    finally:
        if bundle_fd is not None:
            os.close(bundle_fd)


def convert_dir(
    directory: str | Path,
    *,
    output: str | Path | None = None,
    options: ConvertOptions | None = None,
    attachment_extractor: AttachmentExtractor | None = None,
) -> list[ConvertResult]:
    """Convert all .eml, .emlx and .msg files in a directory tree with per-file result reporting."""
    return list(iter_convert_dir(
        directory, output=output, options=options, attachment_extractor=attachment_extractor,
    ))


def iter_convert_dir(
    directory: str | Path,
    *,
    output: str | Path | None = None,
    options: ConvertOptions | None = None,
    attachment_extractor: AttachmentExtractor | None = None,
) -> Iterator[ConvertResult]:
    """Convert the .eml, .emlx and .msg files of a directory tree one at a time, as they are consumed.

    The directory is checked and listed before this returns, in the order and
    by the rules of ``convert_dir``. Each file is converted only when its result
    is requested, so stopping early leaves the remaining files untouched. A file
    that was replaced since the listing is a per-file failure and is not read.
    Without an inode number to compare, only a changed path is noticed, and
    ``delete_eml`` refuses the file. The limits of an ``attachment_extractor``
    apply to each file on its own.
    """
    _require_extractor(attachment_extractor)
    source_dir = resolve_path(Path(directory).expanduser())
    if not source_dir.exists():
        raise FileNotFoundError(str(source_dir))
    if not source_dir.is_dir():
        raise ValueError(f"Expected a directory: {source_dir}")
    output_root = Path(output).expanduser() if output is not None else None
    # A copy: the caller may change its options while it consumes the results.
    opts = replace(options or ConvertOptions())
    files = _snapshot_eml_files(source_dir, suffixes=_SOURCE_FILE_SUFFIXES)
    return _iter_admitted_files(source_dir, files, output_root, opts, attachment_extractor)


def _iter_admitted_files(
    source_dir: Path,
    files: list[tuple[Path, Path, tuple[int, int]]],
    output_root: Path | None,
    options: ConvertOptions,
    attachment_extractor: AttachmentExtractor | None = None,
) -> Generator[ConvertResult, None, None]:
    for file_path, admitted, identity in files:
        if identity[1] == 0 and options.delete_eml and not options.dry_run:
            # Nothing can show that the file read and deleted later is the listed one.
            yield _admitted_file_failure(
                source_dir, file_path, options, error=f"Cannot verify source identity before deletion: {file_path}",
            )
            continue
        error: str | None = None
        try:
            resolved = file_path.resolve()
            if resolved == admitted and resolved.is_relative_to(source_dir) and resolved.is_file():
                result = _convert(
                    resolved,
                    output=_dir_file_output(source_dir, file_path, output_root),
                    options=options,
                    # Pin the captured resolved target (as well as tree containment);
                    # inode comparison also runs when st_ino != 0.
                    admission=_Admission(
                        source_dir,
                        file_path,
                        identity,
                        verify_resolved=lambda path, expected=admitted: path == expected and path.is_relative_to(source_dir),
                        allowed_suffixes=_SOURCE_FILE_SUFFIXES,
                    ),
                    attachment_extractor=attachment_extractor,
                )
            else:
                result = None
        except OSError:
            result = None
        except (ValueError, RuntimeError) as exc:
            result, error = None, str(exc)
        yield result if result is not None else _admitted_file_failure(source_dir, file_path, options, error=error)


def _dir_file_output(source_dir: Path, file_path: Path, output_root: Path | None) -> str | None:
    if output_root is None:
        return None
    relative_parent = file_path.relative_to(source_dir).parent
    # This API always receives a directory, even if its final component
    # ends in .md. Do not create it here: dry runs must remain read-only.
    return f"{output_root / relative_parent}{os.sep}"


def _admitted_file_failure(
    source_dir: Path,
    file_path: Path,
    options: ConvertOptions,
    *,
    error: str | None = None,
) -> ConvertResult:
    # ConvertResult resolves its source, which would follow an escaping symlink
    # or raise on a symlink loop; build it on the resolved root, then report
    # the admitted path as it was listed.
    failure = ConvertResult(
        source=source_dir,
        output=None,
        subject="",
        sender="unknown",
        date=None,
        attachments=[],
        success=False,
        error=error if error is not None else f"Cannot verify the admitted source file: {file_path}",
        dry_run=options.dry_run,
    )
    failure.source = file_path
    return failure


def _convert_admitted_eml_files(
    source_dir: Path,
    files: dict[Path, tuple[int, int]],
    *,
    output: str | Path,
    options: ConvertOptions,
) -> list[ConvertResult]:
    """Convert a snapshot already taken by ``_admit_source_eml_files``.

    The tree is not walked again, so files added after admission are not
    converted. A path that visibly no longer resolves to a regular file inside
    ``source_dir`` is a per-file failure and is not opened. Otherwise the
    bytes come from one nonblocking descriptor that must be a regular file
    with the device and inode recorded at admission, so an entry swapped
    after these checks is a per-file failure and none of its bytes are read.
    """
    output_root = Path(output).expanduser()
    results: list[ConvertResult] = []

    for file_path, identity in sorted(files.items()):
        try:
            resolved = file_path.resolve()
            if identity[1] != 0 and resolved.is_relative_to(source_dir) and resolved.is_file():
                result = _convert(
                    resolved,
                    output=_dir_file_output(source_dir, file_path, output_root),
                    options=options,
                    admission=_Admission(source_dir, file_path, identity),
                )
                results.append(result)
                continue
        except (OSError, ValueError, RuntimeError):
            # A path can change during the final validation inside _convert.
            pass
        results.append(_admitted_file_failure(source_dir, file_path, options))

    return results
