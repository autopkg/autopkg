#!/usr/local/autopkg/python
"""Find the code signature and related parts of Mach-O files."""

import struct
from dataclasses import dataclass

__all__ = ["MachOError", "Slice", "is_macho", "read_slices"]

_FAT = {b"\xca\xfe\xba\xbe": ">5I", b"\xca\xfe\xba\xbf": ">2I2Q2I"}
# The magic number in the file's own byte order, with its header size and 64-bit flag.
_THIN = {
    b"\xce\xfa\xed\xfe": ("<", 28, False),
    b"\xcf\xfa\xed\xfe": ("<", 32, True),
    b"\xfe\xed\xfa\xce": (">", 28, False),
    b"\xfe\xed\xfa\xcf": (">", 32, True),
}
_LIBRARY = b"!<arch>\n"
_OBJECT = 1
_MAX_SLICES = 32
_MAX_COMMANDS_SIZE = 16 * 1024 * 1024
_LC_SEGMENT, _LC_SEGMENT_64, _LC_CODE_SIGNATURE = 0x1, 0x19, 0x1D


class MachOError(Exception):
    """Raised for a Mach-O file that is malformed."""


@dataclass
class Slice:
    """The code for one architecture.

    data covers everything that is signed, and signature is what follows it.
    info_plist is the property list embedded in a tool that is not in a bundle.
    """

    data: memoryview
    signature: memoryview
    info_plist: bytes | None


def is_macho(start: bytes) -> bool:
    """Whether a file that begins with these eight bytes is a Mach-O file."""
    if start[:4] in _THIN:
        return True
    # Java classes have the same magic number. Their version is above any count.
    return start[:4] in _FAT and 0 < int.from_bytes(start[4:8], "big") <= _MAX_SLICES


def is_unlinked(data: memoryview) -> bool:
    """Whether a Mach-O file has only object files or static libraries in it.

    codesign signs those like files that are not code at all.
    """
    try:
        ranges = _read_ranges(data) or [(0, len(data))]
        return all(_is_unlinked(data[offset:]) for offset, _ in ranges)
    except (MachOError, struct.error):
        return False


def _is_unlinked(data: memoryview) -> bool:
    if bytes(data[: len(_LIBRARY)]) == _LIBRARY:
        return True
    kind = _THIN.get(bytes(data[:4]))
    return (
        kind is not None and struct.unpack_from(f"{kind[0]}I", data, 12)[0] == _OBJECT
    )


def read_slices(data: memoryview) -> list[Slice]:
    """Return every architecture in a Mach-O file. Each one has to be signed."""
    try:
        return _read_slices(data)
    except struct.error as err:
        raise MachOError("The Mach-O file is cut off") from err


def _read_ranges(data: memoryview) -> list[tuple[int, int]]:
    """Return where each architecture is. A file for only one has no list of them."""
    if not is_macho(bytes(data[:8])):
        raise MachOError("This is not a Mach-O file")
    layout = _FAT.get(bytes(data[:4]))
    if layout is None:
        return []
    count = struct.unpack_from(">I", data, 4)[0]
    size = struct.calcsize(layout)
    return sorted(
        struct.unpack_from(layout, data, 8 + i * size)[2:4] for i in range(count)
    )


def _read_slices(data: memoryview) -> list[Slice]:
    ranges = _read_ranges(data)
    if not ranges:
        return [_read_thin(data)]
    end = 8 + len(ranges) * struct.calcsize(_FAT[bytes(data[:4])])
    slices = []
    for offset, length in ranges:
        if offset < end or length == 0 or offset + length > len(data):
            raise MachOError("The architectures in a Mach-O file are out of place")
        if any(data[end:offset]):
            raise MachOError("A Mach-O file has data between its architectures")
        slices.append(_read_thin(data[offset : offset + length]))
        end = offset + length
    if end != len(data):
        raise MachOError("A Mach-O file has data after its architectures")
    return slices


def _read_thin(data: memoryview) -> Slice:
    kind = _THIN.get(bytes(data[:4]))
    if kind is None:
        raise MachOError("An architecture in a Mach-O file is not valid")
    order, header_size, is_64 = kind
    count, size = struct.unpack_from(f"{order}2I", data, 16)
    if size > _MAX_COMMANDS_SIZE or header_size + size > len(data):
        raise MachOError("The load commands of a Mach-O file are too large")
    at, end = header_size, header_size + size
    signature, info = None, None
    for _ in range(count):
        command, length = struct.unpack_from(f"{order}2I", data, at)
        if length < 8 or at + length > end:
            raise MachOError("A load command in a Mach-O file is not valid")
        body = data[at : at + length]
        if command == _LC_CODE_SIGNATURE:
            if signature is not None:
                raise MachOError("A Mach-O file has two signatures")
            signature = struct.unpack_from(f"{order}2I", body, 8)
        elif command == (_LC_SEGMENT_64 if is_64 else _LC_SEGMENT):
            info = info or _info_section(body, order, is_64)
        at += length
    if signature is None:
        raise MachOError("The code is not signed")
    offset, length = signature
    if offset < end or offset + length > len(data):
        raise MachOError("The signature of a Mach-O file is out of place")
    if offset + length != len(data):
        raise MachOError("A Mach-O file has data after its signature")
    plist = None
    if info is not None:
        start, length_ = info
        if start + length_ > offset:
            raise MachOError("The embedded Info.plist of a Mach-O file is out of place")
        plist = bytes(data[start : start + length_])
    return Slice(data[:offset], data[offset : offset + length], plist)


def _info_section(body: memoryview, order: str, is_64: bool) -> tuple[int, int] | None:
    """Return the place of the __TEXT,__info_plist section, if a segment has it."""
    if is_64:
        count_at, first, size, layout = 64, 72, 80, f"{order}16s16s2QI"
    else:
        count_at, first, size, layout = 48, 56, 68, f"{order}16s16s2II"
    count = struct.unpack_from(f"{order}I", body, count_at)[0]
    if first + count * size > len(body):
        raise MachOError("A segment in a Mach-O file is not valid")
    for i in range(count):
        name, segment, _, length, offset = struct.unpack_from(
            layout, body, first + i * size
        )
        if (segment.rstrip(b"\0"), name.rstrip(b"\0")) == (b"__TEXT", b"__info_plist"):
            return offset, length
    return None
