#!/usr/local/autopkg/python
"""Write a Bom (bill of materials), which lists the files a package installs.

Apple does not document the format. This follows what mkbom writes.
A Bom is a store of numbered blocks with a table of where each one is.
Named variables point to blocks, and most of them are B+ trees.
"""

import struct
import zlib
from collections.abc import Sequence

from autopkglib.applefmt.tree import Entry

__all__ = ["BomChecksum", "write_bom"]

_HEADER_SIZE = 512
_NODE_SIZE = 4096
_KEYS_PER_NODE = 256
_TYPES = {"file": 1, "directory": 2, "symlink": 3}
_NO_FLAGS = 0x000F
_REVERSED_BITS = bytes(int(f"{n:08b}"[::-1], 2) for n in range(256))


class BomChecksum:
    """The checksum of the POSIX cksum command, which Boms use.

    It is a CRC-32 that takes each byte's bits in the opposite order to zlib's.
    With the bits of the input and the result reversed, zlib gives the same value.
    """

    def __init__(self, data: bytes = b""):
        # This cancels zlib's own starting value, since cksum starts from zero.
        self._crc = 0xFFFFFFFF
        self._size = 0
        self.update(data)

    def update(self, data: bytes) -> None:
        self._crc = zlib.crc32(data.translate(_REVERSED_BITS), self._crc)
        self._size += len(data)

    def value(self) -> int:
        size = self._size.to_bytes((self._size.bit_length() + 7) // 8, "little")
        crc = zlib.crc32(size.translate(_REVERSED_BITS), self._crc)
        return int(f"{crc:032b}"[::-1], 2)


class _Store:
    """Numbered blocks. Number 0 is not used."""

    def __init__(self) -> None:
        self.blocks: list[bytes] = [b""]
        self.variables: list[tuple[bytes, int]] = []

    def add(self, data: bytes) -> int:
        self.blocks.append(data)
        return len(self.blocks) - 1

    def add_tree(
        self, pairs: list[tuple[int, int]], node_size: int = _NODE_SIZE
    ) -> int:
        """Add a tree of (value, key) block numbers that are in key order."""
        starts = range(0, len(pairs), _KEYS_PER_NODE)
        level = [pairs[i : i + _KEYS_PER_NODE] for i in starts] or [[]]
        nodes = self._add_level(level, node_size, leaf=True)
        while len(nodes) > 1:
            starts = range(0, len(nodes), _KEYS_PER_NODE)
            groups = [nodes[i : i + _KEYS_PER_NODE] for i in starts]
            nodes = self._add_level(groups, node_size, leaf=False)
        return self.add(
            b"tree" + struct.pack(">4IB", 1, nodes[0][0], node_size, len(pairs), 0)
        )

    def _add_level(
        self, groups: list[list[tuple[int, int]]], node_size: int, leaf: bool
    ) -> list[tuple[int, int]]:
        """Add one level of nodes. Return each one's number and its last key."""
        first = len(self.blocks)
        added = []
        for i, group in enumerate(groups):
            # Only leaves are linked to their neighbors.
            after = first + i + 1 if leaf and i + 1 < len(groups) else 0
            before = first + i - 1 if leaf and i else 0
            # The last child of an inner node has no key, as it takes all later ones.
            count = len(group) if leaf else len(group) - 1
            node = struct.pack(">HHII", leaf, count, after, before)
            node += b"".join(struct.pack(">II", *pair) for pair in group[:count])
            if not leaf:
                node += struct.pack(">I", group[-1][0])
            number = self.add(node.ljust(node_size, b"\0"))
            added.append((number, group[-1][1] if group else 0))
        return added

    def to_bytes(self) -> bytes:
        variables = struct.pack(">I", len(self.variables))
        for name, number in self.variables:
            variables += struct.pack(">IB", number, len(name)) + name
        table = [struct.pack(">I", len(self.blocks))]
        offset = _HEADER_SIZE
        for block in self.blocks:
            table.append(struct.pack(">II", offset if block else 0, len(block)))
            offset += len(block)
        # The empty list of free space has room for two entries.
        table.append(struct.pack(">I", 0) + b"\0" * 16)
        index = b"".join(table)
        header = b"BOMStore" + struct.pack(
            ">6I",
            1,
            len(self.blocks) - 1,
            offset + len(variables),
            len(index),
            offset,
            len(variables),
        )
        return b"".join(
            (header.ljust(_HEADER_SIZE, b"\0"), *self.blocks, variables, index)
        )


def _path_info(entry: Entry) -> bytes:
    info = struct.pack(
        ">BBHHIIIIB",
        _TYPES[entry.kind],
        1,
        _NO_FLAGS,
        entry.mode & 0xFFFF,
        entry.uid,
        entry.gid,
        entry.mtime,
        entry.size & 0xFFFFFFFF,
        1,
    )
    if entry.kind == "directory":
        return info + b"\0" * 8
    link = entry.link + b"\0" if entry.kind == "symlink" else b""
    return info + struct.pack(">II", entry.checksum, len(link)) + link + b"\0" * 4


def write_bom(entries: Sequence[Entry]) -> bytes:
    """Return the Bom for entries, which must list a directory before its contents."""
    store = _Store()
    numbers: dict[str, int] = {}
    paths, large = [], []
    for number, entry in enumerate(entries, 1):
        numbers[entry.path] = number
        above, _, name = entry.path.rpartition("/")
        parent = numbers[above] if above else 0
        info = store.add(_path_info(entry))
        value = store.add(struct.pack(">II", number, info))
        key = struct.pack(">I", parent) + name.encode("utf-8", "surrogateescape")
        paths.append((key, value, store.add(key + b"\0")))
        if entry.kind == "file" and entry.size > 0xFFFFFFFF:
            size = store.add(struct.pack(">Q", entry.size))
            large.append((size, store.add(struct.pack(">I", info))))
    paths.sort()
    total = sum(e.size for e in entries if e.kind != "directory")
    totals = struct.pack(">4I", 0, 0, total & 0xFFFFFFFF, 0)
    no_items = store.add_tree([], 128)
    store.variables = [
        (b"BomInfo", store.add(struct.pack(">3I", 1, len(entries) + 1, 1) + totals)),
        (b"Paths", store.add_tree([(value, key) for _, value, key in paths])),
        (b"HLIndex", store.add_tree([])),
        (b"VIndex", store.add(struct.pack(">3IB", 1, no_items, 0, 0))),
        (b"Size64", store.add_tree(large)),
    ]
    return store.to_bytes()
