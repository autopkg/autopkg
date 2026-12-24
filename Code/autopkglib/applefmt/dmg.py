#!/usr/local/autopkg/python
"""Unpack disk images with 7-Zip, where there is no hdiutil to mount them.

7-Zip differs from macOS in a few ways, and does not always report an error.
So its listing is read first, links are made here, and the result is checked.
If hfstar or apfs-tool is installed, it reads HFS+ or APFS volumes, and 7-Zip only what is around them.
"""

import hashlib
import os
import re
import shutil
import stat
import struct
import subprocess
import tempfile
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass

from autopkglib import log_err
from autopkglib.applefmt.apfs import ApfsError, find_apfs_tool, list_apfs, unpack_apfs
from autopkglib.applefmt.appledouble import SIGNATURE_PREFIX, AppleDouble
from autopkglib.applefmt.hfs import HfsError, copy_output, find_hfstar, unpack_hfs

__all__ = [
    "DiskImageError",
    "UnpackedImage",
    "Volume",
    "keep_images",
    "release_image",
    "remove_image",
    "take_image",
    "unpack_image",
    "unpacked_image",
]

_MIN_VERSION = (25, 1)
_MAX_SIZE = 64 * 1024**3
_MAX_LINK_LENGTH = 1024
# How much of the streams is read into memory at once, and the most a file can have.
_MAX_STREAMS_SIZE = 256 * 1024**2
_FILESYSTEMS = ("HFS", "APFS", "FAT")
_SHORT = "Unexpected end of archive"
# Where ISO 9660 discs begin, and what is at the start of a Rock Ridge directory.
_ISO_START = 16 * 2048
# An Apple partition map has one entry per block.
_BLOCK = 512
_MAX_PARTITIONS = 63
_ROCK_RIDGE = b"SP\x07\x01\xbe\xef"
_FINDER_INFO = "com.apple.FinderInfo"
_FORKS = ("rsrc", "com.apple.ResourceFork")
# HFS+ keeps the contents of files with hard links in these folders.
_PRIVATE_FOLDERS = ("[HFS+ Private Data]", ".HFS+ Private Directory Data")
_JOURNAL = (".journal", ".journal_info_block")
_PLAIN_NAME = re.compile(r"[^\s\"\x00-\x1f]([^\"\x00-\x1f]*[^\s\"\x00-\x1f])?")


class DiskImageError(Exception):
    """Raised for a disk image that cannot be unpacked."""


@dataclass
class Volume:
    """An unpacked volume."""

    path: str
    # What is at the top of it, in the order that macOS lists it.
    names: list[str]


@dataclass
class _Entry:
    path: str
    size: int
    mode: int
    is_stream: bool
    # Only ISO 9660 has it in the listing.
    target: str = ""

    @property
    def is_link(self) -> bool:
        return stat.S_ISLNK(self.mode)

    @property
    def is_folder(self) -> bool:
        return stat.S_ISDIR(self.mode)


@dataclass
class _Image:
    tool: str
    path: str
    # Options for 7-Zip that say what kind of image it is.
    options: tuple[str, ...] = ()
    # Whether the volume goes on after its partition, which 7-Zip calls an error.
    is_split: bool = False

    def command(self, action: str, *options: str) -> list[str]:
        # -spd turns off wildcards, so that names are only ever names.
        fixed = ("-y", "-spd", "-sccUTF-8", "-scsUTF-8")
        return [self.tool, action, *fixed, *self.options, *options, "--", self.path]

    def run(self, action: str, *options: str) -> bytes:
        return _run(self.command(action, *options), self.is_split)


def unpack_image(path: str, destination: str, use_apfs_tool: bool = True) -> Volume:
    """Unpack a disk image into destination, which has to be an empty folder.

    Returns the folder with what the image's volume shows on macOS.
    Signatures in extended attributes, Finder information and resource forks are kept in "._" files.
    Without use_apfs_tool, 7-Zip reads APFS, which is a real check of what apfs-tool wrote.
    """
    if not os.path.isfile(path):
        raise DiskImageError(f"There is no disk image at {path}")
    image = _Image(_find_tool(), os.path.abspath(path))
    apfs_tool = find_apfs_tool() if use_apfs_tool else None
    try:
        return _unpack(image, os.path.abspath(destination), False, apfs_tool)
    except (ApfsError, HfsError, OSError) as err:
        raise DiskImageError(f"Cannot unpack the disk image: {err}") from err


