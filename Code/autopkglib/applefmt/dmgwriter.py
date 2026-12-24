#!/usr/local/autopkg/python
"""Make disk images, where there is no hdiutil.

Other programs do the work, and TOOLS says which ones can make what.
They do not report everything that goes wrong, and each has its limits.
So what they cannot do is refused first, and the finished image is unpacked again and compared.
"""

import filecmp
import os
import shutil
import stat
import subprocess
import tarfile
import tempfile
import unicodedata
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import NamedTuple

from autopkglib.applefmt.appledouble import (
    SIGNATURE_PREFIX,
    AppleDouble,
    AppleDoubleError,
    read_appledouble,
)
from autopkglib.applefmt.dmg import (
    DiskImageError,
    _without_wildcards,
    remove_image,
    unpack_image,
)

__all__ = ["TOOLS", "create_image"]

_BLOCK = 4096
_MEGABYTE = 1024**2
# macOS shows files of this user and group as belonging to whoever looks at them.
_NOBODY = 99
# These are about the Mac that a file was on before.
# "._" files also store the first one differently, so a copy of it would not be valid.
_LOCAL_ATTRIBUTES = ("com.apple.quarantine", "com.apple.macl", "com.apple.provenance")


@dataclass
class _Job:
    """What to make, and what is known about its source."""

    source: str
    # A folder for temporary files, next to where the image goes.
    work: str
    image_format: str
    zlib_level: int
    size: int = 0
    # Everything that goes on the volume: its path there, and where it is now.
    items: dict[str, str] = field(default_factory=dict)
    # Attributes from "._" files, by the path on the volume of what they belong to.
    attributes: dict[str, AppleDouble] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    @property
    def is_folder(self) -> bool:
        """Whether the source is the volume, and not the only thing on it."""
        return os.path.isdir(self.source) and not self.source.endswith(".app")

    @property
    def volume_name(self) -> str:
        return os.path.basename(self.source).removesuffix(".app")

    @property
    def mode(self) -> str:
        mode = os.stat(self.source).st_mode if self.is_folder else 0o755
        return f"{stat.S_IMODE(mode):o}"

    @property
    def volume(self) -> str:
        return os.path.join(self.work, "volume.raw")

    @property
    def image(self) -> str:
        return os.path.join(self.work, "image.dmg")

    def run(self, *command: str) -> None:
        _run(*command, temporary=self.work)


def _make_with_apfs_tool(job: _Job) -> None:
    tool = _find_tool("apfs-tool")
    options = (
        "-n",
        job.volume_name,
        "-i",
        "-m",
        job.mode,
        "-O",
        f"{_NOBODY}:{_NOBODY}",
    )
    job.run(tool, job.volume, "create", str(job.size), *options)
    archive = _write_tar(job)
    job.run(tool, job.volume, "untar", archive, "/")
    os.remove(archive)
    # Unpacking does not notice a volume that macOS would refuse to mount.
    job.run(tool, job.volume, "verify")
    compression = {"ULFO": "lzfse", "UDZO": "zlib"}[job.image_format]
    job.run(tool, job.volume, "dmg", job.image, "-c", compression)


def _make_hfs_with_fstool(job: _Job) -> None:
    tool = _find_tool("fstool")
    archive = _write_tar(job)
    # Only "create" can name the volume, but it loses permissions and attributes.
    options = ("-t", "hfs+", "--size", str(job.size))
    job.run(tool, "repack", *options, archive, job.volume)
    os.remove(archive)
    job.run(tool, "check", job.volume)
    options = ["--dmg-format", job.image_format]
    if job.image_format == "UDZO":
        options += ["--dmg-level", str(job.zlib_level)]
    job.run(tool, "convert", *options, job.volume, job.image)


def _make_with_libdmg(job: _Job) -> None:
    mkfs, hfsplus, dmg = map(_find_tool, ("mkfs.hfsplus", "hfsplus", "dmg"))
    unusable = [name for name in (job.volume_name, *job.items) if not name.isascii()]
    if unusable:
        raise DiskImageError(
            "libdmg-hfsplus cannot use names with characters that are not ASCII, but "
            "apfs-tool can, with the filesystem APFS: " + _shown(unusable)
        )
    _leave_out_attributes(job)
    root = _copy(job)
    with open(job.volume, "wb") as f:
        f.truncate(job.size)
    options = ("-b", str(_BLOCK), "-M", job.mode, "-v", job.volume_name)
    job.run(mkfs, *options, job.volume)
    options = ("--symlinks", "clone_link", "--special-modes", "no")
    job.run(hfsplus, *options, job.volume, "addall", root)
    options = ("--compression", "zlib", "--level", str(job.zlib_level))
    job.run(dmg, *options, "build", job.volume, job.image)


