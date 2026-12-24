#!/usr/local/autopkg/python
#
# Copyright 2025 Elliot Jordan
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
import shutil
import subprocess
import sys
import unittest
from copy import deepcopy
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from autopkglib import ProcessorError
from autopkglib.munkiicons import IconError
from autopkglib.MunkiImporter import MunkiImporter
from autopkglib.munkirepolibs import fetch_repo_library
from tests.test_applefmt_dmg import has_7zip

REAL_POPEN = subprocess.Popen
_munki_importer_mod = sys.modules["autopkglib.MunkiImporter"]


@unittest.skipUnless(sys.platform == "darwin", "Munki is macOS-only")
class TestMunkiImporter(unittest.TestCase):
    """Test class for MunkiImporter Processor."""

    def setUp(self):
        self.tmp_dir = TemporaryDirectory()
        self.munki_repo = os.path.join(self.tmp_dir.name, "munki_repo")
        self.pkg_path = os.path.join(self.tmp_dir.name, "TestApp-1.0.0.pkg")

        # Create basic munki repo structure
        os.makedirs(os.path.join(self.munki_repo, "pkgs"))
        os.makedirs(os.path.join(self.munki_repo, "pkgsinfo"))
        os.makedirs(os.path.join(self.munki_repo, "catalogs"))
        os.makedirs(os.path.join(self.munki_repo, "icons"))

        # Create empty catalogs/all file
        with open(os.path.join(self.munki_repo, "catalogs", "all"), "wb") as f:
            plistlib.dump([], f)

        # Create a dummy package file
        with open(self.pkg_path, "w") as f:
            f.write("dummy package content")

        self.good_env = {
            "MUNKI_REPO": self.munki_repo,
            "MUNKI_REPO_PLUGIN": "FileRepo",
            "MUNKILIB_DIR": "/usr/local/munki",
            "force_munki_repo_lib": False,
            "pkg_path": self.pkg_path,
        }

        self.processor = MunkiImporter()
        self.processor.env = deepcopy(self.good_env)

    def tearDown(self):
        self.tmp_dir.cleanup()

    def _create_mock_pkginfo(
        self, name="TestApp", version="1.0.0", hash_value="abc123"
    ):
        """Create a mock pkginfo dictionary."""
        return {
            "name": name,
            "version": version,
            "catalogs": ["testing"],
            "installer_item_hash": hash_value,
            "installer_item_size": 1024,
            "_metadata": {},
            "installs": [
                {
                    "type": "application",
                    "path": "/Applications/TestApp.app",
                    "CFBundleShortVersionString": version,
                }
            ],
        }

    # Test fetch_repo_library shared function
    def test_fetch_repo_library_returns_autopkglib_by_default(self):
        """Test that fetch_repo_library returns AutoPkgLib by default."""
        library = fetch_repo_library(
            self.munki_repo, "FileRepo", "/usr/local/munki", None, False
        )

        self.assertEqual(library.__class__.__name__, "AutoPkgLib")

    @patch("autopkglib.munkirepolibs.MunkiLib")
    def test_fetch_repo_library_returns_munkilib_when_forced(self, mock_munkilib_cls):
        """Test that fetch_repo_library returns MunkiLib when forced."""
        mock_library = MagicMock()
        mock_munkilib_cls.return_value = mock_library

        result = fetch_repo_library(
            self.munki_repo, "FileRepo", "/usr/local/munki", None, True
        )

        mock_munkilib_cls.assert_called_once_with(
            self.munki_repo, "FileRepo", "/usr/local/munki", None
        )
        self.assertEqual(result, mock_library)

    @patch("autopkglib.munkirepolibs.MunkiLib")
    def test_fetch_repo_library_uses_munkilib_for_non_filerepo(self, mock_munkilib_cls):
        """Test that fetch_repo_library uses MunkiLib for non-FileRepo plugins."""
        mock_library = MagicMock()
        mock_munkilib_cls.return_value = mock_library

        result = fetch_repo_library(
            self.munki_repo, "Git", "/usr/local/munki", "subdir", False
        )

        mock_munkilib_cls.assert_called_once_with(
            self.munki_repo, "Git", "/usr/local/munki", "subdir"
        )
        self.assertEqual(result, mock_library)

    # Test _find_matching_pkginfo method
    def test_find_matching_pkginfo_returns_none_without_hash(self):
        """Test that _find_matching_pkginfo returns None when no installer_item_hash."""
        mock_library = MagicMock()
        pkginfo = {"name": "TestApp", "version": "1.0.0"}

        result = self.processor._find_matching_pkginfo(mock_library, pkginfo)

        self.assertIsNone(result)

    def test_find_matching_pkginfo_finds_hash_match(self):
        """Test that _find_matching_pkginfo finds items with matching hash."""
        mock_library = MagicMock()
        hash_value = "abc123"
        pkginfo = self._create_mock_pkginfo(hash_value=hash_value)

        # Mock the catalog database
        mock_catalog_db = {
            "hashes": {hash_value: [0, 1]},  # indexes 0 and 1 have this hash
            "items": [
                {"name": "TestApp", "version": "1.0.0"},
                {"name": "TestApp", "version": "1.0.1"},
            ],
        }
        mock_library.make_catalog_db.return_value = mock_catalog_db

        result = self.processor._find_matching_pkginfo(mock_library, pkginfo)

        self.assertEqual(len(result), 2)
        self.assertEqual(result[0]["name"], "TestApp")
        self.assertEqual(result[1]["name"], "TestApp")

    # Test main method flow
    @patch("subprocess.Popen")
    def test_main_calls_makepkginfo_with_basic_args(self, mock_popen):
        """Test that main() calls makepkginfo with correct basic arguments."""
        # Mock subprocess result
        mock_process = MagicMock()
        mock_process.communicate.return_value = (
            plistlib.dumps(self._create_mock_pkginfo()),
            b"",
        )
        mock_process.returncode = 0
        mock_popen.return_value = mock_process

        # Mock library methods
        with patch.object(_munki_importer_mod, "fetch_repo_library") as mock_fetch:
            mock_library = MagicMock()
            mock_library.copy_pkg_to_repo.return_value = self.pkg_path
            mock_library.copy_pkginfo_to_repo.return_value = "/path/to/pkginfo"
            mock_library.munki_repo = self.munki_repo
            mock_fetch.return_value = mock_library

            with patch.object(
                self.processor, "_find_matching_pkginfo", return_value=None
            ):
                self.processor.main()

        # Verify makepkginfo was called with expected args
        expected_args = ["/usr/local/munki/makepkginfo", self.pkg_path]
        mock_popen.assert_called_once()
        actual_args = mock_popen.call_args[0][0]
        self.assertEqual(actual_args, expected_args)

    @patch("subprocess.Popen")
    def test_main_adds_optional_makepkginfo_args(self, mock_popen):
        """Test that main() adds optional arguments to makepkginfo call."""
        self.processor.env.update(
            {
                "munkiimport_pkgname": "CustomName",
                "munkiimport_appname": "CustomApp",
                "uninstaller_pkg_path": "/path/to/uninstaller.pkg",
                "additional_makepkginfo_options": ["--owner", "root"],
            }
        )

        # Mock subprocess result
        mock_process = MagicMock()
        mock_process.communicate.return_value = (
            plistlib.dumps(self._create_mock_pkginfo()),
            b"",
        )
        mock_process.returncode = 0
        mock_popen.return_value = mock_process

        # Mock library methods
        with patch.object(_munki_importer_mod, "fetch_repo_library") as mock_fetch:
            mock_library = MagicMock()
            mock_library.copy_pkg_to_repo.return_value = self.pkg_path
            mock_library.copy_pkginfo_to_repo.return_value = "/path/to/pkginfo"
            mock_library.munki_repo = self.munki_repo
            mock_fetch.return_value = mock_library

            with patch.object(
                self.processor, "_find_matching_pkginfo", return_value=None
            ):
                self.processor.main()

        # Verify all optional args were added
        actual_args = mock_popen.call_args[0][0]
        self.assertIn("--pkgname", actual_args)
        self.assertIn("CustomName", actual_args)
        self.assertIn("--appname", actual_args)
        self.assertIn("CustomApp", actual_args)
        self.assertIn("--uninstallerpkg", actual_args)
        self.assertIn("/path/to/uninstaller.pkg", actual_args)
        self.assertIn("--owner", actual_args)
        self.assertIn("root", actual_args)

    @patch("subprocess.Popen")
    def test_main_makepkginfo_failure_raises_error(self, mock_popen):
        """Test that main() raises ProcessorError when makepkginfo fails."""
        # Mock subprocess failure
        mock_process = MagicMock()
        mock_process.communicate.return_value = (b"", b"makepkginfo failed")
        mock_process.returncode = 1
        mock_popen.return_value = mock_process

        with self.assertRaisesRegex(ProcessorError, "creating pkginfo.*failed"):
            self.processor.main()

    @patch("subprocess.Popen")
    def test_main_makepkginfo_oserror_raises_error(self, mock_popen):
        """Test that main() handles OSError from makepkginfo subprocess."""
        mock_popen.side_effect = OSError("Command not found")

        with self.assertRaisesRegex(ProcessorError, "makepkginfo execution failed"):
            self.processor.main()

    @patch("subprocess.Popen")
    def test_main_merges_pkginfo_from_env(self, mock_popen):
        """Test that main() merges pkginfo data from environment."""
        # Add custom pkginfo to environment
        self.processor.env["pkginfo"] = {
            "description": "Test application",
            "developer": "Test Developer",
        }

        # Mock subprocess result
        base_pkginfo = self._create_mock_pkginfo()
        mock_process = MagicMock()
        mock_process.communicate.return_value = (plistlib.dumps(base_pkginfo), b"")
        mock_process.returncode = 0
        mock_popen.return_value = mock_process

        # Mock library methods
        with patch.object(_munki_importer_mod, "fetch_repo_library") as mock_fetch:
            mock_library = MagicMock()
            mock_library.copy_pkg_to_repo.return_value = self.pkg_path
            mock_library.copy_pkginfo_to_repo.return_value = "/path/to/pkginfo"
            mock_library.munki_repo = self.munki_repo
            mock_fetch.return_value = mock_library

            with patch.object(
                self.processor, "_find_matching_pkginfo", return_value=None
            ):
                self.processor.main()

        # Verify pkginfo was passed to copy_pkginfo_to_repo with merged data
        mock_library.copy_pkginfo_to_repo.assert_called_once()
        pkginfo_arg = mock_library.copy_pkginfo_to_repo.call_args[0][0]
        self.assertEqual(pkginfo_arg["description"], "Test application")
        self.assertEqual(pkginfo_arg["developer"], "Test Developer")

    @patch("subprocess.Popen")
    def test_main_adds_metadata_additions(self, mock_popen):
        """Test that main() adds metadata_additions to pkginfo."""
        self.processor.env["metadata_additions"] = {
            "created_by": "AutoPkg",
            "foo": "bar",
        }

        # Mock subprocess result
        base_pkginfo = self._create_mock_pkginfo()
        mock_process = MagicMock()
        mock_process.communicate.return_value = (plistlib.dumps(base_pkginfo), b"")
        mock_process.returncode = 0
        mock_popen.return_value = mock_process

        # Mock library methods
        with patch.object(_munki_importer_mod, "fetch_repo_library") as mock_fetch:
            mock_library = MagicMock()
            mock_library.copy_pkg_to_repo.return_value = self.pkg_path
            mock_library.copy_pkginfo_to_repo.return_value = "/path/to/pkginfo"
            mock_library.munki_repo = self.munki_repo
            mock_fetch.return_value = mock_library

            with patch.object(
                self.processor, "_find_matching_pkginfo", return_value=None
            ):
                self.processor.main()

        # Verify metadata was added
        pkginfo_arg = mock_library.copy_pkginfo_to_repo.call_args[0][0]
        self.assertEqual(pkginfo_arg["_metadata"]["created_by"], "AutoPkg")
        self.assertEqual(pkginfo_arg["_metadata"]["foo"], "bar")

    @patch("subprocess.Popen")
    def test_main_sets_version_comparison_key(self, mock_popen):
        """Test that main() sets version_comparison_key when specified."""
        self.processor.env["version_comparison_key"] = "CFBundleVersion"

        # Mock subprocess result with installs item
        base_pkginfo = self._create_mock_pkginfo()
        base_pkginfo["installs"][0]["CFBundleVersion"] = "1.0.0"
        mock_process = MagicMock()
        mock_process.communicate.return_value = (plistlib.dumps(base_pkginfo), b"")
        mock_process.returncode = 0
        mock_popen.return_value = mock_process

        # Mock library methods
        with patch.object(_munki_importer_mod, "fetch_repo_library") as mock_fetch:
            mock_library = MagicMock()
            mock_library.copy_pkg_to_repo.return_value = self.pkg_path
            mock_library.copy_pkginfo_to_repo.return_value = "/path/to/pkginfo"
            mock_library.munki_repo = self.munki_repo
            mock_fetch.return_value = mock_library

            with patch.object(
                self.processor, "_find_matching_pkginfo", return_value=None
            ):
                self.processor.main()

        # Verify version_comparison_key was set
        pkginfo_arg = mock_library.copy_pkginfo_to_repo.call_args[0][0]
        self.assertEqual(
            pkginfo_arg["installs"][0]["version_comparison_key"], "CFBundleVersion"
        )

    @patch("subprocess.Popen")
    def test_main_version_comparison_key_missing_raises_error(self, mock_popen):
        """Test that main() raises error when version_comparison_key not found in installs."""
        self.processor.env["version_comparison_key"] = "NonExistentKey"

        # Mock subprocess result
        base_pkginfo = self._create_mock_pkginfo()
        mock_process = MagicMock()
        mock_process.communicate.return_value = (plistlib.dumps(base_pkginfo), b"")
        mock_process.returncode = 0
        mock_popen.return_value = mock_process

        with patch.object(_munki_importer_mod, "fetch_repo_library"):
            with self.assertRaisesRegex(
                ProcessorError, "version_comparison_key.*could not be found"
            ):
                self.processor.main()

    @patch("subprocess.Popen")
    def test_main_skips_import_when_matching_item_exists(self, mock_popen):
        """Test that main() skips import when matching item already exists."""
        # Mock subprocess result
        base_pkginfo = self._create_mock_pkginfo()
        mock_process = MagicMock()
        mock_process.communicate.return_value = (plistlib.dumps(base_pkginfo), b"")
        mock_process.returncode = 0
        mock_popen.return_value = mock_process

        # Mock matching item found
        matching_items = [
            {
                "installer_item_location": "testing/TestApp-1.0.0.pkg",
                "supported_architectures": None,
            }
        ]

        with patch.object(_munki_importer_mod, "fetch_repo_library") as mock_fetch:
            mock_library = MagicMock()
            mock_library.munki_repo = self.munki_repo
            mock_fetch.return_value = mock_library

            with patch.object(
                self.processor, "_find_matching_pkginfo", return_value=matching_items
            ):
                self.processor.main()

        # Verify import was skipped
        self.assertEqual(self.processor.env["munki_repo_changed"], False)
        self.assertEqual(
            self.processor.env["pkg_repo_path"],
            os.path.join(self.munki_repo, "pkgs", "testing/TestApp-1.0.0.pkg"),
        )

    @patch("subprocess.Popen")
    def test_main_forces_import_when_force_munkiimport_set(self, mock_popen):
        """Test that main() forces import when force_munkiimport is set."""
        self.processor.env["force_munkiimport"] = True

        # Mock subprocess result
        base_pkginfo = self._create_mock_pkginfo()
        mock_process = MagicMock()
        mock_process.communicate.return_value = (plistlib.dumps(base_pkginfo), b"")
        mock_process.returncode = 0
        mock_popen.return_value = mock_process

        # Mock library methods
        with patch.object(_munki_importer_mod, "fetch_repo_library") as mock_fetch:
            mock_library = MagicMock()
            mock_library.copy_pkg_to_repo.return_value = self.pkg_path
            mock_library.copy_pkginfo_to_repo.return_value = "/path/to/pkginfo"
            mock_library.munki_repo = self.munki_repo
            mock_fetch.return_value = mock_library

            # Even though we have matching items, it should still import
            with patch.object(self.processor, "_find_matching_pkginfo") as mock_find:
                # _find_matching_pkginfo should not be called when force_munkiimport is True
                self.processor.main()
                mock_find.assert_not_called()

        # Verify import proceeded
        self.assertEqual(self.processor.env["munki_repo_changed"], True)

    @patch("subprocess.Popen")
    def test_main_copies_uninstaller_when_provided(self, mock_popen):
        """Test that main() copies uninstaller package when provided."""
        uninstaller_path = os.path.join(self.tmp_dir.name, "uninstaller.pkg")
        self.processor.env["uninstaller_pkg_path"] = uninstaller_path

        # Mock subprocess result
        base_pkginfo = self._create_mock_pkginfo()
        mock_process = MagicMock()
        mock_process.communicate.return_value = (plistlib.dumps(base_pkginfo), b"")
        mock_process.returncode = 0
        mock_popen.return_value = mock_process

        # Mock library methods
        with patch.object(_munki_importer_mod, "fetch_repo_library") as mock_fetch:
            mock_library = MagicMock()
            mock_library.copy_pkg_to_repo.side_effect = [
                self.pkg_path,  # main package
                "pkgs/uninstaller.pkg",  # uninstaller
            ]
            mock_library.copy_pkginfo_to_repo.return_value = "/path/to/pkginfo"
            mock_library.munki_repo = self.munki_repo
            mock_fetch.return_value = mock_library

            with patch.object(
                self.processor, "_find_matching_pkginfo", return_value=None
            ):
                self.processor.main()

        # Verify uninstaller was copied and pkginfo updated
        self.assertEqual(mock_library.copy_pkg_to_repo.call_count, 2)
        pkginfo_arg = mock_library.copy_pkginfo_to_repo.call_args[0][0]
        self.assertEqual(pkginfo_arg["uninstaller_item_location"], "uninstaller.pkg")
        self.assertTrue(pkginfo_arg["uninstallable"])

    @patch("subprocess.Popen")
    def test_main_sets_summary_result(self, mock_popen):
        """Test that main() sets correct summary result."""
        # Mock subprocess result
        base_pkginfo = self._create_mock_pkginfo()
        mock_process = MagicMock()
        mock_process.communicate.return_value = (plistlib.dumps(base_pkginfo), b"")
        mock_process.returncode = 0
        mock_popen.return_value = mock_process

        # Mock library methods
        with patch.object(_munki_importer_mod, "fetch_repo_library") as mock_fetch:
            mock_library = MagicMock()
            mock_library.copy_pkg_to_repo.return_value = os.path.join(
                self.munki_repo, "pkgs", "TestApp-1.0.0.pkg"
            )
            mock_library.copy_pkginfo_to_repo.return_value = os.path.join(
                self.munki_repo, "pkgsinfo", "TestApp-1.0.0.plist"
            )
            mock_library.munki_repo = self.munki_repo
            mock_fetch.return_value = mock_library

            with patch.object(
                self.processor, "_find_matching_pkginfo", return_value=None
            ):
                self.processor.main()

        # Verify summary result
        summary = self.processor.env["munki_importer_summary_result"]
        self.assertEqual(summary["data"]["name"], "TestApp")
        self.assertEqual(summary["data"]["version"], "1.0.0")
        self.assertEqual(summary["data"]["catalogs"], "testing")
        self.assertEqual(summary["data"]["pkginfo_path"], "TestApp-1.0.0.plist")
        self.assertEqual(summary["data"]["pkg_repo_path"], "TestApp-1.0.0.pkg")

    # Test edge cases and error conditions
    def test_main_clears_existing_summary_result(self):
        """Test that main() clears any pre-existing summary result."""
        self.processor.env["munki_importer_summary_result"] = {"old": "data"}

        with patch("subprocess.Popen") as mock_popen:
            # Mock subprocess result
            mock_process = MagicMock()
            mock_process.communicate.return_value = (
                plistlib.dumps(self._create_mock_pkginfo()),
                b"",
            )
            mock_process.returncode = 0
            mock_popen.return_value = mock_process

            # Mock library methods
            with patch.object(_munki_importer_mod, "fetch_repo_library") as mock_fetch:
                mock_library = MagicMock()
                mock_library.copy_pkg_to_repo.return_value = self.pkg_path
                mock_library.copy_pkginfo_to_repo.return_value = "/path/to/pkginfo"
                mock_library.munki_repo = self.munki_repo
                mock_fetch.return_value = mock_library

                with patch.object(
                    self.processor, "_find_matching_pkginfo", return_value=None
                ):
                    self.processor.main()

        # Should have new summary, not old one
        summary = self.processor.env["munki_importer_summary_result"]
        self.assertNotIn("old", summary)
        self.assertIn("data", summary)


FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")
COMPONENT_PKG = os.path.join(FIXTURES, "applefmt", "component.pkg")


class TestMunkiImporterLinux(unittest.TestCase):
    """MunkiImporter off macOS builds the pkginfo itself, for flat packages and a file repo only."""

    def setUp(self):
        self.tmp_dir = TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)
        self.munki_repo = os.path.join(self.tmp_dir.name, "munki_repo")
        for sub in ("pkgs", "pkgsinfo", "catalogs"):
            os.makedirs(os.path.join(self.munki_repo, sub))
        self.pkg_path = os.path.join(self.tmp_dir.name, "Comp-1.0.pkg")
        shutil.copy(COMPONENT_PKG, self.pkg_path)
        self.processor = MunkiImporter()
        self.processor.env = {
            "MUNKI_REPO": self.munki_repo,
            "MUNKI_REPO_PLUGIN": "FileRepo",
            "MUNKILIB_DIR": "/usr/local/munki",
            "force_munki_repo_lib": False,
            "pkg_path": self.pkg_path,
            "repo_subdirectory": "apps/comp",
            "pkginfo": {"catalogs": ["production"], "display_name": "Comp"},
        }
        platform = patch.object(_munki_importer_mod.sys, "platform", "linux")
        platform.start()
        self.addCleanup(platform.stop)
        popen = patch("subprocess.Popen", side_effect=AssertionError("Popen called"))
        self.popen = popen.start()
        self.addCleanup(popen.stop)

    def read_plist(self, path):
        with open(path, "rb") as fh:
            return plistlib.load(fh)

    def test_linux_flat_pkg_imports_into_file_repo(self):
        self.processor.main()
        env = self.processor.env
        self.assertTrue(env["munki_repo_changed"])
        self.assertEqual(
            env["pkg_repo_path"],
            os.path.join(self.munki_repo, "pkgs", "apps/comp", "Comp-1.0.pkg"),
        )
        self.assertTrue(os.path.isfile(env["pkg_repo_path"]))
        self.assertEqual(
            env["pkginfo_repo_path"],
            os.path.join(self.munki_repo, "pkgsinfo", "apps/comp", "Comp-1.0.plist"),
        )
        pkginfo = self.read_plist(env["pkginfo_repo_path"])
        self.assertEqual(pkginfo["installer_item_location"], "apps/comp/Comp-1.0.pkg")
        self.assertEqual(pkginfo["name"], "Comp")
        self.assertEqual(pkginfo["catalogs"], ["production"])
        self.assertEqual(pkginfo["display_name"], "Comp")
        self.assertEqual(
            pkginfo["receipts"],
            [{"installed_size": 1, "packageid": "com.example.comp", "version": "1.0"}],
        )
        self.assertEqual(pkginfo["uninstall_method"], "removepackages")
        self.assertIn("_metadata", pkginfo)
        self.assertEqual(env["icon_repo_path"], "")
        self.assertEqual(env["munki_importer_summary_result"]["data"]["name"], "Comp")

    def test_installer_item_location_uses_forward_slashes(self):
        # Simulate Windows, where relpath joins with backslashes; Munki locations always use "/".
        real_relpath = os.path.relpath
        with (
            patch.object(_munki_importer_mod.os, "sep", "\\"),
            patch.object(
                _munki_importer_mod.os.path,
                "relpath",
                side_effect=lambda p, s: real_relpath(p, s).replace("/", "\\"),
            ),
        ):
            self.processor.main()
        pkginfo = self.read_plist(self.processor.env["pkginfo_repo_path"])
        self.assertEqual(pkginfo["installer_item_location"], "apps/comp/Comp-1.0.pkg")

    def test_linux_second_import_finds_existing_item(self):
        self.processor.main()
        pkginfo = self.read_plist(self.processor.env["pkginfo_repo_path"])
        with open(os.path.join(self.munki_repo, "catalogs", "all"), "wb") as fh:
            plistlib.dump([pkginfo], fh)
        self.processor.env["pkg_path"] = self.pkg_path
        self.processor.main()
        self.assertFalse(self.processor.env["munki_repo_changed"])
        self.assertEqual(self.processor.env["pkginfo_repo_path"], "")
        self.assertEqual(
            len(os.listdir(os.path.join(self.munki_repo, "pkgs", "apps/comp"))), 1
        )

    def test_linux_never_runs_makepkginfo(self):
        with patch.object(
            _munki_importer_mod.subprocess,
            "run",
            side_effect=AssertionError("run called"),
        ):
            self.processor.main()
            pkginfo = self.processor.make_pkginfo()
        self.popen.assert_not_called()
        self.assertEqual(pkginfo["name"], "Comp")

    def test_linux_metadata_additions_merge(self):
        self.processor.env["metadata_additions"] = {"note": "linux"}
        self.processor.main()
        pkginfo = self.read_plist(self.processor.env["pkginfo_repo_path"])
        self.assertEqual(pkginfo["_metadata"]["note"], "linux")
        self.assertTrue(pkginfo["_metadata"]["munki_version"].startswith("AutoPkg "))

    def test_linux_non_file_repo_raises(self):
        cases = [
            {"MUNKI_REPO_PLUGIN": "GitFileRepo"},
            {"force_munki_repo_lib": True},
        ]
        for update in cases:
            with self.subTest(update=update):
                self.processor.env.update(update)
                with patch.object(
                    _munki_importer_mod,
                    "MunkiLib",
                    side_effect=AssertionError("MunkiLib"),
                ):
                    with patch(
                        "autopkglib.munkirepolibs.MunkiLib",
                        side_effect=AssertionError("MunkiLib"),
                    ):
                        with self.assertRaises(ProcessorError) as ctx:
                            self.processor.main()
                self.assertIn("macOS", str(ctx.exception))
                self.processor.env.update(
                    {"MUNKI_REPO_PLUGIN": "FileRepo", "force_munki_repo_lib": False}
                )

    def test_linux_unsupported_items_raise(self):
        bundle = os.path.join(self.tmp_dir.name, "Bundle.pkg")
        os.makedirs(os.path.join(bundle, "Contents"))
        not_xar = os.path.join(self.tmp_dir.name, "NotXar.pkg")
        with open(not_xar, "wb") as fh:
            fh.write(b"not a xar archive")
        missing = os.path.join(self.tmp_dir.name, "Missing.pkg")
        for path, reason in (
            (bundle, "only supported on macOS"),
            (not_xar, "Cannot read"),
            (missing, "There is no file"),
        ):
            with self.subTest(path=os.path.basename(path)):
                self.processor.env["pkg_path"] = path
                with self.assertRaisesRegex(ProcessorError, reason):
                    self.processor.main()
        self.assertEqual(os.listdir(os.path.join(self.munki_repo, "pkgs")), [])

    def test_linux_options(self):
        self.processor.env["additional_makepkginfo_options"] = [
            "--unattended_install",
            "--requires=Other",
        ]
        self.processor.main()
        pkginfo = self.read_plist(self.processor.env["pkginfo_repo_path"])
        self.assertIs(pkginfo["unattended_install"], True)
        self.assertEqual(pkginfo["requires"], ["Other"])

    def test_linux_unknown_option_raises(self):
        self.processor.env["additional_makepkginfo_options"] = ["--nonsense"]
        with self.assertRaisesRegex(ProcessorError, "'--nonsense' is unknown"):
            self.processor.main()

    def test_linux_uninstaller(self):
        uninstaller = os.path.join(self.tmp_dir.name, "Uninstall.pkg")
        shutil.copy(COMPONENT_PKG, uninstaller)
        self.processor.env["uninstaller_pkg_path"] = uninstaller
        self.processor.main()
        pkginfo = self.read_plist(self.processor.env["pkginfo_repo_path"])
        self.assertEqual(pkginfo["uninstall_method"], "uninstall_package")
        self.assertEqual(
            pkginfo["uninstaller_item_location"], "apps/comp/Uninstall-1.0.pkg"
        )
        self.assertEqual(
            pkginfo["uninstaller_item_hash"], pkginfo["installer_item_hash"]
        )

    def test_linux_unsafe_name_raises(self):
        for name, is_safe in (("../../x", False), ("x", True)):
            self.processor.env["additional_makepkginfo_options"] = ["--name", name]
            with self.subTest(name=name):
                if is_safe:
                    self.processor.main()
                else:
                    with self.assertRaisesRegex(ProcessorError, "file name"):
                        self.processor.main()
        # A name in the recipe's pkginfo replaces it, so that is the one that counts.
        self.processor.env["additional_makepkginfo_options"] = ["--name", "a/b"]
        self.processor.env["pkginfo"] = {"name": "Comp"}
        self.processor.env["force_munkiimport"] = True
        self.processor.env["pkg_path"] = self.pkg_path
        self.processor.main()
        self.assertEqual(self.processor.env["munki_info"]["name"], "Comp")

    @unittest.skipIf(sys.platform == "win32", "Disk images need macOS or Linux")
    @unittest.skipUnless(has_7zip(), "Requires 7-Zip 25.01 or later")
    def test_linux_disk_image(self):
        self.popen.side_effect = REAL_POPEN
        image = os.path.join(self.tmp_dir.name, "Apps.dmg")
        shutil.copy(os.path.join(FIXTURES, "munkipkginfo", "apps.dmg"), image)
        cache = os.path.join(self.tmp_dir.name, "cache")
        os.mkdir(cache)
        self.processor.env.update(
            pkg_path=image, munkiimport_appname="Zed.app", RECIPE_CACHE_DIR=cache
        )
        self.processor.main()
        pkginfo = self.read_plist(self.processor.env["pkginfo_repo_path"])
        self.assertEqual(pkginfo["installs"][0]["path"], "/Applications/Zed.app")
        self.assertEqual(pkginfo["installer_type"], "copy_from_dmg")
        self.assertEqual(pkginfo["installer_item_location"], "apps/comp/Apps-2.7.dmg")
        self.assertEqual(os.listdir(cache), [])

    def test_linux_pkgname_is_accepted(self):
        self.processor.env["munkiimport_pkgname"] = "Other"
        self.processor.env["pkginfo"] = {}
        self.processor.main()
        pkginfo = self.read_plist(self.processor.env["pkginfo_repo_path"])
        self.assertEqual(pkginfo["name"], "Comp")

    def extract_icon(self, **result: object) -> str:
        """Import with a made-up icon or error, and return what was logged."""
        self.processor.env["extract_icon"] = True
        with (
            patch("autopkglib.munkiicons.extract_icon", **result) as self.extracted,
            patch.object(self.processor, "output") as output,
        ):
            self.processor.main()
        return " ".join(str(call.args[0]) for call in output.call_args_list)

    def test_linux_icon(self):
        self.extract_icon(return_value=b"image")
        path = os.path.join(self.munki_repo, "icons", "Comp.png")
        self.assertEqual(self.processor.env["icon_repo_path"], path)
        with open(path, "rb") as f:
            self.assertEqual(f.read(), b"image")
        data = self.processor.env["munki_importer_summary_result"]["data"]
        self.assertEqual(data["icon_repo_path"], "Comp.png")

    def test_linux_icon_that_is_there_already(self):
        os.mkdir(os.path.join(self.munki_repo, "icons"))
        path = os.path.join(self.munki_repo, "icons", "Other.png")
        with open(path, "wb") as f:
            f.write(b"old")
        self.processor.env["pkginfo"]["icon_name"] = "Other"
        self.extract_icon(return_value=b"image")
        self.extracted.assert_not_called()
        self.assertEqual(self.processor.env["icon_repo_path"], path)

    def test_linux_icon_that_cannot_be_used(self):
        logged = self.extract_icon(side_effect=IconError("a reason"))
        self.assertIn("WARNING: Not importing an icon: a reason", logged)
        self.assertEqual(self.processor.env["icon_repo_path"], "")
        self.assertTrue(self.processor.env["munki_repo_changed"])
        self.assertFalse(os.path.exists(os.path.join(self.munki_repo, "icons")))

    def test_darwin_still_runs_makepkginfo(self):
        process = MagicMock()
        process.communicate.return_value = (
            plistlib.dumps(
                {
                    "name": "Comp",
                    "version": "1.0",
                    "catalogs": ["testing"],
                    "_metadata": {},
                }
            ),
            b"",
        )
        process.returncode = 0
        self.popen.side_effect = None
        self.popen.return_value = process
        self.processor.env["munkiimport_pkgname"] = "Other"
        with patch.object(_munki_importer_mod.sys, "platform", "darwin"):
            pkginfo = self.processor.make_pkginfo()
        args = self.popen.call_args[0][0]
        self.assertEqual(args[0], "/usr/local/munki/makepkginfo")
        self.assertEqual(args[1:], [self.pkg_path, "--pkgname", "Other"])
        self.assertEqual(pkginfo["name"], "Comp")


if __name__ == "__main__":
    unittest.main()
