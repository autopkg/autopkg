#!/usr/local/autopkg/python
#
# Copyright 2010 Per Olofsson
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""See docstring for Unarchiver class"""

import io
import mmap
import os
import shutil
import stat
import struct
import subprocess
import tarfile
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Union

from autopkglib import Processor, ProcessorError, is_mac, is_windows

__all__ = ["Unarchiver"]

# Archive format types by file extension
EXTNS = {
    "zip": ["zip"],
    "tar_gzip": ["tar.gz", "tgz"],
    "tar_bzip2": ["tar.bz2", "tbz"],
    "tar": ["tar", "tar.xz"],
    "gzip": ["gzip"],
}

# Says that a zip entry's name is UTF-8.
ZIP_UTF8_FLAG = 0x800
# Largest symlink target we will read out of a zip entry.
MAX_SYMLINK_TARGET = 4096
# Where zips made on a Mac keep attributes, and the largest that we will read.
MAC_ATTRIBUTES = "__MACOSX/"
MAX_MAC_ATTRIBUTES = 64 * 1024 * 1024
# Extract in Python, with what ditto on macOS does with the attributes in zips.
LIKE_DITTO = "auto"

ExtractorType = Union[type[tarfile.TarFile], type[zipfile.ZipFile]]
Extractor = Union[tarfile.TarFile, zipfile.ZipFile]

# Native Python extractors for archive formats
NATIVE_EXTRACTORS: dict[str, ExtractorType] = {
    "tar_bzip2": tarfile.TarFile,
    "tar_gzip": tarfile.TarFile,
    "tar": tarfile.TarFile,
    "zip": zipfile.ZipFile,
    # gzip is only supported by the macOS utility extractor (ditto).
}


class _FileStart(io.FileIO):
    """The first bytes of a file, as if there were no others."""

    def __init__(self, path: str, end: int):
        super().__init__(path)
        self._end = end

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        if whence == os.SEEK_END:
            return super().seek(self._end + offset)
        return super().seek(offset, whence)

    def read(self, size: int = -1) -> bytes:
        left = max(self._end - self.tell(), 0)
        return super().read(left if size < 0 else min(size, left))


def _find_zip_end(path: str) -> int | None:
    """Return where a zip ends that has other data after it, or None if it is not one."""
    if not os.path.getsize(path):
        return None
    with open(path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as m:
        place = m.find(b"PK\5\6")
        while 0 <= place <= len(m) - 22:
            size, offset, comment = struct.unpack_from("<2IH", m, place + 12)
            # A zip inside of the zip has its list of files in another place.
            if offset + size == place:
                return min(place + 22 + comment, len(m))
            place = m.find(b"PK\5\6", place + 1)
    return None


@contextmanager
def _open_zip(path: str) -> Iterator[zipfile.ZipFile]:
    """Open a zip, with any amount of other data after it, which ditto ignores too.

    Python only finds the end of a zip in the last 64 KB of the file.
    """
    try:
        archive = NATIVE_EXTRACTORS["zip"](path, mode="r")
    except zipfile.BadZipFile:
        end = _find_zip_end(path)
        if end is None:
            raise
        with _FileStart(path, end) as f, zipfile.ZipFile(f) as archive:
            yield archive
    else:
        with archive as opened:
            yield opened


def _default_use_python_native_extractor() -> bool | str:
    if is_mac():
        return False
    if is_windows():
        return True
    return LIKE_DITTO


class Unarchiver(Processor):
    """Archive decompressor for zip and common tar-compressed formats."""

    description = __doc__
    lifecycle = {"introduced": "0.1.0"}
    input_variables = {
        "archive_path": {
            "required": False,
            "description": "Path to an archive. Defaults to contents of the "
            "'pathname' variable, for example as is set by "
            "URLDownloader.",
        },
        "destination_path": {
            "required": False,
            "description": (
                "Directory where archive will be unpacked, created "
                "if necessary. Defaults to RECIPE_CACHE_DIR/NAME."
            ),
        },
        "purge_destination": {
            "required": False,
            "description": "Whether the contents of the destination directory "
            "will be removed before unpacking.",
        },
        "archive_format": {
            "required": False,
            "description": (
                "The archive format. Currently supported: 'zip', "
                "'tar_gzip', 'tar_bzip2', 'tar'. If omitted, the "
                "file extension is used to guess the format."
            ),
        },
        "USE_PYTHON_NATIVE_EXTRACTOR": {
            "required": False,
            "description": (
                "Controls whether or not Unarchiver extracts the archive with native "
                "Python code, or calls out to a platform specific utility. "
                "The default is determined on a platform specific basis. "
                "Currently, this means that on macOS platform utilities are used, "
                "and otherwise Python is used. If a recipe sets this to True, "
                "attributes in a zip's __MACOSX folder stay there on any platform."
            ),
            "default": _default_use_python_native_extractor(),
        },
    }

    output_variables = {}

    def get_archive_format(self, archive_path):
        """Guess archive format based on filename extension"""
        for format_str, extns in list(EXTNS.items()):
            for extn in extns:
                if archive_path.endswith(extn):
                    return format_str
        # We found no known archive file extension if we got this far
        return None

    def _validate_archive_members(
        self, archive: Extractor, destination_path: str
    ) -> None:
        """Validate the contents of archives prior to extraction. If any indicators
        of directory traversal attacks are present, stop processing and raise an error.
        """
        members: list = []
        if hasattr(archive, "getmembers"):  # tarfile
            members = archive.getmembers()
            member_names = [member.name for member in members]
        elif hasattr(archive, "namelist"):  # zipfile
            member_names = archive.namelist()
        else:
            # Unknown archive type, can't validate
            return

        for name in member_names:
            # Resolve the final path and ensure it's within destination
            final_path = os.path.realpath(os.path.join(destination_path, name))
            dest_real = os.path.realpath(destination_path)
            if not (
                final_path == dest_real or final_path.startswith(dest_real + os.sep)
            ):
                raise ProcessorError(
                    f"Archive contains path '{name}' that would extract outside "
                    f"destination directory (resolves to '{final_path}'). "
                    "Extraction aborted for security."
                )

    def _extract(self, fmt: str, archive_path: str, destination_path: str) -> None:
        if self.env["USE_PYTHON_NATIVE_EXTRACTOR"]:
            self._extract_native(fmt, archive_path, destination_path)
        else:
            self._extract_utility(fmt, archive_path, destination_path)

    def _extract_native(
        self, fmt: str, archive_path: str, destination_path: str
    ) -> None:
        if fmt not in NATIVE_EXTRACTORS:
            raise ProcessorError(
                f"Archive format {fmt!r} is only supported with the macOS utility "
                "extractor, not the native Python extractor."
            )
        try:
            if fmt == "zip" and is_windows():
                # Python writes links as files, and changes names that Windows refuses.
                with zipfile.ZipFile(archive_path) as archive:
                    self._validate_archive_members(archive, destination_path)
                    archive.extractall(path=destination_path)  # nosec B202
                return
            if fmt == "zip":
                self._extract_native_zip(archive_path, destination_path)
                return
            try:
                self._extract_native_tar(archive_path, destination_path)
            except tarfile.ReadError:
                if not self._extract_like_tar(archive_path, destination_path):
                    raise
        except Exception as ex:
            raise ProcessorError(
                f"Unarchiving {archive_path} with <native extractor> failed: {ex}"
            ) from ex

    def _extract_like_tar(self, archive_path: str, destination_path: str) -> bool:
        """Extract what tar on macOS also unpacks: zips, packages and their payloads."""
        from autopkglib.applefmt.cpio import extract_archive, is_archive
        from autopkglib.applefmt.pkg import extract_xar

        with open(archive_path, "rb") as f:
            magic = f.read(4)
        if magic == b"PK\x03\x04":
            self._extract_native_zip(archive_path, destination_path)
        elif magic == b"xar!":
            extract_xar(archive_path, destination_path)
        elif is_archive(archive_path):
            with open(archive_path, "rb") as f:
                extract_archive(f, destination_path, drop_appledouble=True)
        else:
            return False
        return True

    def _extract_native_tar(self, archive_path: str, destination_path: str) -> None:
        """Extract any tar, with whatever compression it has, safely."""
        if not hasattr(tarfile, "data_filter"):
            # Without the filter nothing stops links from escaping, so fail closed.
            raise ProcessorError(
                "Native tar extraction needs a Python with the tarfile data filter "
                "(3.10.12+, 3.11.4+, 3.12+), or the macOS utility extractor."
            )
        with tarfile.open(archive_path, "r:*") as archive:
            self._remove_replaced(
                [(m.name, m.issym()) for m in archive.getmembers() if not m.isdir()],
                destination_path,
            )
            self._validate_archive_members(archive, destination_path)
            dest_real = os.path.realpath(destination_path)
            links: list[tuple[str, str]] = []

            def check(member: tarfile.TarInfo, path: str) -> tarfile.TarInfo | None:
                try:
                    return tarfile.data_filter(member, path)
                except tarfile.AbsoluteLinkError:
                    if not member.issym():
                        raise
                    where = os.path.join(dest_real, member.name.strip("/"))
                    links.append((where, member.linkname))
                    return None

            # Rejects relative links that leave the destination and unsafe modes.
            archive.extractall(path=destination_path, filter=check)  # nosec B202
            self._create_symlinks(links, dest_real)

    @staticmethod
    def _is_inside(path: str, root: str) -> bool:
        return path == root or path.startswith(root + os.sep)

    @staticmethod
    def _zip_mode(info: zipfile.ZipInfo) -> int:
        """Return the Unix mode of a zip entry, or 0 if it was not made on Unix."""
        return (info.external_attr >> 16) if info.create_system == 3 else 0

    def _remove_replaced(self, members: list[tuple[str, bool]], root: str) -> None:
        """Remove what an earlier run of the recipe extracted from the same place.

        members has the name of each file and link, and whether it is a link.
        A link that would be replaced by a file stays, and is refused later.
        """
        root = os.path.realpath(root)
        for name, is_link in members:
            parent, base = os.path.split(os.path.join(root, name))
            parent = os.path.realpath(parent)
            path = os.path.join(parent, base)
            if not base or not self._is_inside(parent, root):
                continue
            if os.path.islink(path):
                if is_link:
                    os.unlink(path)
            elif os.path.isfile(path):
                os.unlink(path)

    @staticmethod
    def _safe_mode(mode: int, owner_bits: int) -> int:
        """Keep rwx bits but drop setuid, sticky and group/other write."""
        return (mode & 0o777 & ~0o022) | owner_bits

    def _extract_native_zip(self, archive_path: str, destination_path: str) -> None:
        """Extract a zip keeping modes and symlinks.

        Links are created last, so no write or chmod can pass through one.
        """
        dest_real = os.path.realpath(destination_path)
        links: list[tuple[str, str]] = []
        with _open_zip(archive_path) as archive:
            self._fix_zip_names(archive)
            members = [i for i in archive.infolist() if not i.is_dir()]
            self._remove_replaced(
                [(i.filename, stat.S_ISLNK(self._zip_mode(i))) for i in members],
                destination_path,
            )
            self._validate_archive_members(archive, destination_path)
            # Recipes ask for Python to have the app without these attributes.
            like_ditto = self.env["USE_PYTHON_NATIVE_EXTRACTOR"] == LIKE_DITTO
            moved = self._find_mac_attributes(archive) if like_ditto else {}
            for info in archive.infolist():
                name = moved.get(info.filename, info.filename)
                if name is None:
                    continue
                target = os.path.join(dest_real, name.rstrip("/"))
                # A link already on disk must not redirect this member outside.
                # Resolving the parent catches that.
                parent = os.path.realpath(os.path.dirname(target))
                if not self._is_inside(parent, dest_real):
                    raise ProcessorError(
                        f"Archive member {info.filename!r} would be written "
                        f"outside the destination directory (via {parent!r})."
                    )
                path = os.path.join(parent, os.path.basename(target))
                if os.path.islink(path):
                    raise ProcessorError(
                        f"Archive member {info.filename!r} would be written "
                        "through an existing symlink."
                    )
                mode = self._zip_mode(info)
                if stat.S_IFMT(mode) == stat.S_IFLNK:
                    if info.file_size > MAX_SYMLINK_TARGET:
                        raise ProcessorError(
                            f"Archive symlink {info.filename!r} has an oversized target."
                        )
                    links.append((path, archive.read(info).decode("utf-8")))
                elif info.is_dir():
                    os.makedirs(path, exist_ok=True)
                    if mode:
                        os.chmod(path, self._safe_mode(mode, 0o700))
                else:
                    os.makedirs(parent, exist_ok=True)
                    if os.path.lexists(path):
                        os.unlink(path)
                    with archive.open(info) as src, open(path, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    if mode:
                        os.chmod(path, self._safe_mode(mode, 0o600))
        self._create_symlinks(links, dest_real)

    @staticmethod
    def _fix_zip_names(archive: zipfile.ZipFile) -> None:
        """Read names as UTF-8 where they are, even if the zip does not say so.

        macOS does this too. Python takes such names for the old DOS character set.
        """
        for info in archive.infolist():
            if not info.flag_bits & ZIP_UTF8_FLAG:
                try:
                    info.filename = info.filename.encode("cp437").decode("utf-8")
                except UnicodeError:
                    continue

    @staticmethod
    def _find_mac_attributes(archive: zipfile.ZipFile) -> dict[str, str | None]:
        """Say where to put what is in a zip's __MACOSX folder. None is nowhere.

        macOS gives these attributes to the files they belong to.
        Elsewhere, those that signatures need are kept next to the files.
        """
        from autopkglib.applefmt.appledouble import AppleDoubleError, read_appledouble

        names = {info.filename.rstrip("/") for info in archive.infolist()}
        moved: dict[str, str | None] = {}
        for info in archive.infolist():
            if not info.filename.startswith(MAC_ATTRIBUTES):
                continue
            moved[info.filename] = None
            path = info.filename[len(MAC_ATTRIBUTES) :]
            folder, _, name = path.rpartition("/")
            owner = f"{folder}/{name[2:]}" if folder else name[2:]
            if not name.startswith("._") or owner not in names or path in names:
                continue
            if info.file_size > MAX_MAC_ATTRIBUTES:
                raise ProcessorError(f"Archive member {info.filename!r} is too large.")
            try:
                if read_appledouble(archive.read(info)).matters_to_codesign:
                    moved[info.filename] = path
            except AppleDoubleError:
                continue
        return moved

    def _create_symlinks(self, links: list[tuple[str, str]], root: str) -> None:
        """Create links, then check where the relative ones lead.

        A link with an absolute target is kept, as macOS does. One to /Applications
        is common. Nothing is written through it, since links are created last.

        Each link's parent is resolved again just before the link is made.
        That way a link made earlier cannot redirect a later one.
        A later link can still change where an earlier one points.
        The final pass catches that.
        """
        created: list[str] = []
        relative: list[str] = []
        try:
            for path, target in links:
                name = os.path.relpath(path, root)
                parent = os.path.realpath(os.path.dirname(path))
                if not self._is_inside(parent, root):
                    raise ProcessorError(
                        f"Archive symlink {name!r} would be created "
                        f"outside the destination directory (via {parent!r})."
                    )
                link_path = os.path.join(parent, os.path.basename(path))
                os.makedirs(parent, exist_ok=True)
                if os.path.lexists(link_path):
                    os.unlink(link_path)
                os.symlink(target, link_path)
                created.append(link_path)
                if not os.path.isabs(target):
                    relative.append(link_path)
            for link_path in relative:
                if not self._is_inside(os.path.realpath(link_path), root):
                    raise ProcessorError(
                        f"Archive symlink {os.path.relpath(link_path, root)!r} "
                        "resolves outside the destination directory."
                    )
        except Exception:
            for link_path in reversed(created):
                if os.path.islink(link_path):
                    os.unlink(link_path)
            raise

    def _extract_utility(
        self, fmt: str, archive_path: str, destination_path: str
    ) -> None:
        """Extracts an archive using a platform specific utility."""
        if fmt == "zip":
            cmd = [
                "/usr/bin/ditto",
                "--noqtn",
                "-x",
                "-k",
                archive_path,
                destination_path,
            ]
        elif fmt == "gzip":
            cmd = ["/usr/bin/ditto", "--noqtn", "-x", archive_path, destination_path]
        elif fmt.startswith("tar"):
            cmd = ["/usr/bin/tar", "-x", "-f", archive_path, "-C", destination_path]
            if fmt.endswith("gzip"):
                cmd.append("-z")
            elif fmt.endswith("bzip2"):
                cmd.append("-j")

        # Call command.
        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
            )
            _, stderr = proc.communicate()
        except OSError as err:
            raise ProcessorError(
                f"{os.path.basename(cmd[0])} execution failed with error code "
                f"{err.errno}: {err.strerror}"
            )
        if proc.returncode != 0:
            raise ProcessorError(
                f"Unarchiving {archive_path} with {os.path.basename(cmd[0])} failed: "
                f"{stderr}"
            )

    def main(self) -> None:
        """Unarchive a file"""
        # handle some defaults for archive_path and destination_path
        archive_path = self.env.get("archive_path", self.env.get("pathname"))
        if not archive_path:
            raise ProcessorError(
                "Expected an 'archive_path' input variable but none is set!"
            )
        destination_path = self.env.get(
            "destination_path",
            os.path.join(self.env["RECIPE_CACHE_DIR"], self.env["NAME"]),
        )

        # Create the directory if needed.
        if not os.path.exists(destination_path):
            try:
                os.makedirs(destination_path)
            except OSError as err:
                raise ProcessorError(f"Can't create {destination_path}: {err.strerror}")
        elif self.env.get("purge_destination"):
            for entry in os.listdir(destination_path):
                path = os.path.join(destination_path, entry)
                try:
                    if os.path.isdir(path) and not os.path.islink(path):
                        shutil.rmtree(path)
                    else:
                        os.unlink(path)
                except OSError as err:
                    raise ProcessorError(f"Can't remove {path}: {err.strerror}")

        fmt = self.env.get("archive_format")
        if fmt is None:
            fmt = self.get_archive_format(archive_path)
            if not fmt:
                raise ProcessorError(
                    "Can't guess archive format for filename "
                    f"{os.path.basename(archive_path)}"
                )
            self.output(
                f"Guessed archive format '{fmt}' from filename "
                f"{os.path.basename(archive_path)}"
            )
        elif fmt not in list(EXTNS.keys()):
            msg = ", ".join(list(EXTNS.keys()))
            raise ProcessorError(
                f"'{fmt}' is not valid for the 'archive_format' variable. "
                f"Must be one of {msg}."
            )

        self._extract(fmt, archive_path, destination_path)
        self.output(f"Unarchived {archive_path} to {destination_path}")

        # Clear archive_format in case there are subsequent Unarchiver processes
        if self.env.get("archive_format"):
            del self.env["archive_format"]


if __name__ == "__main__":
    PROCESSOR = Unarchiver()
    PROCESSOR.execute_shell()