class _Tool(NamedTuple):
    # The first one is the default.
    formats: tuple[str, ...]
    make: Callable[[_Job], None]


# The tools for each filesystem. The first one is the default, and works best so far.
TOOLS = {
    "APFS": {
        "apfs-tool": _Tool(("ULFO", "UDZO"), _make_with_apfs_tool),
    },
    "HFS+": {
        "libdmg-hfsplus": _Tool(("UDZO",), _make_with_libdmg),
        # It can make ULFO as well, but 7-Zip cannot always read what it makes.
        # Its APFS volumes lose the permissions, so it is not offered for those.
        "fstool": _Tool(("UDZO", "UDBZ", "ULMO", "UDRO"), _make_hfs_with_fstool),
    },
}


def create_image(
    source: str,
    path: str,
    filesystem: str = "APFS",
    image_format: str | None = None,
    tool: str | None = None,
    zlib_level: int = 5,
    megabytes: int | None = None,
) -> list[str]:
    """Make a disk image from a folder.

    As with hdiutil, an app or a single file becomes the only thing on the volume.
    Returns notes about what is not as it would be on macOS.
    """
    chosen = _choose_tool(filesystem, image_format, tool)
    source, path = os.path.abspath(source), os.path.abspath(path)
    if not os.path.exists(source):
        raise DiskImageError(f"There is nothing at {source}")
    try:
        job = _Job(source, "", image_format or chosen.formats[0], zlib_level)
        # The folder for temporary files can be in source, so it comes after this.
        _find_items(job, colons=filesystem == "APFS")
        job.work = work = tempfile.mkdtemp(prefix=".dmg-", dir=os.path.dirname(path))
        try:
            job.size = megabytes * _MEGABYTE if megabytes else _volume_size(job)
            chosen.make(job)
            os.remove(job.volume)
            unpacked = tempfile.mkdtemp(dir=work)
            # apfs-tool would not notice its own mistakes.
            made = unpack_image(job.image, unpacked, use_apfs_tool=False)
            # Only HFS+ volumes are unpacked into a folder with their name.
            if filesystem == "HFS+":
                _check_volume_name(job, os.path.basename(made.path))
            _compare(job, made.path, filesystem)
            os.replace(job.image, path)
        finally:
            remove_image(work)
    except OSError as err:
        raise DiskImageError(f"Cannot make the disk image: {err}") from err
    return job.notes


def _choose_tool(filesystem: str, image_format: str | None, tool: str | None) -> _Tool:
    tools = TOOLS.get(filesystem)
    if tools is None:
        raise DiskImageError(
            f"On this platform the filesystem can only be {' or '.join(TOOLS)}, "
            f"not {filesystem}"
        )
    tool = tool or next(iter(tools))
    if tool not in tools:
        raise DiskImageError(
            f"The tool for {filesystem} can only be {' or '.join(tools)}, not {tool}"
        )
    formats = tools[tool].formats
    if image_format and image_format not in formats:
        raise DiskImageError(
            f"{tool} can only make {filesystem} images in the format "
            f"{' or '.join(formats)}, not {image_format}"
        )
    return tools[tool]


def _find_tool(name: str) -> str:
    # mkfs is often in a folder that only root has in its PATH.
    places = [os.environ.get("PATH", os.defpath), "/usr/sbin", "/sbin"]
    tool = shutil.which(name, path=os.pathsep.join(places))
    if tool is None:
        raise DiskImageError(
            f"Making a disk image needs {name} on this platform, but it was not found. "
            "See 'Running on Linux' in the README"
        )
    return tool


def _run(*command: str, temporary: str | None = None) -> None:
    environment = {**os.environ, "LC_ALL": "C"}
    if temporary:
        # The usual folder for temporary files is often in memory.
        environment["TMPDIR"] = temporary
    done = subprocess.run(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        env=environment,
    )
    if done.returncode:
        reason = " ".join(done.stderr.decode(errors="replace").split())[-300:]
        raise DiskImageError(
            f"{os.path.basename(command[0])} failed with exit code {done.returncode}: "
            f"{reason or 'no reason given'}"
        )


def _shown(names: list[str]) -> str:
    more = f" and {len(names) - 20} more" if len(names) > 20 else ""
    return ", ".join(ascii(name) for name in names[:20]) + more


def _walk(source: str) -> Iterator[tuple[str, list[str]]]:
    """Yield each folder and the names in it, from the top down."""

    def fail(error: OSError) -> None:
        raise error

    for directory, folders, files in os.walk(source, onerror=fail):
        yield directory, sorted((*folders, *files))


