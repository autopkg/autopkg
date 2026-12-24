#!/usr/local/autopkg/python
"""Read and write AppleDouble files, whose names start with "._".

They hold what a file on a Mac has besides its contents.
macOS makes them where that cannot be stored, such as in zips and packages.
"""

import contextlib
import os
import struct
from collections.abc import Mapping
from dataclasses import dataclass, field

__all__ = [
    "SIGNATURE_PREFIX",
    "AppleDouble",
    "AppleDoubleError",
    "appledouble_path",
    "lacks_finder_info",
    "mark_no_finder_info",
    "read_appledouble",
    "write_appledouble",
]

# codesign keeps signatures of files that have no room for one in these attributes.
SIGNATURE_PREFIX = "com.apple.cs."

_MAGIC, _VERSION = 0x00051607, 0x00020000
_FINDER_INFO, _RESOURCE_FORK = 9, 2
# What macOS calls those two when it shows them as attributes.
_FINDER_INFO_NAME = "com.apple.FinderInfo"
_RESOURCE_FORK_NAME = "com.apple.ResourceFork"
_HEADER = struct.Struct(">2I16sH")
_ENTRY = struct.Struct(">3I")
# Extended attributes come after the Finder information, in the same entry.
_FINDER_INFO_SIZE = 32
_ATTRIBUTES_AT = _FINDER_INFO_SIZE + 2
_ATTRIBUTES = struct.Struct(">4s4I12s2H")
_ATTRIBUTE = struct.Struct(">2IHB")
_MAX_ENTRIES = 16
# An extended attribute on Linux, which copies of a folder keep.
_NO_FINDER_INFO = "user.com.github.autopkg.no-finder-info"


class AppleDoubleError(Exception):
    """Raised for data that is not a valid AppleDouble file."""


@dataclass
class AppleDouble:
    """What an AppleDouble file holds. finder_info is empty if it is all zeros."""

    attributes: dict[str, bytes] = field(default_factory=dict)
    finder_info: bytes = b""
    resource_fork: bytes = b""

    @property
    def matters_to_codesign(self) -> bool:
        """Whether any of this is part of a signature, or can make one invalid."""
        return bool(
            self.finder_info
            or self.resource_fork
            or any(name.startswith(SIGNATURE_PREFIX) for name in self.attributes)
        )

    def add(self, name: str, value: bytes) -> None:
        """Add an extended attribute, or leave it out if no signature needs it."""
        if name == _RESOURCE_FORK_NAME:
            self.resource_fork = value
        elif name == _FINDER_INFO_NAME:
            self.finder_info = value if any(value) else b""
        elif name.startswith(SIGNATURE_PREFIX):
            self.attributes[name] = value

    def contents(self) -> bytes:
        """Return the contents of the "._" file for this."""
        return write_appledouble(self.attributes, self.finder_info, self.resource_fork)


def appledouble_path(path: str) -> str:
    """Return where the "._" file for a path is, with "/" between folders."""
    folder, slash, name = path.rpartition("/")
    return f"{folder}{slash}._{name}"


def mark_no_finder_info(folder: str) -> None:
    """Record that a folder has no Finder information on a Mac.

    Without this nobody can tell, since most ways to unpack a folder leave it out.
    """
    # Not every system and disk has these attributes. Then it stays unknown.
    with contextlib.suppress(AttributeError, OSError):
        os.setxattr(folder, _NO_FINDER_INFO, b"1")


def lacks_finder_info(folder: str) -> bool:
    """Whether a folder is known to have no Finder information on a Mac."""
    try:
        return bool(os.getxattr(folder, _NO_FINDER_INFO))
    except (AttributeError, OSError):
        return False


def _part(data: bytes, offset: int, length: int) -> bytes:
    if offset + length > len(data):
        raise AppleDoubleError("The AppleDouble file is cut off")
    return data[offset : offset + length]


def read_appledouble(data: bytes) -> AppleDouble:
    """Parse the contents of a "._" file."""
    try:
        return _read(data)
    except (struct.error, UnicodeDecodeError) as err:
        raise AppleDoubleError(f"The AppleDouble file is not valid: {err}") from err


def _read(data: bytes) -> AppleDouble:
    magic, version, _, count = _HEADER.unpack_from(data)
    if (magic, version) != (_MAGIC, _VERSION) or count > _MAX_ENTRIES:
        raise AppleDoubleError("This is not an AppleDouble file")
    found = AppleDouble()
    for i in range(count):
        kind, offset, length = _ENTRY.unpack_from(data, _HEADER.size + i * _ENTRY.size)
        part = _part(data, offset, length)
        if kind == _RESOURCE_FORK:
            found.resource_fork = part
        elif kind == _FINDER_INFO:
            info = part[:_FINDER_INFO_SIZE]
            found.finder_info = info if any(info) else b""
            if length > _ATTRIBUTES_AT:
                found.attributes = _read_attributes(data, offset + _ATTRIBUTES_AT)
    return found


def _read_attributes(data: bytes, at: int) -> dict[str, bytes]:
    magic, _, _, _, _, _, _, count = _ATTRIBUTES.unpack_from(data, at)
    if magic != b"ATTR":
        raise AppleDoubleError("The AppleDouble file has invalid attributes")
    at += _ATTRIBUTES.size
    attributes: dict[str, bytes] = {}
    total = 0
    for _ in range(count):
        offset, length, _, name_length = _ATTRIBUTE.unpack_from(data, at)
        name = _part(data, at + _ATTRIBUTE.size, name_length).rstrip(b"\0").decode()
        if not name or name in attributes:
            raise AppleDoubleError("The AppleDouble file has invalid attributes")
        # Real values do not overlap. Many copies of a large one would fill the memory.
        total += length
        if total > len(data):
            raise AppleDoubleError("The AppleDouble file has invalid attributes")
        attributes[name] = _part(data, offset, length)
        at += (_ATTRIBUTE.size + name_length + 3) // 4 * 4
    return attributes


def write_appledouble(
    attributes: Mapping[str, bytes],
    finder_info: bytes = b"",
    resource_fork: bytes = b"",
) -> bytes:
    """Return the contents of a "._" file, laid out as macOS does it."""
    start = _HEADER.size + 2 * _ENTRY.size
    names = {name: name.encode() + b"\0" for name in attributes}
    sizes = [(_ATTRIBUTE.size + len(name) + 3) // 4 * 4 for name in names.values()]
    values_at = start + _ATTRIBUTES_AT + _ATTRIBUTES.size + sum(sizes)
    entries, values = b"", b""
    for (name, value), size in zip(attributes.items(), sizes):
        entry = _ATTRIBUTE.pack(
            values_at + len(values), len(value), 0, len(names[name])
        )
        entries += (entry + names[name]).ljust(size, b"\0")
        values += value
    end = values_at + len(values)
    header = _ATTRIBUTES.pack(
        b"ATTR", 0, end, values_at, len(values), b"", 0, len(attributes)
    )
    return b"".join(
        (
            _HEADER.pack(_MAGIC, _VERSION, b"Mac OS X".ljust(16), 2),
            _ENTRY.pack(_FINDER_INFO, start, end - start),
            _ENTRY.pack(_RESOURCE_FORK, end, len(resource_fork)),
            finder_info.ljust(_FINDER_INFO_SIZE, b"\0") + b"\0\0",
            header,
            entries,
            values,
            resource_fork,
        )
    )
