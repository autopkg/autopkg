#!/usr/local/autopkg/python
"""Read and write the cpio archives that packages keep their files in."""

import bz2
import gzip
import io
import lzma
import os
import re
import stat
import struct
import zlib
from collections.abc import Sequence
from typing import BinaryIO

from autopkglib.applefmt.bom import BomChecksum
from autopkglib.applefmt.tree import Entry, TreeError, TreeWriter, scan_tree

__all__ = [
    "CpioError",
    "extract_archive",
    "is_archive",
    "write_archive",
    "write_entries",
]

_CHUNK = 1024 * 1024
_HEADER_SIZE = 76
_MAGIC = b"070707"
_NUMBERS = re.compile(rb"[0-7]{70}")
_TRAILER = b"TRAILER!!!"
MAX_NAME_SIZE = 4096
# The size field of a cpio header has eleven octal digits.
_MAX_FILE_SIZE = 8**11 - 1
_APPLEDOUBLE_MAGIC = b"\x00\x05\x16\x07"
# pbzx uses 16 MiB chunks. The caps leave room without trusting the file.
_MAX_PBZX_CHUNK = 64 * 1024 * 1024
_XZ_MEMORY_LIMIT = 256 * 1024 * 1024


class CpioError(Exception):
    """Raised for a payload that is malformed, unsafe or in an unknown format."""


class _PbzxReader(io.RawIOBase):
    """Decompress pbzx, which is a series of separately compressed xz chunks."""

    def __init__(self, stream: BinaryIO):
        self._stream = stream
        self._data = memoryview(b"")
        if len(stream.read(12)) != 12:
            raise EOFError("pbzx header is cut off")

    def readable(self) -> bool:
        return True

    def _next_chunk(self) -> bytes:
        header = self._stream.read(16)
        if not header:
            return b""
        if len(header) != 16:
            raise EOFError("pbzx chunk header is cut off")
        size, length = struct.unpack(">QQ", header)
        if not 0 < size <= _MAX_PBZX_CHUNK or length > _MAX_PBZX_CHUNK:
            raise OSError("pbzx chunk has an invalid size")
        stored = self._stream.read(length)
        if len(stored) != length:
            raise EOFError("pbzx chunk is cut off")
        if length == size:
            return stored
        xz = lzma.LZMADecompressor(lzma.FORMAT_XZ, memlimit=_XZ_MEMORY_LIMIT)
        data = xz.decompress(stored, size + 1)
        if len(data) != size:
            raise OSError("pbzx chunk does not have its declared size")
        return data

    def readinto(self, buffer) -> int:
        if not self._data:
            self._data = memoryview(self._next_chunk())
        n = min(len(buffer), len(self._data))
        buffer[:n] = self._data[:n]
        self._data = self._data[n:]
        return n


def _decompressed(stream: BinaryIO) -> BinaryIO:
    """Return a stream of the cpio archive inside a payload."""
    start = stream.tell()
    magic = stream.read(6)
    stream.seek(start)
    if magic[:4] in (b"AA01", b"YAA1", b"pbze", b"pbz4", b"pbzz"):
        raise CpioError("Apple Archive payloads can only be unpacked on macOS")
    if magic[:2] == b"\x1f\x8b":
        return gzip.GzipFile(fileobj=stream)
    if magic[:3] == b"BZh":
        return bz2.BZ2File(stream)
    if magic[:4] == b"pbzx":
        return io.BufferedReader(_PbzxReader(stream), _CHUNK)
    return stream


def is_archive(path: str) -> bool:
    """Whether a file is a payload that extract_archive can unpack."""
    with open(path, "rb") as f:
        try:
            return _read(_decompressed(f), len(_MAGIC)) == _MAGIC
        except CpioError:
            return False


def _read(stream: BinaryIO, size: int) -> bytes:
    """Read up to size bytes. Reading less means the archive ended."""
    try:
        return stream.read(size)
    except (OSError, EOFError, ValueError, zlib.error, lzma.LZMAError) as err:
        raise CpioError(f"Cannot read the archive: {err}") from err


def _read_exactly(stream: BinaryIO, size: int) -> bytes:
    data = _read(stream, size)
    if len(data) != size:
        raise CpioError("The archive is cut off")
    return data


def extract_archive(
    stream: BinaryIO, destination: str, drop_appledouble: bool = False
) -> int | None:
    """Unpack a payload into destination, an existing directory.

    The payload is an odc cpio archive, plain or compressed as gzip, bzip2 or pbzx.
    Ownership is not applied.
    With drop_appledouble, "._name" files that hold name's metadata are left out,
    unless its signature needs them. ditto turns all of them into extended attributes,
    which only exist on macOS.
    On an error, what was written so far stays there.

    Returns the mode the archive has for destination itself, which is not applied.
    """
    try:
        source = _decompressed(stream)
    except (OSError, EOFError) as err:
        raise CpioError(f"Cannot read the archive: {err}") from err
    tree = TreeWriter(destination)
    try:
        first = True
        while _extract_member(source, tree, drop_appledouble, first):
            first = False
        tree.finish()
    except TreeError as err:
        raise CpioError(str(err)) from err
    return tree.root_mode


