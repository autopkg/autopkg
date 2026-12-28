#!/usr/local/autopkg/python
"""Unpack APFS volumes with apfs-tool, a program from the libdmg-apfs project.

Unlike 7-Zip, it can read volumes with cloned files.
It lists the volume first, and then writes contents to files with names from here.
So nothing in a volume can decide what is written where.
"""

import json
import os
import shutil
import stat
import struct
import subprocess
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field

from autopkglib.applefmt.appledouble import AppleDouble, appledouble_path
from autopkglib.applefmt.tree import TreeError, TreeWriter

__all__ = ["ApfsError", "ApfsVolume", "find_apfs_tool", "list_apfs", "unpack_apfs"]

_SCHEMA = "apple-firmware.apfs-inventory-metadata/1"
_MAX_LIST_SIZE = 1024**3
_ROOT = 2
_BATCH = 1000
# Kinds of records, and what is in them. Apple's "APFS Reference" describes them.
_INODE, _ATTRIBUTE, _NAME = 3, 4, 9
_INODE_FIELDS = struct.Struct("<24xQ8x8x8x4x4x4xI4x4xH")
_ATTRIBUTE_FIELDS = struct.Struct("<2H")
_COMPRESSED = 0x20
_IS_STREAM, _IS_EMBEDDED = 1, 2


class ApfsError(Exception):
    """Raised for a volume that cannot be unpacked."""


@dataclass
class _Item:
    paths: list[str]
    size: int | None
    target: str | None
    mode: int = 0
    changed: float = 0
    is_compressed: bool = False
    attributes: AppleDouble = field(default_factory=AppleDouble)


@dataclass
class ApfsVolume:
    """What is on a volume."""

    path: str
    items: dict[int, _Item]
    # What is at the top of it, in the order that macOS lists it.
    names: list[str]


def find_apfs_tool() -> str | None:
    return shutil.which("apfs-tool")


def list_apfs(tool: str, volume: str) -> ApfsVolume:
    """List a file with an APFS volume.

    Raises an error for a volume that apfs-tool does not support, such as one with snapshots.
    """
    with tempfile.TemporaryDirectory() as folder:
        listed = os.path.join(folder, "list")
        _run([tool, volume, "inventory", listed, "--metadata-only"])
        if os.path.getsize(listed) > _MAX_LIST_SIZE:
            raise ApfsError("The volume has too many files")
        try:
            with open(listed, encoding="utf-8") as f:
                found = json.load(f)
            if found["schema"] != _SCHEMA:
                raise ApfsError(f"apfs-tool gave an unknown list: {found['schema']!r}")
            return _read_list(volume, found)
        except (LookupError, TypeError, ValueError, struct.error) as err:
            raise ApfsError(f"apfs-tool gave an invalid list: {err!r}") from err


def unpack_apfs(tool: str, volume: ApfsVolume, destination: str, limit: int) -> None:
    """Unpack a listed volume into an empty folder.

    Signatures in extended attributes, Finder information and resource forks are kept in "._" files.
    Raises an error if the files have more than limit bytes.
    """
    files = {
        number: item for number, item in volume.items.items() if item.size is not None
    }
    total = sum(item.size for item in files.values())
    if total > limit:
        raise ApfsError(f"The volume is too large to unpack, with {total} bytes")
    tree = TreeWriter(destination)
    above = os.path.dirname(os.path.abspath(destination))
    try:
        with tempfile.TemporaryDirectory(dir=above) as folder:
            _write_contents(tool, volume.path, list(files), folder)
            for number, item in volume.items.items():
                _place(tree, item, os.path.join(folder, str(number)))
        tree.finish()
    except TreeError as err:
        raise ApfsError(f"Cannot unpack the APFS volume: {err}") from err


def _run(command: Sequence[str], text: bytes = b"") -> None:
    try:
        done = subprocess.run(
            command,
            input=text,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env={**os.environ, "LC_ALL": "C.UTF-8"},
        )
    except OSError as err:
        raise ApfsError(f"Cannot run apfs-tool: {err}") from err
    if done.returncode:
        reason = " ".join(done.stderr.decode(errors="replace").split())[:300]
        raise ApfsError(f"apfs-tool failed with {done.returncode}: {reason}")


