#!/usr/local/autopkg/python
"""Tests for building packages in Python, for use off macOS."""

import gzip
import os
import plistlib
import re
import stat
import struct
import subprocess
import sys
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch

from autopkglib import ProcessorError
from autopkglib.applefmt import bom
from autopkglib.applefmt.component import (
    find_bundles,
    install_kbytes,
    package_info,
    write_package,
)
from autopkglib.applefmt.pkg import expand_flat_package
from autopkglib.applefmt.tree import Entry, TreeError, scan_tree
from autopkglib.applefmt.xar import XarError
from autopkglib.AppPkgCreator import AppPkgCreator
from autopkglib.PkgCreator import PkgCreator
from lxml import etree
from tests import get_processor_module

pkgcreator = get_processor_module(PkgCreator)
posix_only = unittest.skipIf(sys.platform == "win32", "needs POSIX permission bits")
mac_only = unittest.skipUnless(sys.platform == "darwin", "needs macOS package tools")


def read_bom(data):
    """Return {path: (mode, uid, gid, size, checksum, link)} and the tree's depth."""
    _, _, index, _, variables, _ = struct.unpack(">6I", data[8:32])

    def block(number):
        offset, size = struct.unpack_from(">2I", data, index + 4 + 8 * number)
        return data[offset : offset + size]

    names = {}
    at = variables + 4
    for _ in range(struct.unpack_from(">I", data, variables)[0]):
        number, length = struct.unpack_from(">IB", data, at)
        names[data[at + 5 : at + 5 + length].decode()] = number
        at += 5 + length

    def leaves(number, last=None):
        node = block(number)
        leaf, count = struct.unpack_from(">HH", node)
        pairs = [struct.unpack_from(">II", node, 12 + 8 * i) for i in range(count)]
        if leaf:
            assert last is None or pairs[-1][1] == last
            return [pairs], 1
        found, depth = [], 0
        rightmost = struct.unpack_from(">I", node, 12 + 8 * count)[0]
        for child, key in [*pairs, (rightmost, last)]:
            below, depth = leaves(child, key)
            found += below
        return found, depth + 1

    tree = block(names["Paths"])
    top, _, total = struct.unpack_from(">3I", tree, 8)
    nodes, depth = leaves(top)
    pairs = [pair for node in nodes for pair in node]
    assert len(pairs) == total
    keys = [block(key) for _, key in pairs]
    assert keys == sorted(keys)
    items, paths = {}, {}
    for (value, _), key in zip(pairs, keys, strict=True):
        number, info = struct.unpack(">2I", block(value))
        items[number] = (struct.unpack_from(">I", key)[0], key[4:-1].decode(), info)
    for number, (parent, name, info) in sorted(items.items()):
        path = f"{paths[parent][0]}/{name}" if parent else name
        raw = block(info)
        mode, uid, gid, _, size = struct.unpack_from(">HIIII", raw, 4)
        checksum, length = struct.unpack_from(">II", raw, 23)
        paths[number] = (path, (mode, uid, gid, size, checksum, raw[27 + 4 :][:length]))
    return dict(paths.values()), depth


class TempDirTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = os.path.realpath(tmp.name)
        self.root = os.path.join(self.tmp, "root")
        os.mkdir(self.root)

    def write(self, path, data=b"", mode=0o644):
        where = os.path.join(self.root, path)
        os.makedirs(os.path.dirname(where), exist_ok=True)
        with open(where, "wb") as f:
            f.write(data)
        os.chmod(where, mode)
        return where

    def bundle(self, path, layout="Contents/Info.plist", **info):
        self.write(f"{path}/{layout}", plistlib.dumps(info))

    def expand(self, pkg):
        out = os.path.join(self.tmp, "expanded")
        expand_flat_package(pkg, out)
        with open(os.path.join(out, "Bom"), "rb") as f:
            listed, _ = read_bom(f.read())
        return out, listed, etree.parse(os.path.join(out, "PackageInfo")).getroot()