def remove_image(destination: str) -> None:
    """Delete a folder that unpack_image filled, read-only folders included."""
    for directory, folders, _ in os.walk(destination):
        for folder in folders:
            path = os.path.join(directory, folder)
            if not os.path.islink(path):
                os.chmod(path, 0o700)
    shutil.rmtree(destination)


@dataclass
class UnpackedImage:
    """An image that take_image unpacked, until release_image gets it back."""

    volume: Volume
    # The temporary folder that all of it is in.
    folder: str
    # What the image and the unpacked files looked like, if it can be used again.
    source: tuple | None = None
    files: tuple[str, int] | None = None


@dataclass
class _Keeper:
    folder: str
    image: UnpackedImage | None = None

    def drop(self) -> None:
        image, self.image = self.image, None
        # A step of a recipe can have deleted it.
        if image and os.path.isdir(image.folder):
            remove_image(image.folder)


_keeper: _Keeper | None = None


@contextmanager
def keep_images(folder: str) -> Iterator[None]:
    """Keep the last unpacked image inside folder, for whoever needs it next.

    The steps of a recipe often use the same image, and unpacking takes long.
    """
    global _keeper
    previous, _keeper = _keeper, _Keeper(folder)
    try:
        yield
    finally:
        keeper, _keeper = _keeper, previous
        try:
            keeper.drop()
        except OSError as err:
            log_err(f"WARNING: An unpacked image in {folder} was not deleted: {err}")


def take_image(path: str, folder: str | None = None) -> UnpackedImage:
    """Unpack a disk image inside folder, or use the one that was kept."""
    source = None
    if _keeper:
        folder = _keeper.folder
        source = _identity(path)
        kept = _keeper.image
        # A mounted image is read-only, so nobody may find what another step changed.
        if kept and kept.source == source and kept.files == _fingerprint(kept.folder):
            _keeper.image = None
            return kept
        _keeper.drop()
    # The temporary folder can be in memory, and too small for a large image.
    if not folder or not os.path.isdir(folder):
        folder = None
    destination = tempfile.mkdtemp(prefix=".dmg-", dir=folder)
    try:
        image = UnpackedImage(unpack_image(path, destination), destination)
        if source:
            image.source, image.files = source, _fingerprint(destination)
    except BaseException:
        remove_image(destination)
        raise
    return image


def release_image(image: UnpackedImage) -> None:
    """Delete an image from take_image, or keep it for the next one who needs it."""
    if _keeper and image.source and _has_room(image):
        _keeper.drop()
        _keeper.image = image
    else:
        remove_image(image.folder)


@contextmanager
def unpacked_image(path: str, folder: str | None = None) -> Iterator[Volume]:
    """Unpack a disk image inside folder, for as long as it is needed."""
    image = take_image(path, folder)
    try:
        yield image.volume
    finally:
        release_image(image)


def _identity(path: str) -> tuple | None:
    try:
        info = os.stat(path)
    except OSError:
        return None
    times = (info.st_mtime_ns, info.st_ctime_ns)
    return (os.path.realpath(path), info.st_dev, info.st_ino, info.st_size, *times)


def _fingerprint(folder: str) -> tuple[str, int]:
    """Return a value that changes with any file in folder, and their total size."""
    digest = hashlib.sha256()
    total = 0

    def add(path: str) -> None:
        nonlocal total
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return
        total += info.st_size
        # Nobody can set the time of the last change (ctime) to what it was.
        times = (info.st_mtime_ns, info.st_ctime_ns)
        values = (path, info.st_mode, info.st_ino, info.st_nlink, info.st_size, *times)
        digest.update(repr(values).encode())

    add(folder)
    for directory, folders, files in os.walk(folder):
        folders.sort()
        for name in sorted(folders + files):
            add(os.path.join(directory, name))
    return digest.hexdigest(), total


