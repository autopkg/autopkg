#!/usr/local/autopkg/python
"""Tests for autopkglib.applefmt.hfs, with a replacement for hfstar."""

import io
import os
import stat
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from autopkglib.applefmt import hfs
from autopkglib.applefmt.appledouble import read_appledouble
from autopkglib.applefmt.hfs import HfsError, copy_output, unpack_hfs

SIGNATURE = "com.apple.cs.CodeDirectory"
FINDER_INFO = "com.apple.FinderInfo"
RESOURCE_FORK = "com.apple.ResourceFork"


@unittest.skipIf(sys.platform == "win32", "The replacement is a shell script")
class TestUnpackHfs(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        self.root = os.path.join(self.folder, "root")
        os.mkdir(self.root)
        self.tool = os.path.join(self.folder, "hfstar")
        self.archive = os.path.join(self.folder, "archive")
        self.volume = os.path.join(self.folder, "volume")
        self.write_volume(b"H+")
        self.set_tool("")
        self.start_archive()
        self.add("", tarfile.DIRTYPE, mode=0o755)

    def start_archive(self) -> None:
        self.tar = tarfile.open(self.archive, "w", format=tarfile.PAX_FORMAT)
        self.addCleanup(self.tar.close)

    def set_tool(self, after: str) -> None:
        with open(self.tool, "w") as f:
            f.write(f"#!/bin/sh\ncat '{self.archive}'\n{after}\n")
        os.chmod(self.tool, 0o755)

    def write_volume(self, signature: bytes) -> None:
        with open(self.volume, "wb") as f:
            f.write(bytes(1024) + signature)

    def add(
        self,
        path: str,
        kind: bytes = tarfile.REGTYPE,
        data: bytes = b"",
        mode: int = 0o644,
        target: str = "",
        changed: int = 1700000000,
        **attributes: bytes,
    ) -> None:
        """Add a member the way hfstar does it, with a slash before each path."""
        member = tarfile.TarInfo(path)
        member.type, member.mode, member.size = kind, mode, len(data)
        member.linkname, member.mtime = target, changed
        member.pax_headers = {"path": f"/{path}" if path else ""}
        for name, value in attributes.items():
            text = value.decode("utf-8", "surrogateescape")
            member.pax_headers[f"SCHILY.xattr.user.{name}"] = text
        self.tar.addfile(member, io.BytesIO(data))

    def unpack(self, limit: int = 10**6) -> list[str]:
        self.tar.close()
        return unpack_hfs(self.tool, self.volume, self.root, limit)

    def refused(self, reason: str, **options: int) -> None:
        with self.assertRaisesRegex(HfsError, reason):
            self.unpack(**options)

    def read(self, path: str) -> bytes:
        with open(os.path.join(self.root, path), "rb") as f:
            return f.read()

    def test_files_folders_and_links(self):
        self.add("b", data=b"one", mode=0o4755)
        self.add("a_c", tarfile.DIRTYPE, mode=0o555)
        self.add("a_c/file", data=b"two", mode=0o000)
        self.add("AB", tarfile.LNKTYPE, target="/b")
        self.add("link", tarfile.SYMTYPE, target="/Applications")
        # This is how HFS+ sorts them, in lower case.
        self.assertEqual(self.unpack(), ["a_c", "AB", "b", "link"])
        self.assertEqual(self.read("b"), b"one")
        self.assertEqual(self.read("AB"), b"one")
        self.assertEqual(self.read("a_c/file"), b"two")
        self.assertEqual(os.readlink(os.path.join(self.root, "link")), "/Applications")
        # Special bits are dropped, and everything stays readable.
        for path, mode in (("b", 0o755), ("a_c", 0o555), ("a_c/file", 0o400)):
            info = os.stat(os.path.join(self.root, path))
            self.assertEqual(stat.S_IMODE(info.st_mode), mode, path)
            self.assertEqual(info.st_mtime, 1700000000)

    def test_order_on_a_case_sensitive_volume(self):
        self.write_volume(b"HX")
        for name in ("b", "B", "a"):
            self.add(name)
        self.assertEqual(self.unpack(), ["B", "a", "b"])

    def test_missing_date(self):
        self.add("file", changed=-2082844800)
        self.unpack()
        self.assertEqual(os.stat(os.path.join(self.root, "file")).st_mtime, 0)

    def test_attributes(self):
        info = b"APPL????".ljust(32, b"\0")
        self.add("App", tarfile.DIRTYPE, **{FINDER_INFO: info})
        self.add("App/Icon\r", **{RESOURCE_FORK: b"\xff\0\n=", "com.other": b"x"})
        other = "com.apple.cs.CodeSignature"
        self.add(
            "App/script",
            **{other: b"x", SIGNATURE: b"\xfa\xde", FINDER_INFO: bytes(32)},
        )
        self.add("plain", **{"com.other": b"x", FINDER_INFO: bytes(32)})
        self.add("link", tarfile.SYMTYPE, target="plain", **{FINDER_INFO: info})
        self.assertEqual(self.unpack(), ["App", "link", "plain"])
        self.assertEqual(
            sorted(os.listdir(self.root)), ["._App", "App", "link", "plain"]
        )
        self.assertEqual(read_appledouble(self.read("._App")).finder_info, info)
        icon = read_appledouble(self.read("App/._Icon\r"))
        self.assertEqual(icon.resource_fork, b"\xff\0\n=")
        self.assertEqual(icon.attributes, {})
        script = read_appledouble(self.read("App/._script"))
        self.assertEqual(
            list(script.attributes.items()), [(SIGNATURE, b"\xfa\xde"), (other, b"x")]
        )
        self.assertEqual(script.finder_info, b"")

    def test_folders_with_an_icon_and_no_finder_information_are_marked(self):
        info = b"APPL????".ljust(32, b"\0")
        self.add("A.app", tarfile.DIRTYPE, mode=0o555)
        self.add("A.app/Icon\r", **{FINDER_INFO: info})
        self.add("B.app", tarfile.DIRTYPE, **{FINDER_INFO: info})
        self.add("B.app/Icon\r")
        self.add("C.app", tarfile.DIRTYPE)
        self.add("C.app/Icon")
        self.add("D.app/Icon\r")
        self.add("D.app", tarfile.DIRTYPE, **{FINDER_INFO: bytes(32)})
        with patch("autopkglib.applefmt.tree.mark_no_finder_info") as mark:
            self.unpack()
        root = os.path.realpath(self.root)
        self.assertEqual(
            sorted(call.args[0] for call in mark.call_args_list),
            [os.path.join(root, name) for name in ("A.app", "D.app")],
        )

    def test_names_are_decomposed_as_on_the_volume(self):
        # HFS+ leaves the last two alone.
        self.add("\u00dc:\n\ud55c", data=b"x")
        self.add("\u212b", data=b"x")
        self.add("\uf900", data=b"x")
        self.unpack()
        self.assertEqual(
            {os.fsdecode(name) for name in os.listdir(os.fsencode(self.root))},
            {"U\u0308:\n\u1112\u1161\u11ab", "\u212b", "\uf900"},
        )

    def test_unsafe_members_are_refused(self):
        cases = {
            "Unsafe member path": ("../x", tarfile.REGTYPE, ""),
            "not a file or a folder": ("fifo", tarfile.FIFOTYPE, ""),
            "hard link to something else": ("x", tarfile.LNKTYPE, "/folder"),
            "Cannot create": ("x", tarfile.LNKTYPE, "/missing"),
            "'file' twice": ("file", tarfile.REGTYPE, ""),
        }
        for reason, (path, kind, target) in cases.items():
            with self.subTest(reason), tempfile.TemporaryDirectory() as root:
                self.root = root
                self.tar.close()
                self.start_archive()
                self.add("folder", tarfile.DIRTYPE)
                self.add("file")
                self.add(path, kind, target=target)
                self.refused(reason)

    def test_nothing_is_written_through_a_link(self):
        outside = os.path.join(self.folder, "outside")
        os.mkdir(outside)
        self.add("link", tarfile.SYMTYPE, target=outside)
        self.add("link/file", data=b"x")
        self.refused("directory")
        self.assertEqual(os.listdir(outside), [])

    def test_size_limits(self):
        self.add("file", data=b"x" * 100)
        self.refused("too large to unpack", limit=99)

    def test_attributes_that_are_too_large(self):
        self.add("a", **{RESOURCE_FORK: b"x" * 50000})
        self.add("b", **{RESOURCE_FORK: b"x" * 50000})
        with patch.object(hfs, "_MAX_HEADER_SIZE", 80000):
            self.assertEqual(self.unpack(), ["a", "b"])
        with (
            tempfile.TemporaryDirectory() as self.root,
            patch.object(hfs, "_MAX_HEADER_SIZE", 40000),
        ):
            self.refused("too large extended attributes")

    def test_failures(self):
        self.add("file", data=b"x" * 5000)
        self.tar.close()
        cases = {
            "echo bad volume >&2; exit 3": "failed with 3: bad volume",
            "kill -SEGV $$": "crashed. See 'Running on Linux'",
        }
        for after, reason in cases.items():
            with self.subTest(after), tempfile.TemporaryDirectory() as self.root:
                self.set_tool(after)
                self.refused(reason)

    def test_archive_that_ends_early(self):
        self.add("file", data=b"x" * 5000)
        self.tar.close()
        with open(self.archive, "r+b") as f:
            f.truncate(4096)
        self.refused("invalid archive")
        # The reason that the program gives matters more.
        self.set_tool("echo bad volume >&2; exit 3")
        self.refused("failed with 3: bad volume")

    def test_missing_program(self):
        self.tool = os.path.join(self.folder, "missing")
        self.refused("Cannot run missing")

    def test_copy_output(self):
        path = os.path.join(self.folder, "copy")
        size = 2 * hfs._CHUNK_SIZE
        for data in (b"", b"a" + bytes(size) + b"b", b"a" + bytes(2 * size)):
            with self.subTest(len(data)):
                with open(self.archive, "wb") as f:
                    f.write(data)
                copy_output(["cat", self.archive], path, size)
                with open(path, "rb") as f:
                    self.assertEqual(f.read(), data)
        with self.assertRaisesRegex(HfsError, "cat failed with 1"):
            copy_output(["cat", f"{path}/missing"], path, size)

    def test_copy_output_that_is_too_large(self):
        path = os.path.join(self.folder, "copy")
        with open(self.archive, "wb") as f:
            f.write(b"a" * 3 * hfs._CHUNK_SIZE)
        with self.assertRaisesRegex(HfsError, "The volume is too large"):
            copy_output(["cat", self.archive], path, 2 * hfs._CHUNK_SIZE)
        self.assertLessEqual(os.path.getsize(path), 2 * hfs._CHUNK_SIZE)


if __name__ == "__main__":
    unittest.main()
