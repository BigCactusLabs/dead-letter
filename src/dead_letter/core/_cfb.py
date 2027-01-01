"""Bounded [MS-CFB] compound file reader, and the budget every MAPI container shares.

Pure bytes in, bytes out: nothing here opens a file. Every sector number, chain,
tree link and size in the input is untrusted. Written from the [MS-CFB]
specification only.
"""

from __future__ import annotations

import io
import struct
import sys
from array import array
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Literal

from dead_letter.core.mime import MAX_EMBEDDED_MESSAGE_DEPTH, MAX_EMBEDDED_MESSAGES
from dead_letter.core.types import DEFAULT_MAX_MESSAGE_BYTES

MAX_COMPOUND_BYTES = DEFAULT_MAX_MESSAGE_BYTES
MAX_RTF_BYTES = 16 * 1024 * 1024
MAX_COMPOUND_NODES = 4_096

SIGNATURE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_READ_CHUNK_BYTES = 1024 * 1024
_HEADER_BYTES = 512
_HEADER_DIFAT_ENTRIES = 109
_MINI_SECTOR_BYTES = 64
_MINI_STREAM_CUTOFF = 4_096
_ENTRY_BYTES = 128
_MAX_REGULAR_SECTOR = 0xFFFFFFFA
_END_OF_CHAIN = 0xFFFFFFFE
_FREE_SECTOR = 0xFFFFFFFF
_NO_STREAM = 0xFFFFFFFF
# Major version -> sector shift.
_SECTOR_SHIFTS = {3: 9, 4: 12}

_ERROR_MESSAGES = {
    "msg_invalid_format": "The .msg file is not a valid Outlook message file",
    "msg_truncated": "The .msg file is shorter than its own structure declares",
    "msg_budget_exceeded": "The .msg file exceeds the limits on its size or number of parts",
}

BudgetLimit = Literal["bytes", "rtf", "nodes", "depth", "embedded"]


class MsgFormatError(ValueError):
    """A compound message file that cannot be read. The text is fixed: it never quotes input."""

    def __init__(self, code: str) -> None:
        super().__init__(_ERROR_MESSAGES[code])
        self.code = code


class CompoundBudgetError(MsgFormatError):
    """One limit of a ``CompoundBudget`` is used up.

    A caller that can do without the part catches this; otherwise it is the
    ``msg_budget_exceeded`` failure of the whole file.
    """

    def __init__(self, limit: BudgetLimit) -> None:
        super().__init__("msg_budget_exceeded")
        self.limit: BudgetLimit = limit


@dataclass(slots=True)
class CompoundBudget:
    """Cumulative limits for one source file, whatever it holds or however deep.

    One object is shared by a message and every message embedded in it, so
    nesting never multiplies a limit. ``max_total_bytes`` covers the header,
    allocation tables and directory of the container as well as the streams read
    from it. A refused charge is not recorded: a smaller part can still fit
    after a larger one did not.
    """

    max_total_bytes: int = MAX_COMPOUND_BYTES
    max_rtf_bytes: int = MAX_RTF_BYTES
    max_nodes: int = MAX_COMPOUND_NODES
    max_depth: int = MAX_EMBEDDED_MESSAGE_DEPTH
    max_embedded_messages: int = MAX_EMBEDDED_MESSAGES
    total_bytes: int = field(default=0, init=False)
    rtf_bytes: int = field(default=0, init=False)
    nodes: int = field(default=0, init=False)
    depth: int = field(default=0, init=False)
    embedded_messages: int = field(default=0, init=False)

    @property
    def remaining_bytes(self) -> int:
        return self.max_total_bytes - self.total_bytes

    @property
    def remaining_rtf_bytes(self) -> int:
        """What decompressed RTF may still take: its own limit, within the total."""
        return min(self.max_rtf_bytes - self.rtf_bytes, self.remaining_bytes)

    def consume_bytes(self, count: int) -> None:
        """Charge bytes of the source about to be read."""
        if count > self.remaining_bytes:
            raise CompoundBudgetError("bytes")
        self.total_bytes += count

    def consume_rtf(self, count: int) -> None:
        """Charge bytes about to be decompressed, against both byte limits."""
        if count > self.remaining_rtf_bytes:
            raise CompoundBudgetError("rtf")
        self.rtf_bytes += count
        self.total_bytes += count

    def consume_node(self, count: int = 1) -> None:
        """Charge directory entries, storages, recipients, attachments or properties."""
        if count > self.max_nodes - self.nodes:
            raise CompoundBudgetError("nodes")
        self.nodes += count

    def consume_embedded(self) -> None:
        """Charge one embedded message."""
        if self.embedded_messages >= self.max_embedded_messages:
            raise CompoundBudgetError("embedded")
        self.embedded_messages += 1

    @contextmanager
    def enter_depth(self) -> Generator[None, None, None]:
        """Hold one level of embedded messages for the duration of the block."""
        if self.depth >= self.max_depth:
            raise CompoundBudgetError("depth")
        self.depth += 1
        try:
            yield
        finally:
            self.depth -= 1

    @contextmanager
    def at_depth(self, depth: int) -> Generator[None, None, None]:
        """Go back to ``depth`` levels of embedded messages for the duration of the block."""
        if depth > self.max_depth:
            raise CompoundBudgetError("depth")
        outer, self.depth = self.depth, depth
        try:
            yield
        finally:
            self.depth = outer


