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
import plistlib
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from autopkglib import ProcessorError
from autopkglib.MunkiInfoCreator import MunkiInfoCreator
from tests import get_processor_module

creator_module = get_processor_module(MunkiInfoCreator)
COMPONENT_PKG = os.path.join(
    os.path.dirname(__file__), "fixtures", "applefmt", "component.pkg"
)


class TestMunkiInfoCreator(unittest.TestCase):
    """Test class for MunkiInfoCreator Processor."""

    def setUp(self):
        self.processor = MunkiInfoCreator()
        mac = patch.object(creator_module, "is_mac", return_value=True)
        mac.start()
        self.addCleanup(mac.stop)
        # A dmg path avoids the pkg-to-temp-directory copy in main().
        self.processor.env = {"pkg_path": "/munki/repo/pkgs/Test.dmg"}

    def _mock_makepkginfo(self, stdout, stderr=b"", returncode=0):
        """Patch subprocess.Popen so makepkginfo returns canned output."""
        proc = MagicMock()
        proc.communicate.return_value = (stdout, stderr)
        proc.returncode = returncode
        return patch("subprocess.Popen", return_value=proc)

    def test_valid_output_is_parsed(self):
        """A well-formed pkginfo plist should populate munki_info."""
        pkginfo = plistlib.dumps({"name": "Test", "version": "1.0"})

        with self._mock_makepkginfo(pkginfo):
            with patch.object(self.processor, "output"):
                self.processor.main()

        self.assertEqual(self.processor.env["munki_info"]["name"], "Test")

    def test_unparseable_output_raises_processor_error(self):
        """Malformed makepkginfo output should raise ProcessorError."""
        with self._mock_makepkginfo(b"not a plist at all"):
            with patch.object(self.processor, "output"):
                with self.assertRaisesRegex(
                    ProcessorError, "could not be parsed as a plist"
                ):
                    self.processor.main()

    def test_failure_with_undecodable_stderr(self):
        """Non-UTF-8 stderr should still produce a readable ProcessorError."""
        with self._mock_makepkginfo(b"", stderr=b"bad \xff byte", returncode=1):
            with patch.object(self.processor, "output"):
                with self.assertRaisesRegex(ProcessorError, "failed:"):
                    self.processor.main()


class TestMunkiInfoCreatorOffMacOS(unittest.TestCase):
    """Off macOS the pkginfo is built in Python."""

    def run_processor(self, **env):
        processor = MunkiInfoCreator()
        processor.env = env
        with (
            patch.object(creator_module, "is_mac", return_value=False),
            patch("subprocess.Popen", side_effect=AssertionError),
        ):
            processor.main()
        return processor.env["munki_info"]

    def test_flat_package(self):
        info = self.run_processor(pkg_path=COMPONENT_PKG)
        self.assertEqual(info["name"], "component")
        self.assertEqual(info["catalogs"], ["testing"])
        self.assertTrue(info["receipts"])

    def test_options_and_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "info.plist")
            info = self.run_processor(
                pkg_path=COMPONENT_PKG,
                displayname="Display",
                description="Words",
                catalog="production",
                name="Name",
                version="9",
                info_path=path,
            )
            with open(path, "rb") as f:
                self.assertEqual(plistlib.load(f)["name"], "Name")
        expected = {
            "display_name": "Display",
            "description": "Words",
            "catalogs": ["production"],
            "name": "Name",
            "version": "9",
        }
        self.assertEqual({k: info[k] for k in expected}, expected)

    def test_disk_image_and_bad_package(self):
        with self.assertRaisesRegex(ProcessorError, "only supported on macOS"):
            self.run_processor(pkg_path="/repo/Test.dmg")
        with self.assertRaisesRegex(ProcessorError, "creating pkginfo for"):
            self.run_processor(pkg_path="/missing/Test.pkg")


if __name__ == "__main__":
    unittest.main()
