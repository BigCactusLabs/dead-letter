"""O(N) byte-level pre-stubbing of huge valid base64 binary attachments.

When callers do not need attachment payloads, replacing qualifying base64
binary attachment bodies with ``b"AA==\\r\\n"`` avoids CPython's ~8x
``email.feedparser.FeedParser`` memory amplification (python/cpython#115512)
while preserving identical attachment metadata, filenames, order, and defects.
"""

from __future__ import annotations

import base64
import os

from dead_letter.core.attachments import (
    CALENDAR_TYPES,
    FORWARDED_TYPES,
    REPORT_TYPES,
    TNEF_SIGNATURE,
    TNEF_TYPES,
)

LARGE_MESSAGE_THRESHOLD = 256 * 1024
_MIN_PART_BYTES = 64 * 1024
_STUB_BODY = b"AA==\r\n"
_STUB_PREFIX = b"\x00DLSTUB:"
_STUB_NONCE_BYTES = 8
_MAX_STUB_PARTS = 0x10000
_CHUNK_BYTES = 1024 * 1024
_MAX_MULTIPART_DEPTH = 32
_HEADER_WINDOW_BYTES = 4096

_B64_ALPHABET = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
# Byte classes: alphabet -> "A", whitespace -> " ", padding -> "=", and anything
# else -> 0xFF, so ``isascii()`` is False iff a chunk holds an invalid byte.
_B64_CLASSES = bytes(
    0x41 if b in _B64_ALPHABET else 0x20 if b in b" \t\r\n" else 0x3D if b == 0x3D else 0xFF
    for b in range(256)
)

_EXCLUDED_TYPES = frozenset(
    t.encode("ascii") for t in (CALENDAR_TYPES | REPORT_TYPES | FORWARDED_TYPES | TNEF_TYPES)
)
_PREFIX_CHUNK_BYTES = 4096
_EXCLUDED_MAINTYPES = frozenset({b"text", b"multipart", b"message"})
_TOKEN_INVALID = frozenset(b'()<>@,;:\\"/[]?=\r\n \t')


def _is_clean_ascii_headers(block: bytes) -> bool:
    """True when ``block`` is pure ASCII with no NUL and no bare CR."""
    if not block or not block.isascii() or b"\x00" in block:
        return False
    pos = 0
    while (cr := block.find(b"\r", pos)) != -1:
        if cr + 1 >= len(block) or block[cr + 1] != 10:  # b"\n"
            return False
        pos = cr + 2
    return True


def _split_headers(raw: bytes, start: int, end: int) -> tuple[bytes, int] | None:
    """Return ``(header_block, body_start)`` for the MIME entity in ``raw[start:end]``."""
    # Find the earliest blank line separating headers from body. Both searches
    # share a doubling window: a message normally uses only one line-ending
    # style, so an unbounded search for the other would scan the whole body.
    # Mixed blank lines ("\n\r\n") are deliberately not header terminators.
    window = _HEADER_WINDOW_BYTES
    pos = start
    while True:
        limit = min(pos + window, end)
        crlf_pos = raw.find(b"\r\n\r\n", pos, limit)
        lf_pos = raw.find(b"\n\n", pos, limit)
        if crlf_pos != -1 or lf_pos != -1 or limit >= end:
            break
        pos = limit - 3  # keep a terminator straddling the window edge findable
        window *= 2
    if crlf_pos != -1 and (lf_pos == -1 or crlf_pos < lf_pos):
        header_end, body_start = crlf_pos, crlf_pos + 4
    elif lf_pos != -1:
        header_end, body_start = lf_pos, lf_pos + 2
    else:
        return None
    block = raw[start:header_end]
    if not _is_clean_ascii_headers(block):
        return None
    return block, body_start


def _parse_headers(block: bytes) -> dict[bytes, list[bytes]] | None:
    """Parse folded ASCII MIME headers into lowercased name -> raw value lists."""
    headers: dict[bytes, list[bytes]] = {}
    current_name: bytes | None = None
    current_parts: list[bytes] = []

    def flush() -> None:
        nonlocal current_name, current_parts
        if current_name is not None:
            headers.setdefault(current_name, []).append(b" ".join(current_parts))
            current_name = None
            current_parts = []

    for line in block.split(b"\n"):
        if line.endswith(b"\r"):
            line = line[:-1]
        if not line:
            return None
        if line[0] in (32, 9):  # space or tab: folded continuation
            if current_name is None:
                return None
            stripped = line.strip(b" \t")
            if stripped:
                current_parts.append(stripped)
            continue
        flush()
        colon = line.find(b":")
        if colon <= 0:
            return None
        name = line[:colon]
        # RFC 5322 field-name: printable ASCII excluding ":" and whitespace.
        if any(b <= 32 or b >= 127 for b in name):
            return None
        current_name = name.lower()
        val = line[colon + 1 :].strip(b" \t")
        current_parts = [val] if val else []

    flush()
    return headers


