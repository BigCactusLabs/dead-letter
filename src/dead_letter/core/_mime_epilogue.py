"""Epilogue continuation and nested-boundary recovery helpers for MIME parsing."""

from __future__ import annotations

import base64
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from email import policy
from email.message import Message
from email.parser import BytesParser
from typing import Any

try:
    # mail-parser's own reading of MIME continuations in a root epilogue.
    from mailparser.epilogue import epilogue_spans as _epilogue_spans
except ImportError:  # pragma: no cover - mail-parser releases without epilogue recovery
    _epilogue_spans = None

from dead_letter.core.attachments import is_isolated_type
from dead_letter.core.charset_labels import (
    MAIL_POLICY,
    as_sent,
    bounded_header,
    bounding,
    has_bounded_parameters,
)


@dataclass(slots=True)
class _EpilogueEntity:
    """One entity mail-parser rebuilt from an epilogue, read again.

    ``texts`` holds mail-parser's own body texts of an entity that could not be
    read the same way, as parts, so that none of them is lost. ``wire_sources``
    pairs the root message and any nested multiparts whose dropped boundary was
    restored with the bytes each was parsed from, for isolated-part extraction.
    ``has_named_text`` records whether the recovered chunk contained a named
    inline text attachment even if its container boundary could not be restored.
    ``at_root`` is false for a multipart whose own boundary closed an enclosing one.
    ``parser_reading`` holds the parts mail-parser itself retained, where they
    are not those of ``message``, and ``other_reading`` another local reading.
    ``positions`` maps the ``id()`` of a part to its place in ``mime_tree``, and
    ``known`` holds the ``id()`` of the parts that an earlier one of these
    readings holds too. ``isolated`` pairs the top-level isolated parts of all
    with their wire attachments.
    """

    message: Message
    data: bytes
    texts: list[Message]
    wire_sources: list[tuple[Message, bytes]]
    has_named_text: bool = False
    at_root: bool = True
    parser_reading: Message | None = None
    other_reading: Message | None = None
    positions: dict[int, int] = field(default_factory=dict)
    known: set[int] = field(default_factory=set)
    isolated: list[tuple[Message, dict[str, Any]]] = field(default_factory=list)
    chunk_indexes: frozenset[int] = field(default_factory=frozenset)
    claimed_positions: dict[int, set[int]] = field(default_factory=dict)

    def readings(self) -> list[Message]:
        """The root of each reading, mail-parser's own one first."""
        return [
            reading for reading in (self.parser_reading, self.message, self.other_reading) if reading is not None
        ]

    def nodes(self) -> Iterator[Message]:
        for reading in self.readings():
            yield from reading.walk()


def _recovered_chunks(tree: list[Any], first: int) -> list[list[dict[str, Any]]]:
    """The ``mime_tree`` entries from ``first`` on, one list for each entity rebuilt from an epilogue."""
    chunks: list[list[dict[str, Any]]] = []
    for entry in tree[first:]:
        if not isinstance(entry, dict):
            return []
        parent = entry.get("parent")
        if not chunks or parent is None or (isinstance(parent, int) and parent < first):
            chunks.append([])
        chunks[-1].append(entry)
    return chunks


def _raw_headers(part: Message) -> tuple[tuple[str, str], ...]:
    return tuple((name, str(as_sent(value)).strip(" \t\r\n")) for name, value in part.raw_items())


def _raw_leaf(part: Message) -> tuple[object, object]:
    """The header fields of a part and the payload of a leaf, both as sent. Nothing is decoded."""
    return _raw_headers(part), None if part.is_multipart() else getattr(part, "_payload", None)


def _text_part(subtype: str, text: str) -> Message:
    part = Message()
    part["Content-Type"] = f"text/{subtype}; charset=utf-8"
    part["Content-Transfer-Encoding"] = "base64"
    part.set_payload(base64.b64encode(text.encode("utf-8", "replace")).decode("ascii"))
    return part


def _with_boundary(data: bytes, entry: dict[str, Any]) -> bytes | None:
    """An entity whose shortened type lost its boundary, with the one mail-parser read before it.

    The first of two fields with one name is used. The bytes of the parts do not change.
    """
    content_type = entry.get("content_type")
    boundary = entry.get("boundary")
    if (
        not isinstance(content_type, str) or not isinstance(boundary, str)
        or not content_type.isprintable() or not content_type.isascii()
        or not boundary.isprintable() or not boundary.isascii()
    ):
        return None
    quoted = boundary.replace("\\", "\\\\").replace('"', '\\"')
    header = f'{content_type}; boundary="{quoted}"'
    if bounded_header("Content-Type", header) is not header:
        return None
    headers = BytesParser(policy=MAIL_POLICY).parsebytes(data, headersonly=True)
    if not has_bounded_parameters(headers) or headers.get_boundary() is not None:
        return None
    return f"Content-Type: {header}\r\n".encode("ascii") + data


