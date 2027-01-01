"""Writes small Unicode ``.pst`` archives, to run the native reader on real mail items.

It follows [MS-PST] and starts from ``Empty.pst`` of the native package: new blocks
go after its end, and both B-trees are written again. Only what a reader needs is
updated, so Outlook would want to repair the allocation maps of such a file.
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path
from typing import Any

PACKAGE = Path(__file__).parents[1] / "packages" / "dead-letter-pst"
EMPTY_PST = PACKAGE / "tests" / "data" / "Empty.pst"

# First third of mpbbCrypt ([MS-PST] 5.1), which encodes block data.
ENCODE = bytes.fromhex(
    "41361362a8216ebbf416cc047f64e85d1ef2cb2a74c55e35d295479e962d9a884c7d843fdbac31b6485ff6c4d8398be7"
    "233b388ec8c1df25b120a546604e9cfbaad35651457c550007c92b9d859b09a08fadb30f63ab894bd7a7155a716642bf"
    "264a6b98faea7753b270052cfd593a867ece06eb827857c78d43afb41cd45bcde2e9274fc3087280cfb0eff5286dbe30"
    "4d3492d50e3c2232e5e4f99fc2d10a8112e1ee918376e397e6618a1779a4b7dc907a5c8c02a6ca69de501a1193b95287"
    "58fced1d37491b6ae0293399bd6cd994f340546ff0c673b8d63e6518441fdd6710f10c19ecae03a1147ba90bfff8a3c0"
    "a201f72ebc2468750dfeba2fb5d0da3d"
)
TOP_FOLDER, DELETED_ITEMS = 0x8022, 0x8062
INT16, INT32, BOOLEAN, OBJECT, INT64, STRING8, UNICODE, TIME, BINARY = (
    0x02, 0x03, 0x0B, 0x0D, 0x14, 0x1E, 0x1F, 0x40, 0x102,
)
_FIXED = {INT16: 2, INT32: 4, BOOLEAN: 1, INT64: 8, TIME: 8}
MESSAGE = {
    "message_class": (0x001A, UNICODE), "subject": (0x0037, UNICODE), "submit_time": (0x0039, TIME),
    "transport_headers": (0x007D, UNICODE), "sender_name": (0x0C1A, UNICODE),
    "sender_address_type": (0x0C1E, UNICODE), "sender_address": (0x0C1F, UNICODE), "text_body": (0x1000, UNICODE),
    "text_body_8": (0x1000, STRING8), "rtf_compressed": (0x1009, BINARY), "html_body": (0x1013, BINARY),
    "message_id": (0x1035, UNICODE), "codepage": (0x3FFD, INT32), "internet_codepage": (0x3FDE, INT32),
}
ATTACHMENT = {
    "size": (0x0E20, INT32), "display_name": (0x3001, UNICODE), "data": (0x3701, BINARY),
    "short_filename": (0x3704, UNICODE), "method": (0x3705, INT32), "long_filename": (0x3707, UNICODE),
    "pathname": (0x3708, UNICODE), "mime_tag": (0x370E, UNICODE), "content_id": (0x3712, UNICODE),
}
RECIPIENT = {
    "kind": (0x0C15, INT32), "name": (0x3001, UNICODE), "address_type": (0x3002, UNICODE),
    "address": (0x3003, UNICODE), "smtp_address": (0x39FE, UNICODE),
}

type Values = dict[tuple[int, int], Any]


def _crc(data: bytes) -> int:
    return zlib.crc32(data, 0xFFFFFFFF) ^ 0xFFFFFFFF


def _signature(offset: int, block_id: int) -> int:
    mixed = offset ^ block_id
    return (mixed >> 16 ^ mixed) & 0xFFFF


def _encoded(kind: int, value: Any) -> bytes:
    if kind == UNICODE:
        return value.encode("utf-16-le")
    if kind in _FIXED:
        return int(value).to_bytes(_FIXED[kind], "little")
    return value


class _Heap:
    """A heap in one block ([MS-PST] 2.3.1)."""

    def __init__(self, signature: int) -> None:
        self.signature, self.parts = signature, []

    def add(self, data: bytes) -> int:
        self.parts.append(data)
        return len(self.parts) << 5

    def tree(self, key_bytes: int, records: list[tuple[int, bytes]]) -> int:
        data = b"".join(key.to_bytes(key_bytes, "little") + value for key, value in sorted(records))
        size = len(records[0][1]) if records else 4
        root = self.add(data) if records else 0
        return self.add(struct.pack("<4BI", 0xB5, key_bytes, size, 0, root))

    def finish(self, root: int) -> bytes:
        offsets, body = [12], b""
        for part in self.parts:
            body += part
            offsets.append(12 + len(body))
        body += bytes(len(body) % 2)
        page_map = struct.pack("<2H", len(self.parts), 0) + struct.pack(f"<{len(offsets)}H", *offsets)
        data = struct.pack("<H2BII", 12 + len(body), 0xEC, self.signature, root, 0) + body + page_map
        assert len(data) <= 8176
        return data


class PstWriter:
    def __init__(self) -> None:
        self.data = bytearray(EMPTY_PST.read_bytes())
        self.nodes: dict[int, tuple[int, int, int]] = {}
        self.blocks: dict[int, tuple[int, int, int]] = {}
        self._walk(self._int(224), self.nodes, lambda at: (self._int(at + 8), self._int(at + 16), self._int(at + 24)))
        self._walk(self._int(240), self.blocks, lambda at: (self._int(at + 8), self._int(at + 16, 2), 2))
        self.next_block, self.next_page = 0x1000, 0x1000
        self.next_message, self.next_subnode = 0x200004, 0x2000
        self.contents: dict[int, list[tuple[int, Values]]] = {}
        self.folders: list[tuple[int, str]] = [(DELETED_ITEMS, "Deleted Items")]

    def _int(self, at: int, size: int = 8) -> int:
        return int.from_bytes(self.data[at : at + size], "little")

    def _walk(self, page: int, found: dict[int, tuple[int, int, int]], read: Any) -> None:
        count, _maximum, size, level = self.data[page + 488 : page + 492]
        for at in range(page, page + count * size, size):
            if level:
                self._walk(self._int(at + 16), found, read)
            else:
                found[self._int(at)] = read(at)

    # Blocks ([MS-PST] 2.2.2.8)

    def _block(self, data: bytes, *, internal: bool = False) -> int:
        block_id, self.next_block = self.next_block | 2 * internal, self.next_block + 4
        if not internal:
            data = data.translate(ENCODE)
        self.data += bytes(-len(self.data) % 64)
        at, total = len(self.data), -(-(len(data) + 16) // 64) * 64
        trailer = struct.pack("<HHIQ", len(data), _signature(at, block_id), _crc(data), block_id)
        self.data += data + bytes(total - len(data) - 16) + trailer
        self.blocks[block_id] = (at, len(data), 2)
        return block_id

    def _data(self, data: bytes) -> int:
        if len(data) <= 8176:
            return self._block(data)
        parts = [self._block(data[start : start + 8176]) for start in range(0, len(data), 8176)]
        return self._block(struct.pack(f"<2BHI{len(parts)}Q", 1, 1, len(parts), len(data), *parts), internal=True)

    def _subnodes(self, nodes: dict[int, tuple[int, int]]) -> int:
        if not nodes:
            return 0
        entries = b"".join(struct.pack("<3Q", node, *blocks) for node, blocks in sorted(nodes.items()))
        return self._block(struct.pack("<2BHI", 2, 0, len(nodes), 0) + entries, internal=True)

    def _subnode_id(self, kind: int) -> int:
        self.next_subnode += 1
        return self.next_subnode << 5 | kind

    # Property lists and tables ([MS-PST] 2.3.3 and 2.3.4)

    def _properties(self, values: Values, nodes: dict[int, tuple[int, int]]) -> tuple[int, int]:
        """Write a property list; a long value becomes one of its subnodes ``nodes``."""
        heap, records = _Heap(0xBC), []
        for (name, kind), value in values.items():
            if _FIXED.get(kind, 8) <= 4:
                stored = int(value)
            else:
                data = _encoded(kind, value)
                if len(data) <= 1000:
                    stored = heap.add(data) if data else 0
                else:
                    stored = self._subnode_id(0x1F)
                    nodes[stored] = (self._data(data), 0)
            records.append((name, struct.pack("<HI", kind, stored)))
        return self._block(heap.finish(heap.tree(2, records))), self._subnodes(nodes)

    def _table(self, rows: list[tuple[int, Values]]) -> int:
        columns = {(0x67F2, INT32), (0x67F3, INT32)} | {column for _id, values in rows for column in values}
        ordered = sorted(columns, key=lambda column: (-min(_FIXED.get(column[1], 4), 4), column))
        ordered.sort(key=lambda column: column[0] not in (0x67F2, 0x67F3))
        places, offset, ends = {}, 0, {}
        for bit, column in enumerate(ordered):
            size = _FIXED.get(column[1], 4)
            places[column] = (offset, size, bit)
            offset += size
            ends[min(size, 4)] = offset
        end4 = ends[4]
        end2 = ends.get(2, end4)
        end1 = ends.get(1, end2)
        row_bytes = end1 + (len(ordered) + 7) // 8
        heap, matrix, index = _Heap(0x7C), b"", []
        for number, (row_id, values) in enumerate(rows):
            row = bytearray(row_bytes)
            for column, value in {**values, (0x67F2, INT32): row_id, (0x67F3, INT32): 1}.items():
                at, size, bit = places[column]
                data = _encoded(column[1], value)
                if column[1] not in _FIXED:
                    data = struct.pack("<I", heap.add(data) if data else 0)
                row[at : at + size] = data
                row[end1 + bit // 8] |= 0x80 >> bit % 8
            matrix += row
            index.append((row_id, struct.pack("<I", number)))
        described = b"".join(
            struct.pack("<HHHBB", kind, name, *places[name, kind]) for name, kind in sorted(ordered)
        )
        row_index = heap.tree(4, index)
        info = struct.pack("<2B4H3I", 0x7C, len(ordered), end4, end2, end1, row_bytes, row_index,
                           heap.add(matrix) if matrix else 0, 0)
        return self._block(heap.finish(heap.add(info + described)))

    # Messages and folders ([MS-PST] 2.4)

    def _message(self, fields: dict[str, Any], recipients: list[dict[str, Any]], attachments: list[dict[str, Any]]) -> tuple[int, int]:
        nodes: dict[int, tuple[int, int]] = {}
        nodes[0x692] = (self._table([
            (number, {RECIPIENT[name]: value for name, value in recipient.items()})
            for number, recipient in enumerate(recipients)
        ]), 0)
        rows = []
        for attachment in attachments:
            own, embedded = dict(attachment), attachment.get("embedded")
            own.pop("embedded", None)
            outside = own.pop("outside", False)
            row_method = own.pop("row_method", own["method"])
            # ``own_only`` has the properties that the table of attachments does not.
            left_out = {"data", "pathname", *own.pop("own_only", ())}
            listed = {ATTACHMENT[name]: value for name, value in own.items() if name not in left_out}
            listed[ATTACHMENT["method"]] = row_method
            values = {ATTACHMENT[name]: value for name, value in own.items()}
            inner: dict[int, tuple[int, int]] = {}
            if embedded is not None:
                inner_id = self._subnode_id(0x04)
                # ``outside`` puts the message beside its attachment, and not below it.
                (nodes if outside else inner)[inner_id] = self._message(**embedded)
                values[0x3701, OBJECT] = struct.pack("<2I", inner_id, 0)
            attachment_id = self._subnode_id(0x05)
            nodes[attachment_id] = self._properties(values, inner)
            rows.append((attachment_id, listed))
        if rows:
            nodes[0x671] = (self._table(rows), 0)
        return self._properties({MESSAGE[name]: value for name, value in fields.items()}, nodes)

    def add_folder(self, name: str) -> int:
        folder = 0x80A2 + 0x20 * len(self.folders)
        self.folders.append((folder, name))
        return folder

    def add_message(
        self, folder: int, fields: dict[str, Any], *, recipients: list[dict[str, Any]] | None = None,
        attachments: list[dict[str, Any]] | None = None, listed: dict[str, Any] | None = None,
    ) -> int:
        """Add a message; its folder lists it with ``listed``, by default its own class and subject."""
        node, self.next_message = self.next_message, self.next_message + 0x20
        self.nodes[node] = (*self._message(fields, recipients or [], attachments or []), folder)
        if listed is None:
            listed = {name: fields[name] for name in ("message_class", "subject") if name in fields}
        self.contents.setdefault(folder, []).append((node, {MESSAGE[name]: value for name, value in listed.items()}))
        return node

    # The file

    def _tree(self, kind: int, entries: list[bytes]) -> tuple[int, int]:
        """Write a B-tree and return the id and offset of its root page."""
        level, size = 0, len(entries[0])
        while True:
            most, above = 488 // size, []
            for start in range(0, len(entries), most):
                part = entries[start : start + most]
                self.data += bytes(-len(self.data) % 512)
                at, page_id = len(self.data), self.next_page
                self.next_page += 1
                page = b"".join(part).ljust(488, b"\0") + struct.pack("<4BI", len(part), most, size, level, 0)
                self.data += page + struct.pack("<2BHIQ", kind, kind, _signature(at, page_id), _crc(page), page_id)
                above.append(part[0][:8] + struct.pack("<2Q", page_id, at))
            if len(above) == 1:
                return struct.unpack("<2Q", above[0][8:])
            entries, level, size = above, level + 1, 24

    def write(self, path: Path) -> Path:
        names = {"name": (0x3001, UNICODE), "count": (0x3602, INT32), "unread": (0x3603, INT32), "sub": (0x360A, BOOLEAN)}
        rows = []
        for folder, name in self.folders:
            items = self.contents.get(folder, [])
            values = {names["name"]: name, names["count"]: len(items), names["unread"]: 0, names["sub"]: 0}
            rows.append((folder, values))
            self.nodes[folder] = (*self._properties(values, {}), TOP_FOLDER)
            # The hierarchy and associated contents of Deleted Items are empty tables.
            for kind in (0x0D, 0x0F):
                self.nodes[folder & ~0x1F | kind] = self.nodes[DELETED_ITEMS & ~0x1F | kind]
            self.nodes[folder & ~0x1F | 0x0E] = (self._table(items), 0, 0)
        self.nodes[TOP_FOLDER & ~0x1F | 0x0D] = (self._table(rows), 0, 0)
        node_tree = self._tree(0x81, [
            struct.pack("<3QII", node, *blocks, parent, 0) for node, (*blocks, parent) in sorted(self.nodes.items())
        ])
        block_tree = self._tree(0x80, [
            struct.pack("<QQHHI", block, at, size, count, 0) for block, (at, size, count) in sorted(self.blocks.items())
        ])
        self.data[184:192] = struct.pack("<Q", len(self.data))
        self.data[216:248] = struct.pack("<4Q", *node_tree, *block_tree)
        self.data[4:8] = struct.pack("<I", _crc(bytes(self.data[8:479])))
        self.data[524:528] = struct.pack("<I", _crc(bytes(self.data[8:524])))
        path.write_bytes(self.data)
        return path