def is_msg_path(path: Path) -> bool:
    """Whether ``path`` is named like an Outlook message file."""
    return path.suffix.lower() == ".msg"


def read_compound_file(handle: BinaryIO, size: int) -> bytes:
    """The bytes of an open compound file, refused before more than the limit is held.

    ``size`` is what the file system reports. It can be out of date, so the
    bytes that arrive are counted as well.
    """
    if size > MAX_COMPOUND_BYTES:
        raise CompoundBudgetError("bytes")
    buffer = io.BytesIO()
    while chunk := handle.read(min(_READ_CHUNK_BYTES, MAX_COMPOUND_BYTES + 1 - buffer.tell())):
        buffer.write(chunk)
        if buffer.tell() > MAX_COMPOUND_BYTES:
            raise CompoundBudgetError("bytes")
    return buffer.getvalue()


@dataclass(frozen=True, slots=True)
class CfbEntry:
    """One storage or stream of the directory tree."""

    index: int
    name: str
    kind: Literal["root", "storage", "stream"]
    start: int
    size: int
    child: int


class CfbReader:
    """Read-only access to the storages and streams of a version 3 or 4 compound file.

    Opening reads the header, the allocation tables and the directory, and
    charges each to ``budget`` before it is copied, as stream bytes are. The
    stream that holds the mini sectors is read in place, so only the small
    streams in it are charged. Directory entries are parsed, and charged, when
    their storage is listed. Raises
    ``MsgFormatError`` with ``msg_invalid_format``, ``msg_truncated`` or, as a
    ``CompoundBudgetError``, ``msg_budget_exceeded``.
    """

    def __init__(self, data: bytes, *, budget: CompoundBudget) -> None:
        if not data.startswith(SIGNATURE):
            raise MsgFormatError("msg_invalid_format")
        if len(data) < _HEADER_BYTES:
            raise MsgFormatError("msg_truncated")
        major, byte_order, sector_shift, mini_shift = struct.unpack_from("<4H", data, 26)
        (
            directory_count, fat_count, first_directory, _transaction, cutoff,
            first_mini_fat, mini_fat_count, first_difat, difat_count,
        ) = struct.unpack_from("<9I", data, 40)
        if (
            byte_order != 0xFFFE
            or _SECTOR_SHIFTS.get(major) != sector_shift
            or mini_shift != 6
            or cutoff != _MINI_STREAM_CUTOFF
            or fat_count == 0
            # Version 3 has no use for the field; version 4 always has a directory sector.
            or major == 4 and directory_count == 0
        ):
            raise MsgFormatError("msg_invalid_format")
        self._data = data
        self._view = memoryview(data)
        self._budget = budget
        self._version = major
        self._sector_bytes = 1 << sector_shift
        budget.consume_bytes(_HEADER_BYTES)
        # The header takes up sector "-1" whole; a last sector can be cut short.
        self._sector_count = max(0, -(-(len(data) - self._sector_bytes) // self._sector_bytes))
        self._fat = self._load_fat(fat_count, first_difat, difat_count)
        self._directory = self._read_table(
            self._chain(first_directory, self._sectors(directory_count) if major == 4 else None)
        )
        self._mini_fat = _uint32_table(
            self._read_table(self._chain(first_mini_fat, self._sectors(mini_fat_count))) if mini_fat_count else b""
        )
        self._visited = {0}
        self._children: dict[int, dict[str, CfbEntry]] = {}
        self.root = self._entry(0)
        self._mini_sectors: list[int] | None = None

    def children(self, storage: CfbEntry) -> dict[str, CfbEntry]:
        """The entries of a storage by upper-case name; of equal names, the first one found."""
        known = self._children.get(storage.index)
        if known is not None:
            return known
        if storage.kind == "stream":
            raise MsgFormatError("msg_invalid_format")
        found: dict[str, CfbEntry] = {}
        pending = [storage.child]
        while pending:
            index = pending.pop()
            if index == _NO_STREAM:
                continue
            # Each entry has one parent, so a second visit is a cycle or a shared subtree.
            if index in self._visited:
                raise MsgFormatError("msg_invalid_format")
            self._visited.add(index)
            self._budget.consume_node()
            entry = self._entry(index)
            found.setdefault(entry.name.upper(), entry)
            left, right = struct.unpack_from("<2I", self._directory, index * _ENTRY_BYTES + 68)
            pending += (right, left)
        self._children[storage.index] = found
        return found

    def child(self, storage: CfbEntry, name: str) -> CfbEntry | None:
        """The entry of ``storage`` with this name in any case, or None."""
        return self.children(storage).get(name.upper())

    def read_stream(self, entry: CfbEntry) -> bytes:
        """All bytes of a stream."""
        if entry.kind != "stream":
            raise MsgFormatError("msg_invalid_format")
        size = entry.size
        if size == 0:
            return b""
        if size > len(self._data):
            raise MsgFormatError("msg_truncated")
        self._budget.consume_bytes(size)
        if size < _MINI_STREAM_CUTOFF:
            pieces = self._mini_pieces(entry.start, size)
        else:
            pieces = [
                self._view[start : start + self._sector_bytes]
                for start in map(self._offset, self._chain(entry.start, self._sectors_for(size)))
            ]
        stream = b"".join(pieces)[:size]
        if len(stream) != size:
            raise MsgFormatError("msg_truncated")
        return stream

    def _offset(self, sector: int) -> int:
        return (sector + 1) * self._sector_bytes

    def _sectors_for(self, size: int) -> int:
        return -(-size // self._sector_bytes)

    def _sectors(self, count: int) -> int:
        """A declared sector count, which cannot be more than the file holds."""
        if count > self._sector_count:
            raise MsgFormatError("msg_truncated")
        return count

    def _table_sector(self, sector: int) -> memoryview:
        """A sector of an allocation table or the directory, which must be complete."""
        if sector > _MAX_REGULAR_SECTOR:
            raise MsgFormatError("msg_invalid_format")
        start = self._offset(sector)
        if start + self._sector_bytes > len(self._data):
            raise MsgFormatError("msg_truncated")
        return self._view[start : start + self._sector_bytes]

    def _read_table(self, sectors: list[int]) -> bytes:
        """The sectors of a table or the directory, charged to the budget first."""
        self._budget.consume_bytes(len(sectors) * self._sector_bytes)
        return b"".join(map(self._table_sector, sectors))

    def _load_fat(self, fat_count: int, first_difat: int, difat_count: int) -> array[int]:
        self._sectors(fat_count)
        self._sectors(difat_count)
        header = struct.unpack_from(f"<{_HEADER_DIFAT_ENTRIES}I", self._data, 76)
        sectors: list[int] = []
        for sector in header:
            if sector != _FREE_SECTOR and len(sectors) < fat_count:
                sectors.append(sector)
        seen: set[int] = set()
        following = first_difat
        for _ in range(difat_count):
            if following in seen:
                raise MsgFormatError("msg_invalid_format")
            seen.add(following)
            table = _uint32_table(self._read_table([following]))
            following = table[-1]
            if len(sectors) < fat_count:
                for sector in table[:-1]:
                    if sector != _FREE_SECTOR:
                        sectors.append(sector)
                        if len(sectors) == fat_count:
                            break
        # The last sector ends the chain. Without one, writers also leave the header field free.
        if following != _END_OF_CHAIN and (difat_count or following != _FREE_SECTOR):
            raise MsgFormatError("msg_invalid_format")
        if len(sectors) < fat_count:
            raise MsgFormatError("msg_invalid_format")
        if len(set(sectors)) != len(sectors):
            raise MsgFormatError("msg_invalid_format")
        return _uint32_table(self._read_table(sectors))

    def _chain(self, start: int, count: int | None = None) -> list[int]:
        """The sectors of a FAT chain, which must be ``count`` if that is given."""
        return _walk(self._fat, start, count, self._sector_count)

    def _mini_pieces(self, start: int, size: int) -> list[memoryview]:
        """The mini sectors of a small stream, read in place from the root entry's stream.

        That stream ends at the byte its entry declares, also inside a mini sector.
        """
        available = self.root.size
        if size > available:
            raise MsgFormatError("msg_truncated")
        if self._mini_sectors is None:
            if available > len(self._data):
                raise MsgFormatError("msg_truncated")
            self._mini_sectors = self._chain(self.root.start, self._sectors_for(available))
        limit = -(-available // _MINI_SECTOR_BYTES)
        pieces: list[memoryview] = []
        for sector in _walk(self._mini_fat, start, -(-size // _MINI_SECTOR_BYTES), limit):
            begin = sector * _MINI_SECTOR_BYTES
            length = min(_MINI_SECTOR_BYTES, size - len(pieces) * _MINI_SECTOR_BYTES)
            if begin + length > available:
                raise MsgFormatError("msg_truncated")
            index, offset = divmod(begin, self._sector_bytes)
            position = self._offset(self._mini_sectors[index]) + offset
            pieces.append(self._view[position : position + length])
        return pieces

    def _entry(self, index: int) -> CfbEntry:
        offset = index * _ENTRY_BYTES
        if offset + _ENTRY_BYTES > len(self._directory):
            raise MsgFormatError("msg_invalid_format")
        name_bytes, kind_code = struct.unpack_from("<HB", self._directory, offset + 64)
        child, = struct.unpack_from("<I", self._directory, offset + 76)
        start, size = struct.unpack_from("<IQ", self._directory, offset + 116)
        kind: Literal["root", "storage", "stream"]
        if index == 0 and kind_code == 5:
            kind = "root"
        elif index != 0 and kind_code in (1, 2):
            kind = "storage" if kind_code == 1 else "stream"
        else:
            raise MsgFormatError("msg_invalid_format")
        if name_bytes % 2 or not 2 <= name_bytes <= 64:
            raise MsgFormatError("msg_invalid_format")
        name = self._directory[offset : offset + name_bytes - 2].decode("utf-16-le", "replace")
        if self._version == 3:
            # Old writers left garbage in the high half ([MS-CFB] 2.6.1).
            size &= 0xFFFFFFFF
        return CfbEntry(index, name, kind, start, size, child)


def _uint32_table(data: bytes | memoryview) -> array[int]:
    table = array("I")
    table.frombytes(data)
    if sys.byteorder == "big":
        table.byteswap()
    return table


def _walk(table: array[int], start: int, count: int | None, limit: int) -> list[int]:
    """Follow a sector chain below ``limit`` to its end, which must come after ``count`` sectors if given.

    A chain that goes on, runs into a sector with another use or holds a sector
    twice is refused.
    """
    chain: list[int] = []
    sector = start
    while (sector != _END_OF_CHAIN) if count is None else (len(chain) < count):
        if sector > _MAX_REGULAR_SECTOR or len(chain) >= limit:
            raise MsgFormatError("msg_invalid_format")
        if sector >= limit:
            raise MsgFormatError("msg_truncated")
        if sector >= len(table):
            raise MsgFormatError("msg_invalid_format")
        chain.append(sector)
        sector = table[sector]
    if sector != _END_OF_CHAIN or len(set(chain)) != len(chain):
        raise MsgFormatError("msg_invalid_format")
    return chain