def _find_items(job: _Job, colons: bool) -> None:
    """List what goes on the volume, and refuse what no tool can put there.

    colons says whether names can have them. On HFS+, 7-Zip does not show them.
    """
    unusable = []
    # The volume is named after this, and that name never has a colon.
    source_name = os.path.basename(job.source)
    if not _is_usable(source_name, colons=False):
        unusable.append(source_name)
    top = os.path.dirname(job.source)
    folders: Iterator[tuple[str, list[str]]] = iter(())
    if os.path.isdir(job.source):
        folders = _walk(job.source)
    if job.is_folder:
        top = job.source
    else:
        # The other things next to it are not looked at.
        folders = iter([(top, [source_name]), *folders])

    for directory, names in folders:
        seen: dict[str, str] = {}
        for name in names:
            path = os.path.join(directory, name)
            shown = os.path.relpath(path, top)
            if not _is_usable(name, colons):
                if shown not in unusable:
                    unusable.append(shown)
                continue
            # These filesystems see such names as the same one.
            same = unicodedata.normalize("NFD", name).casefold()
            if same in seen:
                raise DiskImageError(
                    f"{shown!r} and {seen[same]!r} differ only in case or in how "
                    "accents are stored, so they cannot be in the same folder on a "
                    "disk image"
                )
            seen[same] = name
            mode = os.lstat(path).st_mode
            if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode) or stat.S_ISLNK(mode)):
                raise DiskImageError(f"{shown!r} is not a file, folder or link")
            owner = name.removeprefix("._")
            is_double = owner != name and owner in names and not owner.startswith("._")
            if is_double and stat.S_ISREG(mode):
                owner = os.path.relpath(os.path.join(directory, owner), top)
                double = _read_attributes(path, shown)
                for local in _LOCAL_ATTRIBUTES:
                    double.attributes.pop(local, None)
                if double != AppleDouble():
                    job.attributes[owner] = double
            else:
                job.items[shown] = path
    if unusable:
        raise DiskImageError(
            f"These names cannot be used on this disk image, since they have "
            f"{'' if colons else 'a colon or '}a line break, or are not valid UTF-8: "
            + _shown(unusable)
        )


def _is_usable(name: str, colons: bool) -> bool:
    try:
        name.encode()
    except UnicodeEncodeError:
        return False
    return "\n" not in name and (colons or ":" not in name)


def _read_attributes(path: str, shown: str) -> AppleDouble:
    try:
        with open(path, "rb") as f:
            return read_appledouble(f.read())
    except AppleDoubleError as err:
        raise DiskImageError(f"Cannot read {shown!r}: {err}") from err


def _leave_out_attributes(job: _Job) -> None:
    """Leave out attributes, but refuse those that something would be missing without."""
    for name, double in job.attributes.items():
        is_signature = any(
            key.startswith(SIGNATURE_PREFIX) for key in double.attributes
        )
        if is_signature or double.resource_fork:
            raise DiskImageError(
                f"{name!r} has a {'signature' if is_signature else 'resource fork'} "
                "in its extended attributes, which this tool cannot put on a disk image. "
                "apfs-tool can, with the filesystem APFS"
            )
    if job.attributes:
        job.notes.append(f"Left out extended attributes in {len(job.attributes)} files")
        job.attributes = {}


def _write_tar(job: _Job) -> str:
    """Write everything to a tar, with extended attributes, and return its path."""
    archive = os.path.join(job.work, "contents.tar")
    options = {"format": tarfile.PAX_FORMAT, "encoding": "utf-8"}
    with tarfile.open(archive, "w", **options) as tar:
        for name, path in job.items.items():
            info = os.lstat(path)
            entry = tarfile.TarInfo(name)
            entry.mode = stat.S_IMODE(info.st_mode)
            entry.mtime = info.st_mtime
            entry.uid = entry.gid = _NOBODY
            if stat.S_ISLNK(info.st_mode):
                entry.type, entry.linkname = tarfile.SYMTYPE, os.readlink(path)
                tar.addfile(entry)
                continue
            if name in job.attributes:
                entry.pax_headers = _pax_headers(job.attributes[name])
            if stat.S_ISDIR(info.st_mode):
                entry.type = tarfile.DIRTYPE
                tar.addfile(entry)
                continue
            entry.size = info.st_size
            with open(path, "rb") as f:
                tar.addfile(entry, f)
    return archive


def _pax_headers(double: AppleDouble) -> dict[str, str]:
    values = dict(double.attributes)
    if double.finder_info:
        values["com.apple.FinderInfo"] = double.finder_info
    if double.resource_fork:
        values["com.apple.ResourceFork"] = double.resource_fork
    # tarfile turns these back into the same bytes.
    return {
        f"SCHILY.xattr.{name}": value.decode("utf-8", "surrogateescape")
        for name, value in values.items()
    }


