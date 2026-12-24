#!/usr/local/autopkg/python
"""Unpack and pack flat packages the way macOS's pkgutil and xar do."""

import os
import tempfile

from autopkglib.applefmt.cpio import CpioError, extract_archive, write_archive
from autopkglib.applefmt.tree import TreeError, TreeWriter
from autopkglib.applefmt.xar import XarEntry, XarError, XarReader, XarWriter

__all__ = ["expand_flat_package", "extract_xar", "flatten_package"]

# Links to directories are followed, so a small tree can hold a great many members.
_MAX_MEMBERS = 100_000
# pkgutil puts these after everything else in their directory.
_LAST = ("Distribution", "PackageInfo")


def expand_flat_package(path: str, destination: str) -> None:
    """Expand a flat package like "pkgutil --expand".

    Each Scripts archive becomes a directory.
    Payload stays an archive.
    destination is created, and must not exist.
    """
    with XarReader(path) as reader:
        os.mkdir(destination)
        _write(reader, reader.entries(), destination, expand_scripts=True)


def extract_xar(path: str, destination: str, exclude: str = "") -> None:
    """Extract every member as it is stored, like "xar -x".

    Members with exclude anywhere in their path are left out, like "--exclude".
    destination must exist.
    """
    with XarReader(path) as reader:
        wanted = [e for e in reader.entries() if not exclude or exclude not in e.path]
        _write(reader, wanted, destination)


def _write(
    reader: XarReader,
    entries: list[XarEntry],
    destination: str,
    expand_scripts: bool = False,
) -> None:
    tree = TreeWriter(destination)
    # Members without a mode get the ones that xar and pkgutil give them.
    try:
        for entry in entries:
            if expand_scripts and entry.name == "Scripts" and entry.type == "file":
                with tempfile.TemporaryFile() as archive:
                    reader.extract(entry, archive)
                    archive.seek(0)
                    where = tree.add_directory(entry.path, 0o755)
                    mode = extract_archive(archive, where)
                    if mode is not None:
                        tree.add_directory(entry.path, mode)
            elif entry.type == "directory":
                tree.add_directory(entry.path, entry.mode or 0o700)
            elif entry.type == "file":
                with tree.new_file(entry.path, entry.mode or 0o644) as out:
                    reader.extract(entry, out)
            elif entry.type == "symlink" and entry.link:
                tree.add_link(entry.path, entry.link)
            else:
                raise XarError(f"{entry.path} has unsupported type {entry.type!r}")
        tree.finish()
    except TreeError as err:
        raise XarError(str(err)) from err


def flatten_package(source: str, destination: str) -> None:
    """Make a flat package from an expanded one, like "pkgutil --flatten".

    Each Scripts directory becomes an archive.
    Links outside those are replaced by what they point to.
    That has to be inside source, so that no other file ends up in the package.
    An existing destination is replaced once the new package is complete.
    """
    if not os.path.isdir(source):
        raise XarError(f"{source} is not a directory")
    try:
        members = _members(os.path.realpath(source))
        with XarWriter(destination) as writer:
            for path, where in members:
                _add(writer, path, where)
    except (CpioError, OSError) as err:
        raise XarError(f"Cannot flatten {source}: {err}") from err


def _members(root: str) -> list[tuple[str, str]]:
    """List the members of a package with the location of each one's data."""
    found: list[tuple[str, str]] = []

    def visit(directory: str, prefix: str, above: tuple[str, ...]) -> None:
        names = sorted(os.listdir(directory), key=lambda name: (name in _LAST, name))
        for name in names:
            path = prefix + name
            where = os.path.realpath(os.path.join(directory, name))
            if not where.startswith(root + os.sep) and where != root:
                raise XarError(f"{path} is a link to something outside the package")
            if where in above:
                raise XarError(f"{path} is a link to a directory that holds itself")
            if not os.path.exists(where):
                raise XarError(f"{path} is a link to {where}, which does not exist")
            found.append((path, where))
            if len(found) > _MAX_MEMBERS:
                raise XarError(f"The package has more than {_MAX_MEMBERS} members")
            if os.path.isdir(where) and name != "Scripts":
                visit(where, path + "/", (*above, where))

    visit(root, "", (root,))
    return found


def _add(writer: XarWriter, path: str, where: str) -> None:
    name = path.rpartition("/")[2]
    # Windows does not keep these modes.
    windows = os.name == "nt"
    mode = os.stat(where).st_mode & 0o7777
    if os.path.isdir(where):
        if name == "Scripts":
            with tempfile.TemporaryFile() as archive:
                write_archive(where, archive)
                archive.seek(0)
                writer.add_stream(path, archive, 0o644, compress=False)
        else:
            writer.add_directory(path, 0o755 if windows else mode)
    elif os.path.isfile(where):
        with open(where, "rb") as f:
            # Payloads are compressed already.
            compress = name not in ("Payload", "Scripts")
            writer.add_stream(path, f, 0o644 if windows else mode, compress)
    else:
        raise XarError(f"{path} is not a file or directory")