def _read_list(volume: str, found: dict) -> ApfsVolume:
    items = {
        node["id"]: _Item(
            paths=[path for path in node["paths"] if path],
            size=node["content"]["size"] if "content" in node else None,
            target=node.get("symlink"),
        )
        for node in found["nodes"]
    }
    streams = {
        stream["id"]: stream["content"].get("inline_hex") for stream in found["streams"]
    }
    order: list[int] = []
    attributes: list[tuple[_Item, str, bytes | int]] = []
    for record in found["records"]:
        key, value = bytes.fromhex(record["key"]), bytes.fromhex(record["value"])
        (header,) = struct.unpack_from("<Q", key)
        number, kind = header & (1 << 60) - 1, header >> 60
        if kind == _INODE:
            changed, flags, mode = _INODE_FIELDS.unpack_from(value)
            item = items[number]
            item.mode, item.changed = mode, changed / 10**9
            item.is_compressed = bool(flags & _COMPRESSED)
        elif kind == _NAME and number == _ROOT:
            order += struct.unpack_from("<Q", value)
        elif kind == _ATTRIBUTE:
            name = key[10:].rstrip(b"\0").decode()
            flags, size = _ATTRIBUTE_FIELDS.unpack_from(value)
            data = value[4 : 4 + size]
            if flags & _IS_STREAM:
                (data,) = struct.unpack_from("<Q", data)
            elif not flags & _IS_EMBEDDED:
                raise ApfsError(f"The attribute {name!r} is not where it should be")
            attributes.append((items[number], name, data))
    for item, name, data in attributes:
        # This is where compressed files have their contents, and the list leaves it out.
        if item.is_compressed and name == "com.apple.ResourceFork":
            continue
        if isinstance(data, int):
            data = bytes.fromhex(streams[data])
        item.attributes.add(name, data)
    shown = {number: item for number, item in items.items() if item.paths}
    paths = [path for item in shown.values() for path in item.paths]
    paths += [
        appledouble_path(path)
        for item in shown.values()
        if item.attributes.matters_to_codesign
        for path in item.paths
    ]
    if len(paths) != len(set(paths)):
        raise ApfsError("The volume has two files for the same path")
    for item in shown.values():
        _check(item)
    # A file can have several names, and those are in this order too.
    tops = {
        number: [path for path in item.paths if "/" not in path]
        for number, item in shown.items()
    }
    return ApfsVolume(volume, shown, [tops[number].pop(0) for number in order])


def _check(item: _Item) -> None:
    kind = stat.S_IFMT(item.mode)
    path = item.paths[0]
    if kind == stat.S_IFLNK:
        is_valid = bool(item.target) and item.size is None
    elif kind == stat.S_IFREG:
        is_valid = isinstance(item.size, int) and item.size >= 0
    elif kind == stat.S_IFDIR:
        is_valid = item.size is None and len(item.paths) == 1
    else:
        raise ApfsError(f"{path!r} on the volume is not a file or a folder")
    if not is_valid:
        raise ApfsError(f"{path!r} on the volume is not valid")


def _write_contents(tool: str, volume: str, numbers: list[int], folder: str) -> None:
    """Write the contents of these files to files with their number as the name."""
    requests = [
        json.dumps(
            {"files": [{"id": n, "path": str(n)} for n in numbers[i : i + _BATCH]]}
        )
        for i in range(0, len(numbers), _BATCH)
    ]
    if requests:
        text = "".join(f"{request}\n" for request in requests)
        _run([tool, volume, "extractfiles", folder, "--request", "-"], text.encode())


def _place(tree: TreeWriter, item: _Item, contents: str) -> None:
    path, *others = item.paths
    mode = stat.S_IMODE(item.mode)
    if item.target is not None:
        for name in item.paths:
            tree.add_link(name, item.target)
        return
    if item.size is None:
        tree.add_directory(path, mode | 0o500, item.changed)
        if not item.attributes.finder_info:
            tree.add_no_finder_info(path)
    else:
        if os.path.getsize(contents) != item.size:
            raise ApfsError(f"apfs-tool did not write all of {path!r}")
        tree.add_file(path, contents, mode | 0o400, item.changed)
    for name in others:
        tree.add_hard_link(name, path)
    if item.attributes.matters_to_codesign:
        for name in item.paths:
            with tree.new_file(appledouble_path(name), 0o644) as f:
                f.write(item.attributes.contents())
