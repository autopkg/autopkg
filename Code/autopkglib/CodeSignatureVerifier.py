#!/usr/local/autopkg/python
#
# Copyright 2014 Hannes Juutilainen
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

"""See docstring for CodeSignatureVerifier class"""

import importlib
import os.path
import re
import subprocess
import sys
from glob import glob
from typing import Any

from autopkglib import ProcessorError, log_err
from autopkglib.DmgMounter import DmgMounter

__all__ = ["CodeSignatureVerifier"]

RE_AUTHORITY_PKGUTIL = re.compile(r"\s+[1-9]+\. (?P<authority>.*)\n")

MACOS_ONLY_MESSAGE = (
    "Code signature verification is only supported on macOS, except for flat "
    "installer packages, apps, other bundles and command line tools, which "
    "are verified in Python on Linux. The "
    "'codesign' and 'pkgutil' utilities are not available on this platform. "
    "Note that all verification can be disabled by setting the variable "
    "DISABLE_CODE_SIGNATURE_VERIFICATION to a non-empty value."
)


def _version_tuple(version_string: str) -> tuple[int, int, int]:
    """Return a dotted-numeric version as a 3-element int tuple.

    Pads to three components so comparisons match the old
    distutils.version.StrictVersion behavior (e.g. "15.0" sorts as "15.0.0",
    not below "15.0.0" as a raw split tuple would).
    """
    parts = [int(component) for component in version_string.split(".")]
    padded_parts = (parts + [0, 0, 0])[:3]
    return (padded_parts[0], padded_parts[1], padded_parts[2])


