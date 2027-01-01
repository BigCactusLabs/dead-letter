"""Shared contracts for dead-letter core conversion pipeline."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from copy import deepcopy
from dataclasses import InitVar, dataclass, field, fields, replace
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypedDict, cast

from dead_letter.core._paths import resolve_path
from dead_letter.core.presets import BARE_FLAGS, PRESET_NAMES, PRESETS, resolve_preset_flags

if TYPE_CHECKING:
    from dead_letter.core._tnef import TnefBody, TnefOccurrence

# Default input bound of ``convert_bytes`` and ``convert_stream``; the same as
# ``MboxLimits.max_message_bytes``.
DEFAULT_MAX_MESSAGE_BYTES = 64 * 1024 * 1024
# Bounds of each address list and each message-ID list in ``EmailMetadata``.
MAX_METADATA_ADDRESSES = 256
MAX_METADATA_MESSAGE_IDS = 128


class ZoneKind(StrEnum):
    """Semantic zone categories used by the thread/zoning stage."""

    BODY = "body"
    QUOTED = "quoted"
    FORWARD_HEADER = "forward_header"
    FORWARDED_BODY = "forwarded_body"
    SIGNATURE_CANDIDATE = "signature_candidate"
    DISCLAIMER_CANDIDATE = "disclaimer_candidate"
    SIGNATURE = "signature"
    DISCLAIMER = "disclaimer"
    DECORATIVE = "decorative"


class StrippedImageCategory(StrEnum):
    """Category of image stripped during pre-sanitization filtering."""

    SIGNATURE_IMAGE = "signature_image"
    TRACKING_PIXEL = "tracking_pixel"


class ThreadMode(StrEnum):
    """How to render prior messages from a thread."""

    LATEST = "latest"
    STRUCTURED = "structured"


class ThreadOrder(StrEnum):
    """Section order for STRUCTURED thread mode."""

    OLDEST_FIRST = "oldest-first"
    LATEST_FIRST = "latest-first"


@dataclass(slots=True)
class StrippedImage:
    """Record of an image stripped during pre-sanitization filtering."""

    category: StrippedImageCategory
    reason: str
    reference: str


@dataclass(slots=True)
class Zone:
    """A segment of message content after zoning analysis."""

    kind: ZoneKind
    content: str
    metadata: dict[str, str] = field(default_factory=dict)
    source_kind: str = "plain"

    def __post_init__(self) -> None:
        # Normalize to a detached mapping to avoid accidental external mutation.
        self.metadata = dict(self.metadata)


@dataclass(slots=True)
class ConvertOptions:
    """Shared conversion options used by convert/convert_dir and pipeline stages.

    The cleanup defaults equal the ``default`` preset. HTML recovery
    (``allow_fallback_on_html_error``, ``allow_html_repair_on_panic``) is a
    separate policy: off here, and never set by a preset.
    """

    strip_signatures: bool = True
    strip_disclaimers: bool = False
    strip_quoted_headers: bool = False
    strip_signature_images: bool = True
    strip_tracking_pixels: bool = True
    embed_inline_images: bool = False
    include_all_headers: bool = False
    include_raw_html: bool = False
    no_calendar_summary: bool = False
    allow_fallback_on_html_error: bool = False
    allow_html_repair_on_panic: bool = False
    delete_eml: bool = False
    dry_run: bool = False
    thread_mode: ThreadMode = ThreadMode.LATEST
    thread_order: ThreadOrder = ThreadOrder.OLDEST_FIRST
    report: bool = False
    strip_hidden_text: bool = field(default=True, kw_only=True)

    def __post_init__(self) -> None:
        if not isinstance(self.thread_mode, ThreadMode):
            self.thread_mode = ThreadMode(self.thread_mode)
        if not isinstance(self.thread_order, ThreadOrder):
            self.thread_order = ThreadOrder(self.thread_order)

    @classmethod
    def from_preset(cls, preset: str, **overrides: Any) -> ConvertOptions:
        """Options with the flags of a named preset, then ``overrides``.

        ``None`` for a preset-controlled flag means "not overridden". Presets
        never enable the HTML recovery options; pass those explicitly.
        """
        if not isinstance(preset, str) or preset not in PRESETS:
            raise ValueError(f"Unknown preset: {preset!r}; expected one of {', '.join(PRESET_NAMES)}")
        known = {option.name for option in fields(cls)}
        if unknown := sorted(overrides.keys() - known):
            raise TypeError(f"Unknown ConvertOptions field(s): {', '.join(unknown)}")
        preset_flags: dict[str, bool | None] = {}
        others: dict[str, Any] = {}
        for name, value in overrides.items():
            is_preset_flag = name in BARE_FLAGS
            # ``bool("false")`` is True, so no other type is ever coerced.
            if (
                name not in {"thread_mode", "thread_order"}
                and type(value) is not bool
                and not (is_preset_flag and value is None)
            ):
                raise TypeError(f"{name} must be a bool, not {type(value).__name__}")
            if is_preset_flag:
                preset_flags[name] = value
            else:
                others[name] = value
        return cls(**resolve_preset_flags(preset, preset_flags), **others)


@dataclass(slots=True)
class AttachmentPart:
    """A decoded MIME attachment or inline asset available for bundle output."""

    filename: str
    content_type: str
    payload: bytes
    content_id: str | None = None
    disposition: str = "attachment"
    from_attached_message: bool = field(default=False, kw_only=True)
    # How many attached messages it is inside. 0 with ``from_attached_message`` is unknown.
    embedded_depth: int = field(default=0, kw_only=True)

    def __post_init__(self) -> None:
        self.payload = bytes(self.payload)
        self.content_id = self.content_id or None


@dataclass(slots=True)
class BodyCandidate:
    """An internal candidate body extracted from the MIME tree."""

    kind: str
    content: str
    source_part_id: str
    is_primary: bool = False
    related_inline_assets: list[str] = field(default_factory=list)
    quality_hints: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.related_inline_assets = list(self.related_inline_assets)
        self.quality_hints = dict(self.quality_hints)


@dataclass(slots=True, frozen=True)
class AttachmentRef:
    """One entry of a message's attachments: its type, its name and its decoded bytes' SHA-256.

    Lets a rendered section name the file a bundle writes for that entry, even
    after attachments are filtered or renamed to avoid a collision.
    """

    content_type: str
    filename: str
    digest: bytes


@dataclass(slots=True)
class ReportPart:
    """A delivery, disposition or feedback report part, rendered as its own section.

    ``payload`` is the complete decoded part, also kept as the attachment named
    ``filename``. ``position`` is the number of ``embedded_messages`` entries that
    precede the part in MIME order, so sections can interleave in document order.
    """

    content_type: str
    filename: str
    payload: bytes
    position: int = 0

    def __post_init__(self) -> None:
        self.payload = bytes(self.payload)

    def attachment_ref(self) -> AttachmentRef:
        """The attachment that holds this report."""
        return AttachmentRef(self.content_type, self.filename, hashlib.sha256(self.payload).digest())


@dataclass(slots=True, frozen=True)
class SecurityPart:
    """One S/MIME or OpenPGP layer of a message, as found in its MIME structure.

    Nothing here is a cryptographic result: a signature is never checked and
    nothing is ever decrypted. ``scope`` is ``message`` when the layer covers
    the whole content of the message and ``part`` when it covers only a part.
    """

    scheme: Literal["smime", "openpgp", "unknown"]
    kind: Literal["signed", "encrypted", "certs_only", "compressed", "indeterminate"]
    scope: Literal["message", "part"]
    wrapper: Literal["opaque_cms", "inline_armor"] | None = None
    micalg: str | None = None
    readable: bool = True
    malformed: bool = False

    def front_matter(self) -> dict[str, Any]:
        """The entry of the ``security`` front matter list."""
        entry: dict[str, Any] = {"scheme": self.scheme, "kind": self.kind}
        if self.wrapper is not None:
            entry["wrapper"] = self.wrapper
        entry["scope"] = self.scope
        if self.kind == "signed":
            # Fixed text. Never "verified" or "unverified": no check was made.
            entry["verification"] = "not_performed"
        if self.micalg:
            entry["micalg"] = self.micalg
        if not self.readable:
            entry["readable"] = False
        if self.malformed:
            entry["malformed"] = True
        return entry


@dataclass(slots=True, frozen=True)
class AmpInfo:
    """The ``text/x-amp-html`` part of a message and the static body shown instead of it."""

    fallback: Literal["html", "plain", "none"]
    # None when the bytes of the part cannot be decoded, so nothing of it is kept.
    attachment: AttachmentRef | None

    def front_matter(self, attachment_name: str | None = None) -> dict[str, Any]:
        """The ``amp`` front matter value.

        ``attachment_name`` is the name the part is kept under; without one it is
        the listed name.
        """
        if attachment_name is None and self.attachment is not None:
            attachment_name = self.attachment.filename
        return {"present": True, "fallback": self.fallback, "attachment": attachment_name}


@dataclass(slots=True, frozen=True)
class TnefFile:
    """A file extracted from a TNEF container. ``content_id`` is what the body can name it by."""

    attachment: AttachmentRef
    content_id: str | None = None


@dataclass(slots=True, frozen=True)
class TnefInfo:
    """The Outlook TNEF containers (``winmail.dat``) of a message and what came out of them.

    An entry of ``containers`` or ``unreadable`` is None when the bytes of the part
    cannot be decoded, so nothing of it is kept. ``unreadable`` lists those
    containers that could not be read.
    """

    containers: tuple[AttachmentRef | None, ...]
    unreadable: tuple[AttachmentRef | None, ...] = ()
    files: tuple[TnefFile, ...] = ()
    body_fallback: Literal["html", "rtf_html", "plain", "rtf_plain", "none"] = "none"

    def front_matter(self, name_of: Callable[[AttachmentRef], str | None] | None = None) -> dict[str, Any]:
        """The ``tnef`` front matter value.

        ``name_of`` gives the exact name an attachment is kept under, or None when it
        is not kept; the default is its listed name.
        """
        def kept(ref: AttachmentRef | None) -> str | None:
            return ref if ref is None else ref.filename if name_of is None else name_of(ref)

        names = [kept(ref) for ref in self.containers]
        entry: dict[str, Any] = {"present": True, "attachment": names[0]}
        if len(names) > 1:
            entry["containers"] = [name for name in names if name is not None]
        if self.unreadable:
            entry["readable"] = False
        if len(self.unreadable) < len(self.containers):
            if files := [name for file in self.files if (name := kept(file.attachment)) is not None]:
                entry["extracted_attachments"] = files
            entry["body_fallback"] = self.body_fallback
        return entry


@dataclass(slots=True, frozen=True)
class OmissionNotice:
    """Content that is not shown in the body, and the attachment that holds its original bytes."""

    kind: Literal[
        "smime_encrypted", "smime_compressed", "smime_unreadable",
        "openpgp_encrypted", "openpgp_inline", "unknown_encrypted", "amp_only", "tnef_unreadable",
    ]
    attachment: AttachmentRef | None = None


@dataclass(slots=True, frozen=True)
class OutlineLeaf:
    """One piece of content of a message with security or AMP parts, in document order.

    ``other`` is anything but plain or HTML body text, and always counts as
    content. Whether body text has anything to show depends on the options.
    ``shown`` marks the body text a reader is shown, and ``fallback`` the plain
    text that can take the place of HTML with nothing visible in it. An attachment
    with a ``content_id`` is no content once the image filter removed it.
    """

    kind: Literal["html", "plain", "other"]
    text: str = ""
    shown: bool = False
    fallback: bool = False
    content_id: str = ""


@dataclass(slots=True, frozen=True)
class OutlineCover:
    """The leaves from ``start`` to before ``end`` that a layer covers, except for ``outside``."""

    start: int
    end: int
    outside: tuple[int, ...] = ()


@dataclass(slots=True, frozen=True)
class OutlineAmp:
    """The leaves beside an AMP part that can be its static fallback.

    ``whole`` is true when the message shows no body text but those. ``notice``
    is the place in ``SecurityOutline.notices`` of the notice used without one.
    """

    start: int
    end: int
    whole: bool
    notice: int


@dataclass(slots=True, frozen=True)
class SecurityOutline:
    """What ``scope``, ``fallback`` and the AMP notices of a message depend on.

    They follow from what is rendered, which is known only after hidden text and
    images are filtered. ``covers`` is parallel to ``ParsedEmail.security_parts``.
    """

    leaves: tuple[OutlineLeaf, ...]
    covers: tuple[OutlineCover, ...]
    amp: tuple[OutlineAmp, ...]
    notices: tuple[OmissionNotice, ...]


@dataclass(slots=True)
class PartDefect:
    """A defect detected while parsing or selecting MIME content."""

    part_id: str
    code: str
    message: str
    severity: str


@dataclass(frozen=True, slots=True)
class SequentialFallbackPart:
    """One ``text/plain`` part inside a fallback branch, with part provenance."""

    text: str
    part_id: int
    in_text_body: bool = True


@dataclass(frozen=True, slots=True)
class SequentialFallbackCandidate:
    """One enclosing ``multipart/alternative`` plain fallback group.

    ``alternative`` identifies the alternative shared by all segments of its
    chosen branch. ``branches`` holds that alternative's non-whitespace plain
    fallback branches in preference order (last declared first), keeping each
    MIME part separate so cleaning never lets escape sequences cross part
    boundaries.
    """

    alternative: int
    branches: tuple[tuple[SequentialFallbackPart, ...], ...]


@dataclass(frozen=True, slots=True)
class SequentialBodySegment:
    """One body part of a message whose body is several consecutive parts.

    ``alternative`` numbers the innermost ``multipart/alternative`` whose chosen
    branch holds the part, and ``alternatives`` lists all enclosing ones from
    innermost to outermost. ``fallback_plain`` is the innermost ``text/plain``
    representation; ``fallbacks`` holds every enclosing alternative's candidates
    in innermost-to-outermost order so the pipeline can fall outward when an
    inner fallback cleans to empty.
    """

    kind: Literal["plain", "html"]
    text: str
    fallback_plain: str | None = None
    alternative: int | None = None
    alternatives: tuple[int, ...] = ()
    fallbacks: tuple[SequentialFallbackCandidate, ...] = ()
    part_id: int | None = None
    in_text_body: bool = True


def clone_metadata_value(value: Any) -> Any:
    """Deep-copy plain container metadata dicts/lists so snapshots never share mutable state."""
    if isinstance(value, dict):
        return {k: clone_metadata_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [clone_metadata_value(item) for item in value]
    return value


@dataclass(slots=True)
class ParsedEmail:
    """Result of MIME parsing before content normalization."""

    source: Path
    subject: str
    sender: str
    date: str | None
    text_body: str
    html_body: str | None
    headers: dict[str, str]
    attachments: list[str]
    attachment_parts: list[AttachmentPart] = field(default_factory=list)
    inline_cid_to_filename: dict[str, str] = field(default_factory=dict)
    inline_cid_to_data_uri: dict[str, str] = field(default_factory=dict)
    calendar_parts: list[str] = field(default_factory=list)
    body_candidates: list[BodyCandidate] = field(default_factory=list)
    selected_body_kind: str | None = None
    defects: list[PartDefect] = field(default_factory=list)
    # Parsed ``message/rfc822`` parts in MIME order, for rendering as delimited
    # sections. Bounded in count and nesting depth; each is also an attachment.
    embedded_messages: list[ParsedEmail] = field(default_factory=list)
    # Report parts (``message/delivery-status`` and the like) in MIME order. Each
    # is also an attachment; none contributes to the body text.
    report_parts: list[ReportPart] = field(default_factory=list)
    # For an attached message (an entry of ``embedded_messages``): the attachment
    # of the enclosing message that holds it.
    attachment_ref: AttachmentRef | None = None
    inline_cid_skip_reasons: dict[str, str] = field(default_factory=dict, kw_only=True)
    ambiguous_inline_cids: frozenset[str] = field(default_factory=frozenset, kw_only=True)
    outer_body_cids: frozenset[str] = field(default_factory=frozenset, kw_only=True)
    # Names in ``attachments`` that stand for no bytes in the message, such as a
    # link to a file: listed also where only files with bytes are, never written.
    metadata_only_attachments: list[str] = field(default_factory=list, kw_only=True)
    # Per-occurrence status parallel to ``attachments`` when payloads were loaded
    # by a container reader (``"part"``, ``"meta"``, or ``"damaged"``), so bundle
    # ordering keeps each recovered or metadata-only item in its exact place.
    _attachment_slot_kinds: list[str] = field(default_factory=list, kw_only=True)
    # Parallel to ``attachment_parts`` in a message with TNEF containers: the reference
    # that ``tnef_info`` has for that very part, or None. Equal files stay apart by it.
    _attachment_part_refs: list[AttachmentRef | None] = field(default_factory=list, kw_only=True, repr=False)
    # Calendar parts left out of ``calendar_parts`` because of their decoded size.
    oversized_calendar_parts: int = field(default=0, kw_only=True)
    empty_html_alternative: bool = field(default=False, kw_only=True)
    empty_html_only: bool = field(default=False, kw_only=True)
    fallback_text_body: str | None = field(default=None, kw_only=True)
    # Individual plain-text parts before joining into ``text_body`` /
    # ``fallback_text_body`` so hidden-text cleaning never lets escape
    # sequences span MIME boundaries. Empty when a single part or unpopulated.
    text_body_parts: tuple[str, ...] = field(default=(), kw_only=True)
    fallback_text_body_parts: tuple[str, ...] = field(default=(), kw_only=True)
    # The consecutive body parts in MIME order, as sent, when there are several
    # and one is HTML (or stands for a text/plain alternative). Empty otherwise.
    sequential_body_segments: tuple[SequentialBodySegment, ...] = field(default=(), kw_only=True)
    # Structured address and threading headers with a "truncated" flag, still to be
    # cleaned value by value. None on an attached message and unless asked for.
    raw_header_metadata: dict[str, Any] | None = field(default=None, kw_only=True)
    # Front matter of the container the message came in, such as ``source_emlx``:
    # untrusted, and never mixed with the message's own headers.
    source_metadata: dict[str, Any] | None = field(default=None, kw_only=True)
    # S/MIME and OpenPGP layers of this message in document order. Those of an
    # attached message are on its own entry of ``embedded_messages`` only.
    security_parts: list[SecurityPart] = field(default_factory=list, kw_only=True)
    amp_info: AmpInfo | None = field(default=None, kw_only=True)
    # The Outlook TNEF containers of this message. Their files and attached messages
    # are in the lists above; their bodies are only used by a conversion, and only
    # when nothing of the message's own body is visible with its options.
    tnef_info: TnefInfo | None = field(default=None, kw_only=True)
    tnef_bodies: list[TnefBody] = field(default_factory=list, kw_only=True, repr=False)
    # Deferred S/MIME handoff for an IPM.Note.SMIME message whose MAPI body candidates
    # are option-dependent (e.g. hidden-only HTML); invoked only if none show visibly.
    _tnef_smime_fallback: Callable[[], ParsedEmail | None] | None = field(
        default=None, kw_only=True, repr=False, compare=False,
    )
    # What each container listed here gave, for the message around this attached one.
    _tnef_occurrences: list[TnefOccurrence] = field(default_factory=list, kw_only=True, repr=False)
    # What the body does not show, in document order.
    omission_notices: list[OmissionNotice] = field(default_factory=list, kw_only=True)
    # The Content-IDs of parts kept for the fields above. A signature image that
    # names one never removes its attachment.
    protected_cids: frozenset[str] = field(default_factory=frozenset, kw_only=True)
    security_outline: SecurityOutline | None = field(default=None, kw_only=True, repr=False)
    _source_resolved: InitVar[bool] = False

    def __post_init__(self, _source_resolved: bool) -> None:
        if not _source_resolved:
            self.source = self.source.resolve()
        self.headers = dict(self.headers)
        self.attachments = list(self.attachments)
        self.attachment_parts = list(self.attachment_parts)
        self.metadata_only_attachments = list(self.metadata_only_attachments)
        self._attachment_slot_kinds = list(self._attachment_slot_kinds)
        self._attachment_part_refs = list(self._attachment_part_refs)
        self.inline_cid_to_filename = dict(self.inline_cid_to_filename)
        self.inline_cid_to_data_uri = dict(self.inline_cid_to_data_uri)
        self.inline_cid_skip_reasons = dict(self.inline_cid_skip_reasons)
        self.ambiguous_inline_cids = frozenset(self.ambiguous_inline_cids)
        self.outer_body_cids = frozenset(self.outer_body_cids)
        self.calendar_parts = list(self.calendar_parts)
        self.body_candidates = list(self.body_candidates)
        self.defects = list(self.defects)
        self.embedded_messages = list(self.embedded_messages)
        self.report_parts = list(self.report_parts)
        self.security_parts = list(self.security_parts)
        self.omission_notices = list(self.omission_notices)
        self.tnef_bodies = list(self.tnef_bodies)
        self._tnef_occurrences = list(self._tnef_occurrences)
        if self.source_metadata is not None:
            self.source_metadata = clone_metadata_value(self.source_metadata)


@dataclass(slots=True)
class ThreadedContent:
    """Output of thread splitting/zoning stage."""

    zones: list[Zone]

    def __post_init__(self) -> None:
        self.zones = list(self.zones)


@dataclass(slots=True)
class MimeModel:
    """Internal normalized MIME model used for body selection and diagnostics."""

    parts: list[str]
    defects: list[PartDefect]
    body_candidates: list[BodyCandidate]
    selected_body_id: str | None = None

    def __post_init__(self) -> None:
        self.parts = list(self.parts)
        self.defects = list(self.defects)
        self.body_candidates = list(self.body_candidates)


@dataclass(slots=True)
class ConversationZone:
    """Internal typed zone with source and confidence metadata."""

    kind: ZoneKind
    content: str
    source_kind: str
    client_hint: str | None = None
    confidence: float = 1.0
    metadata: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.metadata = dict(self.metadata)


@dataclass(slots=True)
class ConversationTrace:
    """Internal trace of body selection and degradation decisions."""

    selected_body_kind: str
    rules_triggered: list[str] = field(default_factory=list)
    fallback_used: str | None = None
    defects: list[PartDefect] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.rules_triggered = list(self.rules_triggered)
        self.defects = list(self.defects)
        self.notes = list(self.notes)


@dataclass(slots=True)
class RenderedMarkdown:
    """Final markdown output before writing to disk."""

    front_matter: dict[str, Any]
    body: str

    def __post_init__(self) -> None:
        self.front_matter = dict(self.front_matter)


class AddressEntry(TypedDict):
    """One mailbox of an address header. ``address`` is empty when none could be read."""

    name: str
    address: str


# Functional form: "from" is a Python keyword.
EmailMetadata = TypedDict(
    "EmailMetadata",
    {
        "from": list[AddressEntry],
        "to": list[AddressEntry],
        "cc": list[AddressEntry],
        "date": str | None,
        "subject": str,
        "message_id": str | None,
        "in_reply_to": list[str],
        "references": list[str],
        "gmail_labels": str | None,
        "gmail_thread_id": str | None,
    },
)


def _empty_metadata() -> EmailMetadata:
    return {
        "from": [],
        "to": [],
        "cc": [],
        "date": None,
        "subject": "",
        "message_id": None,
        "in_reply_to": [],
        "references": [],
        "gmail_labels": None,
        "gmail_thread_id": None,
    }


@dataclass(slots=True)
class ConversionOutput:
    """In-memory result returned by convert_bytes/convert_stream."""

    markdown: str | None
    metadata: EmailMetadata
    attachments: list[str]
    attachment_parts: list[AttachmentPart]
    diagnostics: dict[str, Any] | None
    hidden_text_stripped: bool
    success: bool
    error: str | None = None
    error_code: str | None = None
    plain_text_fallback_available: bool | None = None
    html_repair_available: bool | None = None

    def __post_init__(self) -> None:
        self.metadata = cast(EmailMetadata, {**_empty_metadata(), **deepcopy(self.metadata)})
        self.attachments = list(self.attachments)
        # Copies of the parts share the immutable payload bytes.
        self.attachment_parts = [replace(part) for part in self.attachment_parts]
        self.diagnostics = deepcopy(self.diagnostics)

    @property
    def warnings(self) -> list[dict[str, str]]:
        """A detached copy of the diagnostics warnings."""
        if self.diagnostics is None:
            return []
        return [dict(warning) for warning in self.diagnostics.get("warnings", [])]


@dataclass(slots=True)
class ConvertResult:
    """Public conversion result contract returned by convert/convert_dir."""

    source: Path
    output: Path | None
    subject: str
    sender: str
    date: str | None
    attachments: list[str]
    success: bool
    error: str | None
    dry_run: bool
    error_code: str | None = None
    plain_text_fallback_available: bool | None = None
    html_repair_available: bool | None = None
    _source_resolved: InitVar[bool] = False

    def __post_init__(self, _source_resolved: bool) -> None:
        if not _source_resolved:
            self.source = resolve_path(self.source)
        self.output = None if self.output is None else resolve_path(self.output)
        self.attachments = list(self.attachments)


@dataclass(slots=True)
class BundleResult:
    """Result contract for bundle-oriented conversion output."""

    source: Path
    bundle: Path | None
    markdown: Path | None
    source_artifact: Path | None
    attachments: list[Path]
    success: bool
    error: str | None
    dry_run: bool
    error_code: str | None = None
    plain_text_fallback_available: bool | None = None
    html_repair_available: bool | None = None

    def __post_init__(self) -> None:
        self.source = resolve_path(self.source)
        self.bundle = None if self.bundle is None else resolve_path(self.bundle)
        self.markdown = None if self.markdown is None else resolve_path(self.markdown)
        self.source_artifact = None if self.source_artifact is None else resolve_path(self.source_artifact)
        self.attachments = [resolve_path(Path(path)) for path in self.attachments]
