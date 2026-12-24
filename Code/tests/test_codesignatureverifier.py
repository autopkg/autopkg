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
import sys
import types
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from autopkglib import ProcessorError
from autopkglib.CodeSignatureVerifier import CodeSignatureVerifier


class TestCodeSignatureVerifierCommon(unittest.TestCase):
    """Platform-independent CodeSignatureVerifier tests."""

    def test_main_warns_unconditionally_when_disabled(self):
        """Disabled verification should warn even without verbose output."""
        processor = CodeSignatureVerifier()
        processor.env = {
            "DISABLE_CODE_SIGNATURE_VERIFICATION": "1",
            "input_path": "/path/to/test.app",
            "verbose": 0,
        }

        module = sys.modules[CodeSignatureVerifier.__module__]
        with patch.object(module, "log_err") as mock_log_err:
            processor.main()

        mock_log_err.assert_called_once_with(
            "WARNING: Code signature verification disabled for this recipe run."
        )

    def test_main_rejects_non_string_requirement(self):
        """A non-string requirement should raise before any work."""
        processor = CodeSignatureVerifier()
        processor.env = {
            "input_path": "/path/to/test.app",
            "requirement": ["identifier x"],
        }

        module = sys.modules[CodeSignatureVerifier.__module__]
        with patch.object(module.sys, "platform", "darwin"):
            with self.assertRaisesRegex(
                ProcessorError, "'requirement' must be a string"
            ):
                processor.main()

    def test_main_rejects_non_list_additional_arguments(self):
        """A non-list codesign_additional_arguments should raise."""
        processor = CodeSignatureVerifier()
        processor.env = {
            "input_path": "/path/to/test.app",
            "codesign_additional_arguments": "--force",
        }

        module = sys.modules[CodeSignatureVerifier.__module__]
        with patch.object(module.sys, "platform", "darwin"):
            with self.assertRaisesRegex(
                ProcessorError, "'codesign_additional_arguments' must be a list"
            ):
                processor.main()

    def test_main_rejects_non_list_expected_authority_names(self):
        """A non-list expected_authority_names should raise."""
        processor = CodeSignatureVerifier()
        processor.env = {
            "input_path": "/path/to/test.pkg",
            "expected_authority_names": "Some Authority",
        }

        module = sys.modules[CodeSignatureVerifier.__module__]
        with patch.object(module.sys, "platform", "darwin"):
            with self.assertRaisesRegex(
                ProcessorError, "'expected_authority_names' must be a list"
            ):
                processor.main()

    def test_main_rejects_null_additional_arguments(self):
        """A null codesign_additional_arguments should raise, not crash later."""
        processor = CodeSignatureVerifier()
        processor.env = {
            "input_path": "/path/to/test.app",
            "codesign_additional_arguments": None,
        }

        module = sys.modules[CodeSignatureVerifier.__module__]
        with patch.object(module.sys, "platform", "darwin"):
            with self.assertRaisesRegex(
                ProcessorError, "'codesign_additional_arguments' must be a list"
            ):
                processor.main()

    def test_main_rejects_non_string_additional_argument(self):
        """A non-string entry in codesign_additional_arguments should raise."""
        processor = CodeSignatureVerifier()
        processor.env = {
            "input_path": "/path/to/test.app",
            "codesign_additional_arguments": ["--force", 1],
        }

        module = sys.modules[CodeSignatureVerifier.__module__]
        with patch.object(module.sys, "platform", "darwin"):
            with self.assertRaisesRegex(
                ProcessorError, "'codesign_additional_arguments' must be a list"
            ):
                processor.main()

    def test_main_rejects_non_string_authority_name(self):
        """A non-string entry in expected_authority_names should raise."""
        processor = CodeSignatureVerifier()
        processor.env = {
            "input_path": "/path/to/test.pkg",
            "expected_authority_names": ["Authority 1", 2],
        }

        module = sys.modules[CodeSignatureVerifier.__module__]
        with patch.object(module.sys, "platform", "darwin"):
            with self.assertRaisesRegex(
                ProcessorError, "'expected_authority_names' must be a list"
            ):
                processor.main()

    def test_codesign_verify_wraps_launch_error(self):
        processor = CodeSignatureVerifier()
        processor.env = {}
        module = sys.modules[CodeSignatureVerifier.__module__]

        with (
            patch.object(module.sys, "platform", "darwin"),
            patch.object(
                module.os, "uname", return_value=("", "", "20.0", "", ""), create=True
            ),
            patch("subprocess.Popen", side_effect=OSError(2, "missing")),
        ):
            with self.assertRaisesRegex(ProcessorError, "codesign execution failed"):
                processor.codesign_verify("/path/to/test.app")

    @unittest.skipUnless(sys.platform == "darwin", "Requires macOS")
    def test_pkgutil_check_signature_wraps_launch_error(self):
        processor = CodeSignatureVerifier()

        with patch("subprocess.Popen", side_effect=OSError(2, "missing")):
            with self.assertRaisesRegex(ProcessorError, "pkgutil execution failed"):
                processor.pkgutil_check_signature("/path/to/test.pkg")


HERE = os.path.dirname(os.path.abspath(__file__))
COMPONENT = os.path.join(HERE, "fixtures", "applefmt", "component.pkg")
NAMES = [
    "Software Update",
    "Apple Software Update Certification Authority",
    "Apple Root CA",
]

try:
    import asn1crypto  # noqa: F401
    import cryptography  # noqa: F401
    from tests.applefmt_testca import make_chain, sign_package

    HAS_CRYPTO = True
except ImportError:
    HAS_CRYPTO = False


class _FakeSignatureError(Exception):
    pass