def _has_room(image: UnpackedImage) -> bool:
    """Return whether the next steps have space for copies while image is kept."""
    try:
        return shutil.disk_usage(image.folder).free >= 2 * image.files[1]
    except OSError:
        return False


def _find_tool() -> str:
    needed = "Disk images need 7-Zip {}.{:02} or later on this platform".format(
        *_MIN_VERSION
    )
    problem = "it was not found"
    for name in ("7zz", "7z"):
        tool = shutil.which(name)
        if tool is None:
            continue
        match = re.search(rb"^7-Zip\D*? (\d+)\.(\d+)", _run([tool]), re.MULTILINE)
        if match and tuple(map(int, match.groups())) >= _MIN_VERSION:
            return tool
        version = b".".join(match.groups()).decode() if match else "of unknown version"
        problem = f"{tool} is {version}"
    raise DiskImageError(
        f"{needed}, but {problem}. See 'Running on Linux' in the README"
    )


def _run(command: Sequence[str], is_split: bool = False) -> bytes:
    try:
        done = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env={**os.environ, "LC_ALL": "C.UTF-8"},
        )
    except OSError as err:
        raise DiskImageError(f"Cannot run {command[0]}: {err}") from err
    if done.returncode:
        errors = done.stderr.decode(errors="replace").strip().split("\n")
        if is_split and done.returncode == 2:
            # 7-Zip only reports the error like this if nothing else is wrong.
            listed = command[1] == "l" and errors == [""]
            if listed or errors[1:] == ["ERRORS:", _SHORT]:
                return done.stdout
        # Without a reason it opened a volume that it cannot read as something else.
        if errors == [""] or any("Cannot open the file as" in line for line in errors):
            raise DiskImageError(
                "7-Zip cannot read the disk image. It may be encrypted or damaged, "
                "have cloned files on an APFS volume, which need apfs-tool, or have "
                "no volume with HFS+, APFS, FAT or ISO 9660"
            )
        reason = " ".join(line.strip() for line in errors if line.strip())[:300]
        raise DiskImageError(f"7-Zip failed with exit code {done.returncode}: {reason}")
    return done.stdout


def _list(image: _Image) -> tuple[list[str], list[_Entry]]:
    """Return the types from the image to the innermost volume, and what is in that."""
    types, _, listing = _read_listing(image)
    return types, _entries(listing)


def _read_listing(image: _Image) -> tuple[list[str], list[str], str]:
    """Return the types, the part that each type but the last has, and the listing."""
    try:
        listed = image.run("l", "-slt", "-sns")
    except DiskImageError:
        if not _is_split(image):
            raise
        image.is_split = True
        listed = image.run("l", "-slt", "-sns")
    text = listed.decode(errors="surrogateescape")
    header, found, listing = text.partition("\n----------\n")
    types = re.findall(r"^Type = (.*)$", header, re.MULTILINE)
    if not found or not types:
        raise DiskImageError("7-Zip did not list the disk image's contents")
    parts = re.findall(r"^----\nPath = (.*)$", header, re.MULTILINE)
    return types, parts, listing


def _entries(listing: str) -> list[_Entry]:
    entries = []
    for block in re.split(r"\n\n+", listing.strip("\n")):
        if re.fullmatch(r"(Warnings|Errors): \d+", block):
            continue
        lines = block.split("\n")
        # A line break in a name would make the listing ambiguous.
        if not all(re.match(r"[A-Za-z][A-Za-z -]* =( |\Z)", line) for line in lines):
            raise DiskImageError(
                f"7-Zip's listing has an unknown entry: {block[:200]!r}"
            )
        fields = dict(line.split(" =", 1) for line in lines)
        if len(fields) != len(lines):
            raise DiskImageError(f"7-Zip's listing is ambiguous: {block[:200]!r}")
        entries.append(_entry({k: v.removeprefix(" ") for k, v in fields.items()}))
    return entries


