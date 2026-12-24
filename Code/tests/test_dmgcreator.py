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

import sys
import unittest
from unittest.mock import MagicMock, patch

from autopkglib import ProcessorError, is_linux
from autopkglib.applefmt import dmgwriter
from autopkglib.applefmt.dmg import DiskImageError
from autopkglib.DmgCreator import DEFAULT_DMG_FILESYSTEM, DEFAULT_DMG_FORMAT, DmgCreator
from tests import get_processor_module


class TestDmgCreatorDefaults(unittest.TestCase):
    """Verify that PR #905 changed the default DMG format and filesystem."""

    def test_default_format_is_ulfo(self):
        self.assertEqual(DEFAULT_DMG_FORMAT, "ULFO")

    def test_default_filesystem_is_apfs(self):
        self.assertEqual(DEFAULT_DMG_FILESYSTEM, "APFS")

    def test_format_is_chosen_later_on_linux(self):
        has_default = "default" in DmgCreator.input_variables["dmg_format"]
        self.assertEqual(has_default, not is_linux())


@unittest.skipIf(sys.platform == "win32", "Requires macOS or Linux")
class TestDmgCreatorFormatValidation(unittest.TestCase):
    """Format and filesystem validation raises ProcessorError before any
    subprocess call, so these tests need no mocking."""

    def setUp(self):
        self.processor = DmgCreator()
        self.processor.env = {
            "dmg_root": "/tmp/fake_root",
            "dmg_path": "/tmp/fake.dmg",
        }

    def test_invalid_format_raises(self):
        self.processor.env["dmg_format"] = "BOGUS"
        with self.assertRaises(ProcessorError):
            self.processor.main()

    def test_invalid_filesystem_raises(self):
        self.processor.env["dmg_filesystem"] = "NTFS"
        with self.assertRaises(ProcessorError):
            self.processor.main()

    def test_invalid_zlib_level_raises(self):
        self.processor.env["dmg_zlib_level"] = "10"
        with self.assertRaises(ProcessorError):
            self.processor.main()


class TestWithoutHdiutil(unittest.TestCase):
    def run_processor(self, **env: object) -> MagicMock:
        processor = DmgCreator()
        processor.env = {
            "dmg_root": "/missing/root",
            "dmg_path": "/missing/a.dmg",
            **env,
        }
        module = get_processor_module("DmgCreator")
        with (
            patch.object(module, "is_mac", return_value=False),
            patch.object(module, "is_linux", return_value=True),
            patch("autopkglib.applefmt.dmgwriter.create_image") as create,
            patch("subprocess.Popen", side_effect=AssertionError),
        ):
            create.return_value = ["a note"]
            create.side_effect = env.pop("error", None)
            processor.main()
        return create

    def test_arguments(self):
        paths = ("/missing/root", "/missing/a.dmg")
        create = self.run_processor()
        create.assert_called_once_with(*paths, "APFS", None, None, 5, None)
        create = self.run_processor(
            dmg_filesystem="HFS+",
            dmg_format="UDZO",
            dmg_tool="fstool",
            dmg_zlib_level="9",
            dmg_megabytes="300",
        )
        create.assert_called_once_with(*paths, "HFS+", "UDZO", "fstool", 9, 300)

    def test_what_no_tool_can_make(self):
        for env, reason in (
            ({"dmg_format": "UDSP"}, "not UDSP"),
            ({"dmg_filesystem": "Journaled HFS+"}, "not Journaled HFS"),
            ({"dmg_tool": "hdiutil"}, "not hdiutil"),
        ):
            with self.subTest(env=env):
                with self.assertRaisesRegex(ProcessorError, reason):
                    self.run_processor(error=dmgwriter.create_image, **env)

    def test_failure(self):
        with self.assertRaisesRegex(ProcessorError, "a.dmg failed: a reason"):
            self.run_processor(error=DiskImageError("a reason"))
        with self.assertRaisesRegex(ProcessorError, "a.dmg failed: invalid literal"):
            self.run_processor(dmg_megabytes="many")

    def test_windows_is_refused(self):
        module = get_processor_module("DmgCreator")
        processor = DmgCreator()
        with (
            patch.object(module, "is_mac", return_value=False),
            patch.object(module, "is_linux", return_value=False),
        ):
            with self.assertRaisesRegex(ProcessorError, "macOS and Linux"):
                processor.main()


if __name__ == "__main__":
    unittest.main()
