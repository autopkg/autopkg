#!/usr/local/autopkg/python
"""Tests for autopkglib.applefmt.dmg."""

import base64
import os
import re
import shutil
import stat
import struct
import sys
import tempfile
import time
import unicodedata
import unittest
from unittest.mock import patch

from autopkglib.applefmt import dmg, hfs
from autopkglib.applefmt.apfs import ApfsError, find_apfs_tool
from autopkglib.applefmt.appledouble import read_appledouble
from autopkglib.applefmt.dmg import (
    DiskImageError,
    Volume,
    keep_images,
    remove_image,
    unpack_image,
    unpacked_image,
)
from autopkglib.applefmt.hfs import find_hfstar

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "dmg")
ODD_NAMES = (
    "*",
    "?x",
    "-dash",
    "@at",
    "!bang",
    " lead",
    "trail ",
    'q"uote',
    "back\\slash",
    "Icon\r",
    "a[1]",
)


def has_7zip() -> bool:
    try:
        dmg._find_tool()
    except DiskImageError:
        return False
    return True


class DmgTestCase(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.addCleanup(remove_image, self.folder)
        self.destination = os.path.join(self.folder, "unpacked")
        os.mkdir(self.destination)


@unittest.skipIf(sys.platform == "win32", "Disk images are not supported on Windows")
class TestKeepImages(DmgTestCase):
    """A recipe's next step can use what the last one unpacked."""

    def setUp(self):
        super().setUp()
        self.images = [os.path.join(self.folder, name) for name in ("a.dmg", "b.dmg")]
        for image in self.images:
            self.write(image, "image")
        self.cache = os.path.join(self.folder, "cache")
        os.mkdir(self.cache)
        self.unpacked = []
        for name, new in (("unpack_image", self.fake_unpack), ("_has_room", None)):
            patcher = patch.object(dmg, name, new or (lambda image: self.room))
            patcher.start()
            self.addCleanup(patcher.stop)
        self.room = True

    @staticmethod
    def write(path, text):
        with open(path, "w") as f:
            f.write(text)

    def fake_unpack(self, path, destination):
        self.unpacked.append(os.path.basename(path))
        os.mkdir(os.path.join(destination, "folder"))
        self.write(os.path.join(destination, "folder", "file"), "text")
        os.symlink("folder", os.path.join(destination, "link"))
        return Volume(destination, ["folder", "link"])

    def use(self, image=0):
        with unpacked_image(self.images[image], self.destination) as volume:
            with open(os.path.join(volume.path, "folder", "file")) as f:
                self.assertEqual(f.read(), "text")
            return volume.path

    def test_unpacked_once(self):
        with keep_images(self.cache):
            first = self.use()
            self.assertEqual(os.path.dirname(first), self.cache)
            self.assertEqual(self.use(), first)
            self.assertEqual(self.unpacked, ["a.dmg"])
        self.assertEqual(os.listdir(self.cache), [])

    def test_only_kept_when_asked(self):
        self.use()
        self.use()
        self.assertEqual(self.unpacked, ["a.dmg", "a.dmg"])
        self.assertEqual(os.listdir(self.destination), [])

    def test_only_the_last_one_is_kept(self):
        with keep_images(self.cache):
            self.use(0)
            self.use(1)
            self.assertEqual(len(os.listdir(self.cache)), 1)
            self.use(0)
        self.assertEqual(self.unpacked, ["a.dmg", "b.dmg", "a.dmg"])

    def test_two_at_once(self):
        with keep_images(self.cache):
            with unpacked_image(self.images[0]) as one:
                self.assertNotEqual(self.use(), one.path)
                self.assertTrue(os.path.isdir(one.path))
            self.assertEqual(len(os.listdir(self.cache)), 1)
        self.assertEqual(os.listdir(self.cache), [])

    def test_changed_image_is_unpacked_again(self):
        with keep_images(self.cache):
            self.use()
            self.write(self.images[0], "other")
            self.use()
        self.assertEqual(self.unpacked, ["a.dmg", "a.dmg"])

    def test_changed_files_are_not_used_again(self):
        """On a Mac a step cannot change what the next one finds on the image."""

        def rewrite(root):
            path = os.path.join(root, "folder", "file")
            before = os.stat(path)
            # Some filesystems have a clock with steps of a few milliseconds.
            time.sleep(0.02)
            self.write(path, "TEXT")
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))

        changes = {
            "rewrite": rewrite,
            "add": lambda root: self.write(os.path.join(root, "folder", "new"), ""),
            "mode": lambda root: os.chmod(os.path.join(root, "folder"), 0o500),
            "remove": lambda root: os.remove(os.path.join(root, "link")),
            "remove all": remove_image,
        }
        for name, change in changes.items():
            with self.subTest(name=name), keep_images(self.cache):
                self.unpacked = []
                change(self.use())
                self.use()
                self.assertEqual(self.unpacked, ["a.dmg", "a.dmg"])
            self.assertEqual(os.listdir(self.cache), [])

    def test_not_kept_when_space_is_short(self):
        self.room = False
        with keep_images(self.cache):
            self.use()
            self.assertEqual(os.listdir(self.cache), [])

    def test_removed_after_an_error(self):
        with self.assertRaises(ValueError), keep_images(self.cache):
            self.use()
            raise ValueError
        self.assertEqual(os.listdir(self.cache), [])
        self.use()
        self.assertEqual(self.unpacked, ["a.dmg", "a.dmg"])

    def test_failed_unpacking_leaves_nothing(self):
        def fail(path, destination):
            self.fake_unpack(path, destination)
            raise DiskImageError("no reason")

        with patch.object(dmg, "unpack_image", fail), keep_images(self.cache):
            with self.assertRaisesRegex(DiskImageError, "no reason"):
                self.use()
            self.assertEqual(os.listdir(self.cache), [])