class TestBom(TempDirTest):
    def test_checksum(self):
        for data, expected in (
            (b"", 4294967295),
            (b"hello\n", 3015617425),
            (b"x" * 70000, None),
        ):
            whole = bom.BomChecksum(data)
            parts = bom.BomChecksum()
            for i in range(0, len(data), 999):
                parts.update(data[i : i + 999])
            self.assertEqual(whole.value(), parts.value())
            if expected is not None:
                self.assertEqual(whole.value(), expected)

    def entries(self, count):
        entries = [Entry(".", "", "directory", 0o40755, 0, 64)]
        for i in range(count):
            entries.append(Entry(f"./f{i}", "", "file", 0o100644, 5, i, checksum=i))
        return entries

    def test_trees_of_every_depth(self):
        for size, count, depth in ((256, 3, 1), (256, 600, 2), (4, 15, 2), (4, 99, 4)):
            with self.subTest(count), patch.object(bom, "_KEYS_PER_NODE", size):
                paths, found = read_bom(bom.write_bom(self.entries(count)))
                self.assertEqual(found, depth)
                self.assertEqual(len(paths), count + 1)
                self.assertEqual(paths["./f2"], (0o100644, 0, 0, 2, 2, b""))

    @mac_only
    def test_lsbom_reads_it(self):
        entries = self.entries(700)
        entries[3].size = 5 << 30
        checksum = bom.BomChecksum(b"to").value()
        link = Entry("./é", "", "symlink", 0o120755, 5, 2, b"to", 0, 80, checksum)
        entries.append(link)
        path = os.path.join(self.tmp, "Bom")
        for size in (256, 4):
            with patch.object(bom, "_KEYS_PER_NODE", size), open(path, "wb") as f:
                f.write(bom.write_bom(entries))
            out = subprocess.run(["/usr/bin/lsbom", path], capture_output=True)
            lines = out.stdout.decode().splitlines()
            self.assertEqual(len(lines), 702)
            found = [line for line in lines if line.startswith(("./f2\t", "./é"))]
            self.assertEqual(
                found,
                [
                    "./f2\t100644\t0/0\t5368709120\t2",
                    f"./é\t120755\t0/80\t2\t{checksum}\tto",
                ],
            )