def _is_valid_mime_type(mime_type: bytes) -> bool:
    parts = mime_type.split(b"/")
    if len(parts) != 2:
        return False
    main, sub = parts
    return bool(main and sub) and not any(
        b <= 32 or b >= 127 or b in _TOKEN_INVALID for b in main + sub
    )


def _extract_boundary(ct_value: bytes) -> bytes | None:
    """Extract a single unambiguous ASCII boundary from a ``multipart/*`` Content-Type."""
    if b"(" in ct_value:
        return None
    segments = _split_header_params(ct_value)
    if segments is None or not segments:
        return None
    mime_type = segments[0].strip(b" \t").lower()
    if not mime_type.startswith(b"multipart/") or not _is_valid_mime_type(mime_type):
        return None
    boundary: bytes | None = None
    for param in segments[1:]:
        stripped = param.strip(b" \t")
        if not stripped:
            continue
        eq = stripped.find(b"=")
        if eq <= 0:
            return None
        key = stripped[:eq].strip(b" \t").lower()
        if key == b"boundary*":
            return None
        if key != b"boundary":
            if key.startswith(b"boundary*"):
                return None
            continue
        if boundary is not None:
            return None
        val = stripped[eq + 1 :].strip(b" \t")
        if not val:
            return None
        if val.startswith(b'"'):
            if len(val) < 2 or not val.endswith(b'"'):
                return None
            val = val[1:-1]
            # Reject escapes or embedded quotes inside quoted boundary.
            if b'"' in val or b"\\" in val:
                return None
        elif any(b <= 32 or b >= 127 or b in _TOKEN_INVALID for b in val):
            return None
        if not (1 <= len(val) <= 200) or not all(32 <= b < 127 for b in val):
            return None
        if val.endswith(b" "):
            return None
        boundary = val
    return boundary


def _split_header_params(value: bytes) -> list[bytes] | None:
    """Split a header value on ``;`` outside double-quoted strings."""
    parts: list[bytes] = []
    start = 0
    in_quote = False
    i = 0
    n = len(value)
    while i < n:
        ch = value[i]
        if in_quote:
            if ch == 92:  # backslash escape
                return None
            if ch == 34:  # double quote
                in_quote = False
        else:
            if ch == 34:
                in_quote = True
            elif ch == 59:  # semicolon
                parts.append(value[start:i])
                start = i + 1
        i += 1
    if in_quote:
        return None
    parts.append(value[start:])
    return parts


def _boundary_clashes(boundary: bytes, active: tuple[bytes, ...]) -> bool:
    for outer in active:
        if boundary == outer or boundary.startswith(outer + b"--") or outer.startswith(boundary + b"--"):
            return True
    return False


def _is_strict_base64(raw: bytes, start: int, end: int) -> bool:
    """Return True iff ``raw[start:end]`` is non-empty, 100% strictly valid base64.

    Processed in bounded chunks so validating multi-megabyte attachments uses
    negligible extra memory. Any non-base64 byte (including ``-`` from embedded
    boundaries) or malformed padding immediately returns False.
    """
    if end - start < _MIN_PART_BYTES:
        return False
    total_len = 0
    pad_count = 0
    for pos in range(start, end, _CHUNK_BYTES):
        classes = b""  # free the previous chunk before allocating the next
        classes = raw[pos : min(pos + _CHUNK_BYTES, end)].translate(_B64_CLASSES)
        if not classes.isascii():
            return False
        total_len += len(classes) - classes.count(b" ")
        # From the first "=" onward (across chunks), only "=" and whitespace may follow.
        pad_start = 0 if pad_count else classes.find(b"=")
        if pad_start == -1:
            continue
        if classes.find(b"A", pad_start) != -1:
            return False
        pad_count += classes.count(b"=", pad_start)
        if pad_count > 2:
            return False
    return total_len > 0 and total_len % 4 == 0