def _is_split(image: _Image) -> bool:
    """Return whether an HFS+ volume goes on into the free space after its partition.

    macOS mounts these, since the image has all of the volume.
    """
    if image.options:
        return False
    listed = _Image(image.tool, image.path, is_split=True).run("l", "-slt", "-sns")
    header, _, listing = listed.decode(errors="replace").partition("\n----------\n")
    match = re.search(
        r"^----\nPath = (.+)\nSize = (\d+)\n(?:.+\n)*--\nPath = .+\nType = HFS\n"
        rf"ERRORS:\n{_SHORT}\nPhysical Size = (\d+)$",
        header,
        re.MULTILINE,
    )
    others = header.count("ERRORS:") != 1 or "WARNINGS:" in header
    if not match or others or not listing.rstrip().endswith("\n\nErrors: 1"):
        return False
    name, size, needed = match[1], int(match[2]), int(match[3])
    _, parts = _list(_Image(image.tool, image.path, ("-tdmg",)))
    for part, after in zip(parts, parts[1:]):
        if part.path == name and after.path.endswith(".free"):
            return size < needed <= size + after.size
    return False


def _entry(fields: dict[str, str]) -> _Entry:
    path = fields.get("Path", "")
    if any(part in ("", ".", "..") for part in path.split("/")):
        raise DiskImageError(f"The disk image has an invalid path: {path!r}")
    is_stream = fields.get("Alternate Stream") == "+"
    kind, letters = fields.get("Mode", "")[:1], fields.get("Mode", "")[1:]
    # APFS only has this in the mode.
    is_folder = fields.get("Folder", "+" if kind == "d" else "-") == "+"
    if is_stream or not kind:
        # FAT has no permissions, and this is what macOS shows.
        bits = 0o700
    elif kind == "0":
        # Some HFS+ images have no mode for the volume's own folder.
        bits = 0o755
    elif kind in "dl-" and len(letters) == 9 and (kind == "d") == is_folder:
        # An upper case S or T is a special bit without the x it covers.
        bits = sum(0o400 >> i for i in range(9) if letters[i] not in "-ST")
    else:
        raise DiskImageError(f"{path!r} in the disk image is not a file or a folder")
    if is_folder:
        bits |= stat.S_IFDIR
    else:
        bits |= stat.S_IFLNK if kind == "l" else stat.S_IFREG
    size = fields.get("Size") or "0"
    if not size.isdecimal():
        raise DiskImageError(f"{path!r} in the disk image has no valid size")
    return _Entry(path, int(size), bits, is_stream, fields.get("Symbolic Link", ""))