def _epilogue_readings(
    data: bytes, entry: dict[str, Any], *, is_digest: bool,
) -> Iterator[tuple[Message, bytes]]:
    """Readings of one epilogue entity with the bytes each was made from, the preferred one first."""
    for parse_policy, restore in ((MAIL_POLICY, False), (bounding(policy.compat32), False), (MAIL_POLICY, True)):
        wire = _with_boundary(data, entry) if restore else data
        if wire is None:
            continue
        try:
            candidate = BytesParser(policy=parse_policy).parsebytes(wire)
        except (UnicodeError, ValueError):
            continue
        if is_digest and "Content-Type" not in candidate:
            candidate.set_default_type("message/rfc822")
        yield candidate, wire


def _epilogue_chunk_texts(
    chunk: list[dict[str, Any]],
    found: dict[int, tuple[int, str]],
    hidden: set[int],
    *,
    shown_branches: Callable[[str, list[list[Message]]], list[Message]],
) -> list[Message]:
    """Body parts for one recovered epilogue chunk, respecting container alternatives, digests and attachments."""
    if not chunk:
        return []
    by_parent: dict[int, list[dict[str, Any]]] = {}
    chunk_indexes = {entry.get("index") for entry in chunk}
    for entry in chunk[1:]:
        parent = entry.get("parent")
        if isinstance(parent, int) and parent in chunk_indexes:
            by_parent.setdefault(parent, []).append(entry)

    def walk(entry: dict[str, Any], *, embedded: bool = False) -> list[Message]:
        index = entry.get("index")
        if not isinstance(index, int) or index in hidden:
            return []
        content_type = str(entry.get("content_type") or "").strip().lower()
        if is_isolated_type(content_type):
            return []
        nested = embedded or content_type == "multipart/digest"
        children = by_parent.get(index)
        if children:
            return shown_branches(content_type, [walk(child, embedded=nested) for child in children])
        if nested:
            return []
        if entry.get("attachment") is not None or "attachment" in (entry.get("roles") or ()):
            return []
        which, text = found.get(index, (2, ""))
        return [_text_part("html" if which else "plain", text)] if which < 2 else []

    return walk(chunk[0])


def _restore_nested_boundaries(
    root: Message,
    data: bytes,
    chunk: list[dict[str, Any]],
) -> list[tuple[Message, bytes]]:
    """Restore dropped boundaries on nested epilogue multiparts whose mail-parser tree has children."""
    wire_sources: list[tuple[Message, bytes]] = [(root, data)]
    if not chunk:
        return wire_sources
    by_parent: dict[int, list[dict[str, Any]]] = {}
    chunk_indexes = {entry.get("index") for entry in chunk}
    for entry in chunk[1:]:
        parent = entry.get("parent")
        if isinstance(parent, int) and parent in chunk_indexes:
            by_parent.setdefault(parent, []).append(entry)

    def restore(node: Message, entry: dict[str, Any]) -> None:
        index = entry.get("index")
        if not isinstance(index, int) or not node.is_multipart():
            return
        payload = node.get_payload()
        child_entries = by_parent.get(index, [])
        if not isinstance(payload, list) or len(payload) != len(child_entries):
            return
        for pos, (child, child_entry) in enumerate(zip(payload, child_entries)):
            if not isinstance(child, Message):
                continue
            if (
                not child.is_multipart()
                and has_bounded_parameters(child)
                and child.get_boundary() is None
                and child_entry.get("boundary")
            ):
                body = getattr(child, "_payload", None)
                if not isinstance(body, str):
                    continue
                try:
                    raw_headers = b"".join(
                        f"{name}: {as_sent(value)}\r\n".encode("utf-8", "surrogateescape")
                        for name, value in child.raw_items()
                    )
                    child_raw = raw_headers + b"\r\n" + body.encode("utf-8", "surrogateescape")
                except UnicodeEncodeError:
                    continue
                restored_wire = _with_boundary(child_raw, child_entry)
                if restored_wire is None:
                    continue
                try:
                    restored_child = BytesParser(policy=MAIL_POLICY).parsebytes(restored_wire)
                except (UnicodeError, ValueError):
                    continue
                payload[pos] = restored_child
                wire_sources.append((restored_child, restored_wire))
                restore(restored_child, child_entry)
            elif child.is_multipart():
                restore(child, child_entry)

    restore(root, chunk[0])
    return wire_sources


def _recovered_entity(
    message: Message,
    data: bytes,
    wire_sources: list[tuple[Message, bytes]],
    chunk: list[dict[str, Any]],
    retained: dict[int, Message],
    *,
    texts: list[Message],
    at_root: bool = True,
    other_reading: Message | None = None,
    match_parser_reading: Callable[[_EpilogueEntity, list[dict[str, Any]], dict[int, Message]], None],
    find_isolated: Callable[[_EpilogueEntity], None],
    has_named_inline_text: Callable[[_EpilogueEntity, list[dict[str, Any]]], bool],
) -> _EpilogueEntity:
    """The entity mail-parser describes in ``chunk``, from the local readings and mail-parser's own parts."""
    entity = _EpilogueEntity(
        message, data, texts=texts, wire_sources=wire_sources, at_root=at_root, other_reading=other_reading,
        chunk_indexes=frozenset(index for entry in chunk if isinstance((index := entry.get("index")), int)),
    )
    match_parser_reading(entity, chunk, retained)
    find_isolated(entity)
    entity.has_named_text = has_named_inline_text(entity, chunk)
    return entity


