#!/usr/local/autopkg/python
"""Directory trees that go into an archive or come out of one."""

import contextlib
import os
import stat
from collections.abc import Collection, Iterator
from dataclasses import dataclass
from typing import BinaryIO

from autopkglib.applefmt.appledouble import (
    AppleDoubleError,
    mark_no_finder_info,
    read_appledouble,
)

__all__ = ["Entry", "TreeError", "TreeWriter", "scan_tree"]

_MAX_APPLEDOUBLE = 16 * 1024**2
# macOS and Linux allow paths with 1024 and 4096 bytes.
_MAX_DEPTH = 512


class TreeError(Exception):
    """Raised for an item that is unsafe, or cannot be read or written."""


class TreeWriter:
    """Create an untrusted archive's files, directories and links under root.

    Links may point anywhere, since packages often hold absolute ones.
    They are created by finish(), so no member can be written through one.
    Links that were in root already are followed only while they stay inside it.
    Directory modes are also set by finish(), since a directory may be read-only.
    """

    def __init__(self, root: str):
        self.root = os.path.realpath(root)
        # The mode that was given for root, which is left to the caller.
        self.root_mode: int | None = None
        self._parents: dict[str, str] = {}
        self._links: list[tuple[str, str]] = []
        self._dirs: dict[str, tuple[int, float | None]] = {}
        self._appledouble: list[str] = []
        self._plain_dirs: list[str] = []

    @staticmethod
    def _parts(path: str) -> list[str]:
        parts = [p for p in path.split("/") if p not in ("", ".")]
        for part in parts:
            if part == ".." or "\0" in part:
                raise TreeError(f"Unsafe member path {path!r}")
            if os.sep == "\\" and ("\\" in part or ":" in part):
                raise TreeError(f"Unsafe member path {path!r}")
        if len(parts) > _MAX_DEPTH:
            raise TreeError(f"A member is in more than {_MAX_DEPTH} folders")
        return parts

    def _inside(self, path: str) -> bool:
        return path == self.root or path.startswith(self.root.rstrip(os.sep) + os.sep)

    def _locate(self, path: str) -> str:
        """Return where path goes, after creating its parent directory."""
        parts = self._parts(path)
        if not parts:
            return self.root
        above = "/".join(parts[:-1])
        parent = self._parents.get(above)
        if parent is None:
            parent = os.path.realpath(os.path.join(self.root, *parts[:-1]))
            if not self._inside(parent):
                raise TreeError(f"{path!r} would be written outside {self.root}")
            try:
                os.makedirs(parent, exist_ok=True)
            except OSError as err:
                raise TreeError(f"Cannot create {parent}: {err.strerror}") from err
            self._parents[above] = parent
        return os.path.join(parent, parts[-1])

    @staticmethod
    def _clear(where: str) -> None:
        """Remove a file or link that a member replaces."""
        if os.path.lexists(where):
            if os.path.isdir(where) and not os.path.islink(where):
                raise TreeError(f"{where} is a directory, and the archive differs")
            os.unlink(where)

    def add_directory(self, path: str, mode: int, mtime: float | None = None) -> str:
        """Create a directory and return its location."""
        where = os.path.realpath(self._locate(path))
        if not self._inside(where):
            raise TreeError(f"{path!r} would be written outside {self.root}")
        try:
            os.makedirs(where, exist_ok=True)
        except OSError as err:
            raise TreeError(f"Cannot create {where}: {err.strerror}") from err
        if where == self.root:
            self.root_mode = mode & 0o777
        else:
            self._dirs[where] = (mode & 0o777, mtime)
        return where

    @contextlib.contextmanager
    def new_file(
        self, path: str, mode: int, mtime: float | None = None
    ) -> Iterator[BinaryIO]:
        """Open a new file for writing. Setuid, setgid and sticky are dropped."""
        where = self._locate(path)
        try:
            self._clear(where)
            with open(where, "xb") as f:
                yield f
            os.chmod(where, mode & 0o777)
            if mtime is not None:
                os.utime(where, (mtime, mtime))
        except OSError as err:
            raise TreeError(f"Cannot write {where}: {err.strerror}") from err

    def add_file(self, path: str, source: str, mode: int, mtime: float) -> None:
        """Move a finished file to path, from a folder on the same volume."""
        where = self._locate(path)
        try:
            self._clear(where)
            os.rename(source, where)
            os.chmod(where, mode & 0o777)
            os.utime(where, (mtime, mtime))
        except OSError as err:
            raise TreeError(f"Cannot write {where}: {err.strerror}") from err

    def add_link(self, path: str, target: str) -> None:
        """Queue a symbolic link, which finish() creates."""
        self._links.append((self._locate(path), target))

    def add_hard_link(self, path: str, target: str) -> None:
        """Give a file that was already written another path."""
        where, source = self._locate(path), self._locate(target)
        try:
            if not stat.S_ISREG(os.lstat(source).st_mode):
                raise TreeError(
                    f"{path!r} is a hard link to something else than a file"
                )
            self._clear(where)
            os.link(source, where, follow_symlinks=False)
        except OSError as err:
            raise TreeError(f"Cannot create {where}: {err.strerror}") from err

    def add_no_finder_info(self, path: str) -> None:
        """Have finish() record that a folder has none, if that matters to codesign."""
        self._plain_dirs.append(self._locate(path))

    def drop_appledouble(self, path: str) -> None:
        """Have finish() remove "._name" if "name" is there and needs nothing in it."""
        self._appledouble.append(self._locate(path))

    def finish(self) -> None:
        """Create the links, then set directory modes from the inside out."""
        where = self.root
        try:
            for where, target in self._links:
                self._clear(where)
                os.symlink(target, where)
            for where in self._appledouble:
                parent, name = os.path.split(where)
                owner = os.path.join(parent, name[2:])
                if os.path.lexists(owner) and not _matters_to_codesign(where):
                    os.unlink(where)
            for where in self._plain_dirs:
                # A custom icon is this file, and usually Finder information too.
                if os.path.lexists(os.path.join(where, "Icon\r")):
                    mark_no_finder_info(where)
            for where, (mode, mtime) in sorted(self._dirs.items(), reverse=True):
                if mtime is not None:
                    os.utime(where, (mtime, mtime))
                os.chmod(where, mode)
        except OSError as err:
            raise TreeError(f"Cannot write {where}: {err.strerror}") from err