def _unpack(
    image: _Image, destination: str, is_inner: bool, apfs_tool: str | None
) -> Volume:
    if image.options:
        apfs_tool = None
    try:
        types, parts, listing = _read_listing(image)
    except DiskImageError:
        # 7-Zip reports errors for some discs that were made on a Mac.
        disc = None if is_inner or image.options else _find_disc_volume(image.path)
        if disc:
            return _unpack_disc(image, disc, destination)
        # 7-Zip does not recognize some volumes with cloned files.
        part = _hidden_apfs_part(image) if apfs_tool else None
        if not part:
            raise
        return _unpack_with_apfs_tool(
            apfs_tool, image, ["Dmg", "APFS"], [part], destination, False
        )
    kind = types[-1]
    if types == ["Iso"] and not image.options:
        disc = _find_disc_volume(image.path)
        if disc:
            return _unpack_disc(image, disc, destination)
    if kind == "Iso" and not image.options:
        option = "-tdmg" if types[0] == "Dmg" else _disc_option(image)
        image = _Image(image.tool, image.path, (option,))
        return _unpack(image, destination, is_inner, None)
    # A disc that also has ISO 9660 needs an option, and stays with 7-Zip.
    hfstar = find_hfstar() if kind == "HFS" and not image.options else None
    if hfstar:
        match = re.match(r"Path = ([^/\n]+)", listing)
        if not match or match[1] in (".", ".."):
            raise DiskImageError("The disk image's volume has no name")
        folder = os.path.join(destination, _without_wildcards(match[1]))
        os.mkdir(folder)
        with _inner_volume(image, types, parts, destination) as path:
            return Volume(folder, unpack_hfs(hfstar, path, folder, _limit(folder)))
    if apfs_tool and kind == "APFS":
        volume = _unpack_with_apfs_tool(
            apfs_tool, image, types, parts, destination, True
        )
        if volume:
            return volume
    if types[0] == "Dmg":
        # Unpacking a volume does not check the image's checksums.
        _Image(image.tool, image.path, ("-tdmg",)).run("t")
    entries = _entries(listing)
    total = sum(entry.size for entry in entries)
    if total > _limit(destination):
        raise DiskImageError(f"The disk image is too large to unpack, at {total} bytes")
    if kind not in _FILESYSTEMS and image.options != ("-tiso",):
        # The volume is in a partition map that 7-Zip does not look into by itself.
        # The names of partitions do not always say what is in them.
        with tempfile.TemporaryDirectory(dir=os.path.dirname(destination)) as folder:
            inner = []
            if not is_inner:
                _extract(image, folder)
                paths = [os.path.join(folder, entry.path) for entry in entries]
                inner = [path for path in paths if _is_volume(path)]
            if len(inner) != 1:
                names = ", ".join(entry.path for entry in entries[:5])
                raise DiskImageError(
                    f"The disk image does not have one volume that can be read. It is {kind} with {names}"
                )
            inner_image = _Image(image.tool, inner[0])
            return _unpack(inner_image, destination, True, apfs_tool)

    items = _shown(entries, kind)
    _extract(image, destination)
    for entry in entries:
        if kind == "HFS" and entry.path.count("/") == 1 and not entry.is_stream:
            if _is_private(entry.path):
                shutil.rmtree(os.path.join(destination, entry.path))
            elif _is_journal(entry.path):
                os.remove(os.path.join(destination, entry.path))
    _check(destination, items)
    _add_streams(image, destination, entries, items)
    _add_links(image, destination, kind, items)
    _set_modes(destination, items)
    if kind != "HFS":
        return Volume(destination, [path for path in items if "/" not in path])
    # 7-Zip puts everything on an HFS+ volume in a folder with the volume's name.
    names = [path.split("/")[1] for path in items if path.count("/") == 1]
    return Volume(_volume_folder(destination), names)


@contextmanager
def _inner_volume(
    image: _Image, types: list[str], parts: list[str], destination: str
) -> Iterator[str]:
    """Take the innermost volume out of an image, into a temporary file.

    parts has what 7-Zip opened in the image, in the partition map in that, and so on.
    """
    if len(parts) != len(types) - 1:
        raise DiskImageError("7-Zip's listing does not say where the volume is")
    path = image.path
    with tempfile.TemporaryDirectory(dir=os.path.dirname(destination)) as folder:
        for kind, part in zip(types, parts):
            outer = _Image(image.tool, path, (f"-t{kind}",))
            chosen = [part]
            if image.is_split:
                # The rest of the volume is in the part after it.
                listed = [entry.path for entry in _list(outer)[1]]
                chosen = listed[listed.index(part) :][:2]
            inner = os.path.join(folder, str(len(os.listdir(folder))))
            # 7-Zip checks the checksum of what it takes out of a disk image.
            command = outer.command("x", "-so", *(f"-i!{name}" for name in chosen))
            copy_output(command, inner, _limit(folder))
            path = inner
        yield path


def _limit(destination: str) -> int:
    return min(_MAX_SIZE, shutil.disk_usage(destination).free)


def _hidden_apfs_part(image: _Image) -> str | None:
    """Return the only partition with APFS in an image that 7-Zip cannot list."""
    try:
        types, entries = _list(_Image(image.tool, image.path, ("-tdmg",)))
    except DiskImageError:
        return None
    paths = [entry.path for entry in entries if entry.path.endswith(".apfs")]
    return paths[0] if types == ["Dmg"] and len(paths) == 1 else None


