#!/usr/local/autopkg/python
"""Tests for unpacking and packing payloads and flat packages in Python."""

import bz2
import gzip
import io
import lzma
import os
import shutil
import stat
import struct
import subprocess
import sys
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch

from autopkglib import ProcessorError
from autopkglib.applefmt.appledouble import write_appledouble
from autopkglib.applefmt.cpio import CpioError, extract_archive, write_archive
from autopkglib.applefmt.pkg import expand_flat_package, extract_xar, flatten_package
from autopkglib.applefmt.tree import TreeError, TreeWriter
from autopkglib.applefmt.xar import XarError, XarReader, XarWriter
from autopkglib.FlatPkgPacker import FlatPkgPacker
from autopkglib.FlatPkgUnpacker import FlatPkgUnpacker
from autopkglib.PkgExtractor import PkgExtractor
from autopkglib.PkgPayloadUnpacker import PkgPayloadUnpacker
from tests import get_processor_module

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "applefmt")
APPLEDOUBLE = b"\x00\x05\x16\x07" + b"\0" * 20
posix_only = unittest.skipIf(
    sys.platform == "win32", "needs POSIX symlinks and permission bits"
)
mac_only = unittest.skipUnless(sys.platform == "darwin", "needs macOS installer tools")


def member(name, mode=0o100644, data=b"", mtime=1577836800):
    """Return one odc cpio member."""
    raw = (name.encode() if isinstance(name, str) else name) + b"\0"
    head = b"070707%06o%06o%06o%06o%06o%06o%06o%011o%06o%011o"
    return head % (0, 1, mode, 0, 0, 1, 0, mtime, len(raw), len(data)) + raw + data


END = member("TRAILER!!!", 0)


def pbzx(data, chunk=1 << 24, raw=False):
    out = b"pbzx" + struct.pack(">Q", chunk)
    for i in range(0, len(data), chunk):
        part = data[i : i + chunk]
        stored = part if raw else lzma.compress(part)
        out += struct.pack(">QQ", len(part), len(stored)) + stored
    return out


def listing(root):
    """Map each path under root to its type, mode and contents."""
    found = {}
    for base, dirs, files in os.walk(root):
        for name in dirs + files:
            path = os.path.join(base, name)
            st = os.lstat(path)
            if stat.S_ISLNK(st.st_mode):
                what = ("link", os.readlink(path))
            elif stat.S_ISDIR(st.st_mode):
                what = ("dir", stat.S_IMODE(st.st_mode))
            else:
                with open(path, "rb") as f:
                    what = ("file", stat.S_IMODE(st.st_mode), f.read())
            found[os.path.relpath(path, root).replace(os.sep, "/")] = what
    return found


class TempDirTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = os.path.realpath(tmp.name)
        self.dest = os.path.join(self.tmp, "dest")
        os.mkdir(self.dest)

    def write(self, name, data):
        path = os.path.join(self.tmp, name)
        with open(path, "wb") as f:
            f.write(data)
        return path

    def extract(self, data, **kwargs):
        extract_archive(io.BytesIO(data), self.dest, **kwargs)
        return listing(self.dest)