class TestComponent(TempDirTest):
    def names(self, skip=()):
        return [(b.path, b.nested) for b in self.bundles(skip)]

    def bundles(self, skip=()):
        return find_bundles(self.root, scan_tree(self.root, skip))

    def test_find_bundles(self):
        self.bundle("A.app", CFBundleIdentifier="a", CFBundleVersion=3)
        self.bundle("A.app/Contents/X.xpc", CFBundleIdentifier="x")
        self.bundle("F.framework", "Resources/Info.plist", CFBundleIdentifier="f")
        self.bundle(
            "F.framework/Versions/B", "Resources/Info.plist", CFBundleIdentifier="f"
        )
        self.bundle("Flat.thing", "Info.plist", CFBundleIdentifier="t")
        self.bundle("folder", "Info.plist", CFBundleIdentifier="no")
        self.bundle("NoId.app", CFBundleName="no")
        self.write("Bad.app/Contents/Info.plist", b"junk")
        self.assertEqual(
            self.names(),
            [
                ("./A.app", False),
                ("./A.app/Contents/X.xpc", True),
                ("./F.framework", False),
                ("./Flat.thing", False),
            ],
        )
        self.assertEqual(
            self.bundles()[0].attributes, {"id": "a", "CFBundleVersion": "3"}
        )

    def test_install_size(self):
        # pkgbuild gave these sizes for the same files.
        for size, expected in ((1, 1), (1024, 1), (1025, 2), (4096, 4), (4097, 5)):
            self.write("f", b"x" * size)
            self.assertEqual(install_kbytes(scan_tree(self.root)), expected)
        os.unlink(os.path.join(self.root, "f"))
        self.assertEqual(install_kbytes(scan_tree(self.root)), 0)
        for i in range(40):
            os.mkdir(os.path.join(self.root, str(i)))
        self.assertEqual(install_kbytes(scan_tree(self.root)), 21)

    def test_install_size_leaves_out_attributes(self):
        # As pkgbuild does. A "._" file that belongs to nothing is a file.
        self.write("f", b"x" * 1024)
        self.write("._f", b"x" * 4096)
        self.assertEqual(install_kbytes(scan_tree(self.root)), 1)
        self.write("._g", b"x" * 4096)
        self.assertEqual(install_kbytes(scan_tree(self.root)), 5)

    def test_package_info(self):
        self.bundle("A.app", CFBundleIdentifier="a&b")
        self.bundle("A.app/Contents/N.app", CFBundleIdentifier="n")
        self.bundle("P.plugin", CFBundleIdentifier="p")
        entries = scan_tree(self.root)
        info = etree.fromstring(
            package_info("x.y", "1", entries, self.bundles(), ["postinstall"])
        )
        self.assertEqual(info.get("relocatable"), "false")
        self.assertEqual(info.find("payload").get("numberOfFiles"), str(len(entries)))
        ids = {e.tag: [b.get("id") for b in e] for e in info}
        self.assertEqual(ids["bundle-version"], ["a&b", "p"])
        self.assertEqual(ids["upgrade-bundle"], ["a&b", "p"])
        self.assertEqual(ids["strict-identifier"], ["a&b", "n"])
        self.assertEqual(ids["relocate"], [])
        self.assertEqual(info.find("scripts/postinstall").get("file"), "./postinstall")

    def test_info_file(self):
        path = os.path.join(self.tmp, "info")
        with open(path, "w") as f:
            f.write(
                '<pkg-info identifier="no" version="no" postinstall-action="restart">'
                '<payload installKBytes="9"/><bundle id="no" path="./no"/>'
                '<relocate><bundle id="no"/></relocate>'
                '<must-close><app id="q"/></must-close></pkg-info>'
            )
        raw = package_info("x.y", "1", scan_tree(self.root), info_file=path)
        info = etree.fromstring(raw)
        self.assertEqual(info.get("identifier"), "x.y")
        self.assertEqual(info.get("postinstall-action"), "restart")
        self.assertIsNone(info.get("relocatable"))
        self.assertEqual(len(info.findall("payload")), 1)
        self.assertEqual(info.find("must-close/app").get("id"), "q")
        self.assertNotIn(b'id="no"', raw)
        for text in ("junk", "<other/>"):
            with open(path, "w") as f:
                f.write(text)
            with self.assertRaises(XarError):
                package_info("x.y", "1", scan_tree(self.root), info_file=path)

    @posix_only
    def test_unreadable_items(self):
        os.mkfifo(os.path.join(self.root, "pipe"))
        with self.assertRaisesRegex(TreeError, "not a file, directory or link"):
            scan_tree(self.root)

    @mac_only
    def test_matches_pkgbuild(self):
        self.bundle("Applications/A.app", CFBundleIdentifier="a", CFBundleVersion="3")
        self.bundle("Applications/A.app/Contents/N.app", CFBundleIdentifier="n")
        self.write("Applications/A.app/Contents/MacOS/A", b"x" * 9999, 0o755)
        self.bundle("Library/P.plugin", CFBundleIdentifier="p")
        self.write("Library/.git/config")
        self.write("Library/é", b"1")
        os.symlink("é", os.path.join(self.root, "Library/link"))
        entries = scan_tree(self.root, (".git",))
        for entry in entries:
            st = os.lstat(entry.source)
            entry.uid, entry.gid = st.st_uid, st.st_gid
        ours, apple = (os.path.join(self.tmp, n) for n in ("o.pkg", "a.pkg"))
        write_package(ours, self.root, entries, "x.y", "1")
        plist = os.path.join(self.tmp, "c.plist")
        build = ["/usr/bin/pkgbuild", "--quiet", "--root", self.root]
        subprocess.run(
            [*build[:1], "--analyze", *build[2:], plist],
            check=True,
            capture_output=True,
        )
        with open(plist, "rb") as f:
            components = plistlib.load(f)
        for component in components:
            component["BundleIsRelocatable"] = False
        with open(plist, "wb") as f:
            plistlib.dump(components, f)
        subprocess.run(
            [*build, "--identifier", "x.y", "--version", "1", "--ownership", "preserve"]
            + ["--component-plist", plist, apple],
            check=True,
        )
        results = []
        for pkg in (ours, apple):
            subprocess.run(
                ["/usr/sbin/pkgutil", "--expand", pkg, pkg + ".x"], check=True
            )
            listed = subprocess.run(
                ["/usr/bin/lsbom", pkg + ".x/Bom"], check=True, capture_output=True
            ).stdout.splitlines()
            info = etree.parse(pkg + ".x/PackageInfo").getroot()
            # macOS may add attributes to new files, which pkgbuild keeps as "._" files.
            results.append(
                (
                    [line for line in listed if b"/._" not in line],
                    info.find("payload").get("installKBytes"),
                    {k: v for k, v in info.attrib.items() if k != "generator-version"},
                    sorted(
                        (e.getparent().tag, *sorted(e.attrib.items()))
                        for e in info.iter("bundle")
                    ),
                )
            )
        self.assertEqual(results[0], results[1])