def _fake_pkgsig(names=None, error=None):
    """Return a stand-in for autopkglib.applefmt.pkgsig."""
    module = types.ModuleType("autopkglib.applefmt.pkgsig")
    module.SignatureError = _FakeSignatureError
    if error is not None:
        module.verify_package_signature = Mock(side_effect=error)
    else:
        module.verify_package_signature = Mock(return_value=list(names or NAMES))
    return module


class TestCodeSignatureVerifierLinux(unittest.TestCase):
    """Flat package verification on Linux, with macOS left on pkgutil."""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.module = sys.modules[CodeSignatureVerifier.__module__]

    def _processor(self, input_path, **env):
        processor = CodeSignatureVerifier()
        processor.env = {"input_path": input_path, **env}
        return processor

    def _pkg(self, name="Foo.pkg"):
        path = os.path.join(self.tmp.name, name)
        with open(path, "wb") as handle:
            handle.write(b"xar!")
        return path

    def _run(self, processor, pkgsig=None, uname="7.3.0-12-generic", codesig=None):
        patches = [
            patch.object(self.module.sys, "platform", "linux"),
            patch.object(
                self.module.os, "uname", return_value=("", "", uname), create=True
            ),
            patch.object(
                self.module.subprocess,
                "Popen",
                side_effect=AssertionError("must not shell out"),
            ),
        ]
        if pkgsig is not None:
            patches.append(
                patch.dict(sys.modules, {"autopkglib.applefmt.pkgsig": pkgsig})
            )
        if codesig is not None:
            patches.append(
                patch.dict(sys.modules, {"autopkglib.applefmt.codesig": codesig})
            )
        for each in patches:
            each.start()
            self.addCleanup(each.stop)
        processor.main()

    def test_linux_pkg_uses_python_verifier(self):
        path = self._pkg()
        fake = _fake_pkgsig()
        self._run(self._processor(path, expected_authority_names=NAMES), fake)
        fake.verify_package_signature.assert_called_once_with(
            path, allow_signing_time=True
        )

    def test_linux_unconfirmed_signing_time_setting(self):
        """The command line and preferences can have it as text."""
        for value, wanted in (
            (True, True),
            (False, False),
            ("True", True),
            ("false", False),
            ("no", False),
            ("", False),
            ("maybe", None),
        ):
            with self.subTest(value=value):
                fake = _fake_pkgsig()
                processor = self._processor(
                    self._pkg(),
                    expected_authority_names=NAMES,
                    allow_unconfirmed_signing_time=value,
                )
                if wanted is None:
                    with self.assertRaisesRegex(ProcessorError, "true or false"):
                        self._run(processor, fake)
                    continue
                self._run(processor, fake)
                args = fake.verify_package_signature.call_args
                self.assertIs(args.kwargs["allow_signing_time"], wanted)

    def test_linux_mismatched_names_raises(self):
        fake = _fake_pkgsig(["Other", "Apple Root CA"])
        processor = self._processor(self._pkg(), expected_authority_names=NAMES)
        with self.assertRaisesRegex(ProcessorError, "Mismatch in authority names"):
            self._run(processor, fake)

    def test_linux_verifier_failure_raises(self):
        fake = _fake_pkgsig(error=_FakeSignatureError("TOC checksum does not match"))
        processor = self._processor(self._pkg(), expected_authority_names=NAMES)
        with self.assertRaisesRegex(
            ProcessorError, "Code signature verification failed"
        ) as ctx:
            self._run(processor, fake)
        # The reason is in the error itself, not only in verbose output.
        self.assertIn("TOC checksum does not match", str(ctx.exception))
        self.assertIn("DISABLE_CODE_SIGNATURE_VERIFICATION", str(ctx.exception))

    def _app(self, **env):
        path = os.path.join(self.tmp.name, "Foo.app")
        os.makedirs(path, exist_ok=True)
        return self._processor(path, requirement="identifier x", **env)

    def test_linux_app_uses_python_verifier(self):
        for env, strict, deep in (
            ({}, True, True),
            ({"strict_verification": None}, True, True),
            ({"strict_verification": False}, False, True),
            ({"deep_verification": False}, True, False),
        ):
            fake = Mock(CodeSignatureError=_FakeSignatureError)
            fake.verify_code_signature.return_value = NAMES
            processor = self._app(**env)
            with self.subTest(env=env):
                self._run(processor, codesig=fake)
                fake.verify_code_signature.assert_called_once_with(
                    processor.env["input_path"],
                    "identifier x",
                    strict=strict,
                    deep=deep,
                )

    def test_linux_app_in_a_disk_image(self):
        fake = Mock(CodeSignatureError=_FakeSignatureError)
        fake.verify_code_signature.return_value = NAMES
        processor = self._app()
        processor.env["input_path"] = "/x/Foo.dmg/F*.app"
        with patch.object(processor, "mount", return_value=self.tmp.name) as mount:
            with patch.object(processor, "unmount_if_mounted") as unmount:
                self._run(processor, codesig=fake)
        mount.assert_called_once_with("/x/Foo.dmg")
        unmount.assert_called_once_with("/x/Foo.dmg")
        path = fake.verify_code_signature.call_args.args[0]
        self.assertEqual(path, os.path.join(self.tmp.name, "Foo.app"))

    def test_linux_app_failure_raises_with_the_reason(self):
        fake = Mock(CodeSignatureError=_FakeSignatureError)
        fake.verify_code_signature.side_effect = _FakeSignatureError("a.txt was added")
        with self.assertRaisesRegex(
            ProcessorError, "Code signature verification failed: a.txt was added"
        ):
            self._run(self._app(), codesig=fake)

    def test_windows_app_raises_macos_only(self):
        with patch.object(self.module.sys, "platform", "win32"):
            with self.assertRaisesRegex(ProcessorError, "only supported on macOS"):
                self._app().main()

    def test_linux_app_needs_a_requirement(self):
        fake = Mock(CodeSignatureError=_FakeSignatureError)
        processor = self._app()
        del processor.env["requirement"]
        with self.assertRaisesRegex(ProcessorError, "No 'requirement' set"):
            self._run(processor, codesig=fake)
        fake.verify_code_signature.assert_not_called()

    def test_linux_app_refuses_additional_arguments(self):
        """They could make codesign stricter, so they are not ignored."""
        fake = Mock(CodeSignatureError=_FakeSignatureError)
        processor = self._app(codesign_additional_arguments=["--check-notarization"])
        with self.assertRaisesRegex(ProcessorError, "only supported on macOS"):
            self._run(processor, codesig=fake)
        fake.verify_code_signature.assert_not_called()

    def test_linux_xip_and_dmg_raise_macos_only(self):
        for name in ("Foo.xip", "Foo.dmg"):
            processor = self._processor(self._pkg(name), expected_authority_names=NAMES)
            with self.subTest(name=name):
                with self.assertRaisesRegex(
                    ProcessorError, "only supported on macOS"
                ) as ctx:
                    self._run(processor, _fake_pkgsig())
                self.assertIn("DISABLE_CODE_SIGNATURE_VERIFICATION", str(ctx.exception))

    def test_linux_bundle_pkg_directory_raises(self):
        for name in ("Foo.pkg", "Foo.mpkg"):
            path = os.path.join(self.tmp.name, name)
            os.mkdir(path)
            fake = _fake_pkgsig()
            processor = self._processor(path, expected_authority_names=NAMES)
            with self.subTest(name=name):
                with self.assertRaisesRegex(ProcessorError, "only supported on macOS"):
                    self._run(processor, fake)
                fake.verify_package_signature.assert_not_called()

    def test_linux_flat_mpkg_is_verified_like_a_pkg(self):
        fake = _fake_pkgsig()
        path = self._pkg("Foo.mpkg")
        self._run(self._processor(path, expected_authority_names=NAMES), fake)
        fake.verify_package_signature.assert_called_once()

    def test_linux_skips_darwin_version_check(self):
        processor = self._processor(self._pkg(), expected_authority_names=NAMES)
        fake = _fake_pkgsig()
        with patch.object(processor, "output") as output:
            self._run(processor, fake, uname="7.3.0-12-generic")
        fake.verify_package_signature.assert_called_once()
        for call in output.call_args_list:
            self.assertNotIn("10.6", call.args[0])

    def test_linux_missing_dependencies_raise_clearly(self):
        processor = self._processor(self._pkg(), expected_authority_names=NAMES)
        # A None entry in sys.modules makes the import raise ImportError.
        with patch.dict(sys.modules, {"autopkglib.applefmt.pkgsig": None}):
            with self.assertRaises(ProcessorError) as ctx:
                self._run(processor)
        message = str(ctx.exception)
        self.assertIn("cryptography", message)
        self.assertIn("asn1crypto", message)
        self.assertIn("Running on Linux", message)

    def test_darwin_still_uses_pkgutil(self):
        processor = self._processor(self._pkg(), expected_authority_names=NAMES)
        sentinel = _fake_pkgsig()
        with (
            patch.object(self.module.sys, "platform", "darwin"),
            patch.object(
                self.module.os, "uname", return_value=("", "", "23.0.0"), create=True
            ),
            patch.dict(sys.modules, {"autopkglib.applefmt.pkgsig": sentinel}),
            patch.object(
                processor, "pkgutil_check_signature", return_value=(True, NAMES)
            ) as pkgutil,
        ):
            processor.main()
        pkgutil.assert_called_once()
        sentinel.verify_package_signature.assert_not_called()

    @unittest.skipUnless(sys.platform == "linux" and HAS_CRYPTO, "Linux end-to-end")
    def test_linux_end_to_end_with_test_ca(self):
        chain = make_chain(names=NAMES)
        signed = os.path.join(self.tmp.name, "signed.pkg")
        sign_package(COMPONENT, signed, chain)
        processor = self._processor(signed, expected_authority_names=NAMES)
        with patch(
            "autopkglib.applefmt.pkgsig.apple_root_ders",
            return_value=[chain.root_der],
        ):
            processor.main()

    @unittest.skipUnless(sys.platform == "linux" and HAS_CRYPTO, "Linux end-to-end")
    def test_linux_end_to_end_unsigned_fails(self):
        chain = make_chain(names=NAMES)
        processor = self._processor(COMPONENT, expected_authority_names=NAMES)
        with patch(
            "autopkglib.applefmt.pkgsig.apple_root_ders",
            return_value=[chain.root_der],
        ):
            with self.assertRaisesRegex(
                ProcessorError, "Code signature verification failed: .* is not signed"
            ):
                processor.main()


