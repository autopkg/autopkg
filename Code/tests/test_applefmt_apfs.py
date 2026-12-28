#!/usr/local/autopkg/python
"""Tests for autopkglib.applefmt.apfs, with a replacement for apfs-tool."""

import json
import os
import stat
import struct
import sys
import tempfile
import unittest
from typing import Any
from unittest.mock import patch

from autopkglib.applefmt import apfs
from autopkglib.applefmt.apfs import ApfsError, list_apfs, unpack_apfs
from autopkglib.applefmt.appledouble import read_appledouble

SIGNATURE = "com.apple.cs.CodeDirectory"
FINDER_INFO = "com.apple.FinderInfo"
RESOURCE_FORK = "com.apple.ResourceFork"
FILE, FOLDER, LINK = stat.S_IFREG | 0o644, stat.S_IFDIR | 0o755, stat.S_IFLNK | 0o755
CHANGED = 1700000000


def record(kind: int, number: int, rest: bytes, value: bytes) -> dict[str, str]:
    key = struct.pack("<Q", kind << 60 | number) + rest
    return {"key": key.hex(), "value": value.hex()}


@unittest.skipIf(sys.platform == "win32", "The replacement is a shell script")
class TestUnpackApfs(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        self.root = os.path.join(self.folder, "root")
        self.data = os.path.join(self.folder, "data")
        os.mkdir(self.root)
        os.mkdir(self.data)
        self.tool = os.path.join(self.folder, "apfs-tool")
        self.set_tool()
        self.list: dict[str, Any] = {
            "schema": "apple-firmware.apfs-inventory-metadata/1",
            "nodes": [],
            "streams": [],
            "records": [],
        }
        self.add(2, [""], FOLDER)

    def set_tool(self, before: str = "") -> None:
        """Make a program that gives the list, and the contents that are asked for."""
        with open(self.tool, "w") as f:
            f.write(f"""#!/bin/sh
{before}
case "$2" in
    inventory) cp '{self.folder}/list' "$3" ;;
    extractfiles) cat > '{self.folder}/requests'; cp '{self.data}'/* "$3" ;;
esac
""")
        os.chmod(self.tool, 0o755)

    def add(
        self,
        number: int,
        paths: list[str],
        mode: int = FILE,
        data: bytes | None = None,
        target: str | None = None,
        flags: int = 0,
        **attributes: bytes,
    ) -> dict[str, Any]:
        node: dict[str, Any] = {"id": number, "paths": paths}
        if data is not None:
            node["content"] = {"size": len(data)}
            with open(os.path.join(self.data, str(number)), "wb") as f:
                f.write(data)
        if target is not None:
            node["symlink"] = target
        self.list["nodes"].append(node)
        records = self.list["records"]
        dates = [1, CHANGED * 10**9, 3, 4]
        value = struct.pack("<7Q", 2, number, *dates, 0)
        value += struct.pack("<6I2HQ", 1, 0, 0, flags, 99, 99, mode, 0, 0)
        records.append(record(3, number, b"", value))
        for path in paths:
            if path and "/" not in path:
                records.append(
                    record(
                        9, 2, path.encode() + b"\0", struct.pack("<2QH", number, 0, 8)
                    )
                )
        for name, value in attributes.items():
            text = name.encode() + b"\0"
            rest = struct.pack("<H", len(text)) + text
            header = struct.pack("<2H", 2, len(value))
            records.append(record(4, number, rest, header + value))
        return node

    def names(self) -> list[str]:
        with open(os.path.join(self.folder, "list"), "w") as f:
            json.dump(self.list, f)
        self.volume = list_apfs(self.tool, "volume")
        return self.volume.names

    def unpack(self, limit: int = 10**6) -> list[str]:
        names = self.names()
        unpack_apfs(self.tool, self.volume, self.root, limit)
        return names

    def refused(self, reason: str, **options: int) -> None:
        with self.assertRaisesRegex(ApfsError, reason):
            self.unpack(**options)
        temporary = [name for name in os.listdir(self.folder) if name.startswith("tmp")]
        self.assertEqual(temporary, [])

    def read(self, path: str) -> bytes:
        with open(os.path.join(self.root, path), "rb") as f:
            return f.read()

    def test_files_folders_and_links(self):
        self.add(20, ["z"], data=b"one")
        self.add(17, ["App"], FOLDER & ~0o200)
        self.add(18, ["App/run", "App/also", "b"], FILE | 0o4111, b"two")
        self.add(19, ["App/link"], LINK, target="/etc/hosts")
        self.add(21, ["App/empty"], stat.S_IFREG, b"")
        # Deleted files that were still open have no name.
        self.add(22, [], data=b"deleted")
        # The order is the one of the names on the volume.
        self.assertEqual(self.unpack(), ["z", "App", "b"])
        self.assertEqual(self.read("z"), b"one")
        for name in ("App/run", "App/also", "b"):
            self.assertEqual(self.read(name), b"two")
        run = os.stat(os.path.join(self.root, "App/run"))
        self.assertEqual((run.st_nlink, run.st_mtime), (3, CHANGED))
        self.assertEqual(stat.S_IMODE(run.st_mode), 0o755)
        app = os.stat(os.path.join(self.root, "App"))
        self.assertEqual((app.st_mtime, stat.S_IMODE(app.st_mode)), (CHANGED, 0o555))
        self.assertEqual(os.readlink(os.path.join(self.root, "App/link")), "/etc/hosts")
        # Everything stays readable here.
        empty = os.stat(os.path.join(self.root, "App/empty"))
        self.assertEqual(stat.S_IMODE(empty.st_mode), 0o400)
        os.chmod(os.path.join(self.root, "App"), 0o755)

    def test_contents_get_names_from_here(self):
        self.add(17, ["a\nb"], data=b"1")
        self.add(18, ["c"], data=b"2")
        with patch.object(apfs, "_BATCH", 1):
            self.unpack()
        with open(os.path.join(self.folder, "requests")) as f:
            requests = [json.loads(line) for line in f]
        self.assertEqual(
            requests,
            [{"files": [{"id": n, "path": str(n)}]} for n in (17, 18)],
        )
        self.assertEqual(self.read("a\nb"), b"1")

    def test_attributes(self):
        info = b"\0" * 8 + b"\x20" + b"\0" * 23
        self.add(17, ["App.app"], FOLDER, **{FINDER_INFO: info})
        self.add(
            18,
            ["App.app/a", "b"],
            data=b"",
            **{SIGNATURE: b"signature", RESOURCE_FORK: b"fork", "other": b"x"},
        )
        self.add(19, ["c"], data=b"", **{"other": b"x", FINDER_INFO: bytes(32)})
        # This is where the contents of a compressed file are.
        self.add(20, ["d"], data=b"", flags=0x20, **{RESOURCE_FORK: b"compressed"})
        self.unpack()
        self.assertEqual(read_appledouble(self.read("._App.app")).finder_info, info)
        for path in ("App.app/._a", "._b"):
            double = read_appledouble(self.read(path))
            self.assertEqual(double.attributes, {SIGNATURE: b"signature"})
            self.assertEqual(double.resource_fork, b"fork")
        self.assertEqual(
            sorted(os.listdir(self.root)),
            ["._App.app", "._b", "App.app", "b", "c", "d"],
        )

    def test_folders_with_an_icon_and_no_finder_information_are_marked(self):
        info = b"\0" * 8 + b"\x04" + b"\0" * 23
        self.add(17, ["A.app"], FOLDER)
        self.add(18, ["A.app/Icon\r"], data=b"", **{FINDER_INFO: info})
        self.add(19, ["B.app"], FOLDER, **{FINDER_INFO: info})
        self.add(20, ["B.app/Icon\r"], data=b"")
        self.add(21, ["C.app"], FOLDER)
        with patch("autopkglib.applefmt.tree.mark_no_finder_info") as mark:
            self.unpack()
        mark.assert_called_once_with(os.path.join(os.path.realpath(self.root), "A.app"))

    def add_large_attribute(self, number: int, name: str, **content: str) -> None:
        stream = number + 100
        self.list["streams"].append({"id": stream, "content": {"size": 5, **content}})
        text = name.encode() + b"\0"
        rest = struct.pack("<H", len(text)) + text
        value = struct.pack("<2H6Q", 1, 48, stream, 5, 4096, 0, 0, 0)
        self.list["records"].append(record(4, number, rest, value))

    def test_large_attributes(self):
        self.add(17, ["a"], data=b"")
        self.add_large_attribute(17, SIGNATURE, inline_hex=b"large".hex())
        # apfs-tool leaves out the compressed contents of a file.
        self.add(18, ["b"], data=b"", flags=0x20)
        self.add_large_attribute(18, RESOURCE_FORK)
        self.unpack()
        double = read_appledouble(self.read("._a"))
        self.assertEqual(double.attributes, {SIGNATURE: b"large"})
        self.assertEqual(sorted(os.listdir(self.root)), ["._a", "a", "b"])

    def test_unsafe_paths_are_refused(self):
        for path in ("../a", "a/../../b", ".."):
            with self.subTest(path):
                self.list["nodes"], self.list["records"] = [], []
                self.add(2, [""], FOLDER)
                self.add(17, [path], data=b"x")
                self.refused("Unsafe member path")
                self.assertEqual(os.listdir(self.root), [])

    def test_nothing_is_written_through_a_link(self):
        outside = os.path.join(self.folder, "a")
        os.mkdir(outside)
        self.add(17, ["link"], LINK, target=outside)
        self.add(18, ["link/file"], data=b"x")
        self.refused("is a directory")
        self.assertEqual(os.listdir(outside), [])

    def test_two_files_for_a_path(self):
        self.add(17, ["a"], data=b"", **{SIGNATURE: b"x"})
        self.add(18, ["._a"], data=b"")
        self.refused("two files for the same path")

    def test_items_that_make_no_sense(self):
        for reason, node in {
            "not a file or a folder": {"mode": stat.S_IFIFO},
            "is not valid": {"mode": FILE},
            "'x' on the volume is not valid": {"mode": LINK},
            "on the volume is not valid": {"mode": FOLDER, "data": b""},
        }.items():
            with self.subTest(reason, **node):
                self.list["nodes"], self.list["records"] = [], []
                self.add(17, ["x"], **node)
                self.refused(reason)

    def test_size_limits(self):
        self.add(17, ["a"], data=b"12345")
        self.refused("too large to unpack, with 5 bytes", limit=4)
        with patch.object(apfs, "_MAX_LIST_SIZE", 10):
            self.refused("too many files")
        self.unpack(limit=5)

    def test_contents_of_another_size(self):
        self.add(17, ["a"], data=b"12345")["content"]["size"] = 6
        self.refused("did not write all of 'a'")

    def test_lists_that_make_no_sense(self):
        self.list["records"].append(record(3, 99, b"", bytes(92)))
        self.refused("invalid list: KeyError")
        self.list["records"][-1] = record(3, 2, b"", b"short")
        self.refused("invalid list: error")
        self.list["records"][-1] = {"key": "xx", "value": ""}
        self.refused("invalid list: ValueError")
        # A file with one name is twice in the root folder.
        del self.list["records"][-1]
        self.add(3, ["a"], data=b"")
        self.list["records"].append(self.list["records"][-1])
        self.refused("invalid list: IndexError")
        del self.list["records"]
        self.refused("invalid list: KeyError")
        self.list["schema"] = "other/2"
        self.refused("unknown list: 'other/2'")

    def test_failures(self):
        self.add(17, ["a"], data=b"")
        self.set_tool("echo 'error: snapshots' >&2; exit 1")
        self.refused("failed with 1: error: snapshots")
        self.set_tool('[ "$2" = inventory ] || { echo damaged >&2; exit 3; }')
        self.refused("failed with 3: damaged")
        os.remove(self.tool)
        self.refused("Cannot run apfs-tool")


if __name__ == "__main__":
    unittest.main()