def _starts_with_tnef(raw: bytes, start: int, end: int) -> bool:
    """Whether the base64 in ``raw[start:end]`` starts with the TNEF signature: such a part is always read.

    White space can come before and between the characters, so it is passed over, however
    long it is. That reads each byte once, as the check of the whole part does.
    """
    found = b""
    for pos in range(start, end, _PREFIX_CHUNK_BYTES):
        found += raw[pos : min(pos + _PREFIX_CHUNK_BYTES, end)].translate(None, b" \t\r\n")[:8]
        if len(found) >= 8:
            break
    try:
        return base64.b64decode(found[:8], validate=True).startswith(TNEF_SIGNATURE)
    except ValueError:
        return False


def _qualifies_for_stub(
    headers: dict[bytes, list[bytes]],
    *,
    include_inline_data_uris: bool,
) -> bool:
    """Check all header guardrails for pre-stubbing a leaf MIME attachment."""
    # Exactly one Content-Transfer-Encoding: base64 (no comments or params).
    cte_values = headers.get(b"content-transfer-encoding")
    if cte_values is None or len(cte_values) != 1:
        return False
    if cte_values[0].strip(b" \t").lower() != b"base64":
        return False

    # Content-Disposition must be present and explicitly "attachment".
    disp_values = headers.get(b"content-disposition")
    if disp_values is None or len(disp_values) != 1:
        return False
    disp_raw = disp_values[0]
    if b"(" in disp_raw:
        return False
    disp_head = disp_raw.split(b";", 1)[0].strip(b" \t").lower()
    if disp_head != b"attachment":
        return False

    # Content-Type must be present, comment-free, and a non-text/non-container/non-special type.
    ct_values = headers.get(b"content-type")
    if ct_values is None or len(ct_values) != 1:
        return False
    ct_raw = ct_values[0]
    if b"(" in ct_raw:
        return False
    mime_type = ct_raw.split(b";", 1)[0].strip(b" \t").lower()
    if not _is_valid_mime_type(mime_type):
        return False
    maintype = mime_type.split(b"/", 1)[0]
    if maintype in _EXCLUDED_MAINTYPES or mime_type in _EXCLUDED_TYPES:
        return False

    # Preserve Content-ID parts whenever inline data URIs are requested.
    if include_inline_data_uris and b"content-id" in headers:
        return False

    return True


def _iter_boundary_lines(
    raw: bytes,
    start: int,
    end: int,
    boundary: bytes,
) -> list[tuple[int, int, int, bool]]:
    """Return ``(line_break_before, delim_start, next_part_start, is_close)`` tuples."""
    delim = b"--" + boundary
    delim_len = len(delim)
    found: list[tuple[int, int, int, bool]] = []
    search_pos = start
    while search_pos < end:
        idx = raw.find(delim, search_pos, end)
        if idx == -1:
            break
        if idx > start and raw[idx - 1] != 10:  # not at start of line
            search_pos = idx + 1
            continue
        after = idx + delim_len
        nl = raw.find(b"\n", after, end)
        line_end = end if nl == -1 else nl
        next_start = end if nl == -1 else nl + 1
        rest = raw[after:line_end]
        if rest.endswith(b"\r"):
            rest = rest[:-1]
        is_close = False
        if rest.startswith(b"--"):
            is_close = True
            rest = rest[2:]
        if not rest.strip(b" \t"):
            # Position of the line ending preceding the delimiter line.
            break_before = idx
            if idx > start and raw[idx - 1] == 10:
                break_before = idx - 2 if idx >= start + 2 and raw[idx - 2] == 13 else idx - 1
            found.append((break_before, idx, next_start, is_close))
            if is_close:
                break
        search_pos = next_start
    return found


