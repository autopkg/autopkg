#!/usr/local/autopkg/python
#
# Copyright 2020 Brian Smith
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

import gzip
import io
import os
import re
import stat
import sys
import tarfile
import unittest
import unittest.mock
import zipfile
from copy import deepcopy
from tempfile import TemporaryDirectory
from typing import Any

from autopkglib import ProcessorError
from autopkglib.applefmt.appledouble import write_appledouble
from autopkglib.Unarchiver import Unarchiver
from tests import get_processor_module

UnarchiverModule: Any = get_processor_module(Unarchiver)


# Creating symlinks on Windows needs a privilege, and os.path handles them differently there.
needs_symlinks = unittest.skipIf(
    sys.platform == "win32", "needs POSIX symlinks, which Windows restricts"
)
# Windows keeps only a read-only flag, so permission bits cannot be checked.
needs_posix_modes = unittest.skipIf(
    sys.platform == "win32", "needs POSIX permission bits, which Windows lacks"
)


class TestUnarchiver(unittest.TestCase):
    def setUp(self):
        self.maxDiff = 100000
        self.tmp_dir = TemporaryDirectory()
        self.default_archive_path = os.path.join(
            self.tmp_dir.name, "archive_path", "is", "irrelevant.zip"
        )
        self.default_destination_path = os.path.join(
            self.tmp_dir.name, "destination_path", "is", "irrelevant"
        )
        self.processor_env: dict[str, Any] = {
            "archive_path": self.default_archive_path,
            "destination_path": self.default_destination_path,
            "purge_destination": False,
            "archive_format": None,
            "RECIPE_CACHE_DIR": self.tmp_dir.name,
            "NAME": "destination_path/FAILURE",
        }
        self.processor = Unarchiver(env=deepcopy(self.processor_env))

        self._popen_patcher = unittest.mock.patch.object(
            UnarchiverModule.subprocess, "Popen", autospec=True
        )
        self.popen_mock = self._popen_patcher.start()
        self.process_mock = self.popen_mock.return_value

        self.addCleanup(unittest.mock.patch.stopall)
        self.addCleanup(self.tmp_dir.cleanup)

    @unittest.mock.patch.object(UnarchiverModule, "is_mac", return_value=True)
    def test_default_extractor_selection_macos(self, _mock):
        """Test that we use utility extraction on macOS."""
        self.assertEqual(False, UnarchiverModule._default_use_python_native_extractor())

    @unittest.mock.patch.object(UnarchiverModule, "is_windows", return_value=False)
    @unittest.mock.patch.object(UnarchiverModule, "is_mac", return_value=False)
    def test_default_extractor_selection_other(self, *_mocks):
        """Test that we use native extraction on other platforms."""
        default = UnarchiverModule._default_use_python_native_extractor()
        self.assertTrue(default)
        self.assertNotEqual(True, default)

    @unittest.mock.patch.object(UnarchiverModule, "is_windows", return_value=True)
    @unittest.mock.patch.object(UnarchiverModule, "is_mac", return_value=False)
    def test_zip_on_windows(self, *_mocks):
        """Windows unpacks zips as it always did, with links as files."""
        self.assertIs(UnarchiverModule._default_use_python_native_extractor(), True)
        self.processor.env["USE_PYTHON_NATIVE_EXTRACTOR"] = True
        archive_path = os.path.join(self.tmp_dir.name, "windows.zip")
        with zipfile.ZipFile(archive_path, "w") as archive:
            link = zipfile.ZipInfo("link")
            link.create_system = 3
            link.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(link, "file")
            archive.writestr("__MACOSX/._file", b"")
        folder = os.path.join(self.tmp_dir.name, "out")
        with unittest.mock.patch("os.symlink", side_effect=OSError):
            self.processor._extract("zip", archive_path, folder)
        with open(os.path.join(folder, "link")) as f:
            self.assertEqual(f.read(), "file")
        self.assertTrue(os.path.exists(os.path.join(folder, "__MACOSX", "._file")))

    @unittest.mock.patch.object(Unarchiver, "_extract")
    def test_extract_called(self, extract_mock):
        """Smoke test the processor with a basic configuration."""
        self.processor.process()
        extract_mock.assert_called_once_with(
            "zip", self.default_archive_path, self.default_destination_path
        )

    def test_utility_extract(self):
        # Ensure that utility extraction is used on any test platform,
        # since it won't actually run.
        self.processor.env["USE_PYTHON_NATIVE_EXTRACTOR"] = False
        self.process_mock.communicate.return_value = ("", "")
        self.process_mock.returncode = 0

        utility_cases: list[tuple[str, str, str | None]] = [
            ("autodetects zip format", "/usr/bin/ditto", None),
            ("manual zip", "/usr/bin/ditto", "zip"),
            ("manual tar.gz", "/usr/bin/tar", "tar_gzip"),
            ("manual tar.bz2", "/usr/bin/tar", "tar_bzip2"),
            ("manual gzip", "/usr/bin/ditto", "gzip"),
        ]

        for subtest_name, expected_binary, archive_format in utility_cases:
            with self.subTest(subtest_name, expected_binary=expected_binary):
                self.processor.env["archive_format"] = archive_format
                self.processor.process()
                self.popen_mock.assert_called()
                self.process_mock.communicate.assert_called()

                # Checks the first value of the first positional argument.
                self.assertEqual(expected_binary, self.popen_mock.call_args[0][0][0])

    @unittest.mock.patch.object(UnarchiverModule, "is_windows", return_value=False)
    def test_native_extract(self, _mock):
        # Ensure that native extraction is used on any test platform,
        # since it won't actually run.
        self.processor.env["USE_PYTHON_NATIVE_EXTRACTOR"] = True

        zipfile_mock = unittest.mock.MagicMock(spec=UnarchiverModule.zipfile.ZipFile)
        tar_mock = unittest.mock.MagicMock(spec=UnarchiverModule.tarfile.TarFile)
        tar_mock.getmembers.return_value = []
        tar_mock.__enter__.return_value = tar_mock

        for subtest_name, forced_archive_format in (
            ("autodetects zip format", None),
            ("manual zip", "zip"),
        ):
            with unittest.mock.patch.dict(
                UnarchiverModule.NATIVE_EXTRACTORS, {"zip": zipfile_mock}, clear=True
            ):
                with self.subTest(subtest_name):
                    self.processor.env["archive_format"] = forced_archive_format
                    self.processor.process()
                    zipfile_mock.assert_called_with(
                        self.processor.env["archive_path"], mode="r"
                    )

        for fmt in ("tar_gzip", "tar_bzip2", "tar"):
            with unittest.mock.patch.object(
                UnarchiverModule.tarfile, "open", return_value=tar_mock
            ) as open_mock:
                with self.subTest(fmt):
                    self.processor.env["archive_format"] = fmt
                    self.processor.process()
                    open_mock.assert_called_with(
                        self.processor.env["archive_path"], "r:*"
                    )
                    tar_mock.extractall.assert_called()

        self.popen_mock.assert_not_called()

    # ---------------------------------------------------------------------------
    # get_archive_format
    # ---------------------------------------------------------------------------

    def test_get_archive_format_unknown_extension(self):
        """Unknown extension returns None."""
        result = self.processor.get_archive_format("file.xyz")
        self.assertIsNone(result)

    # ---------------------------------------------------------------------------
    # _validate_archive_members
    # ---------------------------------------------------------------------------

    def test_validate_archive_members_directory_traversal_attack(self):
        """Directory traversal path raises ProcessorError."""

        dest = os.path.join(os.sep, "safe", "destination")
        evil_name = "../../../etc/passwd"

        member_mock = unittest.mock.MagicMock()
        member_mock.name = evil_name
        archive_mock = unittest.mock.MagicMock(spec=UnarchiverModule.tarfile.TarFile)
        archive_mock.getmembers.return_value = [member_mock]

        def fake_realpath(p):
            if p == dest:
                return dest
            return os.path.join(os.sep, "etc", "passwd")

        with unittest.mock.patch.object(
            UnarchiverModule.os.path, "realpath", side_effect=fake_realpath
        ):
            with self.assertRaises(ProcessorError) as ctx:
                self.processor._validate_archive_members(archive_mock, dest)

        self.assertIn("extract outside destination directory", str(ctx.exception))

    def test_validate_archive_members_unknown_archive_type(self):
        """Archive with neither getmembers nor namelist returns silently."""
        archive_mock = unittest.mock.MagicMock(spec=[])  # no attributes
        # Should not raise
        self.processor._validate_archive_members(archive_mock, "/some/dest")

    def test_validate_archive_members_zipfile(self):
        """zipfile path with safe members completes without error."""
        dest = self.tmp_dir.name
        archive_mock = unittest.mock.MagicMock(spec=UnarchiverModule.zipfile.ZipFile)
        archive_mock.namelist.return_value = ["safe/path/file.txt"]

        def fake_realpath(p):
            if p.endswith("file.txt"):
                return os.path.join(dest, "safe", "path", "file.txt")
            return p

        with unittest.mock.patch.object(
            UnarchiverModule.os.path, "realpath", side_effect=fake_realpath
        ):
            # Should not raise
            self.processor._validate_archive_members(archive_mock, dest)

    # ---------------------------------------------------------------------------
    # main() — missing archive_path
    # ---------------------------------------------------------------------------

    def test_main_missing_archive_path(self):
        """Missing archive_path and pathname raises ProcessorError."""

        self.processor.env.pop("archive_path", None)
        self.processor.env.pop("pathname", None)
        with self.assertRaises(ProcessorError) as ctx:
            self.processor.main()
        self.assertIn("archive_path", str(ctx.exception))

    # ---------------------------------------------------------------------------
    # main() — makedirs OSError
    # ---------------------------------------------------------------------------

    def test_main_makedirs_oserror(self):
        """os.makedirs OSError raises ProcessorError with 'Can't create'."""

        non_existent = os.path.join(self.tmp_dir.name, "no_such_dir", "dest")
        self.processor.env["destination_path"] = non_existent

        err = OSError()
        err.strerror = "Permission denied"
        with unittest.mock.patch.object(
            UnarchiverModule.os, "makedirs", side_effect=err
        ):
            with self.assertRaises(ProcessorError) as ctx:
                self.processor.main()
        self.assertIn("Can't create", str(ctx.exception))

    # ---------------------------------------------------------------------------
    # main() — purge_destination OSErrors
    # ---------------------------------------------------------------------------

    def test_main_purge_destination_file_removal_oserror(self):
        """Unlink failure during purge raises ProcessorError with 'Can't remove'."""

        dest = os.path.join(self.tmp_dir.name, "purge_dest_file")
        os.makedirs(dest)
        open(os.path.join(dest, "dummy.txt"), "w").close()

        self.processor.env["destination_path"] = dest
        self.processor.env["purge_destination"] = True

        err = OSError()
        err.strerror = "Permission denied"
        with unittest.mock.patch.object(UnarchiverModule.os, "unlink", side_effect=err):
            with self.assertRaises(ProcessorError) as ctx:
                self.processor.main()
        self.assertIn("Can't remove", str(ctx.exception))

    def test_main_purge_destination_directory_removal_oserror(self):
        """rmtree failure during purge raises ProcessorError with 'Can't remove'."""

        dest = os.path.join(self.tmp_dir.name, "purge_dest_dir")
        os.makedirs(dest)
        os.makedirs(os.path.join(dest, "subdir"))

        self.processor.env["destination_path"] = dest
        self.processor.env["purge_destination"] = True

        err = OSError()
        err.strerror = "Permission denied"
        with unittest.mock.patch.object(
            UnarchiverModule.shutil, "rmtree", side_effect=err
        ):
            with self.assertRaises(ProcessorError) as ctx:
                self.processor.main()
        self.assertIn("Can't remove", str(ctx.exception))

    # ---------------------------------------------------------------------------
    # main() — unknown/invalid archive format
    # ---------------------------------------------------------------------------

    def test_main_cannot_guess_archive_format(self):
        """Unrecognized extension with no explicit format raises ProcessorError."""

        dest = os.path.join(self.tmp_dir.name, "dest_guess")
        os.makedirs(dest)
        self.processor.env["archive_path"] = os.path.join(self.tmp_dir.name, "file.xyz")
        self.processor.env["destination_path"] = dest
        self.processor.env["archive_format"] = None

        with self.assertRaises(ProcessorError) as ctx:
            self.processor.main()
        self.assertIn("Can't guess archive format", str(ctx.exception))

    def test_main_invalid_archive_format(self):
        """Explicit unrecognised format raises ProcessorError."""

        dest = os.path.join(self.tmp_dir.name, "dest_invalid")
        os.makedirs(dest)
        self.processor.env["destination_path"] = dest
        self.processor.env["archive_format"] = "invalid_format"

        with self.assertRaises(ProcessorError) as ctx:
            self.processor.main()
        self.assertIn(
            "'invalid_format' is not valid for the 'archive_format' variable",
            str(ctx.exception),
        )

    # ---------------------------------------------------------------------------
    # _extract_utility — OSError and non-zero return code
    # ---------------------------------------------------------------------------

    def test_extract_utility_oserror(self):
        """Popen OSError raises ProcessorError with 'execution failed with error code'."""

        self.processor.env["USE_PYTHON_NATIVE_EXTRACTOR"] = False

        err = OSError()
        err.errno = 13
        err.strerror = "Permission denied"
        self.popen_mock.side_effect = err

        with self.assertRaises(ProcessorError) as ctx:
            self.processor._extract_utility(
                "zip", self.default_archive_path, self.default_destination_path
            )
        self.assertIn("execution failed with error code 13", str(ctx.exception))

    def test_extract_utility_nonzero_returncode(self):
        """Non-zero returncode raises ProcessorError with stderr message."""

        self.processor.env["USE_PYTHON_NATIVE_EXTRACTOR"] = False
        self.process_mock.communicate.return_value = ("", "tar: unable to open archive")
        self.process_mock.returncode = 1

        with self.assertRaises(ProcessorError) as ctx:
            self.processor._extract_utility(
                "tar_gzip", self.default_archive_path, self.default_destination_path
            )
        self.assertRegex(
            str(ctx.exception),
            re.compile(r"Unarchiving.*failed: tar: unable to open archive"),
        )

    # ---------------------------------------------------------------------------
    # _extract_native — exception during extraction
    # ---------------------------------------------------------------------------

    def test_extract_native_exception(self):
        """Exception during native extraction raises ProcessorError."""

        self.processor.env["USE_PYTHON_NATIVE_EXTRACTOR"] = True

        archive_instance = unittest.mock.MagicMock(
            spec=UnarchiverModule.tarfile.TarFile
        )
        archive_instance.extractall.side_effect = Exception("corrupted archive")
        archive_instance.getmembers.return_value = []
        archive_instance.__enter__.return_value = archive_instance

        with unittest.mock.patch.object(
            UnarchiverModule.tarfile, "open", return_value=archive_instance
        ):
            with self.assertRaises(ProcessorError) as ctx:
                self.processor._extract_native(
                    "tar_gzip",
                    self.default_archive_path,
                    self.default_destination_path,
                )
        self.assertRegex(
            str(ctx.exception),
            re.compile(r"Unarchiving.*failed: corrupted archive"),
        )

    # ---------------------------------------------------------------------------
    # _extract_native: real archives, no mocks
    # ---------------------------------------------------------------------------

    def _native_run(self, name, fmt=None, native=True):
        """Run the processor on an archive in tmp_dir; return the destination."""
        dest = os.path.join(self.tmp_dir.name, "out", name)
        self.processor.env["archive_path"] = os.path.join(self.tmp_dir.name, name)
        self.processor.env["destination_path"] = dest
        self.processor.env["archive_format"] = fmt
        self.processor.env["USE_PYTHON_NATIVE_EXTRACTOR"] = native
        # Windows unpacks zips with Python alone, but can still run these tests.
        with unittest.mock.patch.object(
            UnarchiverModule, "is_windows", return_value=False
        ):
            self.processor.process()
        return dest

    def _make_tar(self, name, mode):
        path = os.path.join(self.tmp_dir.name, name)
        with tarfile.open(path, mode) as tf:
            data = b"hello\n"
            info = tarfile.TarInfo("dir/hello.txt")
            info.size = len(data)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(data))
        return path

    def _assert_hello(self, dest):
        with open(os.path.join(dest, "dir", "hello.txt"), "rb") as f:
            self.assertEqual(b"hello\n", f.read())

    def test_native_extracts_tar_gz(self):
        for name in ("a.tar.gz", "b.tgz"):
            with self.subTest(name):
                self._make_tar(name, "w:gz")
                self._assert_hello(self._native_run(name))

    def test_native_extracts_tar_bz2(self):
        for name in ("a.tar.bz2", "b.tbz"):
            with self.subTest(name):
                self._make_tar(name, "w:bz2")
                self._assert_hello(self._native_run(name))

    def test_native_extracts_tar_xz(self):
        self._make_tar("a.tar.xz", "w:xz")
        self._assert_hello(self._native_run("a.tar.xz"))

    def test_native_extracts_plain_tar(self):
        self._make_tar("a.tar", "w")
        self._assert_hello(self._native_run("a.tar"))

    @needs_symlinks
    @needs_posix_modes
    def test_native_tar_keeps_exec_bit_and_relative_symlink(self):
        path = os.path.join(self.tmp_dir.name, "app.tar.gz")
        with tarfile.open(path, "w:gz") as tf:
            data = b"#!/bin/sh\n"
            info = tarfile.TarInfo("Foo.app/Contents/MacOS/foo")
            info.size = len(data)
            info.mode = 0o755
            tf.addfile(info, io.BytesIO(data))
            for dname in ("Foo.app/Versions/A",):
                d = tarfile.TarInfo(dname)
                d.type = tarfile.DIRTYPE
                d.mode = 0o755
                tf.addfile(d)
            link = tarfile.TarInfo("Foo.app/Versions/Current")
            link.type = tarfile.SYMTYPE
            link.linkname = "A"
            tf.addfile(link)
        dest = self._native_run("app.tar.gz")
        exe = os.path.join(dest, "Foo.app", "Contents", "MacOS", "foo")
        self.assertTrue(os.stat(exe).st_mode & stat.S_IXUSR)
        cur = os.path.join(dest, "Foo.app", "Versions", "Current")
        self.assertTrue(os.path.islink(cur))
        self.assertEqual("A", os.readlink(cur))

    def _zip_add(self, zf, name, data=b"", mode=0o644, kind=stat.S_IFREG, system=3):
        info = zipfile.ZipInfo(name)
        info.create_system = system
        info.external_attr = (kind | mode) << 16
        zf.writestr(info, data)

    @needs_symlinks
    @needs_posix_modes
    def test_native_zip_keeps_exec_bit_and_relative_symlink(self):
        path = os.path.join(self.tmp_dir.name, "app.zip")
        with zipfile.ZipFile(path, "w") as zf:
            self._zip_add(zf, "Foo.app/Contents/MacOS/foo", b"#!/bin/sh\n", 0o755)
            self._zip_add(zf, "Foo.app/Versions/A/x", b"x", 0o644)
            self._zip_add(
                zf, "Foo.app/Versions/Current", b"A", 0o755, kind=stat.S_IFLNK
            )
        dest = self._native_run("app.zip")
        exe = os.path.join(dest, "Foo.app", "Contents", "MacOS", "foo")
        self.assertEqual(0o755, stat.S_IMODE(os.stat(exe).st_mode))
        cur = os.path.join(dest, "Foo.app", "Versions", "Current")
        self.assertTrue(os.path.islink(cur))
        self.assertEqual("A", os.readlink(cur))
        self.assertTrue(os.path.exists(os.path.join(cur, "x")))

    @needs_symlinks
    def test_native_extracts_the_same_archive_again(self):
        """Recipes do that each time they run, unless they purge the destination."""
        with zipfile.ZipFile(os.path.join(self.tmp_dir.name, "a.zip"), "w") as zf:
            self._zip_add(zf, "dir/hello.txt", b"hello\n", 0o444)
            self._zip_add(zf, "current", b"dir", 0o755, kind=stat.S_IFLNK)
            self._zip_add(zf, "root", b"/Applications", 0o755, kind=stat.S_IFLNK)
        with tarfile.open(os.path.join(self.tmp_dir.name, "a.tar"), "w") as tf:
            info = tarfile.TarInfo("dir/hello.txt")
            info.size, info.mode = 6, 0o444
            tf.addfile(info, io.BytesIO(b"hello\n"))
            for name, target in (("current", "dir"), ("root", "/Applications")):
                info = tarfile.TarInfo(name)
                info.type, info.linkname = tarfile.SYMTYPE, target
                tf.addfile(info)
            info = tarfile.TarInfo("hard")
            info.type, info.linkname = tarfile.LNKTYPE, "dir/hello.txt"
            tf.addfile(info)
        for name in ("a.zip", "a.tar"):
            for run in (1, 2):
                with self.subTest(name, run=run):
                    dest = self._native_run(name)
                    self._assert_hello(dest)
                    self.assertEqual("dir", os.readlink(os.path.join(dest, "current")))

    def test_native_zip_keeps_attributes_that_signatures_need(self):
        needed = write_appledouble({"com.apple.cs.CodeDirectory": b"x"})
        other = write_appledouble({"com.apple.quarantine": b"x"})
        path = os.path.join(self.tmp_dir.name, "mac.zip")
        with zipfile.ZipFile(path, "w") as zf:
            for name in ("top", "Foo.app/a", "Foo.app/b", "Foo.app/c", "Foo.app/._d"):
                self._zip_add(zf, name, b"file")
            self._zip_add(zf, "Foo.app/d", b"file")
            for name, content in (
                ("._top", needed),
                ("Foo.app/._a", needed),
                ("Foo.app/._b", other),
                ("Foo.app/._c", b"not valid"),
                ("Foo.app/._d", needed),
                ("Foo.app/._gone", needed),
                ("Foo.app/plain", b"x"),
            ):
                self._zip_add(zf, f"__MACOSX/{name}", content)

        dest = self._native_run("mac.zip", native="auto")
        self.assertEqual({"top", "._top", "Foo.app"}, set(os.listdir(dest)))
        self.assertEqual(
            {"a", "._a", "b", "c", "d", "._d"},
            set(os.listdir(os.path.join(dest, "Foo.app"))),
        )
        for name, content in (("._top", needed), ("Foo.app/._d", b"file")):
            with open(os.path.join(dest, name), "rb") as f:
                self.assertEqual(content, f.read())

    def test_native_zip_is_unpacked_as_it_is_if_a_recipe_asks_for_python(self):
        """AppZapper's recipe does, as codesign refuses the attributes it has."""
        path = os.path.join(self.tmp_dir.name, "mac.zip")
        with zipfile.ZipFile(path, "w") as zf:
            self._zip_add(zf, "a", b"file")
            self._zip_add(zf, "__MACOSX/._a", write_appledouble({}, b"TEXT"))
        dest = self._native_run("mac.zip")
        self.assertEqual({"a", "__MACOSX"}, set(os.listdir(dest)))

    def test_native_zip_non_unix_entry_is_plain_file(self):
        path = os.path.join(self.tmp_dir.name, "dos.zip")
        with zipfile.ZipFile(path, "w") as zf:
            self._zip_add(zf, "f", b"A", 0o755, kind=stat.S_IFLNK, system=0)
        dest = self._native_run("dos.zip")
        self.assertFalse(os.path.islink(os.path.join(dest, "f")))
        with open(os.path.join(dest, "f"), "rb") as f:
            self.assertEqual(b"A", f.read())

    def _assert_zip_rejected(self, entries):
        path = os.path.join(self.tmp_dir.name, "evil.zip")
        with zipfile.ZipFile(path, "w") as zf:
            for args, kwargs in entries:
                self._zip_add(zf, *args, **kwargs)
        with self.assertRaises(ProcessorError):
            self._native_run("evil.zip")
        # Nothing may have been written outside the destination.
        self.assertEqual(["evil.zip", "out"], sorted(os.listdir(self.tmp_dir.name)))
        self.assertEqual(
            ["evil.zip"], os.listdir(os.path.join(self.tmp_dir.name, "out"))
        )
        dest = os.path.join(self.tmp_dir.name, "out", "evil.zip")
        self.assertFalse(os.path.lexists(os.path.join(dest, "link")))
        self.assertFalse(os.path.lexists(os.path.join(dest, "d", "link")))

    @needs_symlinks
    def test_native_zip_rejects_symlink_escaping_destination(self):
        self._assert_zip_rejected(
            [(("link", b"../../etc"), {"kind": stat.S_IFLNK, "mode": 0o755})]
        )

    @needs_symlinks
    def test_native_keeps_absolute_symlinks(self):
        """macOS does too. Many apps come with a link to /Applications."""
        targets = {"Applications": "/Applications", "d/broken": "/no/such/file"}
        folder = self.tmp_dir.name
        with zipfile.ZipFile(os.path.join(folder, "links.zip"), "w") as zf:
            for name, target in targets.items():
                self._zip_add(zf, name, target.encode(), 0o755, kind=stat.S_IFLNK)
        with tarfile.open(os.path.join(folder, "links.tar"), "w") as tf:
            for name, target in targets.items():
                link = tarfile.TarInfo(name)
                link.type = tarfile.SYMTYPE
                link.linkname = target
                tf.addfile(link)
        for name in ("links.zip", "links.tar"):
            with self.subTest(name):
                dest = self._native_run(name)
                found = {n: os.readlink(os.path.join(dest, n)) for n in targets}
                self.assertEqual(targets, found)

    @needs_symlinks
    def test_native_never_writes_through_an_absolute_symlink(self):
        outside = os.path.join(self.tmp_dir.name, "outside")
        os.mkdir(outside)
        for member in ("link/pwned", "link"):
            for kind in ("zip", "tar"):
                with self.subTest(member=member, kind=kind):
                    name = f"evil-{len(member)}.{kind}"
                    path = os.path.join(self.tmp_dir.name, name)
                    if kind == "zip":
                        with zipfile.ZipFile(path, "w") as zf:
                            target = outside.encode()
                            self._zip_add(zf, "link", target, kind=stat.S_IFLNK)
                            self._zip_add(zf, member, b"x")
                    else:
                        with tarfile.open(path, "w") as tf:
                            link = tarfile.TarInfo("link")
                            link.type = tarfile.SYMTYPE
                            link.linkname = outside
                            tf.addfile(link)
                            info = tarfile.TarInfo(member)
                            info.size = 1
                            tf.addfile(info, io.BytesIO(b"x"))
                    try:
                        self._native_run(name)
                    except ProcessorError:
                        pass
                    self.assertEqual([], os.listdir(outside))

    @needs_symlinks
    def test_native_rejects_links_through_an_absolute_symlink(self):
        absolute = (("d", b"/"), {"kind": stat.S_IFLNK})
        for second in (("d/link", b"x"), ("link", b"d/etc")):
            with self.subTest(second):
                self._assert_zip_rejected([absolute, (second, {"kind": stat.S_IFLNK})])

    def test_native_tar_rejects_an_absolute_hard_link(self):
        with tarfile.open(os.path.join(self.tmp_dir.name, "a.tar"), "w") as tf:
            link = tarfile.TarInfo("link")
            link.type = tarfile.LNKTYPE
            link.linkname = "/etc/hosts"
            tf.addfile(link)
        with self.assertRaises(ProcessorError):
            self._native_run("a.tar")

    def test_native_extracts_a_zip_named_as_a_tar(self):
        for name in ("a.tar.bz2", "b.tar.gz", "c.tar"):
            with self.subTest(name):
                path = os.path.join(self.tmp_dir.name, name)
                with zipfile.ZipFile(path, "w") as zf:
                    self._zip_add(zf, "dir/hello.txt", b"hello\n")
                self._assert_hello(self._native_run(name))

    def test_native_extracts_packages_and_payloads_as_tars(self):
        """As the recipes for cloudflared and DEPNotify need."""
        from autopkglib.applefmt.xar import XarWriter
        from tests.test_applefmt_unpack import END, member

        with XarWriter(os.path.join(self.tmp_dir.name, "a.pkg")) as xar:
            xar.add_directory("dir")
            xar.add_bytes("dir/hello.txt", b"hello\n")
        self._assert_hello(self._native_run("a.pkg", "tar_gzip"))
        payload = (
            member("dir", 0o40755) + member("dir/hello.txt", data=b"hello\n") + END
        )
        with gzip.open(os.path.join(self.tmp_dir.name, "Payload"), "wb") as f:
            f.write(payload)
        self._assert_hello(self._native_run("Payload", "tar_gzip"))
        with gzip.open(os.path.join(self.tmp_dir.name, "other"), "wb") as f:
            f.write(b"something else")
        with self.assertRaisesRegex(ProcessorError, "could not be opened"):
            self._native_run("other", "tar_gzip")

    def test_native_zip_with_other_data_after_it(self):
        """As the download of Any Video Converter has."""
        inner = io.BytesIO()
        with zipfile.ZipFile(inner, "w") as zf:
            self._zip_add(zf, "wrong.txt", b"x")
        path = os.path.join(self.tmp_dir.name, "a.zip")
        with zipfile.ZipFile(path, "w") as zf:
            self._zip_add(zf, "inner.zip", inner.getvalue())
            self._zip_add(zf, "dir/hello.txt", b"hello\n")
        with open(path, "ab") as f:
            f.write(b"PK\5\6" + bytes(100_000))
        dest = self._native_run("a.zip")
        self.assertEqual(sorted(os.listdir(dest)), ["dir", "inner.zip"])
        self._assert_hello(dest)

    def test_native_zip_that_is_not_one(self):
        for data in (b"", b"PK\5\6", b"PK\3\4" + bytes(100_000)):
            with self.subTest(size=len(data)):
                with open(os.path.join(self.tmp_dir.name, "a.zip"), "wb") as f:
                    f.write(data)
                with self.assertRaisesRegex(ProcessorError, "not a zip file"):
                    self._native_run("a.zip")

    def test_native_zip_names_are_utf8_even_if_not_marked(self):
        # Python marks such names, so take the mark out of the finished zip.
        path = os.path.join(self.tmp_dir.name, "names.zip")
        with zipfile.ZipFile(path, "w") as zf:
            self._zip_add(zf, "\u4e16/\u754c.txt", b"x")
        with open(path, "rb") as f:
            data = bytearray(f.read())
        data[data.index(b"PK\3\4") + 7] &= ~8
        data[data.index(b"PK\1\2") + 9] &= ~8
        with open(path, "wb") as f:
            f.write(data)
        dest = self._native_run("names.zip")
        self.assertEqual(["\u4e16"], os.listdir(dest))
        self.assertEqual(["\u754c.txt"], os.listdir(os.path.join(dest, "\u4e16")))

    def test_native_zip_names_that_are_not_utf8(self):
        path = os.path.join(self.tmp_dir.name, "names.zip")
        with zipfile.ZipFile(path, "w") as zf:
            self._zip_add(zf, "caf?.txt", b"x")
        with open(path, "rb") as f:
            data = f.read()
        with open(path, "wb") as f:
            f.write(data.replace(b"caf?", b"caf\x82"))
        self.assertEqual(["caf\xe9.txt"], os.listdir(self._native_run("names.zip")))

    @needs_symlinks
    def test_native_zip_rejects_link_target_resolved_from_link_directory(self):
        # "d/link -> ../x" stays inside, but "d/link -> ../../x" does not, even though both would be inside if resolved against some other directory.
        self._assert_zip_rejected(
            [(("d/link", b"../../x"), {"kind": stat.S_IFLNK, "mode": 0o755})]
        )

    @needs_symlinks
    def test_native_zip_rejects_write_through_extracted_symlink(self):
        # "a -> ." is allowed, "b -> a/.." climbs out through a real symlink.
        self._assert_zip_rejected(
            [
                (("a", b"."), {"kind": stat.S_IFLNK, "mode": 0o755}),
                (("b", b"a/.."), {"kind": stat.S_IFLNK, "mode": 0o755}),
                (("b/pwned", b"x"), {}),
            ]
        )

    @needs_symlinks
    def test_native_zip_rejects_member_through_preexisting_symlink(self):
        dest = os.path.join(self.tmp_dir.name, "out", "evil.zip")
        os.makedirs(dest)
        os.symlink("..", os.path.join(dest, "up"))
        self._assert_zip_rejected([(("up/pwned", b"x"), {})])

    def test_native_zip_rejects_oversized_symlink_target(self):
        path = os.path.join(self.tmp_dir.name, "big.zip")
        with zipfile.ZipFile(path, "w") as zf:
            self._zip_add(zf, "link", b"a" * 5000, 0o755, kind=stat.S_IFLNK)
        # Stub symlink() so only the size cap can reject the entry.
        with unittest.mock.patch.object(UnarchiverModule.os, "symlink"):
            with self.assertRaises(ProcessorError) as ctx:
                self._native_run("big.zip")
        self.assertIn("oversized", str(ctx.exception))

    @needs_symlinks
    def test_native_zip_rejects_late_link_redirecting_earlier_link(self):
        # "x -> y/.." is inside while y is missing, "y -> ." then moves x to the parent.
        dest = os.path.join(self.tmp_dir.name, "out", "evil.zip")
        path = os.path.join(self.tmp_dir.name, "evil.zip")
        with zipfile.ZipFile(path, "w") as zf:
            self._zip_add(zf, "x", b"y/..", 0o755, kind=stat.S_IFLNK)
            self._zip_add(zf, "y", b".", 0o755, kind=stat.S_IFLNK)
        with self.assertRaises(ProcessorError):
            self._native_run("evil.zip")
        self.assertFalse(os.path.lexists(os.path.join(dest, "x")))
        self.assertFalse(os.path.lexists(os.path.join(dest, "y")))

    @needs_symlinks
    @needs_posix_modes
    def test_native_zip_link_chain_cannot_chmod_or_write_outside(self):
        out = os.path.join(self.tmp_dir.name, "out")
        os.makedirs(out)
        os.chmod(out, 0o755)
        path = os.path.join(self.tmp_dir.name, "evil.zip")
        with zipfile.ZipFile(path, "w") as zf:
            self._zip_add(zf, "x", b"y/..", 0o755, kind=stat.S_IFLNK)
            self._zip_add(zf, "y", b".", 0o755, kind=stat.S_IFLNK)
            self._zip_add(zf, "x/", b"", 0o777, kind=stat.S_IFDIR)
            self._zip_add(zf, "x/pwned", b"x")
        with self.assertRaises(ProcessorError):
            self._native_run("evil.zip")
        self.assertEqual(0o755, stat.S_IMODE(os.stat(out).st_mode))
        self.assertEqual(["evil.zip"], os.listdir(out))
        dest = os.path.join(out, "evil.zip")
        self.assertFalse(os.path.islink(os.path.join(dest, "x")))
        self.assertFalse(os.path.islink(os.path.join(dest, "y")))

    def _assert_no_escaping_links(self, dest):
        root = os.path.realpath(dest)
        for base, dirs, files in os.walk(dest):
            for name in dirs + files:
                path = os.path.join(base, name)
                if os.path.islink(path):
                    real = os.path.realpath(path)
                    self.assertTrue(real == root or real.startswith(root + os.sep))

    @needs_symlinks
    def test_native_zip_cleanup_removes_link_made_under_earlier_link(self):
        dest = os.path.join(self.tmp_dir.name, "out", "evil.zip")
        path = os.path.join(self.tmp_dir.name, "evil.zip")
        with zipfile.ZipFile(path, "w") as zf:
            self._zip_add(zf, "sub/f", b"x")
            self._zip_add(zf, "x", b"sub", 0o755, kind=stat.S_IFLNK)
            self._zip_add(zf, "x/y", b"../..", 0o755, kind=stat.S_IFLNK)
        with self.assertRaises(ProcessorError):
            self._native_run("evil.zip")
        self.assertFalse(os.path.lexists(os.path.join(dest, "sub", "y")))
        self.assertFalse(os.path.lexists(os.path.join(dest, "x")))
        self._assert_no_escaping_links(dest)

    @needs_symlinks
    def test_native_zip_cleanup_case_variant_link_parent(self):
        probe = os.path.join(self.tmp_dir.name, "CaseProbe")
        open(probe, "w").close()
        if not os.path.exists(probe.lower()):
            self.skipTest("filesystem is case sensitive")
        dest = os.path.join(self.tmp_dir.name, "out", "evil.zip")
        path = os.path.join(self.tmp_dir.name, "evil.zip")
        with zipfile.ZipFile(path, "w") as zf:
            self._zip_add(zf, "sub/f", b"x")
            self._zip_add(zf, "a", b"sub", 0o755, kind=stat.S_IFLNK)
            self._zip_add(zf, "A/q", b"../..", 0o755, kind=stat.S_IFLNK)
        with self.assertRaises(ProcessorError):
            self._native_run("evil.zip")
        self.assertFalse(os.path.lexists(os.path.join(dest, "sub", "q")))
        self._assert_no_escaping_links(dest)

    @needs_symlinks
    def test_native_zip_link_cannot_unlink_through_preexisting_escaping_link(self):
        # "sub/P" already points outside; once "x -> sub" exists, "x/P/q" would replace outside/q.
        outside = os.path.join(self.tmp_dir.name, "outside")
        os.makedirs(outside)
        victim = os.path.join(outside, "q")
        with open(victim, "w") as f:
            f.write("keep")
        dest = os.path.join(self.tmp_dir.name, "out", "evil.zip")
        os.makedirs(os.path.join(dest, "sub"))
        os.symlink(outside, os.path.join(dest, "sub", "P"))
        path = os.path.join(self.tmp_dir.name, "evil.zip")
        with zipfile.ZipFile(path, "w") as zf:
            self._zip_add(zf, "x", b"sub", 0o755, kind=stat.S_IFLNK)
            self._zip_add(zf, "x/P/q", b"zzz", 0o755, kind=stat.S_IFLNK)
        with self.assertRaises(ProcessorError):
            self._native_run("evil.zip")
        self.assertFalse(os.path.islink(victim))
        with open(victim) as f:
            self.assertEqual("keep", f.read())
        self.assertFalse(os.path.lexists(os.path.join(dest, "x")))

    @needs_symlinks
    def test_native_zip_rejects_member_over_preexisting_inside_symlink(self):
        dest = os.path.join(self.tmp_dir.name, "out", "evil.zip")
        os.makedirs(os.path.join(dest, "sub"))
        os.symlink("sub", os.path.join(dest, "l"))
        path = os.path.join(self.tmp_dir.name, "evil.zip")
        with zipfile.ZipFile(path, "w") as zf:
            self._zip_add(zf, "l", b"x")
        with self.assertRaises(ProcessorError):
            self._native_run("evil.zip")
        self.assertEqual([], os.listdir(os.path.join(dest, "sub")))

    @needs_symlinks
    def test_native_zip_parent_check_stands_without_member_validation(self):
        dest = os.path.join(self.tmp_dir.name, "out", "evil.zip")
        os.makedirs(dest)
        os.symlink("..", os.path.join(dest, "up"))
        path = os.path.join(self.tmp_dir.name, "evil.zip")
        with zipfile.ZipFile(path, "w") as zf:
            self._zip_add(zf, "up/pwned", b"x")
        with unittest.mock.patch.object(Unarchiver, "_validate_archive_members"):
            with self.assertRaises(ProcessorError):
                self._native_run("evil.zip")
        self.assertFalse(os.path.exists(os.path.join(dest, "..", "pwned")))

    @needs_posix_modes
    def test_native_zip_drops_group_other_write(self):
        path = os.path.join(self.tmp_dir.name, "m.zip")
        with zipfile.ZipFile(path, "w") as zf:
            self._zip_add(zf, "f", b"x", 0o666)
            self._zip_add(zf, "d/", b"", 0o777, kind=stat.S_IFDIR)
        dest = self._native_run("m.zip")
        self.assertEqual(0o644, stat.S_IMODE(os.stat(os.path.join(dest, "f")).st_mode))
        self.assertEqual(0o755, stat.S_IMODE(os.stat(os.path.join(dest, "d")).st_mode))

    def test_native_tar_fails_closed_without_data_filter(self):
        path = os.path.join(self.tmp_dir.name, "evil.tar")
        with tarfile.open(path, "w") as tf:
            link = tarfile.TarInfo("a")
            link.type = tarfile.SYMTYPE
            link.linkname = self.tmp_dir.name
            tf.addfile(link)
            data = b"x"
            info = tarfile.TarInfo("a/pwned")
            info.size = 1
            tf.addfile(info, io.BytesIO(data))
        with unittest.mock.patch.object(tarfile, "data_filter", create=True):
            del tarfile.data_filter
            with self.assertRaises(ProcessorError) as ctx:
                self._native_run("evil.tar")
        self.assertIn("data filter", str(ctx.exception))
        self.assertFalse(os.path.exists(os.path.join(self.tmp_dir.name, "pwned")))
        dest = os.path.join(self.tmp_dir.name, "out", "evil.tar")
        self.assertEqual([], os.listdir(dest))

    def test_native_gzip_raises_clear_error(self):
        path = os.path.join(self.tmp_dir.name, "x.gzip")
        with gzip.open(path, "wb") as f:
            f.write(b"data")
        with self.assertRaises(ProcessorError) as ctx:
            self._native_run("x.gzip", "gzip")
        msg = str(ctx.exception)
        self.assertIn("gzip", msg)
        self.assertIn("macOS", msg)