def _extract_member(
    source: BinaryIO, tree: TreeWriter, drop_appledouble: bool, first: bool
) -> bool:
    """Unpack one member. Return False at the end of the archive."""
    header = _read(source, _HEADER_SIZE)
    if header[:6] in (b"070701", b"070702"):
        raise CpioError("newc cpio archives are not supported")
    if header[:6] != _MAGIC and (first or len(header) == _HEADER_SIZE):
        raise CpioError("This is not a cpio archive")
    if len(header) != _HEADER_SIZE:
        raise CpioError("The archive is cut off")
    if not _NUMBERS.fullmatch(header, 6):
        raise CpioError("Invalid number in a cpio header")
    mode, mtime = int(header[18:24], 8), int(header[48:59], 8)
    name_size, size = int(header[59:65], 8), int(header[65:76], 8)
    if not 1 < name_size <= MAX_NAME_SIZE:
        raise CpioError("Invalid name size in a cpio header")
    raw_name = _read_exactly(source, name_size)
    if raw_name.find(b"\0") != name_size - 1:
        raise CpioError(f"Invalid member name {raw_name!r}")
    if raw_name[:-1] == _TRAILER:
        return False
    name = os.fsdecode(raw_name[:-1])

    kind = stat.S_IFMT(mode)
    if kind == stat.S_IFREG:
        _extract_file(source, tree, name, mode, mtime, size, drop_appledouble)
        return True
    if size > MAX_NAME_SIZE:
        raise CpioError(f"{name!r} has more data than its type allows")
    data = _read_exactly(source, size)
    if kind == stat.S_IFDIR:
        tree.add_directory(name, mode, mtime)
    elif kind == stat.S_IFLNK:
        if not data or b"\0" in data:
            raise CpioError(f"{name!r} is a link with an invalid target")
        tree.add_link(name, os.fsdecode(data))
    else:
        raise CpioError(f"{name!r} has an unsupported file type")
    return True


def _extract_file(
    source: BinaryIO,
    tree: TreeWriter,
    name: str,
    mode: int,
    mtime: int,
    size: int,
    drop_appledouble: bool,
) -> None:
    metadata = False
    with tree.new_file(name, mode, mtime) as out:
        remaining = size
        while remaining:
            chunk = _read_exactly(source, min(_CHUNK, remaining))
            if remaining == size:
                metadata = chunk.startswith(_APPLEDOUBLE_MAGIC)
            out.write(chunk)
            remaining -= len(chunk)
    if drop_appledouble and metadata and name.split("/")[-1].startswith("._"):
        tree.drop_appledouble(name)


def write_archive(source: str, out: BinaryIO) -> None:
    """Write the directory source to out as flat packages store their scripts.

    Everything is owned by root, and links are stored as links.
    """
    try:
        write_entries(scan_tree(source), out)
    except TreeError as err:
        raise CpioError(str(err)) from err


def write_entries(entries: Sequence[Entry], out: BinaryIO) -> None:
    """Write entries to out as a gzip-compressed odc cpio archive.

    This sets the checksum of each file, since it reads them all.
    """
    # pkgbuild compresses at this level too, and higher ones are much slower.
    with gzip.GzipFile("", "wb", compresslevel=6, fileobj=out, mtime=0) as archive:
        for number, entry in enumerate(entries, 1):
            _write_entry(archive, entry, number)
        archive.write(_header(0, None, len(_TRAILER) + 1) + _TRAILER + b"\0")


def _header(number: int, entry: Entry | None, name_size: int) -> bytes:
    mode, uid, gid, links, mtime, size = 0, 0, 0, 0, 0, 0
    if entry is not None:
        mode, uid, gid, links, mtime = entry.mode, entry.uid, entry.gid, 1, entry.mtime
        size = 0 if entry.kind == "directory" else entry.size
    # Inode numbers only matter for hard links, which are not written.
    return (
        f"070707{0:06o}{number % 8**6:06o}{mode:06o}{uid:06o}{gid:06o}{links:06o}"
        f"{0:06o}{mtime:011o}{name_size:06o}{size:011o}"
    ).encode("ascii")


def _write_entry(archive: BinaryIO, entry: Entry, number: int) -> None:
    name = entry.path.encode("utf-8", "surrogateescape") + b"\0"
    if len(name) > MAX_NAME_SIZE:
        raise CpioError(f"{entry.path} has a name that is too long")
    if entry.size > _MAX_FILE_SIZE:
        raise CpioError(f"{entry.path} is too large for a cpio archive")
    if not (0 <= entry.uid < 8**6 and 0 <= entry.gid < 8**6):
        raise CpioError(f"{entry.path} has an owner that a cpio archive cannot hold")
    archive.write(_header(number, entry, len(name)) + name)
    checksum = BomChecksum(entry.link)
    if entry.kind == "symlink":
        archive.write(entry.link)
    elif entry.kind == "file":
        with open(entry.source, "rb") as f:
            remaining = entry.size
            while remaining:
                chunk = f.read(min(_CHUNK, remaining))
                if not chunk:
                    raise CpioError(f"{entry.source} changed while it was read")
                checksum.update(chunk)
                archive.write(chunk)
                remaining -= len(chunk)
    entry.checksum = checksum.value()