def _matters_to_codesign(path: str) -> bool:
    with open(path, "rb") as f:
        data = f.read(_MAX_APPLEDOUBLE + 1)
    if len(data) > _MAX_APPLEDOUBLE:
        # Only a resource fork gets this large.
        return True
    try:
        return read_appledouble(data).matters_to_codesign
    except AppleDoubleError:
        return False


@dataclass
class Entry:
    """A file, directory or link to put in an archive.

    path starts with "." and always uses "/". source is where the data is.
    """

    path: str
    source: str
    kind: str
    mode: int
    mtime: int
    size: int
    link: bytes = b""
    uid: int = 0
    gid: int = 0
    checksum: int = 0


_KINDS = {
    stat.S_IFREG: "file",
    stat.S_IFDIR: "directory",
    stat.S_IFLNK: "symlink",
}


def scan_tree(root: str, skip: Collection[str] = ()) -> list[Entry]:
    """List root and everything in it, each directory before its contents.

    Items with a name in skip are left out, with their contents.
    Everything is owned by root, whoever owns it here.
    """
    entries: list[Entry] = []
    pending = [(root, ".")]
    while pending:
        source, path = pending.pop()
        try:
            entry = _scan(source, path)
            if entry.kind == "directory":
                names = sorted(n for n in os.listdir(source) if n not in skip)
                # Linux gives directories a size that depends on the file system.
                # This is what APFS reports.
                entry.size = 32 * (len(names) + 2)
                children = [(os.path.join(source, n), f"{path}/{n}") for n in names]
                pending.extend(reversed(children))
        except OSError as err:
            raise TreeError(f"Cannot read {source}: {err.strerror}") from err
        entries.append(entry)
    return entries


def _scan(source: str, path: str) -> Entry:
    info = os.lstat(source)
    kind = _KINDS.get(stat.S_IFMT(info.st_mode))
    if kind is None:
        raise TreeError(f"{source} is not a file, directory or link")
    mode = info.st_mode
    if os.name == "nt":
        # Windows has no executable bit, and installer needs scripts to have it.
        mode = stat.S_IFMT(mode) | 0o755
    link = os.fsencode(os.readlink(source)) if kind == "symlink" else b""
    size = len(link) if kind == "symlink" else info.st_size
    mtime = min(max(int(info.st_mtime), 0), 0xFFFFFFFF)
    return Entry(path, source, kind, mode, mtime, size, link)
