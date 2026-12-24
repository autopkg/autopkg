#!/usr/local/autopkg/python
"""Tests for autopkglib.applefmt.appledouble."""

import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
from unittest.mock import patch

from autopkglib.applefmt.appledouble import (
    AppleDouble,
    AppleDoubleError,
    lacks_finder_info,
    mark_no_finder_info,
    read_appledouble,
    write_appledouble,
)

# Made by ditto from a file with three attributes and a resource fork.
FROM_DITTO = bytes.fromhex(
    "00051607000200004d6163204f532058202020202020202000020000000900000032000000b6"
    "00000002000000e80000000400000000000000000000000000000000000000000000000000000000"
    "0000000000004154545200000000000000e8000000d4000000140000000000000000000000000000"
    "0003000000d400000003000008636f6d2e612e620000000000d70000000600001b636f6d2e617070"
    "6c652e63732e436f64654469726563746f7279000000000000dd0000000b000015636f6d2e617070"
    "6c652e70726f76656e616e63650056414c313233343536010200ca65f4d6cde8639d5245530a"
)
ATTRIBUTES = {
    "com.a.b": b"VAL",
    "com.apple.cs.CodeDirectory": b"123456",
    "com.apple.provenance": bytes.fromhex("010200ca65f4d6cde8639d"),
}


class TestAppleDouble(unittest.TestCase):
    def test_reads_a_file_made_by_macos(self):
        self.assertEqual(
            read_appledouble(FROM_DITTO), AppleDouble(ATTRIBUTES, b"", b"RES\n")
        )

    def test_writes_the_same_file_as_macos(self):
        self.assertEqual(write_appledouble(ATTRIBUTES, b"", b"RES\n"), FROM_DITTO)

    def test_reads_what_it_writes(self):
        for double in (
            AppleDouble(),
            AppleDouble({"a": b""}),
            AppleDouble({"ü": b"1", "bb": b"\0" * 9}, b"TEXTttxt" + bytes(24), b"fork"),
        ):
            with self.subTest(double):
                data = write_appledouble(
                    double.attributes, double.finder_info, double.resource_fork
                )
                self.assertEqual(read_appledouble(data), double)

    def test_every_truncation_is_refused(self):
        for length in range(len(FROM_DITTO)):
            with self.subTest(length), self.assertRaises(AppleDoubleError):
                read_appledouble(FROM_DITTO[:length])

    def test_changed_bytes_never_give_another_error(self):
        for i in range(0xE8):
            for value in (0, 0x7F, 0xFF):
                data = bytearray(FROM_DITTO)
                data[i] = value
                try:
                    read_appledouble(bytes(data))
                except AppleDoubleError:
                    pass

    def test_other_files_are_refused(self):
        for data in (b"", b"text", bytes(200)):
            with self.subTest(data[:4]), self.assertRaises(AppleDoubleError):
                read_appledouble(data)

    @unittest.skipUnless(sys.platform == "darwin", "Requires macOS")
    def test_macos_restores_the_attributes(self):
        with tempfile.TemporaryDirectory() as folder:
            archive = os.path.join(folder, "a.zip")
            double = write_appledouble({"com.example.x": b"value"}, b"", b"RES")
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("f", b"data")
                zf.writestr("__MACOSX/._f", double)
            result = os.path.join(folder, "result")
            subprocess.run(["/usr/bin/ditto", "-x", "-k", archive, result], check=True)
            self.assertEqual(os.listdir(result), ["f"])
            value = subprocess.run(
                ["/usr/bin/xattr", "-p", "com.example.x", os.path.join(result, "f")],
                capture_output=True,
                check=True,
            ).stdout
            self.assertEqual(value.strip(), b"value")
            with open(os.path.join(result, "f/..namedfork/rsrc"), "rb") as f:
                self.assertEqual(f.read(), b"RES")

    def test_values_that_overlap_are_refused(self):
        names = {f"a{i}": b"x" for i in range(200)}
        data = bytearray(write_appledouble(names, b"", bytes(1000)))
        at = data.index(b"ATTR") + 36
        for _ in names:
            length = data[at + 10]
            data[at : at + 8] = struct.pack(">2I", 0, len(data))
            at += (11 + length + 3) // 4 * 4
        with self.assertRaisesRegex(AppleDoubleError, "invalid attributes"):
            read_appledouble(bytes(data))


class TestNoFinderInfo(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.app = os.path.join(folder.name, "A.app")
        self.copy = os.path.join(folder.name, "B.app")
        os.mkdir(self.app)

    def test_folders_are_not_marked_by_themselves(self):
        self.assertFalse(lacks_finder_info(self.app))
        self.assertFalse(lacks_finder_info(self.copy))

    @unittest.skipUnless(sys.platform == "linux", "Only Linux needs this")
    def test_copies_keep_the_mark(self):
        try:
            os.setxattr(self.app, "user.test", b"")
        except OSError as err:
            self.skipTest(f"The disk does not keep attributes: {err}")
        mark_no_finder_info(self.app)
        os.chmod(self.app, 0o555)
        shutil.copytree(self.app, self.copy, symlinks=True)
        self.assertTrue(lacks_finder_info(self.app))
        self.assertTrue(lacks_finder_info(self.copy))

    def test_disks_and_systems_without_attributes(self):
        for error in (OSError(95, "Operation not supported"), AttributeError()):
            with (
                self.subTest(error),
                patch("os.setxattr", side_effect=error, create=True),
                patch("os.getxattr", side_effect=error, create=True),
            ):
                mark_no_finder_info(self.app)
                self.assertFalse(lacks_finder_info(self.app))


if __name__ == "__main__":
    unittest.main()