class TestExtractArchive(TempDirTest):
    BODY = member(".", 0o40755) + member("./a", 0o40755) + member("./a/f", data=b"hi")

    def test_every_compression_gives_the_same_tree(self):
        plain = self.BODY + END
        for label, data in {
            "none": plain,
            "gzip": gzip.compress(plain),
            "bzip2": bz2.compress(plain),
            "pbzx": pbzx(plain),
            "pbzx, several chunks": pbzx(plain, chunk=50),
            "pbzx, stored chunks": pbzx(plain, chunk=50, raw=True),
        }.items():
            with self.subTest(label):
                found = self.extract(data)
                self.assertEqual(set(found), {"a", "a/f"})
                self.assertEqual(found["a/f"][2], b"hi")
                shutil.rmtree(os.path.join(self.dest, "a"))

    @posix_only
    def test_modes_links_and_times(self):
        found = self.extract(
            member("./ro", 0o40555)
            + member("./ro/x", 0o100755, b"x")
            + member("./suid", 0o104775, b"s")
            + member("./link", 0o120755, b"/Applications/Foo.app")
            + END
        )
        self.addCleanup(os.chmod, os.path.join(self.dest, "ro"), 0o755)
        self.assertEqual(found["ro"], ("dir", 0o555))
        self.assertEqual(found["ro/x"], ("file", 0o755, b"x"))
        # ditto drops setuid too.
        self.assertEqual(found["suid"], ("file", 0o775, b"s"))
        self.assertEqual(found["link"], ("link", "/Applications/Foo.app"))
        self.assertEqual(os.stat(os.path.join(self.dest, "ro/x")).st_mtime, 1577836800)

    def test_appledouble_companions_are_dropped_only_when_asked(self):
        data = (
            member("./f", data=b"f")
            + member("./._f", data=APPLEDOUBLE)
            + member("./._lonely", data=APPLEDOUBLE)
            + member("./g", data=b"g")
            + member("./._g", data=b"not metadata")
            + END
        )
        self.assertEqual(
            set(self.extract(data, drop_appledouble=True)),
            {"f", "._lonely", "g", "._g"},
        )
        self.assertIn("._f", self.extract(data))

    def test_appledouble_companions_with_a_signature_are_kept(self):
        """VirtualBox has such a file in its package."""
        signed = write_appledouble({"com.apple.cs.CodeSignature": b"signature"})
        other = write_appledouble({"com.apple.quarantine": b"x"})
        data = (
            member("./f")
            + member("./._f", data=signed)
            + member("./g")
            + member("./._g", data=other)
            + member("./h")
            + member("./._h", data=signed[:30])
            + END
        )
        found = self.extract(data, drop_appledouble=True)
        self.assertEqual(set(found), {"f", "._f", "g", "h"})
        self.assertEqual(found["._f"][2], signed)

    def test_later_archives_merge_into_the_same_tree(self):
        self.extract(member("./a", 0o40755) + member("./a/f", data=b"old") + END)
        found = self.extract(
            member("./a", 0o40755) + member("./a/f", data=b"new") + member("./b") + END
        )
        self.assertEqual(found["a/f"][2], b"new")
        self.assertEqual(set(found), {"a", "a/f", "b"})

    def test_bad_archives_raise(self):
        odd = member("./a", data=b"hi")
        for label, data, message in (
            ("empty", b"", "not a cpio archive"),
            ("no trailer", self.BODY, "cut off"),
            ("short data", member("./f", data=b"hello")[:-2], "cut off"),
            ("newc", b"070701" + b"0" * 104, "newc"),
            ("signs in a number", b"070707" + b"-00001" + odd[12:] + END, "number"),
            ("empty name", member("") + END, "name"),
            ("device", member("./dev", 0o20644) + END, "type"),
            ("dot dot", member("../esc") + END, "Unsafe"),
            ("inner dot dot", member("./a/../../esc") + END, "Unsafe"),
            ("nul in name", member("./a\0b") + END, "name"),
            ("bad gzip", gzip.compress(self.BODY + END)[:-12], "Cannot read"),
            ("bad pbzx", pbzx(self.BODY + END)[:-6], "Cannot read"),
            ("pbzx junk", b"pbzx" + b"\0" * 8 + b"\xff" * 40, "Cannot read"),
            ("apple archive", b"AA01" + b"\0" * 40, "Apple Archive"),
            ("file under a file", member("./a") + member("./a/b") + END, "a"),
        ):
            with self.subTest(label), self.assertRaisesRegex(CpioError, message):
                self.extract(data)
        self.assertEqual(os.listdir(self.tmp), ["dest"])

    def test_pbzx_chunk_may_not_exceed_its_declared_size(self):
        big = lzma.compress(b"\0" * 5_000_000)
        data = b"pbzx" + struct.pack(">QQQ", 1 << 24, 100, len(big)) + big
        with self.assertRaisesRegex(CpioError, "Cannot read"):
            self.extract(data)

    def test_absolute_names_stay_inside_the_destination(self):
        self.assertEqual(set(self.extract(member("/abs/f") + END)), {"abs", "abs/f"})

    @posix_only
    def test_nothing_is_written_through_links(self):
        outside = os.path.join(self.tmp, "outside")
        os.mkdir(outside)
        link = member("./l", 0o120755, outside.encode())
        cases = {
            "link then file": link + member("./l/f", data=b"x") + END,
            "file then link": member("./l/f", data=b"x") + link + END,
        }
        for label, data in cases.items():
            with self.subTest(label), self.assertRaises(CpioError):
                self.extract(data)
            self.assertEqual(os.listdir(outside), [])
            shutil.rmtree(os.path.join(self.dest, "l"))
        self.extract(link + END)
        for data in (member("./l/f", data=b"x"), member("./l/d", 0o40755)):
            with self.assertRaisesRegex(CpioError, "outside"):
                self.extract(data + END)
        # The name itself may be a link: it is replaced, not followed.
        self.assertEqual(self.extract(member("./l", data=b"x") + END)["l"][0], "file")
        self.assertEqual(os.listdir(outside), [])