class TestPkgCreatorOffMacOS(TempDirTest):
    def setUp(self):
        super().setUp()
        off = patch.object(pkgcreator, "is_mac", return_value=False)
        off.start()
        self.addCleanup(off.stop)
        self.write("Applications/f", b"hi", 0o600)
        self.write("Applications/dir/g", b"hi", 0o755)

    def run_processor(self, cls=PkgCreator, env=None, **request):
        processor = cls()
        processor.env = {"RECIPE_CACHE_DIR": self.tmp, **(env or {})}
        if cls is PkgCreator:
            processor.env["pkg_request"] = {
                "pkgroot": self.root,
                "pkgname": "Made-1.0",
                "id": "com.example.made",
                "version": "1.0",
                **request,
            }
        with (
            patch("subprocess.Popen", side_effect=AssertionError),
            patch("socket.socket", side_effect=AssertionError),
        ):
            processor.main()
        return processor.env

    @posix_only
    def test_builds_once(self):
        env = self.run_processor()
        self.assertTrue(env["new_package_request"])
        self.assertEqual(env["pkg_path"], os.path.join(self.tmp, "Made-1.0.pkg"))
        out, listed, info = self.expand(env["pkg_path"])
        self.assertEqual(info.get("identifier"), "com.example.made")
        self.assertEqual(listed["./Applications/f"][:4], (0o100600, 0, 0, 2))
        with gzip.open(os.path.join(out, "Payload")) as f:
            self.assertEqual(f.read(6), b"070707")
        self.assertFalse(self.run_processor()["new_package_request"])
        self.assertTrue(self.run_processor(version="1.1")["new_package_request"])
        self.assertEqual(
            sorted(os.listdir(self.tmp)), ["Made-1.0.pkg", "expanded", "root"]
        )

    @posix_only
    def test_chown_and_mode(self):
        env = self.run_processor(
            chown=[
                {"path": "/Applications", "user": "root", "group": "admin"},
                {
                    "path": "Applications/dir",
                    "user": 501,
                    "group": "staff",
                    "mode": "4711",
                },
                {"path": "Applications/f", "user": "_www", "group": 5, "mode": "0644"},
            ]
        )
        _, listed, _ = self.expand(env["pkg_path"])
        self.assertEqual(listed["."][:3], (0o41775, 0, 80))
        self.assertEqual(listed["./Applications"][1:3], (0, 80))
        # As on macOS, a mode applies to what a directory holds and not to itself.
        self.assertEqual(listed["./Applications/dir"][:3], (0o40755, 501, 20))
        self.assertEqual(listed["./Applications/dir/g"][:3], (0o104711, 501, 20))
        self.assertEqual(listed["./Applications/f"][:3], (0o100644, 70, 5))

    @posix_only
    def test_chown_everything(self):
        owner = {"path": "/", "user": "root", "group": "staff", "mode": "0775"}
        env = self.run_processor(chown=[owner])
        _, listed, _ = self.expand(env["pkg_path"])
        self.assertEqual(listed["."][:3], (0o41775, 0, 20))
        self.assertEqual(listed["./Applications"][:3], (0o40775, 0, 20))
        self.assertEqual(listed["./Applications/dir/g"][:3], (0o100775, 0, 20))

    @posix_only
    def test_scripts_and_arguments(self):
        scripts = os.path.join(self.tmp, "scripts")
        os.mkdir(scripts)
        path = os.path.join(scripts, "preinstall")
        with open(path, "w") as f:
            f.write("#!/bin/sh\n")
        with self.assertRaisesRegex(ProcessorError, "not executable"):
            self.run_processor(scripts=scripts)
        os.chmod(path, 0o755)
        arguments = ["--min-os-version", "13.0", "--install-location", "/opt"]
        env = self.run_processor(scripts=scripts, pkgbuild_args=arguments)
        out, _, info = self.expand(env["pkg_path"])
        self.assertEqual(info.get("minimumSystemVersion"), "13.0")
        self.assertEqual(info.get("install-location"), "/opt")
        self.assertIsNotNone(info.find("scripts/preinstall"))
        mode = os.stat(os.path.join(out, "Scripts", "preinstall")).st_mode
        self.assertEqual(stat.S_IMODE(mode), 0o755)

    @posix_only
    def test_refused_requests(self):
        os.symlink("dir", os.path.join(self.root, "Applications/link"))
        owner = {"user": "root", "group": "wheel"}
        for request, message in (
            ({"pkgroot": os.path.join(self.tmp, "none")}, "not a directory"),
            ({"id": "bad"}, "Invalid package id"),
            ({"pkgname": "../x"}, "Invalid package name"),
            ({"pkgtype": "bundle"}, "Unsupported pkgtype"),
            ({"pkgbuild_args": ["--sign", "me"]}, "--sign is only supported on macOS"),
            ({"pkgbuild_args": ["--min-os-version"]}, "needs a value"),
            ({"chown": [{**owner, "path": "nope"}]}, "does not exist"),
            ({"chown": [{**owner, "path": "Applications/../x"}]}, "not allowed"),
            ({"chown": [{**owner, "path": "Applications/link"}]}, "soft link"),
            ({"chown": [{**owner, "path": ""}]}, "Empty chown path"),
            ({"chown": [{**owner, "path": "Applications", "user": "me"}]}, "Unknown"),
            ({"chown": [{**owner, "path": "Applications", "group": -1}]}, "Invalid"),
            (
                {"chown": [{**owner, "path": "Applications", "mode": "9"}]},
                "Invalid mode",
            ),
        ):
            with self.subTest(request), self.assertRaisesRegex(
                ProcessorError, re.escape(message)
            ):
                self.run_processor(**request)
        self.assertEqual(os.listdir(self.tmp), ["root"])

    @posix_only
    def test_app_pkg_creator(self):
        self.bundle(
            "src/My.app", CFBundleIdentifier="com.my", CFBundleShortVersionString="2.0"
        )
        self.write("src/My.app/Contents/MacOS/My", b"run", 0o755)
        env = self.run_processor(
            AppPkgCreator, {"app_path": os.path.join(self.root, "src", "*.app")}
        )
        self.assertEqual(env["pkg_path"], os.path.join(self.tmp, "My-2.0.pkg"))
        _, listed, info = self.expand(env["pkg_path"])
        self.assertEqual(info.get("version"), "2.0")
        self.assertEqual(info.find("bundle").get("path"), "./Applications/My.app")
        self.assertEqual(
            listed["./Applications/My.app/Contents/MacOS/My"][:3], (0o100755, 0, 80)
        )

    def test_bad_existing_package_is_replaced(self):
        path = os.path.join(self.tmp, "Made-1.0.pkg")
        with open(path, "wb") as f:
            f.write(b"junk")
        with patch.object(PkgCreator, "python_build", return_value=path) as build:
            self.assertTrue(self.run_processor()["new_package_request"])
        build.assert_called_once()
        self.assertFalse(os.path.exists(path))

    def test_windows(self):
        with (
            patch.object(pkgcreator, "is_windows", return_value=True),
            self.assertRaisesRegex(ProcessorError, "not supported on Windows"),
        ):
            self.run_processor()


if __name__ == "__main__":
    unittest.main()
