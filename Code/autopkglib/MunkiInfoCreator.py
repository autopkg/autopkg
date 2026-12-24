#!/usr/local/autopkg/python
#
# Copyright 2010 Per Olofsson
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

"""See docstring for MunkiInfoCreator class"""

import os.path
import plistlib
import shutil
import subprocess
import tempfile

from autopkglib import Processor, ProcessorError, is_mac

__all__ = ["MunkiInfoCreator"]


class MunkiInfoCreator(Processor):
    """Creates a pkginfo file for a munki package.

    Off macOS this is done in Python, for flat packages only."""

    description = __doc__
    lifecycle = {"introduced": "0.1.0"}
    input_variables = {
        "pkg_path": {
            "required": True,
            "description": "Path to a pkg or dmg in the munki repository.",
        },
        "version": {
            "required": False,
            "description": "Version to override makepkginfo.",
        },
        "name": {"required": False, "description": "Name to override makepkginfo."},
        "info_path": {"required": False, "description": "Path to the pkgsinfo file."},
    }
    output_variables = {"munki_info": {"description": "The pkginfo property list."}}

    def python_pkginfo(self) -> dict:
        """Makes a pkginfo without Munki's tools."""
        from autopkglib.munkipkginfo import PkginfoError, pkginfo_for_flat_package

        pkg_path = self.env["pkg_path"]
        if not pkg_path.endswith(".pkg"):
            raise ProcessorError(
                f"Making a pkginfo for {pkg_path} is only supported on macOS. "
                "On this platform only a flat .pkg file can be used."
            )
        try:
            pkginfo = pkginfo_for_flat_package(pkg_path)
        except PkginfoError as err:
            raise ProcessorError(
                f"creating pkginfo for {pkg_path} failed: {err}"
            ) from err
        if "displayname" in self.env:
            pkginfo["display_name"] = self.env["displayname"]
        if "description" in self.env:
            pkginfo["description"] = self.env["description"]
        if "catalog" in self.env:
            pkginfo["catalogs"] = [self.env["catalog"]]
        return pkginfo

    def makepkginfo(self) -> dict:
        """Calls makepkginfo to make a pkginfo."""
        # Wrap in a try/finally so the temp_path is always removed.
        temp_path = None
        try:
            # Check munki version.
            munkiopts: tuple[str, ...]
            if os.path.exists("/usr/local/munki/munkilib/version.plist"):
                # Assume 0.7.0 or higher.
                munkiopts = ("displayname", "description", "catalog")
            else:
                # Assume 0.6.0
                munkiopts = ("catalog",)

            # Copy pkg to a temporary local directory, as installer -query
            # (which is called by makepkginfo) doesn't work on network drives.
            if self.env["pkg_path"].endswith("pkg"):
                # Create temporary directory.
                temp_path = tempfile.mkdtemp(prefix="autopkg", dir="/private/tmp")

                # Copy the pkg there
                pkg_for_makepkginfo = os.path.join(
                    temp_path, os.path.basename(self.env["pkg_path"])
                )
                shutil.copyfile(self.env["pkg_path"], pkg_for_makepkginfo)
            else:
                pkg_for_makepkginfo = self.env["pkg_path"]

            # Generate arguments for makepkginfo.
            args = ["/usr/local/munki/makepkginfo"]
            for option in munkiopts:
                if option in self.env:
                    args.append(f"--{option}={self.env[option]}")
            args.append(pkg_for_makepkginfo)

            # Call makepkginfo.
            try:
                proc = subprocess.Popen(
                    args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=False
                )
                stdout, stderr = proc.communicate()
            except OSError as err:
                raise ProcessorError(
                    f"makepkginfo execution failed with error code {err.errno}: "
                    f"{err.strerror}"
                )
            if proc.returncode != 0:
                decoded_stderr = stderr.decode("utf-8", errors="replace")
                raise ProcessorError(
                    f"creating pkginfo for {self.env['pkg_path']} failed: "
                    f"{decoded_stderr}"
                )

        # makepkginfo cleanup.
        finally:
            if temp_path is not None:
                shutil.rmtree(temp_path)

        # Read output plist.
        try:
            return plistlib.loads(stdout)
        except Exception as err:
            raise ProcessorError(
                f"makepkginfo output for {self.env['pkg_path']} could not be "
                f"parsed as a plist: {err}"
            ) from err

    def main(self) -> None:
        output = self.makepkginfo() if is_mac() else self.python_pkginfo()

        # Set version and name.
        if "version" in self.env:
            output["version"] = self.env["version"]
        if "name" in self.env:
            output["name"] = self.env["name"]

        # Save info.
        self.env["munki_info"] = output
        if "info_path" in self.env:
            with open(self.env["info_path"], "wb") as f:
                plistlib.dump(output, f)


if __name__ == "__main__":
    PROCESSOR = MunkiInfoCreator()
    PROCESSOR.execute_shell()
