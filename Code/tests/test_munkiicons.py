#!/usr/local/autopkg/python
"""Tests for autopkglib.munkiicons."""

import io
import os
import plistlib
import shutil
import struct
import sys
import tempfile
import unittest
from contextlib import nullcontext
from unittest.mock import patch

from autopkglib import munkiicons
from autopkglib.applefmt.cpio import write_archive
from autopkglib.applefmt.dmg import Volume
from autopkglib.applefmt.xar import XarWriter
from autopkglib.munkiicons import IconError, extract_icon


def png(height: int, note: bytes = b"") -> bytes:
    header = struct.pack(">I4sII", 13, b"IHDR", height, height)
    return b"\x89PNG\r\n\x1a\n" + header + note


def icns(*images: tuple[bytes, bytes]) -> bytes:
    body = b"".join(
        kind + struct.pack(">I", len(data) + 8) + data for kind, data in images
    )
    return b"icns" + struct.pack(">I", len(body) + 8) + body


class TestBestImage(unittest.TestCase):
    """Which image is taken from an icon file."""

    def check(self, images: list[tuple[bytes, int]], expected: bytes) -> None:
        icon = icns(*((kind, png(height, kind)) for kind, height in images))
        with self.subTest(images=images):
            self.assertTrue(munkiicons._best_png(icon).endswith(expected))

    def test_choice(self):
        # The exact height is best, and then the one that is not doubled.
        self.check([(b"ic14", 512), (b"ic09", 512), (b"ic10", 1024)], b"ic09")
        self.check([(b"ic10", 1024), (b"ic14", 512), (b"ic08", 256)], b"ic14")
        # Then the smallest of the larger ones.
        self.check([(b"ic07", 128), (b"ic10", 1024)], b"ic10")
        self.check([(b"ic10", 600), (b"abcd", 2048), (b"efgh", 1024)], b"efgh")
        # Then the largest of the smaller ones.
        self.check([(b"ic13", 256), (b"ic08", 256), (b"ic07", 128)], b"ic13")

    def test_other_formats_are_passed_over(self):
        old = (b"it32", b"\0" * 100)
        icon = icns(old, (b"ic09", b"\0\0\0\x0cjP  \r\n\x87\n"), (b"ic07", png(128)))
        self.assertEqual(munkiicons._best_png(icon), png(128))
        with self.assertRaisesRegex(IconError, "no PNG images"):
            munkiicons._best_png(icns(old))

    def test_damaged(self):
        for icon, reason in (
            (b"", "not an icns"),
            (png(512), "not an icns"),
            (icns((b"ic09", png(512)))[:-1], "damaged"),
            (b"icns\0\0\0\x10ic09\0\0\0\0", "damaged"),
        ):
            with self.subTest(icon=icon[:12]):
                with self.assertRaisesRegex(IconError, reason):
                    munkiicons._best_png(icon)


@unittest.skipIf(sys.platform == "win32", "Needs macOS or Linux")
class TestExtractIcon(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder)
        self.root = os.path.join(self.folder, "root")
        self.work = os.path.join(self.folder, "work")
        os.mkdir(self.root)
        os.mkdir(self.work)

    def app(self, path: str, icon: str = "App.icns", **info: object) -> bytes:
        """Make an app, and return the image that its icon has."""
        contents = os.path.join(self.root, path, "Contents")
        os.makedirs(os.path.join(contents, "Resources"))
        with open(os.path.join(contents, "Info.plist"), "wb") as f:
            plistlib.dump(info or {"CFBundleIconFile": "App"}, f)
        image = png(512, path.encode())
        with open(os.path.join(contents, "Resources", icon), "wb") as f:
            f.write(icns((b"ic09", image)))
        return image

    def from_image(self, **pkginfo: object) -> bytes:
        volume = Volume(self.root, sorted(os.listdir(self.root)))
        with patch.object(
            munkiicons, "unpacked_image", return_value=nullcontext(volume)
        ):
            return extract_icon("Test.dmg", pkginfo, self.work)

    def items(self, *names: str) -> list[dict]:
        return [{"source_item": name} for name in names]

    def package(self, path: str, *components: str) -> str:
        """Make a package with what is in root as the payload of each component."""
        payload = io.BytesIO()
        write_archive(self.root, payload)
        with XarWriter(path) as writer:
            for name in components:
                if name:
                    writer.add_directory(name)
                writer.add_bytes(os.path.join(name, "Payload"), payload.getvalue())
        return path

    def test_app(self):
        image = self.app("A.app")
        self.app("B.app")
        self.assertEqual(self.from_image(items_to_copy=self.items("A.app")), image)

    def test_names_of_the_icon_file(self):
        for number, (icon, info) in enumerate(
            (
                ("App.icns", {"CFBundleIconFile": "App.icns"}),
                ("App.icns", {"CFBundleIconFile": "app"}),
                ("Named.icns", {"CFBundleIconName": "Named"}),
                ("v1 beta.icns", {"CFBundleIconFile": "v1 beta"}),
            )
        ):
            with self.subTest(info=info):
                name = f"{number}.app"
                image = self.app(name, icon, **info)
                self.assertEqual(self.from_image(items_to_copy=self.items(name)), image)

    def test_folder_of_apps(self):
        self.app("Suite/A.app", CFBundleName="has no icon")
        image = self.app("Suite/B.app")
        self.app("Suite/C.app")
        self.assertEqual(self.from_image(items_to_copy=self.items("Suite")), image)

    def test_nothing_with_an_icon(self):
        self.app("A.app", CFBundleIconFile="Other")
        self.app("B.app", CFBundleIconFile="../../../outside")
        os.mkdir(os.path.join(self.root, "empty"))
        for name in ("A.app", "B.app", "empty"):
            with self.subTest(name=name):
                with self.assertRaisesRegex(IconError, "no app with an icon file"):
                    self.from_image(items_to_copy=self.items(name))

    def test_package(self):
        image = self.app("Applications/A.app")
        for components in (("",), ("a.pkg",)):
            with self.subTest(components=components):
                path = os.path.join(self.folder, f"{len(components[0])}.pkg")
                self.package(path, *components)
                self.assertEqual(extract_icon(path, {}, self.work), image)
        self.assertEqual(os.listdir(self.work), [])

    def test_package_with_several_apps(self):
        self.app("Applications/A.app")
        path = self.package(os.path.join(self.folder, "a.pkg"), "a.pkg", "b.pkg")
        with self.assertRaisesRegex(IconError, "2 apps with an icon"):
            extract_icon(path, {}, self.work)

    def test_package_on_a_disk_image(self):
        image = self.app("Applications/A.app")
        path = self.package(os.path.join(self.folder, "a.pkg"), "")
        os.rename(path, os.path.join(self.root, "a.pkg"))
        self.assertEqual(self.from_image(), image)
        self.assertEqual(self.from_image(package_path="a.pkg"), image)

    def test_packages_that_cannot_be_read(self):
        path = os.path.join(self.folder, "bad.pkg")
        with self.assertRaises(IconError):
            extract_icon(path, {}, self.work)
        with XarWriter(path) as writer:
            writer.add_bytes("Payload", b"YAA1 is an Apple Archive")
        with self.assertRaises(IconError):
            extract_icon(path, {}, self.work)
        self.assertEqual(os.listdir(self.work), [])


if __name__ == "__main__":
    unittest.main()