def _collect_stub_spans(
    raw: bytes,
    body_start: int,
    body_end: int,
    boundary: bytes,
    active_boundaries: tuple[bytes, ...],
    *,
    include_inline_data_uris: bool,
    spans: list[tuple[int, int]],
    depth: int = 0,
) -> None:
    """Recursively collect ``(start, end)`` byte spans eligible for stubbing."""
    if depth >= _MAX_MULTIPART_DEPTH:
        return
    delims = _iter_boundary_lines(raw, body_start, body_end, boundary)
    if len(delims) < 2:
        return
    for index in range(len(delims) - 1):
        _, _, part_start, is_close = delims[index]
        if is_close:
            break
        part_end, _, _, _ = delims[index + 1]
        if part_end <= part_start:
            continue
        split = _split_headers(raw, part_start, part_end)
        if split is None:
            continue
        header_block, part_body_start = split
        headers = _parse_headers(header_block)
        if headers is None:
            continue
        # Descend into nested multipart/* containers cleanly.
        ct_values = headers.get(b"content-type")
        if ct_values is not None and len(ct_values) == 1:
            inner_boundary = _extract_boundary(ct_values[0])
            if inner_boundary is not None:
                if not _boundary_clashes(inner_boundary, active_boundaries):
                    _collect_stub_spans(
                        raw,
                        part_body_start,
                        part_end,
                        inner_boundary,
                        (*active_boundaries, inner_boundary),
                        include_inline_data_uris=include_inline_data_uris,
                        spans=spans,
                        depth=depth + 1,
                    )
                continue
        if part_end - part_body_start < _MIN_PART_BYTES:
            continue
        if not _qualifies_for_stub(headers, include_inline_data_uris=include_inline_data_uris):
            continue
        if _starts_with_tnef(raw, part_body_start, part_end):
            continue
        if _is_strict_base64(raw, part_body_start, part_end):
            spans.append((part_body_start, part_end))


def _find_stub_spans(
    raw: bytes,
    *,
    include_inline_data_uris: bool,
) -> list[tuple[int, int]]:
    """Return qualifying ``(body_start, body_end)`` spans, or empty list."""
    if len(raw) < LARGE_MESSAGE_THRESHOLD:
        return []
    split = _split_headers(raw, 0, len(raw))
    if split is None:
        return []
    header_block, body_start = split
    headers = _parse_headers(header_block)
    if headers is None:
        return []
    ct_values = headers.get(b"content-type")
    if ct_values is None or len(ct_values) != 1:
        return []
    boundary = _extract_boundary(ct_values[0])
    if boundary is None:
        return []
    spans: list[tuple[int, int]] = []
    _collect_stub_spans(
        raw,
        body_start,
        len(raw),
        boundary,
        (boundary,),
        include_inline_data_uris=include_inline_data_uris,
        spans=spans,
    )
    return spans


def stub_large_binary_attachments_with_spans(
    raw: bytes,
    *,
    include_inline_data_uris: bool,
    include_calendar_parts: bool,
) -> tuple[bytes, dict[bytes, tuple[int, int]]]:
    """Replace huge valid base64 binary attachment bodies with unique markers.

    Each marker is ``b"\\x00DLSTUB:" + index(2B) + nonce(8B)`` (18 bytes -> exact
    24 ASCII base64 bytes + ``b"\\r\\n"``). Callers that need exact payloads map
    each decoded marker back to its original ``(body_start, body_end)`` slice in
    ``raw`` and decode it once after MIME parsing.

    Returns ``(raw, {})`` (zero copy) when ``len(raw) < 256 KiB`` or when no
    parts satisfy every safety guardrail. ``include_calendar_parts`` is accepted
    for contract symmetry; calendar types are never stubbed regardless.
    """
    del include_calendar_parts
    spans = _find_stub_spans(raw, include_inline_data_uris=include_inline_data_uris)
    if not spans:
        return raw, {}
    nonce = os.urandom(_STUB_NONCE_BYTES)
    marker_spans: dict[bytes, tuple[int, int]] = {}
    out = bytearray()
    cursor = 0
    for index, (start, end) in enumerate(spans):
        if index >= _MAX_STUB_PARTS:
            break
        marker = _STUB_PREFIX + index.to_bytes(2, "big") + nonce
        marker_spans[marker] = (start, end)
        out.extend(raw[cursor:start])
        out.extend(base64.b64encode(marker))
        out.extend(b"\r\n")
        cursor = end
    out.extend(raw[cursor:])
    return bytes(out), marker_spans


def stub_large_binary_attachments(
    raw: bytes,
    *,
    include_inline_data_uris: bool,
    include_calendar_parts: bool,
) -> bytes:
    """Replace huge valid base64 binary attachment bodies with ``b"AA==\\r\\n"``.

    Returns ``raw`` itself (zero copy) when ``len(raw) < 256 KiB`` or when no
    parts satisfy every safety guardrail. ``include_calendar_parts`` is accepted
    for contract symmetry; calendar types are never stubbed regardless.
    """
    del include_calendar_parts
    spans = _find_stub_spans(raw, include_inline_data_uris=include_inline_data_uris)
    if not spans:
        return raw
    out = bytearray()
    cursor = 0
    for start, end in spans:
        out.extend(raw[cursor:start])
        out.extend(_STUB_BODY)
        cursor = end
    out.extend(raw[cursor:])
    return bytes(out)
