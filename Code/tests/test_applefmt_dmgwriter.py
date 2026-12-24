#!/usr/local/autopkg/python
"""Tests for autopkglib.applefmt.dmgwriter."""

import os
import shutil
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

from autopkglib.applefmt import dmg, dmgwriter
from autopkglib.applefmt.appledouble import SIGNATURE_PREFIX, write_appledouble
from autopkglib.applefmt.dmg import DiskImageError, Volume, remove_image, unpacked_image
from autopkglib.applefmt.dmgwriter import create_image
from tests.test_applefmt_dmg import has_7zip

PROGRAMS = {
    "apfs-tool": ("apfs-tool",),
    "fstool": ("fstool",),
    "libdmg-hfsplus": ("mkfs.hfsplus", "hfsplus", "dmg"),
}


def has_tool(tool: str) -> bool:
    try:
        for name in PROGRAMS[tool]:
            dmgwriter._find_tool(name)
    except DiskImageError:
        return False
    return has_7zip()


def signature(*sizes: int) -> bytes:
    """Return a "._" file with signatures that are not text."""
    attributes = {
        f"{SIGNATURE_PREFIX}Part{number}": (bytes(range(256)) * size)[:size]
        for number, size in enumerate(sizes)
    }
    return write_appledouble(attributes)