def _unpack_with_apfs_tool(
    tool: str,
    image: _Image,
    types: list[str],
    parts: list[str],
    destination: str,
    is_listed: bool,
) -> Volume | None:
    """Unpack an APFS volume. Returns None if it is one for 7-Zip."""
    with _inner_volume(image, types, parts, destination) as path:
        try:
            volume = list_apfs(tool, path)
        except ApfsError:
            if is_listed:
                return None
            raise
        unpack_apfs(tool, volume, destination, _limit(destination))
    return Volume(destination, volume.names)


def _volume_folder(destination: str) -> str:
    """Return the only folder in destination, without wildcards in its name."""
    tops = os.listdir(destination)
    if len(tops) != 1:
        raise DiskImageError("The disk image's volume has no name")
    folder = os.path.join(destination, tops[0])
    plain = os.path.join(destination, _without_wildcards(tops[0]))
    if plain != folder:
        os.rename(folder, plain)
    return plain


def _without_wildcards(name: str) -> str:
    """Processors look for files with glob(), and expect none in a volume's path."""
    return re.sub(r"[][*?]", "_", name)


def _is_volume(path: str) -> bool:
    """Whether a file has an HFS+, APFS or ISO 9660 volume, going by its first bytes."""
    if not os.path.isfile(path) or os.path.islink(path):
        return False
    with open(path, "rb") as f:
        start = f.read(1026)
        f.seek(_ISO_START + 1)
        is_disc = f.read(5) == b"CD001"
    return is_disc or start[1024:] in (b"H+", b"HX") or start[32:36] == b"NXSB"


def _disc_option(image: _Image) -> str:
    """Return the option for the volume that macOS shows of an ISO 9660 disc."""
    try:
        # Discs made on a Mac also have an HFS+ volume, which comes first.
        _list(_Image(image.tool, image.path, ("-thfs",)))
        return "-thfs"
    except DiskImageError:
        pass
    if not _is_plain_rock_ridge(image.path):
        # 7-Zip shows other names, permissions or links than macOS for these.
        raise DiskImageError(
            "ISO 9660 discs are only supported with Rock Ridge names and without "
            "Joliet names"
        )
    return "-tiso"


def _find_disc_volume(path: str) -> tuple[int, int] | None:
    """Return where the HFS+ volume of a disc that was made on a Mac starts, and its size.

    These discs often have the same files as ISO 9660 or UDF too, but macOS shows the HFS+ volume.
    Returns None if the file is not such a disc.
    """
    with open(path, "rb") as f:
        start = f.read(_BLOCK * (_MAX_PARTITIONS + 1))
        size = f.seek(0, os.SEEK_END)
    if start[:2] != b"ER":
        return None
    volumes = []
    # Every entry of the partition map has the number of entries.
    count = int.from_bytes(start[_BLOCK + 4 : _BLOCK + 8], "big")
    for number in range(1, min(count, _MAX_PARTITIONS) + 1):
        entry = start[number * _BLOCK : (number + 1) * _BLOCK]
        if entry[:2] != b"PM":
            return None
        first, blocks = struct.unpack_from(">2I", entry, 8)
        if entry[48:80].rstrip(b"\0") == b"Apple_HFS":
            volumes.append((first * _BLOCK, blocks * _BLOCK))
    if len(volumes) != 1 or sum(volumes[0]) > size:
        return None
    return volumes[0]


def _unpack_disc(image: _Image, disc: tuple[int, int], destination: str) -> Volume:
    offset, size = disc
    if size > _limit(destination):
        raise DiskImageError(f"The disk image is too large to unpack, at {size} bytes")
    with tempfile.TemporaryDirectory(dir=os.path.dirname(destination)) as folder:
        path = os.path.join(folder, "volume")
        with open(image.path, "rb") as disc_file, open(path, "wb") as volume_file:
            disc_file.seek(offset)
            while size:
                data = disc_file.read(min(size, 1024**2))
                if not data:
                    raise DiskImageError("The disk image ends too early")
                volume_file.write(data)
                size -= len(data)
        return _unpack(_Image(image.tool, path), destination, True, None)