@unittest.skipIf(sys.platform == "win32", "Disk images are not supported on Windows")
@unittest.skipUnless(has_7zip(), "Requires 7-Zip 25.01 or later")
class TestUnpackImage(DmgTestCase):
    """With 7-Zip alone."""

    hfstar: str | None = None
    apfs_tool: str | None = None

    def setUp(self):
        super().setUp()
        for name, tool in (
            ("find_hfstar", self.hfstar),
            ("find_apfs_tool", self.apfs_tool),
        ):
            patcher = patch.object(dmg, name, return_value=tool)
            patcher.start()
            self.addCleanup(patcher.stop)

    def unpack(self, name: str) -> str:
        image = os.path.join(FIXTURES, f"{name}.dmg")
        return unpack_image(image, self.destination).path

    def test_order_is_the_one_on_the_volume(self):
        with unpacked_image(os.path.join(FIXTURES, "hfs-zlib.dmg")) as volume:
            self.assertEqual(volume.names, ["Applications", "Folder", "Lib", "Odd"])
            self.assertEqual(sorted(os.listdir(volume.path)), volume.names)
        self.assertFalse(os.path.exists(volume.path))
        # APFS does not sort by name.
        with unpacked_image(
            os.path.join(FIXTURES, "apfs-lzfse.dmg"), self.folder
        ) as volume:
            self.assertEqual(volume.names, ["Folder", "Odd", "Applications", "Lib"])
            self.assertEqual(
                os.path.commonpath([volume.path, self.folder]), self.folder
            )

    def check_tree(self, name: str) -> None:
        root = self.unpack(name)

        def path(*parts: str) -> str:
            return os.path.join(root, *parts)

        def read(*parts: str) -> bytes:
            with open(path(*parts), "rb") as f:
                return f.read()

        # The file system's own files are not part of what macOS shows.
        self.assertEqual(
            set(os.listdir(root)) - {".fseventsd", ".Trashes", ".DS_Store"},
            {"Applications", "Folder", "Lib", "Odd"},
        )
        self.assertEqual(read("Folder", "a.txt"), b"hello\n")
        self.assertEqual(read("Folder", "nothing"), b"")
        # HFS+ stores decomposed names, which macOS shows as they are.
        form = "NFD" if name.startswith("hfs") else "NFC"
        self.assertEqual(
            read("Folder", unicodedata.normalize(form, "Ünï ファイル.txt")), b"x\n"
        )
        self.assertEqual(read("Folder", "compressed.txt"), b"hello\n" * 20000)
        self.assertEqual(os.listdir(path("Folder", "Empty")), [])
        for name, mode in (("run", 0o755), ("a.txt", 0o644), ("Empty", 0o755)):
            found = stat.S_IMODE(os.stat(path("Folder", name)).st_mode)
            self.assertEqual(found, mode, name)
        for link, target in (
            ("Folder/link", "a.txt"),
            ("Lib/folder-link", "../Folder"),
            ("Applications", "/Applications"),
            ("Folder/outside", "../../../../../etc/hosts"),
        ):
            self.assertEqual(os.readlink(path(link)), target)

        # Only what matters for signatures is kept from the attributes.
        double = read_appledouble(read("Folder", "._script"))
        self.assertEqual(
            double.attributes,
            {
                "com.apple.cs.CodeDirectory": bytes.fromhex("FADE0C0200FF"),
                "com.apple.cs.CodeSignature": bytes.fromhex("308000"),
            },
        )
        self.assertEqual(
            read_appledouble(read("Folder", "._fork")).resource_fork, b"RES"
        )
        for i, name in enumerate(ODD_NAMES, 1):
            with self.subTest(name):
                self.assertEqual(read("Odd", name), b"%d\n" % i)
                self.assertEqual(os.readlink(path("Odd", f"L{name}")), f"target {i}")
                self.assertEqual(
                    read_appledouble(read("Odd", f"._{name}")).attributes,
                    {"com.apple.cs.CodeDirectory": b"attribute %d" % i},
                )
        self.assertEqual(len(os.listdir(path("Odd"))), 3 * len(ODD_NAMES))

    def test_hfs_zlib(self):
        self.check_tree("hfs-zlib")

    def test_hfs_bzip2(self):
        self.check_tree("hfs-bzip2")

    def test_apfs_lzfse(self):
        self.check_tree("apfs-lzfse")

    def test_apfs_lzma(self):
        self.check_tree("apfs-lzma")

    def check_tree_in_parts(self, name):
        """JASP has 400 MB of attributes, as each of its 42,000 files is signed."""
        with (
            patch.object(dmg, "_MAX_STREAMS_SIZE", 20),
            patch.object(dmg, "_write_streams", wraps=dmg._write_streams) as write,
        ):
            self.check_tree(name)
        self.assertGreater(write.call_count, 2)

    def test_attributes_in_parts_on_hfs(self):
        self.check_tree_in_parts("hfs-zlib")

    def test_attributes_in_parts_on_apfs(self):
        self.check_tree_in_parts("apfs-lzfse")

    def test_too_large_attributes(self):
        with (
            patch.object(dmg, "_MAX_STREAMS_SIZE", 8),
            self.assertRaisesRegex(DiskImageError, "too large extended attributes"),
        ):
            self.unpack("hfs-zlib")

    def test_fat(self):
        root = self.unpack("fat")
        with open(os.path.join(root, "a.txt")) as f:
            self.assertEqual(f.read(), "x\n")

    def test_hard_links_on_hfs_are_refused(self):
        """7-Zip makes these files empty without an error."""
        with self.assertRaisesRegex(DiskImageError, "hard links"):
            self.unpack("hfs-hardlink")

    def test_hard_links_on_apfs(self):
        root = self.unpack("apfs-hardlink")
        for name in ("a", "b"):
            with open(os.path.join(root, name)) as f:
                self.assertEqual(f.read(), "one\n")

    def test_colon_in_a_name(self):
        """7-Zip changes it on HFS+, and does not say so."""
        self.assertIn("a:b", os.listdir(self.unpack("apfs-colon")))
        remove_image(self.destination)
        os.mkdir(self.destination)
        self.assertIn("a_b", os.listdir(self.unpack("hfs-colon")))

    def test_line_break_in_a_name_is_refused(self):
        with self.assertRaisesRegex(DiskImageError, "as listed"):
            self.unpack("apfs-newline")

    def test_cloned_files_are_refused(self):
        with self.assertRaisesRegex(
            DiskImageError, "cloned files .* which need apfs-tool"
        ):
            self.unpack("apfs-clones")

    def test_volume_that_goes_on_after_its_partition(self):
        root = self.unpack("hfs-split")
        self.assertEqual(sorted(os.listdir(root)), ["Tool.app", "link"])
        with open(os.path.join(root, "link", "file")) as f:
            self.assertEqual(f.read(), "hello\n")

    def check_disc(self, root: str) -> None:
        found = {}
        for directory, folders, files in os.walk(root):
            for name in folders + files:
                path = os.path.join(directory, name)
                info = os.lstat(path)
                link = os.readlink(path) if stat.S_ISLNK(info.st_mode) else ""
                found[os.path.relpath(path, root)] = link or stat.filemode(info.st_mode)
        self.assertEqual(
            found,
            {
                "Read Me é.txt": "-rw-r-----",
                "Tool.app": "drwxr-xr-x",
                "Tool.app/Contents": "drwxr-xr-x",
                "Tool.app/Contents/MacOS": "drwxr-xr-x",
                "Tool.app/Contents/MacOS/Tool": "-rwxr-xr-x",
                "a:b": "-r--r--r--",
                "link": "Tool.app/Contents",
            },
        )
        with open(os.path.join(root, "link", "MacOS", "Tool")) as f:
            self.assertEqual(f.read(), "code\n")

    def test_iso_9660(self):
        self.check_disc(self.unpack("iso-rockridge"))

    def test_iso_9660_without_a_disk_image(self):
        path = os.path.join(self.folder, "disc.iso")
        with open(path, "wb") as f:
            f.write(self.partition("iso-rockridge", ""))
        self.check_disc(unpack_image(path, self.destination).path)

    def partition(self, name: str, extension: str) -> bytes:
        """Return the only partition of an image with this extension."""
        folder = tempfile.mkdtemp(dir=self.folder)
        image = os.path.join(FIXTURES, f"{name}.dmg")
        dmg._run([dmg._find_tool(), "x", "-tdmg", f"-o{folder}", image])
        (part,) = [part for part in os.listdir(folder) if part.endswith(extension)]
        with open(os.path.join(folder, part), "rb") as f:
            return f.read()

    def make_disc(self, iso: bytes, *kinds: bytes) -> str:
        """Make a disc as macOS does, with an HFS+ volume after the one for others."""
        volume = self.partition("hfs-zlib", ".hfs")
        start = max(len(iso), 32768)
        # macOS really writes the number of blocks in this wrong order.
        header = b"ER" + struct.pack(">H", 2048) + struct.pack("<I", 0x330)
        for number, kind in enumerate((b"Apple_partition_map", *kinds)):
            first, size = (start, len(volume)) if number else (512, 32256)
            header = header.ljust(512 * (number + 1), b"\0")
            header += struct.pack(">2sHI", b"PM", 0, len(kinds) + 1)
            header += struct.pack(">2I", first // 512, size // 512)
            header += b"Apple".ljust(32, b"\0") + kind.ljust(32, b"\0")
        path = os.path.join(self.folder, "disc.iso")
        with open(path, "wb") as f:
            f.write(header.ljust(32768, b"\0") + iso[32768:] + volume)
        return path

    def test_discs_made_on_a_mac(self):
        for name, iso in (
            ("HFS+", b""),
            ("HFS+ and ISO 9660", self.partition("iso-joliet", "")),
        ):
            with self.subTest(name):
                path = self.make_disc(iso, b"Apple_HFS")
                volume = unpack_image(path, self.destination)
                self.assertEqual(volume.names, ["Applications", "Folder", "Lib", "Odd"])
                self.assertEqual(os.path.dirname(volume.path), self.destination)
                remove_image(self.destination)
                os.mkdir(self.destination)

    def test_discs_that_make_no_sense(self):
        def two_volumes() -> str:
            return self.make_disc(b"", b"Apple_HFS", b"Apple_HFS")

        def too_short() -> str:
            path = self.make_disc(b"", b"Apple_HFS")
            os.truncate(path, os.path.getsize(path) - 4096)
            return path

        for make in (two_volumes, too_short):
            with self.subTest(make.__name__):
                with self.assertRaises(DiskImageError):
                    unpack_image(make(), self.destination)
                self.assertEqual(os.listdir(self.destination), [])

    def test_iso_9660_that_7zip_shows_differently_is_refused(self):
        for name, reason in (
            ("iso-joliet", "ISO 9660"),
            ("iso-plain", "ISO 9660"),
            # Folders that are too deep for the disc are somewhere else on it.
            ("iso-deep", "'1/2/3/4/5/6/7/8' in the disk image is not a file"),
        ):
            with self.subTest(name):
                with self.assertRaisesRegex(DiskImageError, reason):
                    self.unpack(name)
                self.assertEqual(os.listdir(self.destination), [])

    def test_other_files_are_refused(self):
        path = os.path.join(self.folder, "other.dmg")
        with open(path, "wb") as f:
            f.write(b"not a disk image" * 1000)
        with self.assertRaisesRegex(DiskImageError, "cannot read the disk image"):
            unpack_image(path, self.destination)

    def test_damaged_image_is_refused(self):
        with open(os.path.join(FIXTURES, "hfs-zlib.dmg"), "rb") as f:
            data = bytearray(f.read())
        for i in range(8000, 8010):
            data[i] ^= 0xFF
        path = os.path.join(self.folder, "damaged.dmg")
        with open(path, "wb") as f:
            f.write(data)
        with self.assertRaisesRegex(DiskImageError, "Data Error : 4.hfs"):
            unpack_image(path, self.destination)

    def test_wrong_checksum_of_the_volume(self):
        """hdiutil accepts these, but no real image needed that so far."""
        with open(os.path.join(FIXTURES, "hfs-zlib.dmg"), "rb") as f:
            data = f.read()
        # Each partition has a table, and the volume's is the largest.
        tables = re.findall(rb"<data>(\s*bWlza[^<]+)</data>", data)
        table = max(tables, key=len)
        changed = bytearray(base64.b64decode(table))
        changed[72] ^= 0xFF
        encoded = iter(base64.b64encode(changed).decode())
        # Keep the length and the line breaks.
        text = "".join(c if c.isspace() else next(encoded) for c in table.decode())
        path = os.path.join(self.folder, "changed.dmg")
        with open(path, "wb") as f:
            f.write(data.replace(table, text.encode()))
        with self.assertRaisesRegex(DiskImageError, "CRC Failed : 4.hfs"):
            unpack_image(path, self.destination)


@unittest.skipIf(sys.platform == "win32", "Disk images are not supported on Windows")
@unittest.skipUnless(has_7zip(), "Requires 7-Zip 25.01 or later")
@unittest.skipUnless(find_hfstar(), "Requires hfstar")
class TestUnpackImageWithHfstar(TestUnpackImage):
    """hfstar reads HFS+ volumes, and nothing changes for other ones."""

    hfstar = find_hfstar()

    def test_attributes_in_parts_on_hfs(self):
        self.skipTest("hfstar gives each file with its attributes")

    def test_too_large_attributes(self):
        with (
            patch.object(hfs, "_MAX_HEADER_SIZE", 9000),
            self.assertRaisesRegex(DiskImageError, "too large extended attributes"),
        ):
            self.unpack("hfs-zlib")

    def test_hard_links_on_hfs(self):
        root = self.unpack("hfs-hardlink")
        self.assertEqual(sorted(os.listdir(root)), ["a", "b"])
        for name in ("a", "b"):
            with open(os.path.join(root, name)) as f:
                self.assertEqual(f.read(), "one\n")

    # Without hfstar, this is an error.
    test_hard_links_on_hfs_are_refused = None

    def test_colon_in_a_name(self):
        self.assertEqual(os.listdir(self.unpack("hfs-colon")), ["a:b"])

    def test_folder_has_the_name_of_the_volume(self):
        name = os.path.basename(self.unpack("hfs-hardlink"))
        self.assertEqual(os.listdir(self.destination), [name])
        with patch.object(dmg, "find_hfstar", return_value=None):
            other = os.path.join(self.folder, "other")
            os.mkdir(other)
            image = os.path.join(FIXTURES, "hfs-colon.dmg")
            self.assertEqual(os.path.basename(unpack_image(image, other).path), name)


@unittest.skipIf(sys.platform == "win32", "Disk images are not supported on Windows")
@unittest.skipUnless(has_7zip(), "Requires 7-Zip 25.01 or later")
@unittest.skipUnless(find_apfs_tool(), "Requires apfs-tool")
class TestUnpackImageWithApfsTool(TestUnpackImage):
    """apfs-tool reads APFS volumes, and nothing changes for other ones."""

    apfs_tool = find_apfs_tool()

    def test_attributes_in_parts_on_apfs(self):
        self.skipTest("apfs-tool gives all attributes in its list")

    def test_cloned_files(self):
        root = os.path.join(self.unpack("apfs-clones"), "Folder")
        first = b"hello\n" * 16666 + b"hell"
        contents = {
            "first": first,
            "linked": first,
            "second": first,
            "third": first[:50000] + b"changed" + first[50007:],
        }
        self.assertEqual(sorted(os.listdir(root)), sorted(contents))
        for name, wanted in contents.items():
            with self.subTest(name), open(os.path.join(root, name), "rb") as f:
                self.assertEqual(f.read(), wanted)
        self.assertTrue(
            os.path.samefile(os.path.join(root, "linked"), os.path.join(root, "second"))
        )
        # 7-Zip does not show what folders have.
        with open(os.path.join(os.path.dirname(root), "._Folder"), "rb") as f:
            info = read_appledouble(f.read()).finder_info
        self.assertEqual(info, b"\0" * 8 + b"\x20" + b"\0" * 23)

    def test_line_break_in_a_name(self):
        self.assertIn("a\nb", os.listdir(self.unpack("apfs-newline")))

    # Without apfs-tool, these are errors.
    test_cloned_files_are_refused = None
    test_line_break_in_a_name_is_refused = None

    def test_7zip_reads_what_apfs_tool_does_not_support(self):
        with patch.object(dmg, "list_apfs", side_effect=ApfsError("snapshots")):
            self.assertIn("a:b", os.listdir(self.unpack("apfs-colon")))
            self.assertIn("a", os.listdir(self.unpack_again("apfs-hardlink")))
            with self.assertRaisesRegex(DiskImageError, "snapshots"):
                self.unpack_again("apfs-clones")

    def unpack_again(self, name: str) -> str:
        remove_image(self.destination)
        os.mkdir(self.destination)
        return self.unpack(name)

    def test_error_while_unpacking(self):
        """7-Zip does not get another try, as this can be a damaged image."""
        with (
            patch.object(dmg, "unpack_apfs", side_effect=ApfsError("damaged")),
            self.assertRaisesRegex(DiskImageError, "damaged"),
        ):
            self.unpack("apfs-colon")


ENTRY = """Path = {path}
Folder = {folder}
Size = {size}
Mode = {mode}
Alternate Stream = -
"""


def entry(path: str, mode: str = "-rw-r--r--", size: int = 0) -> str:
    folder = "+" if mode.startswith("d") else "-"
    return ENTRY.format(path=path, mode=mode, size=size, folder=folder)


@unittest.skipIf(sys.platform == "win32", "The replacement for 7-Zip is a shell script")
class TestWithoutTool(DmgTestCase):
    """What only happens with other output than that of the real 7-Zip."""

    def test_volume_name_has_no_wildcards(self):
        for name, wanted in (("App [x86]", "App _x86_"), ("a*?", "a__"), ("a", "a")):
            with self.subTest(name), tempfile.TemporaryDirectory() as folder:
                os.makedirs(os.path.join(folder, name, "App.app"))
                volume = dmg._volume_folder(folder)
                self.assertEqual(volume, os.path.join(folder, wanted))
                self.assertEqual(os.listdir(volume), ["App.app"])

    def fake(
        self,
        *entries: str,
        version: str = "26.00",
        kind: str = "APFS",
        unpack: str = "",
        test: str = "",
        name: str = "7zz",
    ) -> None:
        """Put a 7-Zip on the path that lists entries and unpacks with shell code."""
        tools = os.path.join(self.folder, "tools")
        os.makedirs(tools, exist_ok=True)
        with open(os.path.join(self.folder, "listing"), "w") as f:
            types = "".join(f"--\nType = {name}\n\n" for name in kind.split())
            f.write(f"{types}----------\n" + "\n".join(entries))
        script = os.path.join(tools, name)
        with open(script, "w") as f:
            f.write(f"""#!/bin/sh
case "$1" in
    "") echo; echo "7-Zip (z) {version} (x64) : Copyright" ;;
    l) /bin/cat '{self.folder}/listing' ;;
    t) {test or ":"} ;;
    x) cd '{self.destination}' && {unpack or ":"} ;;
esac
""")
        os.chmod(script, 0o755)
        patcher = patch.dict(os.environ, {"PATH": tools})
        patcher.start()
        self.addCleanup(patcher.stop)

    def check_refused(self, reason: str) -> None:
        image = os.path.join(self.folder, "image.dmg")
        with open(image, "wb"):
            pass
        with self.assertRaisesRegex(DiskImageError, reason):
            unpack_image(image, self.destination)

    def test_missing_tool(self):
        with patch.dict(os.environ, {"PATH": self.destination}):
            self.check_refused("25.01 or later on this platform, but it was not found")

    def test_old_tool(self):
        self.fake(version="24.09")
        self.check_refused("7zz is 24.09")

    def test_tool_without_a_version(self):
        self.fake(version="")
        self.check_refused("7zz is of unknown version")

    def test_other_name_is_used_if_the_first_is_too_old(self):
        self.fake(version="24.09")
        self.fake(entry("a"), name="7z", unpack=": > a")
        image = os.path.join(self.folder, "image.dmg")
        with open(image, "wb"):
            pass
        self.assertEqual(
            unpack_image(image, self.destination), Volume(self.destination, ["a"])
        )

    def test_missing_image(self):
        with self.assertRaisesRegex(DiskImageError, "There is no disk image"):
            unpack_image(os.path.join(self.folder, "none.dmg"), self.destination)

    def test_error_from_the_tool(self):
        self.fake(entry("a"), unpack="echo 'CRC Failed : a' >&2; exit 2")
        self.check_refused("exit code 2: CRC Failed : a")

    def test_wrong_checksum(self):
        self.fake(
            entry("a"),
            kind="Dmg APFS",
            unpack=": > a",
            test="echo 'CRC Failed : 4.apfs' >&2; exit 2",
        )
        self.check_refused("CRC Failed : 4.apfs")

    def fake_split(self, size: int, free: int, unpack: str) -> None:
        """An image with a volume of 100 bytes, in a partition with fewer."""
        self.fake(entry("V", "drwxr-xr-x"), entry("V/a"), unpack=unpack)
        with open(os.path.join(self.folder, "listing"), "w") as f:
            f.write(
                "--\nType = Dmg\n----\n"
                f"Path = 4.hfs\nSize = {size}\nChecksum = 0\n"
                "--\nPath = 4.hfs\nType = HFS\nERRORS:\nUnexpected end of archive\n"
                "Physical Size = 100\n\n----------\n"
                + "\n".join([entry("V", "drwxr-xr-x"), entry("V/a")])
                + "\n\nErrors: 1\n"
            )
        with open(os.path.join(self.folder, "partitions"), "w") as f:
            f.write("--\nType = Dmg\n\n----------\n")
            f.write(entry("4.hfs", size=size) + "\n" + entry("5.free", size=free))
        script = os.path.join(self.folder, "tools", "7zz")
        with open(script) as f:
            text = f.read()
        listing = f"/bin/cat '{self.folder}/listing'"
        self.assertIn(listing, text)
        with open(script, "w") as f:
            f.write(
                text.replace(
                    listing,
                    f"""case "$*" in
        *-tdmg*) /bin/cat '{self.folder}/partitions' ;;
        *) /bin/cat '{self.folder}/listing'; exit 2 ;;
        esac""",
                )
            )

    def test_volume_that_goes_on_after_its_partition(self):
        short = "echo 4.hfs >&2; echo ERRORS: >&2; echo Unexpected end of archive >&2"
        made = "/bin/mkdir V; : > V/a"
        self.fake_split(80, 20, f"{made}; {short}; exit 2")
        image = os.path.join(self.folder, "image.dmg")
        with open(image, "wb"):
            pass
        volume = unpack_image(image, self.destination)
        self.assertEqual(volume.names, ["a"])
        shutil.rmtree(self.destination)
        os.mkdir(self.destination)
        # The end of the volume is not in the image.
        self.fake_split(80, 19, f"{made}; {short}; exit 2")
        self.check_refused("7-Zip cannot read the disk image")
        # Something that a file needs is missing too.
        broken = "echo ERROR: Unexpected end of data : V/a >&2"
        self.fake_split(80, 20, f"{made}; {short}; {broken}; exit 2")
        self.check_refused("Unexpected end of data")

    def test_result_that_differs_from_the_listing(self):
        for unpack in (":", "echo x > a", ": > a; : > b", "/bin/mkdir a"):
            with self.subTest(unpack):
                self.fake(entry("a"), unpack=unpack)
                self.check_refused("did not unpack the disk image as listed")
                shutil.rmtree(self.destination)
                os.mkdir(self.destination)

    def test_link_made_by_the_tool(self):
        self.fake(entry("a"), unpack="/bin/ln -s /etc/hosts a")
        self.check_refused("something unexpected at 'a'")

    def test_paths_outside_are_refused(self):
        for path in ("../a", "a/../../b", "/etc/x", "a//b", ""):
            with self.subTest(path):
                self.fake(entry(path))
                self.check_refused("invalid path")

    def test_file_below_a_link_is_refused(self):
        link = entry("a", "lrwxr-xr-x", 4)
        self.fake(link, entry("a/b"), unpack="/bin/mkdir -p a && : > a/b")
        self.check_refused("as listed")

    def test_devices_are_refused(self):
        self.fake(entry("a", "crw-r--r--"))
        self.check_refused("not a file or a folder")

    def test_large_image_is_refused(self):
        self.fake(entry("a", size=1 << 50))
        self.check_refused("too large")

    def test_other_file_systems_are_refused(self):
        self.fake(entry("0.ext"), entry("1.swap"), kind="GPT")
        self.check_refused("volume that can be read. It is GPT with 0.ext, 1.swap")

    def test_several_volumes_are_refused(self):
        unpack = """printf '%1024sH+' '' > a; printf '%32sNXSB' '' > b"""
        self.fake(entry("a", size=1026), entry("b", size=36), kind="APM", unpack=unpack)
        self.check_refused("does not have one volume")

    def test_failure_without_a_reason(self):
        self.fake(entry("a"), kind="Dmg APFS", test="exit 2")
        self.check_refused("7-Zip cannot read the disk image")

    def test_unknown_listing_is_refused(self):
        self.fake("Something else")
        self.check_refused("unknown entry")


@unittest.skipIf(sys.platform == "win32", "Disk images are not supported on Windows")
class TestRemoveImage(unittest.TestCase):
    def test_read_only_folders_and_links(self):
        folder = tempfile.mkdtemp()
        outside = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, outside)
        os.chmod(outside, 0o500)
        os.makedirs(os.path.join(folder, "a", "b"))
        with open(os.path.join(folder, "a", "b", "file"), "w"):
            pass
        os.symlink(outside, os.path.join(folder, "a", "link"))
        os.chmod(os.path.join(folder, "a", "b"), 0o500)
        os.chmod(os.path.join(folder, "a"), 0o500)
        before = os.stat(outside).st_mode
        remove_image(folder)
        self.assertFalse(os.path.exists(folder))
        self.assertEqual(os.stat(outside).st_mode, before)


if __name__ == "__main__":
    unittest.main()