class CodeSignatureVerifier(DmgMounter):
    """Verifies application bundle or installer package signature.

    On Linux, the signatures of flat packages, apps, other bundles and tools
    are verified in Python against Apple's roots. There is no revocation check.
    The signatures of disk images themselves and of .xip files are macOS-only.
    """

    description = __doc__
    lifecycle = {"introduced": "0.3.1"}
    input_variables = {
        "DISABLE_CODE_SIGNATURE_VERIFICATION": {
            "required": False,
            "description": (
                "Skip this Processor step altogether. Typically this "
                "would be invoked using AutoPkg's defaults or via '--key' "
                "CLI options at the time of the run, rather than being "
                "defined explicitly within a recipe."
            ),
        },
        "input_path": {
            "required": True,
            "description": (
                "File path to an application bundle (.app) or installer "
                "package (.pkg or .mpkg). Can point to a path inside "
                "a .dmg which will be mounted."
            ),
        },
        "expected_authority_names": {
            "required": False,
            "description": (
                "An array of strings defining a list of expected certificate "
                "authority names. Complete list of the certificate name chain "
                "is required and it needs to be in the correct order. These "
                "can be determined by running: "
                "\n\tpkgutil --check-signature <path_to_pkg>"
                "\nRequired to verify an installer package unless "
                "DISABLE_CODE_SIGNATURE_VERIFICATION is set."
            ),
        },
        "requirement": {
            "required": False,
            "description": (
                "A requirement string to pass to codesign. "
                "This should always be set to the original designated "
                "requirement of the application and can be determined "
                "by running:"
                "\n\t$ codesign --display -r- <path_to_app>"
                "\nRequired to verify an application unless "
                "DISABLE_CODE_SIGNATURE_VERIFICATION is set."
            ),
        },
        "deep_verification": {
            "required": False,
            "description": (
                "Boolean value to specify that any nested code content will be "
                "recursively verified as to its full content. Note that this option "
                "is ignored if the current system version is less than 10.9."
            ),
            "default": True,
        },
        "strict_verification": {
            "required": False,
            "default": True,
            "description": (
                "Boolean value to control the strictness of signature validation. "
                "Defaults to True, which passes '--strict' to codesign; set to "
                "False to pass '--no-strict'. Note that this option is ignored if "
                "the current system version is less than 10.11."
            ),
        },
        "allow_unconfirmed_signing_time": {
            "required": False,
            "default": True,
            "description": (
                "Boolean value to accept a package whose certificate has expired if "
                "the signer says that it was signed before that. Only a trusted "
                "timestamp can confirm this. pkgutil always accepts it, so setting "
                "this to False has no effect on macOS."
            ),
        },
        "codesign_additional_arguments": {
            "required": False,
            "description": (
                "Array of additional argument strings to pass to codesign."
            ),
        },
    }
    output_variables: dict[str, Any] = {}

    # Most recent codesign exit status, set by codesign_verify.
    codesign_returncode = None

    def codesign_verify(
        self,
        path,
        test_requirement=None,
        strict_verification=True,
        deep_verification=True,
        codesign_additional_arguments=None,
    ):
        """
        Runs 'codesign --verify --verbose <path>'. Returns True if
        codesign exited with 0 and False otherwise.
        """
        if sys.platform != "darwin":
            raise ProcessorError(
                "The 'codesign' utility is not available on this platform."
            )

        if not codesign_additional_arguments:
            codesign_additional_arguments = []

        process = ["/usr/bin/codesign", "--verify", "--verbose=1"]

        # Use --deep option in OS X 10.9.5 or later
        darwin_version = os.uname()[2]
        darwin_version_tuple = _version_tuple(darwin_version)
        if darwin_version_tuple >= (13, 4, 0):
            if deep_verification:
                self.output("Deep verification enabled...")
                process.append("--deep")
            else:
                self.output("Deep verification disabled...")

        # Use --strict option in OS X 10.11 or later and only if requested by the recipe
        if darwin_version_tuple >= (15, 0, 0):
            if strict_verification is None:
                self.output(
                    "Strict verification not defined. Using codesign defaults..."
                )
            elif strict_verification:
                self.output("Strict verification enabled...")
                process.append("--strict")
            else:
                self.output("Strict verification disabled...")
                process.append("--no-strict")

        # Add additional arguments (if any).
        for argument in codesign_additional_arguments:
            process.append(argument)

        # Add the requirement string
        if test_requirement:
            if self.env.get("CODE_SIGNATURE_VERIFICATION_DEBUG"):
                self.output(f"Requirement: {test_requirement}")
            process.append("--test-requirement")
            process.append(f"={test_requirement}")

        process.append(path)

        if self.env.get("CODE_SIGNATURE_VERIFICATION_DEBUG"):
            self.output(f"{' '.join(process)}")

        try:
            proc = subprocess.Popen(
                process,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            output, error = proc.communicate()
        except OSError as err:
            raise ProcessorError(
                f"codesign execution failed with error code {err.errno}: {err.strerror}"
            )

        # Log all output. codesign seems to output only
        # to stderr but check the stdout too
        if error:
            for line in error.splitlines():
                self.output(line)
        if output:
            for line in output.splitlines():
                self.output(line)

        # Return True if codesign exited with 0
        self.codesign_returncode = proc.returncode
        return proc.returncode == 0

    def pkgutil_check_signature(self, path):
        """
        Runs 'pkgutil --check-signature <path>'. Returns a tuple with boolean
        pkgutil exit status and a list of found certificate authority names
        """
        if sys.platform != "darwin":
            raise ProcessorError(
                "Installer package signature verification is only supported "
                "on macOS. The 'pkgutil' utility is not available on this "
                "platform."
            )

        process = ["/usr/sbin/pkgutil", "--check-signature", path]

        try:
            proc = subprocess.Popen(
                process, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
            )
            output, error = proc.communicate()
        except OSError as err:
            raise ProcessorError(
                f"pkgutil execution failed with error code {err.errno}: {err.strerror}"
            )

        # Log everything
        if output:
            for line in output.splitlines():
                self.output(line)
        if error:
            for line in error.splitlines():
                self.output(line)

        # Parse the output for certificate authority names
        authority_name_chain = []
        for match in re.finditer(RE_AUTHORITY_PKGUTIL, output):
            authority_name_chain.append(match.group("authority"))

        # Return a tuple with boolean status and
        # a list with certificate authority names
        return proc.returncode == 0, authority_name_chain

    def check_installer_package_signature(self, path):
        """Return (valid, authority names) for an installer package.

        On macOS this runs pkgutil.
        Elsewhere only flat files are supported, and they are verified in Python.
        There a failed verification raises ProcessorError with the reason.
        """
        if sys.platform == "darwin":
            return self.pkgutil_check_signature(path)

        if not (path.lower().endswith((".pkg", ".mpkg")) and os.path.isfile(path)):
            raise ProcessorError(MACOS_ONLY_MESSAGE)
        pkgsig = self._import_verifier("pkgsig")
        try:
            names = pkgsig.verify_package_signature(
                path, allow_signing_time=self._allows_unconfirmed_signing_time()
            )
        except pkgsig.SignatureError as err:
            # The reason is one short line, so it goes in the error itself.
            raise ProcessorError(
                f"Code signature verification failed: {err}. Note that all "
                "verification can be disabled by setting the variable "
                "DISABLE_CODE_SIGNATURE_VERIFICATION to a non-empty value."
            ) from err
        for index, name in enumerate(names, start=1):
            self.output(f"    {index}. {name}")
        return True, names

    def _allows_unconfirmed_signing_time(self):
        """Return the setting, which is a string if it comes from the command line."""
        value = self.env.get("allow_unconfirmed_signing_time", True)
        if value is None or isinstance(value, (bool, int)):
            return value is None or bool(value)
        text = str(value).strip().lower()
        if text not in ("true", "yes", "1", "false", "no", "0", ""):
            raise ProcessorError(
                f"'allow_unconfirmed_signing_time' must be true or false, not {value!r}"
            )
        return text in ("true", "yes", "1")

    @staticmethod
    def _import_verifier(name):
        """Import a Python verifier, whose libraries are not installed everywhere."""
        try:
            return importlib.import_module(f"autopkglib.applefmt.{name}")
        except ImportError as err:
            raise ProcessorError(
                "Verifying signatures on this platform needs the "
                "'cryptography' and 'asn1crypto' Python libraries "
                f"({err}). See 'Running on Linux' in the README."
            ) from err

    def python_verify_code(self, path, requirement, strict, deep, arguments):
        """Verify an app, another bundle or a tool without codesign.

        Raises ProcessorError with the reason if the signature is not valid.
        """
        if arguments:
            raise ProcessorError(
                "'codesign_additional_arguments' is only supported on macOS."
            )
        codesig = self._import_verifier("codesig")
        try:
            names = codesig.verify_code_signature(
                path,
                requirement,
                # None means codesign's defaults. Only an explicit False is less strict.
                strict=strict is None or bool(strict),
                deep=bool(deep),
            )
        except codesig.CodeSignatureError as err:
            raise ProcessorError(
                f"Code signature verification failed: {err}. Note that all "
                "verifications can be disabled by setting the variable "
                "DISABLE_CODE_SIGNATURE_VERIFICATION to a non-empty value."
            ) from err
        for index, name in enumerate(names, start=1):
            self.output(f"    {index}. {name}")

    def process_code_signature(self, path):
        """Verifies the code signature for a path"""
        self.output("Verifying code signature...")

        if "requirements" in self.env:
            raise ProcessorError("Use 'requirement' instead of 'requirements'.")

        # The first step is to run 'codesign --verify <path>'
        requirement = self.env.get("requirement")
        strict_verification = self.env.get("strict_verification", True)
        deep_verification = self.env.get("deep_verification", True)
        codesign_additional_arguments = self.env.get(
            "codesign_additional_arguments", []
        )

        requirement_in_additional_args = any(
            arg.startswith("-R")
            or arg == "--test-requirement"
            or arg.startswith("--test-requirement=")
            for arg in codesign_additional_arguments
        )
        has_requirement = requirement or requirement_in_additional_args
        expected_authority_names = self.env.get("expected_authority_names")

        if has_requirement:
            # 'expected_authority_names' is inert here; 'requirement' pins.
            if expected_authority_names:
                self.output(
                    "WARNING: Ignoring 'expected_authority_names' on the "
                    "codesign path; 'requirement' is verifying the signature."
                )
        elif expected_authority_names:
            # Wrong key: 'expected_authority_names' is pkg-only and inert here,
            # so honoring it would accept any valid signer. Fail closed.
            self.output(
                "ERROR: 'expected_authority_names' cannot verify an application "
                "signature; use 'requirement' instead."
            )
            self.output(
                "See https://github.com/autopkg/autopkg/wiki/Using-"
                "CodeSignatureVerifier for more information."
            )
            raise ProcessorError(
                "Using 'expected_authority_names' to verify an application "
                "signature is not supported; use 'requirement' instead. Note "
                "that all verifications can be disabled by setting the variable "
                "DISABLE_CODE_SIGNATURE_VERIFICATION to a non-empty value."
            )
        else:
            # No pinning: a bare 'codesign --verify' confirms a valid Developer
            # ID signature but not the expected signer. Fail closed.
            raise ProcessorError(
                "No 'requirement' set. Confirming only that the code is signed "
                "by some valid Developer ID does not verify the expected signer. "
                "Set 'requirement' to the app's designated requirement from "
                "'codesign --display -r- <path>'. Note that verification can be "
                "disabled by setting the variable "
                "DISABLE_CODE_SIGNATURE_VERIFICATION to a non-empty value."
            )

        if sys.platform != "darwin":
            self.python_verify_code(
                path,
                requirement,
                strict_verification,
                deep_verification,
                codesign_additional_arguments,
            )
            self.output("Signature is valid")
        elif self.codesign_verify(
            path,
            requirement,
            strict_verification,
            deep_verification,
            codesign_additional_arguments,
        ):
            self.output("Signature is valid")
        elif self.codesign_returncode == 3:
            # codesign(1): exit 3 = validly signed but failed the -R requirement.
            raise ProcessorError(
                "Code signature verification failed: signed by an unexpected "
                "identity. Note that all verifications can be disabled by "
                "setting the variable DISABLE_CODE_SIGNATURE_VERIFICATION to a "
                "non-empty value."
            )
        elif self.codesign_returncode == 2:
            # codesign(1): exit 2 = invalid arguments, i.e. a recipe config error.
            raise ProcessorError(
                "Code signature verification failed: codesign rejected its "
                "arguments (exit 2). Check the 'requirement' string and "
                "'codesign_additional_arguments'. Note that all verifications "
                "can be disabled by setting the variable "
                "DISABLE_CODE_SIGNATURE_VERIFICATION to a non-empty value."
            )
        else:
            raise ProcessorError(
                "Code signature verification failed: the code is unsigned or "
                "has an invalid signature. Note that all verifications can be "
                "disabled by setting the variable "
                "DISABLE_CODE_SIGNATURE_VERIFICATION to a non-empty value."
            )

    def process_installer_package(self, path):
        """Verifies the signature for an installer pkg"""
        self.output("Verifying installer package signature...")

        if "expected_authorities" in self.env:
            raise ProcessorError(
                "Use 'expected_authority_names' instead of 'expected_authorities'."
            )

        expected_authority_names = self.env.get("expected_authority_names")
        if "expected_authority_names" in self.env and not expected_authority_names:
            raise ProcessorError(
                "'expected_authority_names' is set but empty. Provide the "
                "full certificate authority chain or remove the key. Note "
                "that all verification can be disabled by setting the "
                "variable DISABLE_CODE_SIGNATURE_VERIFICATION to a non-empty "
                "value."
            )

        # 'requirement' and '-R' are codesign options; pkgutil never sees them.
        codesign_additional_arguments = self.env.get(
            "codesign_additional_arguments", []
        )
        codesign_pinning = self.env.get("requirement") or any(
            arg.startswith("-R")
            or arg == "--test-requirement"
            or arg.startswith("--test-requirement=")
            for arg in codesign_additional_arguments
        )
        if codesign_pinning and expected_authority_names:
            self.output(
                "WARNING: Ignoring 'requirement'/'-R' on installer packages; "
                "'expected_authority_names' is pinning the signer."
            )
        elif codesign_pinning:
            # Wrong key: 'requirement' is app-only and inert here, so ignoring
            # it would accept any Apple-trusted signer. Fail closed.
            raise ProcessorError(
                "'requirement' cannot verify an installer package signature; "
                "use 'expected_authority_names' to pin the signer. Note that "
                "verification can be disabled by setting the variable "
                "DISABLE_CODE_SIGNATURE_VERIFICATION to a non-empty value."
            )
        elif not expected_authority_names:
            # No pinning: a valid package signature confirms some Apple-trusted
            # signer but not the expected one. Fail closed.
            raise ProcessorError(
                "No 'expected_authority_names' set. A valid package signature "
                "alone does not verify the expected signer. Set "
                "'expected_authority_names' to the certificate authority chain "
                "from 'pkgutil --check-signature <path>'. Note that "
                "verification can be disabled by setting the variable "
                "DISABLE_CODE_SIGNATURE_VERIFICATION to a non-empty value."
            )

        # Run 'pkgutil --check-signature <path>', or the Python verifier.
        pkgutil_succeeded, authority_names = self.check_installer_package_signature(
            path
        )

        if not pkgutil_succeeded:
            raise ProcessorError(
                "Code signature verification failed. Note that all "
                "verification can be disabled by setting the variable "
                "DISABLE_CODE_SIGNATURE_VERIFICATION to a non-empty value."
            )
        self.output("Signature is valid")

        if authority_names != expected_authority_names:
            self.output("Mismatch in authority names")
            self.output(f"Expected: {' -> '.join(expected_authority_names)}")
            self.output(f"Found:    {' -> '.join(authority_names)}")
            raise ProcessorError(
                "Mismatch in authority names. Note that all "
                "verification can be disabled by setting the variable "
                "DISABLE_CODE_SIGNATURE_VERIFICATION to a non-empty value."
            )
        self.output("Authority name chain is valid")

    def main(self) -> None:
        if self.env.get("DISABLE_CODE_SIGNATURE_VERIFICATION"):
            log_err(
                "WARNING: Code signature verification disabled for this recipe run."
            )
            return

        # Validate argument types before doing any work.
        requirement = self.env.get("requirement")
        if requirement is not None and not isinstance(requirement, str):
            raise ProcessorError("'requirement' must be a string.")
        if "codesign_additional_arguments" in self.env:
            additional_arguments = self.env["codesign_additional_arguments"]
            if not isinstance(additional_arguments, list) or not all(
                isinstance(arg, str) for arg in additional_arguments
            ):
                raise ProcessorError(
                    "'codesign_additional_arguments' must be a list of strings."
                )
        expected_authority_names = self.env.get("expected_authority_names")
        if expected_authority_names is not None and (
            not isinstance(expected_authority_names, list)
            or not all(isinstance(name, str) for name in expected_authority_names)
        ):
            raise ProcessorError(
                "'expected_authority_names' must be a list of strings."
            )

        # Check if we're trying to read something inside a dmg.
        input_path = self.env["input_path"]
        dmg_path, dmg, dmg_source_path = self.parsePathForDMG(input_path)
        try:
            if dmg:
                # Mount dmg and copy path inside.
                mount_point = self.mount(dmg_path)
                input_path, matches = self.glob_paths_in_mount(
                    mount_point, dmg_source_path
                )
            else:
                # process path with glob.glob
                matches = glob(input_path)
            if len(matches) == 0:
                raise ProcessorError(
                    f"Error processing path '{input_path}' with glob. "
                )
            matched_input_path = matches[0]
            if len(matches) > 1:
                self.output(
                    f"WARNING: Multiple paths match 'input_path' glob '{input_path}':"
                )
                for match in matches:
                    self.output(f"  - {match}")

            if [c for c in "*?[]!" if c in input_path]:
                self.output(
                    f"Using path '{matched_input_path}' matched from "
                    f"globbed '{input_path}'."
                )

            file_extension = os.path.splitext(matched_input_path)[1]
            if sys.platform != "darwin":
                # The old .mpkg can be a flat file, just like .pkg, or a folder.
                if file_extension.lower() in (".pkg", ".mpkg"):
                    self.process_installer_package(matched_input_path)
                    return
                # Windows does not keep the links and file names that bundles need.
                if (
                    file_extension.lower() in (".xip", ".dmg")
                    or sys.platform == "win32"
                ):
                    raise ProcessorError(MACOS_ONLY_MESSAGE)
                self.process_code_signature(matched_input_path)
                return

            # Get current Darwin kernel version
            darwin_version = os.uname()[2]

            # Get the input file extension and use pkgutil
            # for .pkg, .mpkg and .xip files.
            if file_extension in [".pkg", ".mpkg", ".xip"]:
                # Check the kernel version to make sure we're running on
                # 10.7 or later (10.6.8 == Darwin Kernel Version 10.8.0)
                if _version_tuple(darwin_version) >= (11, 0, 0):
                    self.process_installer_package(matched_input_path)
                else:
                    self.output(
                        "WARNING: Installer package signature "
                        "verification not supported on Mac OS X 10.6"
                    )

            # For everything else, use /usr/bin/codesign.
            else:
                self.process_code_signature(matched_input_path)

        finally:
            self.unmount_if_mounted(dmg_path)


if __name__ == "__main__":
    PROCESSOR = CodeSignatureVerifier()
    PROCESSOR.execute_shell()
