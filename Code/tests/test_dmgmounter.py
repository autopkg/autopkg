#!/usr/local/autopkg/python
#
# Copyright 2026 Elliot Jordan
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from autopkglib import ProcessorError
from autopkglib.applefmt.dmg import DiskImageError, Volume, keep_images
from autopkglib.Copier import Copier
from autopkglib.DmgMounter import DmgMounter
from autopkglib.FileFinder import FileFinder
from tests import get_processor_module
from tests.test_applefmt_dmg import has_7zip
from tests.test_autopkglib import ignores_case


class TestDmgMounterPathConfinement(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.mount_point = os.path.join(self.tmpdir, "mount")
        self.outside_dir = os.path.join(self.tmpdir, "outside")
        os.makedirs(self.mount_point)
        os.makedirs(self.outside_dir)
        self.processor = DmgMounter()

    def tearDown(self):
        shutil.rmtree(self.tmpdir)

    def _symlink_or_skip(self, target, link_name):
        try:
            os.symlink(target, link_name)
        except (AttributeError, NotImplementedError, OSError) as err:
            self.skipTest(f"symlink creation is unavailable: {err}")

    def test_parse_path_for_dmg_detects_windows_separator(self):
        dmg_path = r"C:\path\to\test.dmg\TestApp.app"

        result = self.processor.parsePathForDMG(dmg_path)

        self.assertEqual(result, (r"C:\path\to\test.dmg", ".dmg\\", "TestApp.app"))

    def test_path_in_mount_accepts_child_path(self):
        self.assertEqual(
            self.processor.path_in_mount(self.mount_point, "App/Test.app"),
            os.path.join(self.mount_point, "App", "Test.app"),
        )

    @unittest.skipIf(ignores_case(), "The disk ignores case by itself")
    def test_path_in_mount_with_the_wrong_case(self):
        app = os.path.join(self.mount_point, "AFFiNE.app")
        os.makedirs(os.path.join(app, "Contents"))
        self.processor.env = {}
        find = self.processor.path_in_mount
        self.assertEqual(find(self.mount_point, "Affine.app"), app)
        self.assertEqual(
            find(self.mount_point, "Affine.app/contents/x"), f"{app}/Contents/x"
        )
        _, matches = self.processor.glob_paths_in_mount(self.mount_point, "affine.app")
        self.assertEqual(matches, [app])
        # A link that leads out of the image is still refused.
        os.symlink(self.outside_dir, os.path.join(self.mount_point, "Link"))
        with self.assertRaises(ProcessorError):
            find(self.mount_point, "link/outside.pkg")

    def test_path_in_mount_rejects_parent_reference(self):
        with self.assertRaises(ProcessorError):
            self.processor.path_in_mount(self.mount_point, "../outside.pkg")

    def test_path_in_mount_rejects_normalized_parent_reference(self):
        with self.assertRaises(ProcessorError):
            self.processor.path_in_mount(self.mount_point, "dir/../../outside.pkg")

    def test_path_in_mount_rejects_absolute_inner_path(self):
        with self.assertRaises(ProcessorError):
            self.processor.path_in_mount(self.mount_point, "/outside.pkg")

    def test_path_in_mount_rejects_symlink_escape(self):
        link_path = os.path.join(self.mount_point, "link")
        self._symlink_or_skip(self.outside_dir, link_path)

        with self.assertRaises(ProcessorError):
            self.processor.path_in_mount(self.mount_point, "link/outside.pkg")

    def test_glob_paths_in_mount_accepts_matches_inside_mount(self):
        pkg_path = os.path.join(self.mount_point, "Inside.pkg")
        with open(pkg_path, "w", encoding="utf-8"):
            pass

        pattern, matches = self.processor.glob_paths_in_mount(self.mount_point, "*.pkg")

        self.assertEqual(pattern, os.path.join(self.mount_point, "*.pkg"))
        self.assertEqual(matches, [pkg_path])

    def test_glob_paths_in_mount_rejects_symlink_match_escape(self):
        outside_pkg = os.path.join(self.outside_dir, "Outside.pkg")
        with open(outside_pkg, "w", encoding="utf-8"):
            pass
        link_path = os.path.join(self.mount_point, "Linked.pkg")
        self._symlink_or_skip(outside_pkg, link_path)

        with self.assertRaises(ProcessorError):
            self.processor.glob_paths_in_mount(self.mount_point, "*.pkg")

    @unittest.skipUnless(sys.platform == "darwin", "Requires macOS")
    def test_dmg_has_sla_wraps_launch_error(self):
        with patch("subprocess.Popen", side_effect=OSError(2, "missing")):
            with self.assertRaisesRegex(ProcessorError, "hdiutil execution failed"):
                self.processor.dmg_has_sla("/path/to/test.dmg")

    def test_unmount_if_mounted_skips_when_not_mounted(self):
        self.processor.unmount_if_mounted("/not/mounted.dmg")

    def test_unmount_if_mounted_calls_unmount_when_mounted(self):
        self.processor.mounts["/path/to/image.dmg"] = self.mount_point
        with patch.object(self.processor, "unmount") as mock_unmount:
            self.processor.unmount_if_mounted("/path/to/image.dmg")
        mock_unmount.assert_called_once_with("/path/to/image.dmg")

    def test_unmount_if_mounted_preserves_unmount_error(self):
        self.processor.mounts["/path/to/image.dmg"] = self.mount_point
        unmount_error = ProcessorError("detach failed")
        with patch.object(self.processor, "unmount", side_effect=unmount_error):
            with self.assertRaises(ProcessorError) as ctx:
                self.processor.unmount_if_mounted("/path/to/image.dmg")
        self.assertIs(ctx.exception, unmount_error)


FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "dmg")