def _is_plain_rock_ridge(path: str) -> bool:
    with open(path, "rb") as f:
        root = None
        for number in range(64):
            f.seek(_ISO_START + number * 2048)
            descriptor = f.read(2048)
            if len(descriptor) < 2048 or descriptor[1:6] != b"CD001":
                return False
            if descriptor[0] == 1 and root is None:
                root = int.from_bytes(descriptor[158:162], "little")
            elif descriptor[0] == 2:
                # A second set of names, such as Joliet's, which 7-Zip prefers.
                return False
            elif descriptor[0] == 255:
                break
        if root is None:
            return False
        f.seek(root * 2048)
        # The first entry is the folder itself, with a name of one byte.
        return f.read(2048)[34:40] == _ROCK_RIDGE


def _is_private(path: str) -> bool:
    parts = path.split("/")
    # The name of the second folder ends in a carriage return.
    return len(parts) > 1 and parts[1].rstrip("\r") in _PRIVATE_FOLDERS


def _is_journal(path: str) -> bool:
    return path.count("/") == 1 and path.split("/")[1] in _JOURNAL


def _shown(entries: list[_Entry], kind: str) -> dict[str, _Entry]:
    """Return the files, folders and links by path, without what macOS hides."""
    items = {}
    for entry in entries:
        if kind == "HFS" and _is_private(entry.path):
            if entry.path.count("/") > 1:
                # 7-Zip makes these empty, and nothing says which files they are.
                raise DiskImageError(
                    "The disk image has files with hard links on an HFS+ volume, "
                    "which need hfstar. See 'Running on Linux' in the README"
                )
        elif not entry.is_stream and not (kind == "HFS" and _is_journal(entry.path)):
            if entry.path in items:
                raise DiskImageError(f"The disk image has {entry.path!r} twice")
            items[entry.path] = entry
    return items


def _extract(image: _Image, destination: str) -> None:
    """Unpack everything but links and streams."""
    image.run("x", "-snl-", "-sns-", f"-o{destination}")


def _check(destination: str, items: dict[str, _Entry]) -> None:
    """Check that exactly what was listed is there."""
    wanted = {
        path: None if entry.is_folder else entry.size
        for path, entry in items.items()
        if not entry.is_link
    }
    found: dict[str, int | None] = {}
    for directory, folders, files in os.walk(destination):
        for name in folders + files:
            full = os.path.join(directory, name)
            info = os.lstat(full)
            if not stat.S_ISDIR(info.st_mode) and not stat.S_ISREG(info.st_mode):
                raise DiskImageError(f"7-Zip made something unexpected at {name!r}")
            path = os.path.relpath(full, destination)
            found[path] = None if stat.S_ISDIR(info.st_mode) else info.st_size
    if found != wanted:
        different = sorted(
            path
            for path in {*found, *wanted}
            if path not in found or path not in wanted or found[path] != wanted[path]
        )
        raise DiskImageError(
            f"7-Zip did not unpack the disk image as listed, starting with {different[0]!r}"
        )


def _contents(image: _Image, entries: Iterable[_Entry], option: str) -> list[bytes]:
    """Return the contents of small entries, which 7-Zip gives in listing order."""
    chosen = list(entries)
    if not chosen:
        return []
    # There can be too many names for a command line, so they go into a file.
    # 7-Zip trims those, so names such as "Icon\r" are options after all.
    listed = [entry.path for entry in chosen if _PLAIN_NAME.fullmatch(entry.path)]
    others = [entry.path for entry in chosen if not _PLAIN_NAME.fullmatch(entry.path)]
    with tempfile.NamedTemporaryFile("wb", suffix=".txt") as names:
        lines = "".join(f"{path}\n" for path in listed)
        names.write(lines.encode(errors="surrogateescape"))
        names.flush()
        options = [f"-i!{path}" for path in others]
        if listed:
            options.append(f"-i@{names.name}")
        data = image.run("x", "-so", option, *options)
    if len(data) != sum(entry.size for entry in chosen):
        raise DiskImageError("7-Zip did not give all of the disk image's links")
    found, at = [], 0
    for entry in chosen:
        found.append(data[at : at + entry.size])
        at += entry.size
    return found


