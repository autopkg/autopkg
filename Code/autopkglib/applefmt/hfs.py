#!/usr/local/autopkg/python
"""Unpack HFS+ volumes with hfstar, a program from the hfsfuse project.

Unlike 7-Zip, it can read files with hard links and Finder information.
"""

import contextlib
import os
import re
import shutil
import signal
import stat
import subprocess
import tarfile
import tempfile
import unicodedata
from collections.abc import Iterator, Sequence
from typing import BinaryIO

from autopkglib.applefmt.appledouble import AppleDouble, appledouble_path
from autopkglib.applefmt.tree import TreeError, TreeWriter

__all__ = ["HfsError", "copy_output", "find_hfstar", "unpack_hfs"]

# The most that all attributes of a file can have, as they are read into memory.
_MAX_HEADER_SIZE = 256 * 1024**2
_CHUNK_SIZE = 1024**2
_ATTRIBUTE = "SCHILY.xattr.user."
# HFS+ stores names decomposed, except for these characters.
_DECOMPOSED = re.compile("[^\u2000-\u2fff\uf900-\ufaff\U00010000-\U0010ffff]+")


class HfsError(Exception):
    """Raised for a volume that cannot be unpacked."""


class _Limited:
    """A stream that raises an error once more than allowed bytes were read."""

    def __init__(self, stream: BinaryIO):
        self.stream = stream
        self.allowed = 0

    def read(self, size: int) -> bytes:
        data = self.stream.read(size)
        self.allowed -= len(data)
        if self.allowed < 0:
            raise HfsError("The volume has too large extended attributes")
        return data


def find_hfstar() -> str | None:
    return shutil.which("hfstar")


def unpack_hfs(tool: str, volume: str, destination: str, limit: int) -> list[str]:
    """Unpack a file with an HFS+ volume into an empty folder.

    Returns what is at the top of the volume, in the order that macOS lists it.
    Signatures in extended attributes, Finder information and resource forks are kept in "._" files.
    Raises an error if the files have more than limit bytes.
    """
    # -e makes it stop at the first error, instead of leaving out the file.
    options = ("-e", "--format", "pax", "--options", "xattrheader=SCHILY")
    tree = TreeWriter(destination)
    try:
        with _output([tool, *options, volume, "-"]) as output:
            paths = _extract(output, tree, limit)
        tree.finish()
    except (tarfile.TarError, TreeError, UnicodeError) as err:
        raise HfsError(f"Cannot unpack the HFS+ volume: {err}") from err
    # hfstar goes backwards. This is how HFS+ sorts names.
    with open(volume, "rb") as f:
        f.seek(1024)
        is_case_sensitive = f.read(2) == b"HX"
    return sorted(
        (path for path in paths if "/" not in path),
        key=lambda name: (name if is_case_sensitive else name.lower()).encode(
            "utf-16-be", "replace"
        ),
    )


def copy_output(command: Sequence[str], path: str, limit: int) -> None:
    """Write what a program prints to a file, without using space for empty parts.

    Raises an error if that needs more than limit bytes.
    """
    empty = bytes(_CHUNK_SIZE)
    written = 0
    with _output(command) as output, open(path, "wb") as f:
        while chunk := output.read(_CHUNK_SIZE):
            if chunk == empty:
                f.seek(len(chunk), os.SEEK_CUR)
                continue
            written += len(chunk)
            if written > limit:
                raise HfsError(f"The volume is too large, with over {limit} bytes")
            f.write(chunk)
        f.truncate()


@contextlib.contextmanager
def _output(command: Sequence[str]) -> Iterator[BinaryIO]:
    """Run a program and read what it prints. Raises an error if it fails."""
    name = os.path.basename(command[0])
    with tempfile.TemporaryFile() as errors:
        try:
            process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=errors,
                env={**os.environ, "LC_ALL": "C.UTF-8"},
            )
        except OSError as err:
            raise HfsError(f"Cannot run {name}: {err}") from err
        problem = None
        with process:
            try:
                yield process.stdout
                # The end of an archive can come before the end of the output.
                while process.stdout.read(_CHUNK_SIZE):
                    pass
            except (tarfile.TarError, EOFError) as err:
                # This is what an archive that was cut off looks like.
                problem = err
            except BaseException:
                process.kill()
                raise
        if process.returncode:
            errors.seek(0)
            reason = " ".join(errors.read(300).decode(errors="replace").split())
            if process.returncode == -signal.SIGSEGV:
                reason = "it crashed. See 'Running on Linux' in the README"
            raise HfsError(f"{name} failed with {process.returncode}: {reason}")
        if problem:
            raise HfsError(f"{name} gave an invalid archive: {problem}")


def _path(name: str) -> str:
    """Return a path on the volume as macOS shows it. libarchive composes names."""
    return _DECOMPOSED.sub(
        # Later versions of Unicode decompose more characters than HFS+.
        lambda match: unicodedata.ucd_3_2_0.normalize("NFD", match[0]),
        name.removeprefix("/"),
    )


def _extract(output: BinaryIO, tree: TreeWriter, limit: int) -> list[str]:
    """Write everything but links, and return the paths."""
    paths: list[str] = []
    seen: set[str] = set()
    total = 0

    def add(path: str, size: int) -> None:
        nonlocal total
        total += size
        if total > limit:
            raise HfsError(f"The volume is too large to unpack, with {total} bytes")
        if path in seen:
            raise HfsError(f"The volume has {path!r} twice")
        seen.add(path)

    source = _Limited(output)
    source.allowed = _MAX_HEADER_SIZE
    with tarfile.open(
        fileobj=source, mode="r|", encoding="utf-8", errors="surrogateescape"
    ) as archive:
        while member := archive.next():
            # tarfile keeps every member, with its attributes.
            archive.members = []
            # Attributes are part of the next member's header.
            source.allowed = member.size + _MAX_HEADER_SIZE
            path = _path(member.name)
            if not path:
                # The volume itself.
                continue
            add(path, member.size)
            paths.append(path)
            mode = stat.S_IMODE(member.mode)
            # HFS+ counts from 1904, and macOS shows 1970 for dates before that.
            changed = max(member.mtime, 0)
            if member.isdir():
                tree.add_directory(path, mode | 0o500, changed)
            elif member.issym():
                tree.add_link(path, member.linkname)
            elif member.islnk():
                tree.add_hard_link(path, _path(member.linkname))
            elif member.isreg():
                with tree.new_file(path, mode | 0o400, changed) as f:
                    shutil.copyfileobj(archive.extractfile(member), f, _CHUNK_SIZE)
            else:
                raise HfsError(f"{path!r} on the volume is not a file or a folder")
            double = None if member.issym() else _attributes(member)
            if double and member.isdir() and not double.finder_info:
                tree.add_no_finder_info(path)
            if double and double.matters_to_codesign:
                beside, data = appledouble_path(path), double.contents()
                add(beside, len(data))
                with tree.new_file(beside, 0o644) as f:
                    f.write(data)
    return paths


def _attributes(member: tarfile.TarInfo) -> AppleDouble:
    double = AppleDouble()
    # hfstar goes backwards here too.
    for key, text in sorted(member.pax_headers.items()):
        if key.startswith(_ATTRIBUTE):
            value = text.encode("utf-8", "surrogateescape")
            double.add(key.removeprefix(_ATTRIBUTE), value)
    return double
