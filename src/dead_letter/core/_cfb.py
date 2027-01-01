"""Bounded [MS-CFB] compound file reader, and the budget every MAPI container shares.

Pure bytes in, bytes out: nothing here opens a file. Every sector number, chain,
tree link and size in the input is untrusted. Written from the [MS-CFB]
specification only.
"""

from __future__ import annotations

import struct
import sys
from array import array
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from dead_letter.core.mime import MAX_EMBEDDED_MESSAGE_DEPTH, MAX_EMBEDDED_MESSAGES
from dead_letter.core.types import DEFAULT_MAX_MESSAGE_BYTES

MAX_RTF_BYTES = 16 * 1024 * 1024
MAX_COMPOUND_NODES = 4_096

SIGNATURE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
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
    nesting never multiplies a limit. A refused charge is not recorded: a
    smaller part can still fit after a larger one did not.
    """

    max_total_bytes: int = DEFAULT_MAX_MESSAGE_BYTES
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
        """Charge bytes about to be copied out of the source."""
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


def is_msg_path(path: Path) -> bool:
    """Whether ``path`` is named like an Outlook message file."""
    return path.suffix.lower() == ".msg"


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

    Opening reads the allocation tables, which are never larger than the file.
    Directory entries are parsed, and charged to ``budget``, when their storage
    is listed; stream bytes are charged before they are copied. Raises
    ``MsgFormatError`` with ``msg_invalid_format``, ``msg_truncated`` or, as a
    ``CompoundBudgetError``, ``msg_budget_exceeded``.
    """

    def __init__(self, data: bytes, *, budget: CompoundBudget) -> None:
        if not data.startswith(SIGNATURE):
            raise MsgFormatError("msg_invalid_format")
        if len(data) < _HEADER_BYTES:
            raise MsgFormatError("msg_truncated")
        major, byte_order, sector_shift, mini_shift = struct.unpack_from("<4H", data, 26)
        fat_count, first_directory, _transaction, cutoff, first_mini_fat, mini_fat_count, first_difat, difat_count = (
            struct.unpack_from("<8I", data, 44)
        )
        if (
            byte_order != 0xFFFE
            or _SECTOR_SHIFTS.get(major) != sector_shift
            or mini_shift != 6
            or cutoff != _MINI_STREAM_CUTOFF
            or fat_count == 0
        ):
            raise MsgFormatError("msg_invalid_format")
        self._data = data
        self._view = memoryview(data)
        self._budget = budget
        self._version = major
        self._sector_bytes = 1 << sector_shift
        # The header takes up sector "-1" whole; a last sector can be cut short.
        self._sector_count = max(0, -(-(len(data) - self._sector_bytes) // self._sector_bytes))
        self._fat = self._load_fat(fat_count, first_difat, difat_count)
        directory = self._chain(first_directory)
        self._directory = b"".join(self._table_sector(sector) for sector in directory)
        self._mini_fat = _uint32_table(
            b"".join(self._table_sector(sector) for sector in self._chain(first_mini_fat, self._sectors(mini_fat_count)))
            if mini_fat_count else b""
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

    def _load_fat(self, fat_count: int, first_difat: int, difat_count: int) -> array[int]:
        self._sectors(fat_count)
        self._sectors(difat_count)
        header = struct.unpack_from(f"<{_HEADER_DIFAT_ENTRIES}I", self._data, 76)
        sectors = [sector for sector in header if sector != _FREE_SECTOR]
        seen: set[int] = set()
        following = first_difat
        while len(sectors) < fat_count:
            # Bounded: each pass takes a sector not seen before, at most as many as declared.
            if following in seen or len(seen) >= difat_count:
                raise MsgFormatError("msg_invalid_format")
            seen.add(following)
            *entries, following = _uint32_table(self._table_sector(following))
            sectors += [sector for sector in entries if sector != _FREE_SECTOR]
        del sectors[fat_count:]
        if len(set(sectors)) != len(sectors):
            raise MsgFormatError("msg_invalid_format")
        return _uint32_table(b"".join(map(self._table_sector, sectors)))

    def _chain(self, start: int, count: int | None = None) -> list[int]:
        """The sectors of a FAT chain: the first ``count`` of them, or all."""
        return _walk(self._fat, start, count, self._sector_count)

    def _mini_pieces(self, start: int, size: int) -> list[memoryview]:
        """The mini sectors of a small stream, read in place from the root entry's stream."""
        if self._mini_sectors is None:
            if self.root.size > len(self._data):
                raise MsgFormatError("msg_truncated")
            self._mini_sectors = self._chain(self.root.start, self._sectors_for(self.root.size))
        limit = -(-self.root.size // _MINI_SECTOR_BYTES)
        pieces: list[memoryview] = []
        for sector in _walk(self._mini_fat, start, -(-size // _MINI_SECTOR_BYTES), limit):
            index, offset = divmod(sector * _MINI_SECTOR_BYTES, self._sector_bytes)
            position = self._offset(self._mini_sectors[index]) + offset
            pieces.append(self._view[position : position + _MINI_SECTOR_BYTES])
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
    """Follow a sector chain below ``limit``, for ``count`` sectors or to its end.

    A cycle is refused: a whole chain cannot be longer than ``limit``, and a part
    of one cannot hold a sector twice.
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
    if len(set(chain)) != len(chain):
        raise MsgFormatError("msg_invalid_format")
    return chain