def _copy(job: _Job) -> str:
    """Copy everything to a folder, with links where possible, and return its path."""
    root = os.path.join(job.work, "root")
    os.mkdir(root)
    folders = []
    for name, path in job.items.items():
        copy = os.path.join(root, name)
        if os.path.isdir(path) and not os.path.islink(path):
            os.mkdir(copy)
            folders.append((path, copy))
            continue
        try:
            os.link(path, copy, follow_symlinks=False)
        except (OSError, NotImplementedError):
            shutil.copy2(path, copy, follow_symlinks=False)
    # Last and deepest first, because some of them may be read-only.
    for path, copy in reversed(folders):
        shutil.copystat(path, copy)
    if job.is_folder:
        shutil.copystat(job.source, root)
    return root


def _volume_size(job: _Job) -> int:
    """Return a size that everything fits in. Empty space compresses to nothing."""

    def blocks(size: int) -> int:
        return -(-size // _BLOCK) * _BLOCK

    size = 0
    for path in job.items.values():
        info = os.lstat(path)
        if not stat.S_ISDIR(info.st_mode):
            size += blocks(info.st_size)
    for double in job.attributes.values():
        size += sum(blocks(len(value)) for value in double.attributes.values())
        size += blocks(len(double.resource_fork))
    # The catalog has a few records for each file, and its size goes up in steps.
    size += len(job.items) * 4096 + size // 20 + 8 * _MEGABYTE
    return -(-size // _MEGABYTE) * _MEGABYTE


def _check_volume_name(job: _Job, name: str) -> None:
    # Unpacking takes wildcards out of the name.
    if _composed(name) != _composed(_without_wildcards(job.volume_name)):
        job.notes.append(
            f"The volume is named {name!r} and not {job.volume_name!r}, "
            "because the tool that made it cannot name it"
        )


def _composed(name: str) -> str:
    """Return a name in one form. HFS+ stores accents separately from their letters."""
    return unicodedata.normalize("NFC", name)


def _compare(job: _Job, made: str, filesystem: str) -> None:
    """Check that the image has what it should."""
    expected = {_composed(name): path for name, path in job.items.items()}
    found: dict[str, str] = {}
    for directory, names in _walk(made):
        for name in names:
            path = os.path.join(directory, name)
            found[_composed(os.path.relpath(path, made))] = path
    doubles = {}
    for name in set(found) - set(expected):
        folder, base = os.path.split(name)
        owner = os.path.join(folder, base.removeprefix("._"))
        if base.startswith("._") and owner in expected:
            doubles[owner] = found.pop(name)

    different = set(expected) ^ set(found)
    for name in set(expected) & set(found):
        if not _is_same(expected[name], found[name]):
            different.add(name)
    for name in {_composed(name) for name in job.attributes} | set(doubles):
        wanted = got = AppleDouble()
        if not os.path.islink(expected[name]):
            wanted = job.attributes.get(name, wanted)
        if name in doubles:
            got = _read_attributes(doubles[name], name)
        elif filesystem == "APFS" and os.path.isdir(expected[name]):
            # 7-Zip does not show the attributes of folders on APFS volumes.
            continue
        if _checked(wanted, filesystem) != _checked(got, filesystem):
            different.add(name)
    if different:
        raise DiskImageError(
            "The finished disk image is not the same as its source at "
            f"{min(different)!r}"
        )


def _checked(double: AppleDouble, filesystem: str) -> tuple:
    """Return the attributes that can be compared, since unpacking drops others."""
    signature = {
        name: value
        for name, value in double.attributes.items()
        if name.startswith(SIGNATURE_PREFIX) and value
    }
    # 7-Zip does not show Finder information on HFS+ volumes.
    finder_info = double.finder_info if filesystem == "APFS" else b""
    return signature, double.resource_fork, finder_info


def _is_same(path: str, copy: str) -> bool:
    info, copied = os.lstat(path), os.lstat(copy)
    if stat.S_IFMT(info.st_mode) != stat.S_IFMT(copied.st_mode):
        return False
    if stat.S_ISLNK(info.st_mode):
        return os.readlink(path) == os.readlink(copy)
    # Unpacking makes everything readable, and drops the special bits.
    readable = 0o500 if stat.S_ISDIR(info.st_mode) else 0o400
    if info.st_mode & 0o777 | readable != copied.st_mode & 0o777:
        return False
    return stat.S_ISDIR(info.st_mode) or filecmp.cmp(path, copy, shallow=False)