@unittest.skipIf(sys.platform == "win32", "Disk images are not supported on Windows")
@patch.object(get_processor_module("DmgMounter"), "is_mac", return_value=False)
class TestUnpackInsteadOfMount(unittest.TestCase):
    """What DmgMounter does where there is no hdiutil."""

    def setUp(self):
        self.cache = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.cache)
        self.processor = DmgMounter(data={"RECIPE_CACHE_DIR": self.cache})

    def fake_unpack(self, _path, destination):
        """Unpack an image with a read-only folder and a link that leads outside."""
        root = os.path.join(destination, "Volume")
        os.makedirs(os.path.join(root, "locked"))
        with open(os.path.join(root, "locked", "file"), "w"):
            pass
        os.symlink("/", os.path.join(root, "link"))
        os.chmod(os.path.join(root, "locked"), 0o500)
        return Volume(root, ["link", "locked"])

    def test_mount_and_unmount_repeatedly(self, _is_mac):
        with patch("autopkglib.applefmt.dmg.unpack_image", self.fake_unpack):
            for _ in range(2):
                root = self.processor.mount("a.dmg")
                self.assertTrue(os.path.exists(os.path.join(root, "locked", "file")))
                self.assertEqual(os.path.commonpath([root, self.cache]), self.cache)
                with self.assertRaisesRegex(ProcessorError, "already mounted"):
                    self.processor.mount("a.dmg")
                self.processor.unmount("a.dmg")
                self.assertEqual(os.listdir(self.cache), [])
        with self.assertRaisesRegex(ProcessorError, "is not mounted"):
            self.processor.unmount("a.dmg")

    def test_steps_of_a_recipe_share_an_image(self, _is_mac):
        image = os.path.join(self.cache, "a.dmg")
        with open(image, "w"):
            pass
        with patch("autopkglib.applefmt.dmg.unpack_image", self.fake_unpack):
            with keep_images(self.cache):
                roots = set()
                for processor in (self.processor, DmgMounter(data={})):
                    roots.add(processor.mount(image))
                    processor.unmount(image)
                self.assertEqual(len(roots), 1)
        self.assertEqual(os.listdir(self.cache), ["a.dmg"])

    def test_failure_leaves_nothing(self, _is_mac):
        def fail(path, destination):
            self.fake_unpack(path, destination)
            raise DiskImageError("no reason")

        with patch("autopkglib.applefmt.dmg.unpack_image", fail):
            with self.assertRaisesRegex(
                ProcessorError, "unpacking a.dmg failed: no reason"
            ):
                self.processor.mount("a.dmg")
        self.assertEqual(os.listdir(self.cache), [])
        self.assertEqual(self.processor.mounts, {})

    def test_no_cache_folder(self, _is_mac):
        self.processor.env = {}
        with patch("autopkglib.applefmt.dmg.unpack_image", self.fake_unpack):
            root = self.processor.mount("a.dmg")
            self.processor.unmount("a.dmg")
        self.assertFalse(os.path.exists(root))

    def test_windows_is_refused(self, _is_mac):
        with patch.object(
            get_processor_module("DmgMounter"), "is_windows", return_value=True
        ):
            with self.assertRaisesRegex(ProcessorError, "only supported on macOS"):
                self.processor.mount("a.dmg")

    def test_processors_read_from_an_image(self, _is_mac):
        if not has_7zip():
            self.skipTest("Requires 7-Zip 25.01 or later")
        image = os.path.join(FIXTURES, "hfs-zlib.dmg")
        copy = os.path.join(self.cache, "copy")
        env = {
            "RECIPE_CACHE_DIR": self.cache,
            "source_path": f"{image}/Folder/a.*",
            "destination_path": copy,
        }
        Copier(data=env).main()
        with open(copy) as f:
            self.assertEqual(f.read(), "hello\n")
        finder = FileFinder(
            data={
                "RECIPE_CACHE_DIR": self.cache,
                "find_method": "glob",
                "pattern": f"{image}/Fold*/r?n",
            }
        )
        finder.main()
        self.assertEqual(finder.env["dmg_found_filename"], "Folder/run")
        self.assertEqual(os.listdir(self.cache), ["copy"])


if __name__ == "__main__":
    unittest.main()