def _epilogue_entities(
    parsed: Any,
    texts_as_sent: Any,
    parser_message: Message | None,
    *,
    texts_by_entry: Callable[[Any], dict[int, tuple[int, str]] | None],
    positions_below_isolated: Callable[[list[dict[str, Any]]], set[int]],
    retained_parts: Callable[[Any], dict[int, Message]],
    shown_branches: Callable[[str, list[list[Message]]], list[Message]],
    build_entity: Callable[..., _EpilogueEntity],
) -> list[_EpilogueEntity]:
    """The entities mail-parser rebuilt from the root epilogue, read again, with their bytes.

    mail-parser lists such entities in its body text and ``mime_tree`` only,
    never in a Message tree. Its candidate spans are parsed here with the
    stdlib parser, whose reading is compared with mail-parser's own tree
    entries for them, in order. mail-parser reads these header fields whole,
    so the two also differ where a field had to be shortened. The text of such
    an entity comes from ``texts_as_sent``, which holds no normalized text.
    """
    if (
        _epilogue_spans is None
        or parser_message is None
        or "MimeEpilogueDefect" not in (getattr(parsed, "defects_categories", None) or ())
        or not parser_message.is_multipart()
    ):
        return []
    tree = getattr(parsed, "mime_tree", None)
    epilogue = parser_message.epilogue
    boundary = parser_message.get_boundary()
    if not isinstance(tree, list) or not isinstance(epilogue, str) or not epilogue or not boundary:
        return []
    first = sum(1 for _ in parser_message.walk())
    # Group mail-parser's recovered mime_tree entries into root-level chunks
    # (each starting at parent == 0) so one mismatched nested subtree or a
    # recovery-limit truncation does not discard valid sibling spans. Subtrees
    # rooted at a non-root node (such as a nested close-clash) belong to that
    # inner container, not the root epilogue.
    chunks = [chunk for chunk in _recovered_chunks(tree, first) if chunk[0].get("parent") == 0]
    if not chunks:
        return []
    found = (texts_by_entry(texts_as_sent) if texts_as_sent is not None else None) or {}
    hidden = positions_below_isolated(tree) if found else set()
    texts = [
        _epilogue_chunk_texts(chunk, found, hidden, shown_branches=shown_branches)
        for chunk in chunks
    ]
    retained = retained_parts(parsed)

    is_digest = parser_message.get_content_type() == "multipart/digest"
    entities: list[_EpilogueEntity] = []
    try:
        raw_spans = [
            epilogue[start:end].encode("ascii", "surrogateescape")
            for start, end in _epilogue_spans(epilogue, boundary)
            if start is not None and end is not None
        ]
    except (UnicodeError, ValueError):
        return []

    chunk_index = 0
    for data in raw_spans:
        if chunk_index >= len(chunks):
            break
        chunk = chunks[chunk_index]
        expected_types = [entry.get("content_type") for entry in chunk]
        chosen: tuple[Message, bytes, list[tuple[Message, bytes]]] | None = None
        preferred: Message | None = None
        fallback: tuple[Message, bytes, list[tuple[Message, bytes]]] | None = None
        for candidate, wire in _epilogue_readings(data, chunk[0], is_digest=is_digest):
            wire_sources = _restore_nested_boundaries(candidate, wire, chunk)
            if preferred is None:
                preferred = candidate
            walk_types = [node.get_content_type() for node in candidate.walk()]
            if walk_types == expected_types:
                chosen = candidate, wire, wire_sources
                break
            # A shortened type can differ from mail-parser's and is still this entity. With
            # its boundary restored, more of its parts are read, if not all of them.
            if wire is not data or len(wire_sources) > 1 or fallback is None and (
                walk_types[0] == expected_types[0] or has_bounded_parameters(candidate)
            ):
                fallback = candidate, wire, wire_sources
        entity = chosen or fallback
        if entity is None:
            continue
        message, wire, wire_sources = entity
        entities.append(build_entity(
            message, wire, wire_sources, chunk, retained, texts=[] if chosen else texts[chunk_index],
            other_reading=None if preferred is message else preferred,
        ))
        chunk_index += 1
    # Entities no span was matched to: only mail-parser's reading is known.
    for left, chunk in zip(texts[chunk_index:], chunks[chunk_index:]):
        entities.append(build_entity(Message(), b"", [], chunk, retained, texts=left))
    return entities