@unittest.skipUnless(sys.platform == "darwin", "macOS codesign utility only")
class TestCodeSignatureVerifier(unittest.TestCase):
    """Test cases for CodeSignatureVerifier processor."""

    def setUp(self):
        """Set up test fixtures."""
        self.tmp_dir = TemporaryDirectory()
        self.processor = CodeSignatureVerifier()
        self.processor.env = {
            "input_path": "/path/to/test.app",
        }

    def tearDown(self):
        """Clean up after tests."""
        self.tmp_dir.cleanup()

    def _create_mock_process(self, returncode=0, stdout="", stderr=""):
        """Create a mock subprocess.Popen for testing."""
        mock_proc = Mock()
        mock_proc.returncode = returncode
        mock_proc.communicate.return_value = (stdout, stderr)
        return mock_proc

    # Test main functionality
    def test_main_skips_when_disabled(self):
        """Test that main() skips verification when disabled."""
        self.processor.env["DISABLE_CODE_SIGNATURE_VERIFICATION"] = "1"

        module = sys.modules[CodeSignatureVerifier.__module__]
        with patch.object(module, "log_err") as mock_log_err:
            self.processor.main()

        mock_log_err.assert_called_with(
            "WARNING: Code signature verification disabled for this recipe run."
        )

    def test_main_processes_app_bundle(self):
        """Test that main() processes application bundles correctly."""
        app_path = os.path.join(self.tmp_dir.name, "TestApp.app")
        os.makedirs(app_path)
        self.processor.env["input_path"] = app_path

        with patch.object(self.processor, "process_code_signature") as mock_process:
            self.processor.main()

        mock_process.assert_called_once_with(app_path)

    def test_main_processes_pkg_file(self):
        """Test that main() processes installer packages correctly."""
        pkg_path = os.path.join(self.tmp_dir.name, "test.pkg")
        open(pkg_path, "a", encoding="utf-8").close()  # Create empty file
        self.processor.env["input_path"] = pkg_path

        module = sys.modules[CodeSignatureVerifier.__module__]
        with (
            patch.object(module.os, "uname", return_value=("", "", "20.0.0", "", "")),
            patch.object(self.processor, "process_installer_package") as mock_process,
        ):
            self.processor.main()

        mock_process.assert_called_once_with(pkg_path)

    def test_main_processes_dmg_content(self):
        """Test that main() mounts DMG and processes content inside."""
        dmg_path = os.path.join(self.tmp_dir.name, "test.dmg")
        mount_point = os.path.join(self.tmp_dir.name, "mount")
        app_path = os.path.join(mount_point, "TestApp.app")
        self.processor.env["input_path"] = f"{dmg_path}/TestApp.app"

        with (
            patch.object(
                self.processor, "mount", return_value=mount_point
            ) as mock_mount,
            patch.object(
                self.processor,
                "glob_paths_in_mount",
                return_value=(app_path, [app_path]),
            ) as mock_glob,
            patch.object(self.processor, "process_code_signature") as mock_process,
            patch.object(self.processor, "unmount_if_mounted") as mock_unmount,
        ):
            self.processor.main()

        mock_mount.assert_called_once_with(dmg_path)
        mock_glob.assert_called_once_with(mount_point, "TestApp.app")
        mock_process.assert_called_once_with(app_path)
        mock_unmount.assert_called_once_with(dmg_path)

    def test_main_raises_error_on_no_glob_matches(self):
        """Test that main() raises error when glob finds no matches."""
        missing_path = os.path.join(self.tmp_dir.name, "not-here.app")
        self.processor.env["input_path"] = missing_path

        with self.assertRaises(ProcessorError) as context:
            self.processor.main()

        self.assertIn(f"Error processing path '{missing_path}'", str(context.exception))

    def test_main_warns_on_multiple_glob_matches(self):
        """Test that main() warns when glob finds multiple matches."""
        app_one = os.path.join(self.tmp_dir.name, "One.app")
        app_two = os.path.join(self.tmp_dir.name, "Two.app")
        os.makedirs(app_one)
        os.makedirs(app_two)
        input_glob = os.path.join(self.tmp_dir.name, "*.app")
        self.processor.env["input_path"] = input_glob

        with (
            patch.object(self.processor, "output") as mock_output,
            patch.object(self.processor, "process_code_signature") as mock_process,
        ):
            self.processor.main()

        mock_output.assert_any_call(
            f"WARNING: Multiple paths match 'input_path' glob '{input_glob}':"
        )
        mock_output.assert_any_call(f"  - {app_one}")
        mock_output.assert_any_call(f"  - {app_two}")
        mock_process.assert_called_once()
        self.assertIn(mock_process.call_args.args[0], [app_one, app_two])

    def test_main_skips_pkg_verification_on_old_macos(self):
        """Test that main() skips pkg verification on macOS 10.6."""
        pkg_path = os.path.join(self.tmp_dir.name, "test.pkg")
        open(pkg_path, "a", encoding="utf-8").close()
        self.processor.env["input_path"] = pkg_path

        module = sys.modules[CodeSignatureVerifier.__module__]
        with (
            patch.object(module.os, "uname", return_value=("", "", "10.8.0", "", "")),
            patch.object(self.processor, "output") as mock_output,
            patch.object(self.processor, "process_installer_package") as mock_process,
        ):
            self.processor.main()

        mock_output.assert_called_with(
            "WARNING: Installer package signature verification not supported on Mac OS X 10.6"
        )
        mock_process.assert_not_called()

    # Test codesign verification
    @unittest.skipUnless(sys.platform == "darwin", "Requires macOS")
    def test_codesign_verify_success(self):
        """Test successful codesign verification."""
        mock_proc = self._create_mock_process(returncode=0)

        with patch("subprocess.Popen", return_value=mock_proc):
            result = self.processor.codesign_verify("/path/to/app")

        self.assertTrue(result)

    @unittest.skipUnless(sys.platform == "darwin", "Requires macOS")
    def test_codesign_verify_failure(self):
        """Test failed codesign verification."""
        mock_proc = self._create_mock_process(returncode=1, stderr="signature invalid")

        with patch("subprocess.Popen", return_value=mock_proc):
            with patch.object(self.processor, "output"):
                result = self.processor.codesign_verify("/path/to/app")

        self.assertFalse(result)

    @unittest.skipUnless(sys.platform == "darwin", "Requires macOS")
    def test_codesign_verify_with_requirement(self):
        """Test codesign verification with requirement string."""
        requirement = 'identifier "com.example.app"'
        mock_proc = self._create_mock_process(returncode=0)

        with patch("subprocess.Popen", return_value=mock_proc) as mock_popen:
            result = self.processor.codesign_verify(
                "/path/to/app", test_requirement=requirement
            )

        self.assertTrue(result)
        # Verify requirement was added to command
        call_args = mock_popen.call_args[0][0]
        self.assertIn("--test-requirement", call_args)
        self.assertIn(f"={requirement}", call_args)

    @unittest.skipUnless(sys.platform == "darwin", "Requires macOS")
    def test_codesign_verify_with_deep_verification(self):
        """Test codesign verification with deep verification enabled."""
        mock_proc = self._create_mock_process(returncode=0)

        with patch("subprocess.Popen", return_value=mock_proc) as mock_popen:
            with patch("os.uname", return_value=("", "", "20.0", "", "")):  # macOS 11+
                result = self.processor.codesign_verify(
                    "/path/to/app", deep_verification=True
                )

        self.assertTrue(result)
        # Verify --deep was added to command
        call_args = mock_popen.call_args[0][0]
        self.assertIn("--deep", call_args)

    @unittest.skipUnless(sys.platform == "darwin", "Requires macOS")
    def test_codesign_verify_without_deep_verification(self):
        """Test codesign verification with deep verification disabled."""
        mock_proc = self._create_mock_process(returncode=0)

        with patch("subprocess.Popen", return_value=mock_proc) as mock_popen:
            with patch("os.uname", return_value=("", "", "20.0", "", "")):  # macOS 11+
                result = self.processor.codesign_verify(
                    "/path/to/app", deep_verification=False
                )

        self.assertTrue(result)
        # Verify --deep was NOT added to command
        call_args = mock_popen.call_args[0][0]
        self.assertNotIn("--deep", call_args)

    @unittest.skipUnless(sys.platform == "darwin", "Requires macOS")
    def test_codesign_verify_with_strict_verification(self):
        """Test codesign verification with strict verification enabled."""
        mock_proc = self._create_mock_process(returncode=0)

        with patch("subprocess.Popen", return_value=mock_proc) as mock_popen:
            with patch("os.uname", return_value=("", "", "20.0", "", "")):  # macOS 11+
                result = self.processor.codesign_verify(
                    "/path/to/app", strict_verification=True
                )

        self.assertTrue(result)
        # Verify --strict was added to command
        call_args = mock_popen.call_args[0][0]
        self.assertIn("--strict", call_args)

    @unittest.skipUnless(sys.platform == "darwin", "Requires macOS")
    def test_codesign_verify_defaults_to_strict_verification(self):
        """codesign_verify should pass --strict when not given an argument."""
        mock_proc = self._create_mock_process(returncode=0)

        with patch("subprocess.Popen", return_value=mock_proc) as mock_popen:
            with patch("os.uname", return_value=("", "", "20.0", "", "")):  # macOS 11+
                result = self.processor.codesign_verify("/path/to/app")

        self.assertTrue(result)
        # Verify --strict was added by default
        call_args = mock_popen.call_args[0][0]
        self.assertIn("--strict", call_args)

    @unittest.skipUnless(sys.platform == "darwin", "Requires macOS")
    def test_codesign_verify_without_strict_verification(self):
        """Test codesign verification with strict verification disabled."""
        mock_proc = self._create_mock_process(returncode=0)

        with patch("subprocess.Popen", return_value=mock_proc) as mock_popen:
            with patch("os.uname", return_value=("", "", "20.0", "", "")):  # macOS 11+
                result = self.processor.codesign_verify(
                    "/path/to/app", strict_verification=False
                )

        self.assertTrue(result)
        # Verify --no-strict was added to command
        call_args = mock_popen.call_args[0][0]
        self.assertIn("--no-strict", call_args)

    @unittest.skipUnless(sys.platform == "darwin", "Requires macOS")
    def test_codesign_verify_with_additional_arguments(self):
        """Test codesign verification with additional arguments."""
        additional_args = ["--foo", "--bar"]
        mock_proc = self._create_mock_process(returncode=0)

        with patch("subprocess.Popen", return_value=mock_proc) as mock_popen:
            result = self.processor.codesign_verify(
                "/path/to/app", codesign_additional_arguments=additional_args
            )

        self.assertTrue(result)
        # Verify additional arguments were added
        call_args = mock_popen.call_args[0][0]
        self.assertIn("--foo", call_args)
        self.assertIn("--bar", call_args)

    @unittest.skipUnless(sys.platform == "darwin", "Requires macOS")
    def test_codesign_verify_logs_debug_info(self):
        """Test that codesign verification logs debug info when enabled."""
        self.processor.env["CODE_SIGNATURE_VERIFICATION_DEBUG"] = "1"
        requirement = 'identifier "com.example.app"'
        mock_proc = self._create_mock_process(returncode=0)

        with patch("subprocess.Popen", return_value=mock_proc):
            with patch.object(self.processor, "output") as mock_output:
                self.processor.codesign_verify(
                    "/path/to/app", test_requirement=requirement
                )

        # Should log the requirement and command
        mock_output.assert_any_call(f"Requirement: {requirement}")

    # Test pkgutil verification
    def test_pkgutil_check_signature_success(self):
        """Test successful pkgutil signature check."""
        output = """Package "test.pkg":
   Status: signed by a certificate trusted by Mac OS X
   Certificate Chain:
    1. Developer ID Installer: Example Developer (ABCD123456)
       SHA1 fingerprint: XX XX XX XX XX XX XX XX XX XX XX XX XX XX XX XX XX XX XX XX
    2. Developer ID Certification Authority
       SHA1 fingerprint: YY YY YY YY YY YY YY YY YY YY YY YY YY YY YY YY YY YY YY YY
    3. Apple Root CA
       SHA1 fingerprint: ZZ ZZ ZZ ZZ ZZ ZZ ZZ ZZ ZZ ZZ ZZ ZZ ZZ ZZ ZZ ZZ ZZ ZZ ZZ ZZ"""

        mock_proc = self._create_mock_process(returncode=0, stdout=output)

        with patch("subprocess.Popen", return_value=mock_proc):
            success, authorities = self.processor.pkgutil_check_signature(
                "/path/to/test.pkg"
            )

        self.assertTrue(success)
        expected_authorities = [
            "Developer ID Installer: Example Developer (ABCD123456)",
            "Developer ID Certification Authority",
            "Apple Root CA",
        ]
        self.assertEqual(authorities, expected_authorities)

    def test_pkgutil_check_signature_failure(self):
        """Test failed pkgutil signature check."""
        mock_proc = self._create_mock_process(
            returncode=1, stderr="signature verification failed"
        )

        with patch("subprocess.Popen", return_value=mock_proc):
            with patch.object(self.processor, "output"):
                success, authorities = self.processor.pkgutil_check_signature(
                    "/path/to/test.pkg"
                )

        self.assertFalse(success)
        self.assertEqual(authorities, [])

    # Test code signature processing
    def test_process_code_signature_success(self):
        """Test successful code signature processing."""
        self.processor.env["requirement"] = 'identifier "com.example.app"'

        with patch.object(self.processor, "codesign_verify", return_value=True):
            with patch.object(self.processor, "output") as mock_output:
                self.processor.process_code_signature("/path/to/app")

        mock_output.assert_any_call("Signature is valid")

    @unittest.skipUnless(sys.platform == "darwin", "Requires macOS")
    def test_process_code_signature_defaults_strict_verification(self):
        """Undefined strict_verification should pass --strict on codesign path."""
        self.processor.env["requirement"] = 'identifier "com.example.app"'
        mock_proc = self._create_mock_process(returncode=0)

        with patch("subprocess.Popen", return_value=mock_proc) as mock_popen:
            with patch("os.uname", return_value=("", "", "20.0", "", "")):  # macOS 11+
                with patch.object(self.processor, "output"):
                    self.processor.process_code_signature("/path/to/app")

        call_args = mock_popen.call_args[0][0]
        self.assertIn("--strict", call_args)

    def test_process_code_signature_failure(self):
        """Test failed code signature processing."""
        self.processor.env["requirement"] = 'identifier "com.example.app"'

        with patch.object(self.processor, "codesign_verify", return_value=False):
            with self.assertRaises(ProcessorError) as context:
                self.processor.process_code_signature("/path/to/app")

            self.assertIn("Code signature verification failed", str(context.exception))

    def test_process_code_signature_requires_pinning(self):
        """Missing requirement should fail closed before verifying."""
        with patch.object(self.processor, "codesign_verify") as mock_verify:
            with self.assertRaises(ProcessorError) as context:
                self.processor.process_code_signature("/path/to/app")

        self.assertIn("No 'requirement' set", str(context.exception))
        mock_verify.assert_not_called()

    def test_process_code_signature_requirement_via_additional_args(self):
        """A requirement in codesign_additional_arguments satisfies the gate."""
        self.processor.env["codesign_additional_arguments"] = [
            "-R",
            "=anchor apple generic",
        ]

        with patch.object(self.processor, "codesign_verify", return_value=True):
            with patch.object(self.processor, "output") as mock_output:
                self.processor.process_code_signature("/path/to/app")

        mock_output.assert_any_call("Signature is valid")

    def test_process_code_signature_requirement_via_attached_arg(self):
        """An attached --test-requirement=<req> arg satisfies the gate."""
        self.processor.env["codesign_additional_arguments"] = [
            "--test-requirement=anchor apple generic",
        ]

        with patch.object(self.processor, "codesign_verify", return_value=True):
            with patch.object(self.processor, "output") as mock_output:
                self.processor.process_code_signature("/path/to/app")

        mock_output.assert_any_call("Signature is valid")

    def test_process_code_signature_requirement_mismatch_exit_3(self):
        """codesign exit 3 should report a signing-identity mismatch."""
        self.processor.env["requirement"] = 'identifier "com.example.app"'
        self.processor.codesign_returncode = 3

        with patch.object(self.processor, "codesign_verify", return_value=False):
            with patch.object(self.processor, "output"):
                with self.assertRaises(ProcessorError) as context:
                    self.processor.process_code_signature("/path/to/app")

        self.assertIn("unexpected identity", str(context.exception))

    def test_process_code_signature_invalid_signature_exit_1(self):
        """codesign exit 1 should report an unsigned or invalid signature."""
        self.processor.env["requirement"] = 'identifier "com.example.app"'
        self.processor.codesign_returncode = 1

        with patch.object(self.processor, "codesign_verify", return_value=False):
            with patch.object(self.processor, "output"):
                with self.assertRaises(ProcessorError) as context:
                    self.processor.process_code_signature("/path/to/app")

        self.assertIn("unsigned or", str(context.exception))

    def test_process_code_signature_argument_error_exit_2(self):
        """codesign exit 2 should report a codesign argument error."""
        self.processor.env["requirement"] = 'identifier "com.example.app"'
        self.processor.codesign_returncode = 2

        with patch.object(self.processor, "codesign_verify", return_value=False):
            with patch.object(self.processor, "output"):
                with self.assertRaises(ProcessorError) as context:
                    self.processor.process_code_signature("/path/to/app")

        self.assertIn("codesign rejected its arguments", str(context.exception))

    def test_process_code_signature_rejects_requirements_key(self):
        """The misspelled 'requirements' key should raise before verifying."""
        self.processor.env["requirements"] = 'identifier "com.example.app"'

        with patch.object(self.processor, "codesign_verify") as mock_verify:
            with self.assertRaises(ProcessorError) as context:
                self.processor.process_code_signature("/path/to/app")

        self.assertIn(
            "Use 'requirement' instead of 'requirements'", str(context.exception)
        )
        mock_verify.assert_not_called()

    def test_process_code_signature_rejects_expected_authority_names(self):
        """expected_authority_names without a requirement should fail closed."""
        self.processor.env["expected_authority_names"] = ["Some Authority"]

        with patch.object(self.processor, "codesign_verify") as mock_verify:
            with patch.object(self.processor, "output"):
                with self.assertRaises(ProcessorError) as context:
                    self.processor.process_code_signature("/path/to/app")

        self.assertIn(
            "Using 'expected_authority_names' to verify an application "
            "signature is not supported",
            str(context.exception),
        )
        mock_verify.assert_not_called()

    def test_process_code_signature_ignores_authority_names_with_requirement(self):
        """Leaked expected_authority_names should not block requirement checks."""
        self.processor.env["requirement"] = 'identifier "com.example.app"'
        self.processor.env["expected_authority_names"] = ["Some Authority"]

        with patch.object(
            self.processor, "codesign_verify", return_value=True
        ) as mock_verify:
            with patch.object(self.processor, "output") as mock_output:
                self.processor.process_code_signature("/path/to/app")

        mock_verify.assert_called_once_with(
            "/path/to/app",
            'identifier "com.example.app"',
            True,
            True,
            [],
        )
        mock_output.assert_any_call(
            "WARNING: Ignoring 'expected_authority_names' on the "
            "codesign path; 'requirement' is verifying the signature."
        )
        mock_output.assert_any_call("Signature is valid")

    def test_process_code_signature_empty_authority_names_with_requirement_arg(
        self,
    ):
        """An empty leaked expected_authority_names is ignored without warning."""
        additional_args = ["-R", "=anchor apple generic"]
        self.processor.env["codesign_additional_arguments"] = additional_args
        self.processor.env["expected_authority_names"] = []

        with patch.object(
            self.processor, "codesign_verify", return_value=True
        ) as mock_verify:
            with patch.object(self.processor, "output") as mock_output:
                self.processor.process_code_signature("/path/to/app")

        mock_verify.assert_called_once_with(
            "/path/to/app",
            None,
            True,
            True,
            additional_args,
        )
        warnings = [
            call.args[0]
            for call in mock_output.call_args_list
            if call.args and "Ignoring 'expected_authority_names'" in call.args[0]
        ]
        self.assertEqual(warnings, [])
        mock_output.assert_any_call("Signature is valid")

    def test_process_code_signature_rejects_empty_requirements_key(self):
        """An empty 'requirements' key should still raise, not be ignored."""
        self.processor.env["requirements"] = []

        with patch.object(self.processor, "codesign_verify") as mock_verify:
            with self.assertRaises(ProcessorError) as context:
                self.processor.process_code_signature("/path/to/app")

        self.assertIn(
            "Use 'requirement' instead of 'requirements'", str(context.exception)
        )
        mock_verify.assert_not_called()

    # Test installer package processing
    def test_process_installer_package_success(self):
        """Test successful installer package processing."""
        expected_authorities = ["Authority 1", "Authority 2"]
        self.processor.env["expected_authority_names"] = expected_authorities

        with patch.object(
            self.processor,
            "pkgutil_check_signature",
            return_value=(True, expected_authorities),
        ):
            with patch.object(self.processor, "output") as mock_output:
                self.processor.process_installer_package("/path/to/test.pkg")

        mock_output.assert_any_call("Signature is valid")
        mock_output.assert_any_call("Authority name chain is valid")

    def test_process_installer_package_signature_failure(self):
        """Test installer package processing with signature failure."""
        self.processor.env["expected_authority_names"] = ["Authority 1"]

        with patch.object(
            self.processor, "pkgutil_check_signature", return_value=(False, [])
        ):
            with self.assertRaises(ProcessorError) as context:
                self.processor.process_installer_package("/path/to/test.pkg")

            self.assertIn("Code signature verification failed", str(context.exception))

    def test_process_installer_package_authority_mismatch(self):
        """Test installer package processing with authority mismatch."""
        expected_authorities = ["Authority 1", "Authority 2"]
        found_authorities = ["Authority 1", "Different Authority"]
        self.processor.env["expected_authority_names"] = expected_authorities

        with patch.object(
            self.processor,
            "pkgutil_check_signature",
            return_value=(True, found_authorities),
        ):
            with patch.object(self.processor, "output"):
                with self.assertRaises(ProcessorError) as context:
                    self.processor.process_installer_package("/path/to/test.pkg")

                self.assertIn("Mismatch in authority names", str(context.exception))

    def test_process_installer_package_rejects_expected_authorities(self):
        """The misspelled 'expected_authorities' key should raise before pkgutil."""
        self.processor.env["expected_authorities"] = ["Authority 1", "Authority 2"]

        with patch.object(self.processor, "pkgutil_check_signature") as mock_pkgutil:
            with self.assertRaises(ProcessorError) as context:
                self.processor.process_installer_package("/path/to/test.pkg")

        self.assertIn(
            "Use 'expected_authority_names' instead of 'expected_authorities'",
            str(context.exception),
        )
        mock_pkgutil.assert_not_called()

    def test_process_installer_package_rejects_empty_expected_authorities(self):
        """An empty/null 'expected_authorities' key should still raise."""
        self.processor.env["expected_authorities"] = []

        with patch.object(self.processor, "pkgutil_check_signature") as mock_pkgutil:
            with self.assertRaises(ProcessorError) as context:
                self.processor.process_installer_package("/path/to/test.pkg")

        self.assertIn(
            "Use 'expected_authority_names' instead of 'expected_authorities'",
            str(context.exception),
        )
        mock_pkgutil.assert_not_called()

    def test_process_installer_package_rejects_empty_authority_names(self):
        """An empty expected_authority_names should raise, not silently skip."""
        self.processor.env["expected_authority_names"] = []

        with patch.object(
            self.processor,
            "pkgutil_check_signature",
            return_value=(True, ["Some Authority"]),
        ):
            with patch.object(self.processor, "output"):
                with self.assertRaises(ProcessorError) as context:
                    self.processor.process_installer_package("/path/to/test.pkg")

        self.assertIn("set but empty", str(context.exception))

    def test_process_installer_package_rejects_null_authority_names(self):
        """A null expected_authority_names (YAML empty value) should raise."""
        self.processor.env["expected_authority_names"] = None

        with patch.object(
            self.processor,
            "pkgutil_check_signature",
            return_value=(True, ["Some Authority"]),
        ):
            with patch.object(self.processor, "output"):
                with self.assertRaises(ProcessorError) as context:
                    self.processor.process_installer_package("/path/to/test.pkg")

        self.assertIn("set but empty", str(context.exception))

    def test_process_installer_package_requires_pinning(self):
        """Without expected_authority_names the pkg path should fail closed."""
        with patch.object(self.processor, "pkgutil_check_signature") as mock_pkgutil:
            with self.assertRaises(ProcessorError) as context:
                self.processor.process_installer_package("/path/to/test.pkg")

        self.assertIn("No 'expected_authority_names' set", str(context.exception))
        mock_pkgutil.assert_not_called()

    def test_process_installer_package_rejects_requirement_only(self):
        """A 'requirement' with no expected_authority_names should fail closed."""
        self.processor.env["requirement"] = 'identifier "com.example.app"'

        with patch.object(self.processor, "pkgutil_check_signature") as mock_pkgutil:
            with self.assertRaises(ProcessorError) as context:
                self.processor.process_installer_package("/path/to/test.pkg")

        self.assertIn(
            "'requirement' cannot verify an installer package signature",
            str(context.exception),
        )
        mock_pkgutil.assert_not_called()

    def test_process_installer_package_rejects_codesign_args_only(self):
        """A '-R' in codesign_additional_arguments cannot pin a pkg; fail closed."""
        self.processor.env["codesign_additional_arguments"] = [
            "-R",
            "=anchor apple generic",
        ]

        with patch.object(self.processor, "pkgutil_check_signature") as mock_pkgutil:
            with self.assertRaises(ProcessorError) as context:
                self.processor.process_installer_package("/path/to/test.pkg")

        self.assertIn(
            "'requirement' cannot verify an installer package signature",
            str(context.exception),
        )
        mock_pkgutil.assert_not_called()

    def test_process_installer_package_requirement_and_authority_names(self):
        """requirement + expected_authority_names: warn on requirement, still pin."""
        authorities = ["Authority 1", "Authority 2"]
        self.processor.env["requirement"] = 'identifier "com.example.app"'
        self.processor.env["expected_authority_names"] = authorities

        with patch.object(
            self.processor,
            "pkgutil_check_signature",
            return_value=(True, authorities),
        ):
            with patch.object(self.processor, "output") as mock_output:
                self.processor.process_installer_package("/path/to/test.pkg")

        mock_output.assert_any_call(
            "WARNING: Ignoring 'requirement'/'-R' on installer "
            "packages; 'expected_authority_names' is pinning the signer."
        )
        mock_output.assert_any_call("Authority name chain is valid")

    # Test operating system version handling
    def test_deep_verification_skipped_on_old_macos(self):
        """Test that deep verification is skipped on macOS < 10.9.5."""
        mock_proc = self._create_mock_process(returncode=0)

        with patch("subprocess.Popen", return_value=mock_proc) as mock_popen:
            with patch(
                "os.uname", return_value=("", "", "13.3.0", "", "")
            ):  # macOS 10.9.4
                result = self.processor.codesign_verify(
                    "/path/to/app", deep_verification=True
                )

        self.assertTrue(result)
        # Verify --deep was NOT added due to old OS
        call_args = mock_popen.call_args[0][0]
        self.assertNotIn("--deep", call_args)

    def test_strict_verification_skipped_on_old_macos(self):
        """Test that strict verification is skipped on macOS < 10.11."""
        mock_proc = self._create_mock_process(returncode=0)

        with patch("subprocess.Popen", return_value=mock_proc) as mock_popen:
            with patch(
                "os.uname", return_value=("", "", "14.5.0", "", "")
            ):  # macOS 10.10
                result = self.processor.codesign_verify(
                    "/path/to/app", strict_verification=True
                )

        self.assertTrue(result)
        # Verify --strict was NOT added due to old OS
        call_args = mock_popen.call_args[0][0]
        self.assertNotIn("--strict", call_args)

    # Test error handling
    @unittest.skipUnless(sys.platform == "darwin", "Requires macOS")
    def test_codesign_verify_logs_output_and_error(self):
        """Test that codesign_verify logs both stdout and stderr."""
        mock_proc = self._create_mock_process(
            returncode=1, stdout="some stdout output", stderr="some stderr output"
        )

        with patch("subprocess.Popen", return_value=mock_proc):
            with patch.object(self.processor, "output") as mock_output:
                self.processor.codesign_verify("/path/to/app")

        mock_output.assert_any_call("some stdout output")
        mock_output.assert_any_call("some stderr output")


if __name__ == "__main__":
    unittest.main()