def _add_links(
    image: _Image, destination: str, kind: str, items: dict[str, _Entry]
) -> None:
    """Make links with the targets they have in the image, wherever those lead."""
    links = [entry for entry in items.values() if entry.is_link]
    if links and kind not in ("HFS", "APFS", "Iso"):
        raise DiskImageError(f"Links on {kind} volumes are not supported")
    if any(link.size > _MAX_LINK_LENGTH for link in links):
        raise DiskImageError("The disk image has a link that is too long")
    if kind == "Iso":
        targets = [os.fsencode(link.target) for link in links]
    else:
        targets = _contents(image, links, "-sns-")
    for link, target in zip(links, targets):
        if kind == "APFS":
            target = target.removesuffix(b"\0")
        if not target or b"\0" in target:
            raise DiskImageError(f"{link.path!r} in the disk image is not a valid link")
        os.symlink(target, os.fsencode(os.path.join(destination, link.path)))


def _add_streams(
    image: _Image,
    destination: str,
    entries: list[_Entry],
    items: dict[str, _Entry],
) -> None:
    """Write what files have besides their contents to "._" files."""
    streams: dict[str, list[tuple[int, str, _Entry]]] = {}
    for index, entry in enumerate(entries):
        if not entry.is_stream:
            continue
        places = [i for i, letter in enumerate(entry.path) if letter == ":"]
        found = [i for i in places if entry.path[:i] in items]
        if not found:
            raise DiskImageError(f"{entry.path!r} in the disk image belongs to nothing")
        # The longest path is the file, since names of attributes have no colon.
        owner, name = entry.path[: found[-1]], entry.path[found[-1] + 1 :]
        kept = name.startswith(SIGNATURE_PREFIX) or name in (_FINDER_INFO, *_FORKS)
        if kept and entry.size and not items[owner].is_link:
            streams.setdefault(owner, []).append((index, owner, entry))
    group, size = [], 0
    for owner, found in streams.items():
        more = sum(entry.size for _, _, entry in found)
        if more > _MAX_STREAMS_SIZE:
            raise DiskImageError(f"{owner!r} has too large extended attributes")
        if size + more > _MAX_STREAMS_SIZE:
            _write_streams(image, destination, group)
            group, size = [], 0
        group += found
        size += more
    _write_streams(image, destination, group)


def _write_streams(
    image: _Image, destination: str, streams: list[tuple[int, str, _Entry]]
) -> None:
    """Write all of the streams that these files have. 7-Zip needs their own order."""
    streams = sorted(streams, key=lambda stream: stream[0])
    doubles: dict[str, AppleDouble] = {}
    contents = _contents(image, [entry for _, _, entry in streams], "-sns")
    for (_, owner, entry), data in zip(streams, contents):
        double = doubles.setdefault(owner, AppleDouble())
        name = entry.path[len(owner) + 1 :]
        if name in _FORKS:
            double.resource_fork = data
        else:
            double.add(name, data)
    for owner, double in doubles.items():
        if not double.matters_to_codesign:
            continue
        folder, name = os.path.split(os.path.join(destination, owner))
        path = os.path.join(folder, f"._{name}")
        if os.path.lexists(path):
            raise DiskImageError(f"The disk image already has a file at {path!r}")
        with open(path, "wb") as f:
            f.write(double.contents())


def _set_modes(destination: str, items: dict[str, _Entry]) -> None:
    """Set the permissions, deepest first, keeping everything readable."""
    for path in sorted(items, reverse=True):
        entry = items[path]
        if not entry.is_link:
            readable = 0o500 if entry.is_folder else 0o400
            os.chmod(os.path.join(destination, path), entry.mode & 0o777 | readable)