class TestTreeWriter(TempDirTest):
    def test_too_many_folders_are_refused(self):
        with self.assertRaisesRegex(TreeError, "in more than"):
            TreeWriter(self.dest).add_directory("a/" * 1500, 0o755)

    def test_drive_and_backslash_names_are_refused_on_windows(self):
        with patch("autopkglib.applefmt.tree.os.sep", "\\"):
            for name in ("a\\..\\..\\b", "C:x"):
                with self.subTest(name), self.assertRaisesRegex(TreeError, "Unsafe"):
                    TreeWriter(self.dest).add_directory(name, 0o755)


class TestExpandFlatPackage(TempDirTest):
    def test_scripts_are_expanded_and_the_payload_is_left(self):
        shutil.rmtree(self.dest)
        expand_flat_package(os.path.join(FIXTURES, "product.pkg"), self.dest)
        found = listing(self.dest)
        self.assertEqual(found["component.pkg/Scripts"][0], "dir")
        self.assertIn(b"exit 0", found["component.pkg/Scripts/postinstall"][2])
        self.assertEqual(found["component.pkg/Payload"][2][:2], b"\x1f\x8b")
        self.assertIn("Distribution", found)

    def test_skip_payload_keeps_scripts_packed(self):
        extract_xar(os.path.join(FIXTURES, "component.pkg"), self.dest, "Payload")
        self.assertEqual(set(listing(self.dest)), {"Bom", "PackageInfo", "Scripts"})
        self.assertEqual(listing(self.dest)["Scripts"][0], "file")

    def test_corrupt_member_raises(self):
        with open(os.path.join(FIXTURES, "component.pkg"), "rb") as f:
            data = bytearray(f.read())
        with XarReader(os.path.join(FIXTURES, "component.pkg")) as r:
            data[r.heap_start + r.entry("Payload").data.offset + 5] ^= 1
        path = self.write("bad.pkg", bytes(data))
        with self.assertRaisesRegex(Exception, "checksum mismatch"):
            extract_xar(path, self.dest)

    def test_member_larger_than_declared_raises(self):
        path = os.path.join(self.tmp, "x.xar")
        with XarWriter(path) as w:
            w.add_bytes("f", b"\0" * 100_000)
        with XarReader(path) as r:
            entry = r.entry("f")
            entry.data.size = 10
            with self.assertRaisesRegex(Exception, "size"):
                r.extract(entry, io.BytesIO())

    @mac_only
    def test_same_as_pkgutil_and_xar(self):
        for name in ("component.pkg", "product.pkg"):
            pkg = os.path.join(FIXTURES, name)
            ours, apple = (os.path.join(self.tmp, d + name) for d in ("o", "a"))
            expand_flat_package(pkg, ours)
            subprocess.run(["/usr/sbin/pkgutil", "--expand", pkg, apple], check=True)
            self.assertEqual(listing(ours), listing(apple))
            ours, apple = ours + "x", apple + "x"
            os.mkdir(ours)
            os.mkdir(apple)
            extract_xar(pkg, ours, "Payload")
            subprocess.run(
                ["/usr/bin/xar", "-x", "-C", apple, "-f", pkg, "--exclude", "Payload"],
                check=True,
            )
            self.assertEqual(listing(ours), listing(apple))

    @mac_only
    def test_same_as_ditto(self):
        root = os.path.join(self.tmp, "root")
        os.makedirs(os.path.join(root, "Applications/Foo.app/Contents"))
        os.makedirs(os.path.join(root, "usr/bin"), 0o775)
        for name, mode in (
            ("Applications/Foo.app/Contents/x", 0o644),
            ("usr/bin/y", 0o755),
        ):
            with open(os.path.join(root, name), "w") as f:
                f.write(name)
            os.chmod(os.path.join(root, name), mode)
        os.symlink("/usr/bin/y", os.path.join(root, "usr/bin/z"))
        subprocess.run(
            [
                "/usr/bin/xattr",
                "-w",
                "com.example.a",
                "b",
                os.path.join(root, "usr/bin/y"),
            ],
            check=True,
        )
        pkg = os.path.join(self.tmp, "t.pkg")
        subprocess.run(
            [
                "/usr/bin/pkgbuild",
                "--quiet",
                "--root",
                root,
                "--identifier",
                "a.b",
                pkg,
            ],
            check=True,
        )
        extract_xar(pkg, self.dest)
        payload = os.path.join(self.dest, "Payload")
        ours, apple = (os.path.join(self.tmp, d) for d in ("ours", "apple"))
        os.mkdir(ours)
        with open(payload, "rb") as f:
            extract_archive(f, ours, drop_appledouble=True)
        subprocess.run(["/usr/bin/ditto", "-x", "-z", payload, apple], check=True)
        self.assertEqual(listing(ours), listing(apple))


