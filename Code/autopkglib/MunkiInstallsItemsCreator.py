#!/usr/local/autopkg/python
#
# Copyright 2013 Greg Neagle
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

"""See docstring for MunkiInstallsItemsCreator class"""

import plistlib
import subprocess
from collections.abc import Mapping

from autopkglib import (
    APLooseVersion,
    Processor,
    ProcessorError,
    is_mac,
    match_path_case,
)

__all__ = ["MunkiInstallsItemsCreator"]


class MunkiInstallsItemsCreator(Processor):
    """Generates an installs array for a pkginfo file.

    This uses Munki's makepkginfo. Off macOS it is done in Python."""

    description = __doc__
    lifecycle = {"introduced": "0.1.0"}
    input_variables = {
        "installs_item_paths": {
            "required": True,
            "description": "Array of paths to create installs items for.",
        },
        "derive_minimum_os_version": {
            "required": False,
            "description": "If minosversion is present in the installs array within "
            "additional_pkginfo, then an additional key will be added to "
            "additional_pkginfo named minimum_os_version with the value of "
            "minosversion.",
        },
        "faux_root": {
            "required": False,
            "description": "The root of an expanded package or filesystem.",
        },
        "version_comparison_key": {
            "required": False,
            "description": (
                "Set 'version_comparison_key' for installs items. "
                "If this is a string, it is set to this value for "
                "all items given to 'installs_item_paths'. If this "
                "is a dictionary, takes a mapping of a path as "
                "given to 'installs_item_paths' to the desired "
                "version_comparison_key.\n"
                "Example:\n"
                "{'/Applications/Foo.app': 'CFBundleVersion',\n"
                "'/Library/Bar.plugin': 'CFBundleShortVersionString'}"
            ),
        },
    }
    output_variables = {
        "additional_pkginfo": {
            "description": "Pkginfo dictionary containing installs array."
        }
    }

    def python_installs(self, paths: list[str], faux_root: str = "") -> list[dict]:
        """Creates an installs array without Munki's tools."""
        from autopkglib.munkipkginfo import PkginfoError, installs_items

        installs_array = []
        for path in paths:
            try:
                items, missing = installs_items([match_path_case(path, faux_root)])
            except PkginfoError as err:
                raise ProcessorError(f"creating pkginfo failed: {err}") from err
            if missing:
                self.output(f"Item {path} doesn't exist. Skipping.")
            for item in items:
                # The recipe's spelling, like makepkginfo on a disk that ignores case.
                item["path"] = path if path == "/" else path.removesuffix("/")
            installs_array.extend(items)
        return installs_array

    def makepkginfo_installs(self, paths: list[str]) -> list[dict]:
        """Calls makepkginfo to create an installs array."""
        args = ["/usr/local/munki/makepkginfo"]
        for path in paths:
            args.extend(["-f", path])

        # Call makepkginfo.
        try:
            proc = subprocess.Popen(
                args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=False
            )
            out, err = proc.communicate()
        except OSError as os_err:
            raise ProcessorError(
                f"makepkginfo execution failed with error code {os_err.errno}: "
                f"{os_err.strerror}"
            )
        if proc.returncode != 0:
            raise ProcessorError(f"creating pkginfo failed: {err.decode()}")

        # Get pkginfo from output plist.
        pkginfo = plistlib.loads(out)
        return pkginfo.get("installs", [])

    def create_installs_items(self) -> None:
        """Creates an installs array and adds it to additional_pkginfo."""
        faux_root = ""
        if self.env.get("faux_root"):
            faux_root = self.env["faux_root"].rstrip("/")

        paths = [faux_root + item for item in self.env["installs_item_paths"]]
        if is_mac():
            installs_array = self.makepkginfo_installs(paths)
        else:
            installs_array = self.python_installs(paths, faux_root)

        for item in installs_array:
            if faux_root and item["path"].startswith(faux_root):
                item["path"] = item["path"][len(faux_root) :]
            self.output(f"Created installs item for {item['path']}")

            # If key derive_minimum_os_version has a value, try to get the minosversion
            if self.env.get("derive_minimum_os_version"):
                if item.get("minosversion"):
                    # Set self.env["minimum_os_version"] if not set
                    if "minimum_os_version" not in self.env:
                        self.env["minimum_os_version"] = item["minosversion"]
                        self.output(
                            "Derived minimum os version as: "
                            f"{self.env['minimum_os_version']}"
                        )
                    else:
                        # Compare any subsequent values of item['minosversion']
                        # against self.env["minimum_os_version"] setting
                        # self.env["minimum_os_version"] to the highest minimum
                        item_version = APLooseVersion(item["minosversion"])
                        minimum_version = APLooseVersion(self.env["minimum_os_version"])
                        if item_version > minimum_version:
                            self.output(
                                "Setting minimum os version to: "
                                f"{item['minosversion']}, as greater than prior "
                                f"value of: {self.env['minimum_os_version']}"
                            )
                            self.env["minimum_os_version"] = item["minosversion"]
                        elif item_version < minimum_version:
                            self.output(
                                f"Minimum os version: {item['minosversion']}, "
                                "is lower than prior value of: "
                                f"{self.env['minimum_os_version']}... skipping..."
                            )

        if "version_comparison_key" in self.env:
            for item in installs_array:
                cmp_key = None
                # If it's a string, set it for all installs items
                if isinstance(self.env["version_comparison_key"], str):
                    cmp_key = self.env["version_comparison_key"]
                # It it's a dict, find if there's a key that matches a path
                elif isinstance(self.env["version_comparison_key"], Mapping):
                    for path, key in list(self.env["version_comparison_key"].items()):
                        if path == item["path"]:
                            cmp_key = key

                if cmp_key:
                    # Check that we really have this key available to compare
                    if cmp_key in item:
                        item["version_comparison_key"] = cmp_key
                    else:
                        raise ProcessorError(
                            f"version_comparison_key '{cmp_key}' could not be found in "
                            f"the installs item for path '{item['path']}'"
                        )

        if "additional_pkginfo" not in self.env:
            self.env["additional_pkginfo"] = {}
        self.env["additional_pkginfo"]["installs"] = installs_array

        # If minimum_os_version has a value, add to additional_pkginfo
        if self.env.get("minimum_os_version"):
            self.env["additional_pkginfo"]["minimum_os_version"] = self.env[
                "minimum_os_version"
            ]

    def main(self) -> None:
        self.create_installs_items()


if __name__ == "__main__":
    PROCESSOR = MunkiInstallsItemsCreator()
    PROCESSOR.execute_shell()