class WriterTestCase(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.addCleanup(remove_image, self.folder)
        self.source = os.path.join(self.folder, "My Files")
        self.output = os.path.join(self.folder, "output")
        self.image = os.path.join(self.output, "Image.dmg")
        os.mkdir(self.source)
        os.mkdir(self.output)

    def write(self, *path: str, data: bytes = b"text", mode: int = 0o644) -> str:
        full = os.path.join(self.source, *path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as f:
            f.write(data)
        os.chmod(full, mode)
        return full


class ToolTests:
    """What each combination of a filesystem and a tool has to do."""

    filesystem = ""
    tool = ""

    def create(self, source: str, **options: object) -> list[str]:
        notes = create_image(
            source, self.image, self.filesystem, tool=self.tool, **options
        )
        self.assertEqual(os.listdir(self.output), ["Image.dmg"])
        return notes

    def check_volume_name(self, volume: Volume, name: str) -> None:
        if self.filesystem == "HFS+":
            self.assertEqual(os.path.basename(volume.path), name)

    def test_folder(self):
        self.write("F.app/Contents/MacOS/run", data=b"#!/bin/sh\n", mode=0o755)
        self.write("big", data=os.urandom(3_000_000), mode=0o600)
        self.write("empty", data=b"")
        self.write("sub/ odd [name] *?")
        self.write("locked/file", mode=0o444)
        os.chmod(os.path.join(self.source, "locked"), 0o555)
        os.symlink("/Applications", os.path.join(self.source, "Applications"))
        os.symlink("../big", os.path.join(self.source, "sub", "link"))
        os.chmod(self.source, 0o750)
        self.create(self.source)
        # The source is only read.
        self.assertEqual(stat.S_IMODE(os.stat(self.source).st_mode), 0o750)
        with unpacked_image(self.image) as volume:
            self.check_volume_name(volume, "My Files")
            self.assertCountEqual(
                volume.names,
                ["Applications", "big", "empty", "F.app", "locked", "sub"],
            )
            link = os.path.join(volume.path, "sub", "link")
            self.assertEqual(os.readlink(link), "../big")

    def test_app_and_file(self):
        self.write("Test.app/Contents/Info.plist")
        self.write("One.txt")
        for name, volume_name in (("Test.app", "Test"), ("One.txt", "One.txt")):
            with self.subTest(name=name):
                self.create(os.path.join(self.source, name))
                with unpacked_image(self.image) as volume:
                    self.check_volume_name(volume, volume_name)
                    self.assertEqual(volume.names, [name])

    def test_many_files(self):
        for number in range(3000):
            self.write(f"{number % 30}", f"a file with a long name {number:060}")
        self.create(self.source)

    def test_too_small(self):
        self.write("big", data=os.urandom(3_000_000))
        with self.assertRaisesRegex(DiskImageError, "failed|not the same"):
            create_image(
                self.source, self.image, self.filesystem, tool=self.tool, megabytes=2
            )
        self.assertEqual(os.listdir(self.output), [])

    def test_formats(self):
        self.write("text", data=b"".join(b"%d\n" % n for n in range(300_000)))
        for image_format in dmgwriter.TOOLS[self.filesystem][self.tool].formats:
            with self.subTest(image_format=image_format):
                self.create(self.source, image_format=image_format, megabytes=20)


class AttributeTests(ToolTests):
    """For tools that also store extended attributes, and any name."""

    def test_attributes(self):
        self.write("Signed.app/script")
        self.write("Signed.app/._script", data=signature(1, 300, 4_000, 70_000))
        self.write("old")
        double = write_appledouble({"a.b": b"x"}, b"TEXTttxt", b"\xff\x00" * 9000)
        self.write("._old", data=double)
        self.write("._alone")
        self.create(self.source)
        with unpacked_image(self.image) as volume:
            self.assertCountEqual(volume.names, ["._alone", "old", "Signed.app"])
            with open(os.path.join(volume.path, "Signed.app", "._script"), "rb") as f:
                self.assertEqual(f.read(), signature(1, 300, 4_000, 70_000))

    def test_attributes_of_folders(self):
        """As in apps that were in iCloud Drive, whose bundles have the bundle bit."""
        self.write("Some.app", "Some.framework", "a")
        double = write_appledouble({"a.b": b"x"}, b"\0" * 8 + b"\x20" + b"\0" * 23)
        self.write("Some.app", "._Some.framework", data=double)
        self.create(self.source)

    def test_names(self):
        self.source = os.path.join(self.folder, 'Caf\u00e9 "1", \u65e5\u672c')
        names = ["R\u00e9sum\u00e9.txt", "e\u0301", "\u65e5\u672c", 'a "quoted", \\ b']
        for name in names:
            self.write("sub", name)
        self.create(self.source)


@unittest.skipIf(sys.platform == "win32", "Disk images are not supported on Windows")
@unittest.skipUnless(has_tool("apfs-tool"), "Requires apfs-tool and 7-Zip")
class TestApfsTool(AttributeTests, WriterTestCase):
    filesystem, tool = "APFS", "apfs-tool"

    def test_names_with_a_colon(self):
        """As in Coda 2. Attributes also have a colon in 7-Zip's list of files."""
        self.write("a::b.txt", data=b"b")
        self.write("._a::b.txt", data=signature(5))
        self.write("c:d", "e:f", data=b"f")
        self.create(self.source)
        with unpacked_image(self.image) as volume:
            self.assertEqual(sorted(volume.names), ["a::b.txt", "c:d"])
            with open(os.path.join(volume.path, "._a::b.txt"), "rb") as f:
                self.assertEqual(f.read(), signature(5))
            with open(os.path.join(volume.path, "c:d", "e:f"), "rb") as f:
                self.assertEqual(f.read(), b"f")

    def test_no_notes(self):
        self.write("a")
        self.assertEqual(self.create(self.source), [])

    def test_7zip_checks_the_result(self):
        self.write("a")
        with patch.object(dmg, "list_apfs") as read:
            self.create(self.source)
        read.assert_not_called()

    def test_is_the_default(self):
        self.write("a")
        self.create(self.source)
        with patch.object(dmgwriter, "_run", wraps=dmgwriter._run) as run:
            create_image(self.source, self.image)
        programs = {os.path.basename(call.args[0]) for call in run.call_args_list}
        self.assertEqual(programs, {"apfs-tool"})


@unittest.skipIf(sys.platform == "win32", "Disk images are not supported on Windows")
@unittest.skipUnless(has_tool("fstool"), "Requires fstool and 7-Zip")
class TestFstoolHfs(AttributeTests, WriterTestCase):
    filesystem, tool = "HFS+", "fstool"

    def check_volume_name(self, volume: Volume, name: str) -> None:
        # fstool cannot name the volume when it keeps the permissions.
        self.assertEqual(os.path.basename(volume.path), "Untitled")

    def test_note_about_the_name(self):
        self.write("a")
        self.assertEqual(
            self.create(self.source),
            [
                "The volume is named 'Untitled' and not 'My Files', because the tool "
                "that made it cannot name it"
            ],
        )


@unittest.skipIf(sys.platform == "win32", "Disk images are not supported on Windows")
@unittest.skipUnless(
    has_tool("libdmg-hfsplus"), "Requires hfsprogs, libdmg-hfsplus and 7-Zip"
)
class TestLibdmg(ToolTests, WriterTestCase):
    filesystem, tool = "HFS+", "libdmg-hfsplus"

    def test_attributes_are_left_out(self):
        self.write("a")
        self.write("._a", data=write_appledouble({"com.example.note": b"x"}))
        self.write("._alone")
        self.assertEqual(
            self.create(self.source), ["Left out extended attributes in 1 files"]
        )
        with unpacked_image(self.image) as volume:
            self.assertEqual(volume.names, ["._alone", "a"])

    def test_level(self):
        self.write("text", data=b"".join(b"%d\n" % n for n in range(300_000)))
        sizes = []
        for level in (1, 9):
            self.create(self.source, zlib_level=level)
            sizes.append(os.path.getsize(self.image))
        self.assertGreater(sizes[0], sizes[1])


@unittest.skipIf(sys.platform == "win32", "Disk images are not supported on Windows")
class TestRefused(WriterTestCase):
    """What is checked before and after the tools run."""

    def setUp(self):
        super().setUp()
        for name, value in (("_find_tool", "tool"), ("_run", None)):
            patcher = patch.object(dmgwriter, name, return_value=value)
            self.addCleanup(patcher.stop)
            setattr(self, name.strip("_"), patcher.start())

    def check(self, reason: str, **options: str) -> None:
        with self.assertRaisesRegex(DiskImageError, reason):
            create_image(self.source, self.image, **options)
        self.assertEqual(os.listdir(self.output), [])

    def test_image_inside_its_source(self):
        """The folder for temporary files must not end up on the volume."""
        self.write("a")
        image = os.path.join(self.source, "Image.dmg")
        with patch.object(dmgwriter, "_volume_size", side_effect=OSError) as size:
            with self.assertRaises(DiskImageError):
                create_image(self.source, image)
        self.assertEqual(list(size.call_args.args[0].items), ["a"])
        self.assertEqual(os.listdir(self.source), ["a"])

    def test_volume_name_with_wildcards(self):
        job = dmgwriter._Job("/x/App [1]", "", "UDZO", 5)
        dmgwriter._check_volume_name(job, "App _1_")
        self.assertEqual(job.notes, [])

    def test_missing_tool(self):
        self.find_tool.side_effect = DiskImageError("needs dmg")
        self.check("needs dmg")

    def test_missing_source(self):
        with self.assertRaisesRegex(DiskImageError, "There is nothing at"):
            create_image(os.path.join(self.folder, "none"), self.image)

    def test_unknown_choices(self):
        for options, reason in (
            ({"filesystem": "ExFAT"}, "can only be APFS or HFS\\+, not ExFAT"),
            ({"tool": "x"}, "for APFS can only be apfs-tool, not x"),
            (
                {"filesystem": "HFS+", "tool": "apfs-tool"},
                r"for HFS\+ can only be libdmg-hfsplus or fstool, not apfs-tool",
            ),
            (
                {"image_format": "UDBZ"},
                "apfs-tool can only make APFS images in the format ULFO or UDZO, "
                "not UDBZ",
            ),
            (
                {"filesystem": "HFS+", "image_format": "ULFO"},
                "libdmg-hfsplus can only make .* in the format UDZO, not ULFO",
            ),
        ):
            with self.subTest(options=options):
                self.check(reason, **options)
        self.run.assert_not_called()

    def test_names(self):
        self.write("a:b")
        self.write("sub", "a\nb")
        self.check(r"a colon or .* UTF-8: 'a:b', 'sub/a\\nb'$", filesystem="HFS+")
        self.check(r"have a line break, .* UTF-8: 'sub/a\\nb'$")
        self.run.assert_not_called()

    def test_names_that_are_not_ascii(self):
        self.write("sub", "R\u00e9sum\u00e9.txt")
        self.check(
            r"not ASCII, .* APFS: 'sub/R\\xe9sum\\xe9.txt'$",
            filesystem="HFS+",
            tool="libdmg-hfsplus",
        )
        self.run.assert_not_called()

    def test_many_names(self):
        for number in range(25):
            self.write(f"a:{number}")
        self.check("and 5 more$", filesystem="HFS+")

    def test_name_of_the_source(self):
        self.source = os.path.join(self.folder, "a:b")
        os.mkdir(self.source)
        self.check("UTF-8: 'a:b'$")

    def test_special_file(self):
        os.mkfifo(os.path.join(self.source, "pipe"))
        self.check("'pipe' is not a file, folder or link")

    def test_same_name_in_another_case(self):
        os.makedirs(os.path.join(self.source, "sub"))
        info = os.stat(self.write("file"))
        for names in (["A", "a"], ["e\u0301", "\u00c9"]):
            walked = [(self.source, ["sub"], []), (f"{self.source}/sub", [], names)]
            job = dmgwriter._Job(self.source, self.output, "ULFO", 5)
            with (
                self.subTest(names=names),
                patch.object(dmgwriter.os, "walk", return_value=walked),
                patch.object(dmgwriter.os, "lstat", return_value=info),
                self.assertRaisesRegex(
                    DiskImageError, f"'sub/{names[1]}' and '{names[0]}' differ only"
                ),
            ):
                dmgwriter._find_items(job, colons=True)

    def test_local_attributes(self):
        self.write("a")
        self.write("b")
        local = {"com.apple.quarantine": b"q/0081;", "com.apple.macl": b"x"}
        self.write("._a", data=write_appledouble(local))
        self.write("._b", data=write_appledouble({**local, "other": b"y"}))
        job = dmgwriter._Job(self.source, self.output, "ULFO", 5)
        dmgwriter._find_items(job, colons=True)
        self.assertEqual(set(job.items), {"a", "b"})
        self.assertEqual(set(job.attributes), {"b"})
        self.assertEqual(set(job.attributes["b"].attributes), {"other"})

    def test_attributes(self):
        self.write("a")
        for double, reason in (
            (signature(1), "'a' has a signature"),
            (write_appledouble({}, b"", b"RES"), "'a' has a resource fork"),
            (b"not one", "Cannot read '._a'"),
        ):
            with self.subTest(reason=reason):
                self.write("._a", data=double)
                self.check(reason, filesystem="HFS+")
        self.run.assert_not_called()

    def test_result_that_differs(self):
        self.write("sub/a", data=b"one", mode=0o755)
        self.write("sub/b")
        self.write("sub/._b", data=signature(3))
        os.symlink("a", os.path.join(self.source, "sub", "link"))
        job = dmgwriter._Job(self.source, self.output, "ULFO", 5)
        dmgwriter._find_items(job, colons=True)
        made = os.path.join(self.folder, "made", "My Files")

        def change(name: str, data: bytes | None = None, link: str = "") -> None:
            path = os.path.join(made, "sub", name)
            if os.path.lexists(path):
                os.remove(path)
            if link:
                os.symlink(link, path)
            elif data is not None:
                with open(path, "wb") as f:
                    f.write(data)
                os.chmod(path, 0o755)

        cases = {
            "contents": ("a", lambda: change("a", b"two")),
            "missing": ("b", lambda: change("b")),
            "extra": ("c", lambda: change("c", b"")),
            "mode": ("b", lambda: os.chmod(os.path.join(made, "sub/b"), 0o755)),
            "link": ("link", lambda: change("link", link="b")),
            "kind": ("link", lambda: change("link", b"a")),
            "signature": ("b", lambda: change("._b", signature(4))),
            "no signature": ("b", lambda: change("._b")),
            "extra signature": ("a", lambda: change("._a", signature(3))),
        }
        for case, (name, damage) in cases.items():
            with self.subTest(case=case):
                shutil.copytree(self.source, made, symlinks=True)
                dmgwriter._compare(job, made, "APFS")
                damage()
                with self.assertRaisesRegex(DiskImageError, f"source at 'sub/{name}'"):
                    dmgwriter._compare(job, made, "APFS")
                shutil.rmtree(made)


@unittest.skipIf(sys.platform == "win32", "Disk images are not supported on Windows")
class TestTools(WriterTestCase):
    def test_missing(self):
        with patch.object(dmgwriter.shutil, "which", return_value=None):
            with self.assertRaisesRegex(DiskImageError, "needs apfs-tool on this"):
                create_image(self.source, self.image)

    def test_failure(self):
        with self.assertRaisesRegex(
            DiskImageError, "sh failed with exit code 3: a reason"
        ):
            dmgwriter._run("/bin/sh", "-c", "echo a reason >&2; exit 3")


if __name__ == "__main__":
    unittest.main()