class TestFlatten(TempDirTest):
    """flatten_package undoes expand_flat_package, as pkgutil's options do."""

    def expanded(self, name):
        source = os.path.join(self.tmp, "ex-" + name)
        expand_flat_package(os.path.join(FIXTURES, name), source)
        return source

    def test_round_trip(self):
        for name in ("component.pkg", "product.pkg"):
            with self.subTest(name):
                source = self.expanded(name)
                script = [p for p in listing(source) if p.endswith("postinstall")][0]
                with open(os.path.join(source, script), "a") as f:
                    f.write("# edited\n")
                pkg = self.write("flat-" + name, b"an older file")
                flatten_package(source, pkg)
                again = os.path.join(self.tmp, "again-" + name)
                expand_flat_package(pkg, again)
                self.assertEqual(listing(again), listing(source))

    def test_layout(self):
        source = self.expanded("component.pkg")
        pkg = os.path.join(self.tmp, "flat.pkg")
        flatten_package(source, pkg)
        with XarReader(pkg) as r:
            self.assertEqual(r.entries()[-1].name, "PackageInfo")
            for name in ("Payload", "Scripts"):
                self.assertEqual(
                    r.entry(name).data.encoding, "application/octet-stream"
                )
            self.assertEqual(r.entry("Bom").data.encoding, "application/x-gzip")

    @posix_only
    def test_every_scripts_member_is_an_archive(self):
        source = self.expanded("product.pkg")
        for folder in ("Scripts", "Resources/Scripts"):
            os.makedirs(os.path.join(source, folder))
            self.write(f"ex-product.pkg/{folder}/run", b"hi")
            os.chmod(os.path.join(source, folder), 0o775)
        pkg = os.path.join(self.tmp, "flat.pkg")
        flatten_package(source, pkg)
        again = os.path.join(self.tmp, "again")
        expand_flat_package(pkg, again)
        self.assertEqual(listing(again), listing(source))
        for folder in ("Scripts", "Resources/Scripts"):
            mode = os.stat(os.path.join(again, folder)).st_mode
            self.assertEqual(stat.S_IMODE(mode), 0o775)

    def test_scripts_archive_is_reproducible(self):
        source = os.path.join(self.expanded("component.pkg"), "Scripts")
        first, second = io.BytesIO(), io.BytesIO()
        write_archive(source, first)
        write_archive(source, second)
        self.assertEqual(first.getvalue(), second.getvalue())

    @posix_only
    def test_links_are_followed_inside_the_source_only(self):
        source = self.expanded("component.pkg")
        os.makedirs(os.path.join(source, "Resources/en.lproj"))
        self.write("ex-component.pkg/Resources/en.lproj/w", b"hi")
        os.symlink("en.lproj", os.path.join(source, "Resources/link"))
        os.symlink("postinstall", os.path.join(source, "Scripts/alias"))
        pkg = os.path.join(self.tmp, "flat.pkg")
        flatten_package(source, pkg)
        expand_flat_package(pkg, os.path.join(self.tmp, "again"))
        found = listing(os.path.join(self.tmp, "again"))
        self.assertEqual(found["Resources/link/w"][2], b"hi")
        self.assertEqual(found["Scripts/alias"], ("link", "postinstall"))

        for target, message in ((FIXTURES, "outside"), (".", "itself"), ("no", "no")):
            with self.subTest(target), self.assertRaisesRegex(XarError, message):
                os.unlink(os.path.join(source, "Resources/link"))
                os.symlink(target, os.path.join(source, "Resources/link"))
                flatten_package(source, pkg)

    def test_missing_source_leaves_the_destination_alone(self):
        pkg = self.write("old.pkg", b"old")
        with self.assertRaises(XarError):
            flatten_package(os.path.join(self.tmp, "missing"), pkg)
        with open(pkg, "rb") as f:
            self.assertEqual(f.read(), b"old")
        self.assertEqual(sorted(os.listdir(self.tmp)), ["dest", "old.pkg"])

    @mac_only
    def test_macos_tools_read_the_result(self):
        for name in ("component.pkg", "product.pkg"):
            source = self.expanded(name)
            ours, apple = (os.path.join(self.tmp, d + name) for d in ("o", "a"))
            flatten_package(source, ours)
            subprocess.run(
                ["/usr/sbin/pkgutil", "--flatten", source, apple], check=True
            )
            trees = []
            for pkg in (ours, apple):
                subprocess.run(
                    ["/usr/sbin/pkgutil", "--expand", pkg, pkg + ".x"], check=True
                )
                trees.append(listing(pkg + ".x"))
            self.assertEqual(trees[0], trees[1])
            subprocess.run(
                ["/usr/sbin/installer", "-pkginfo", "-pkg", ours],
                check=True,
                stdout=subprocess.DEVNULL,
            )


class TestProcessorsOffMacOS(TempDirTest):
    """The processors use the Python code when macOS's tools aren't there."""

    def run_processor(self, cls, env):
        module = get_processor_module(cls)
        p = cls()
        p.env = env
        with (
            patch.object(module, "is_mac", return_value=False),
            patch.object(module.subprocess, "Popen", side_effect=AssertionError),
            patch.object(p, "output"),
        ):
            p.main()

    def test_flatpkgunpacker(self):
        self.write("dest/old", b"")
        env = {
            "flat_pkg_path": os.path.join(FIXTURES, "component.pkg"),
            "destination_path": self.dest,
        }
        self.run_processor(FlatPkgUnpacker, env)
        found = listing(self.dest)
        self.assertEqual(found["Scripts"][0], "dir")
        self.assertNotIn("old", found)

        self.write("dest/old", b"")
        self.run_processor(
            FlatPkgUnpacker, {**env, "skip_payload": True, "purge_destination": True}
        )
        self.assertEqual(set(listing(self.dest)), {"Bom", "PackageInfo", "Scripts"})

    def test_payload_unpacker_after_flat_unpacker(self):
        self.run_processor(
            FlatPkgUnpacker,
            {
                "flat_pkg_path": os.path.join(FIXTURES, "component.pkg"),
                "destination_path": self.dest,
            },
        )
        out = os.path.join(self.tmp, "out")
        self.run_processor(
            PkgPayloadUnpacker,
            {
                "pkg_payload_path": os.path.join(self.dest, "Payload"),
                "destination_path": out,
            },
        )
        self.assertEqual(listing(out)["a.txt"][2], b"hi")

    def test_flatpkgpacker(self):
        source = os.path.join(self.tmp, "ex")
        expand_flat_package(os.path.join(FIXTURES, "component.pkg"), source)
        pkg = os.path.join(self.tmp, "flat.pkg")
        self.run_processor(
            FlatPkgPacker, {"source_flatpkg_dir": source, "destination_pkg": pkg}
        )
        with XarReader(pkg) as r:
            self.assertEqual(r.entry("Scripts").type, "file")

    def test_pkgextractor(self):
        os.makedirs(os.path.join(self.tmp, "B.pkg/Contents"))
        self.write(
            "B.pkg/Contents/Info.plist",
            b'<plist version="1.0"><dict><key>IFPkgFlagDefaultLocation</key>'
            b"<string>/Applications</string></dict></plist>",
        )
        self.write(
            "B.pkg/Contents/Archive.pax.gz",
            gzip.compress(member("./f", data=b"x") + END),
        )
        root = os.path.join(self.tmp, "root")
        self.run_processor(
            PkgExtractor,
            {"pkg_path": os.path.join(self.tmp, "B.pkg"), "extract_root": root},
        )
        self.assertEqual(listing(root)["Applications/f"][2], b"x")

    def test_errors_are_processor_errors(self):
        bad = self.write("bad", b"nonsense")
        for cls, env in (
            (FlatPkgPacker, {"source_flatpkg_dir": bad, "destination_pkg": bad + "p"}),
            (FlatPkgUnpacker, {"flat_pkg_path": bad, "destination_path": self.dest}),
            (
                PkgPayloadUnpacker,
                {"pkg_payload_path": bad, "destination_path": self.dest},
            ),
            (
                PkgPayloadUnpacker,
                {"pkg_payload_path": bad + "x", "destination_path": self.dest},
            ),
        ):
            with self.subTest(cls), self.assertRaisesRegex(ProcessorError, "bad"):
                self.run_processor(cls, env)


if __name__ == "__main__":
    unittest.main()
