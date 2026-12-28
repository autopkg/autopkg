#!/usr/local/autopkg/python
#
# Copyright 2013 Jesse Peterson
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

"""See docstring for FlatPkgPacker class"""

import subprocess

from autopkglib import Processor, ProcessorError, is_mac

__all__ = ["FlatPkgPacker"]


class FlatPkgPacker(Processor):
    """Flatten an expanded package using pkgutil.

    Off macOS this is done in Python."""

    description = __doc__
    lifecycle = {"introduced": "0.2.4"}
    input_variables = {
        "source_flatpkg_dir": {
            "description": "Path to an extracted flat package",
            "required": True,
        },
        "destination_pkg": {
            "description": "Name of destination pkg to be flattened",
            "required": True,
        },
    }
    output_variables = {}

    @staticmethod
    def python_flatten(source_dir, dest_pkg):
        """Flattens a package without pkgutil"""
        from autopkglib.applefmt.pkg import flatten_package
        from autopkglib.applefmt.xar import XarError

        try:
            flatten_package(source_dir, dest_pkg)
        except XarError as err:
            raise ProcessorError(f"{err} flattening {source_dir}") from err

    def flatten(self, source_dir, dest_pkg):
        """Flattens a previously expanded flat package"""
        if not is_mac():
            self.python_flatten(source_dir, dest_pkg)
            return

        try:
            subprocess.check_call(
                ["/usr/sbin/pkgutil", "--flatten", source_dir, dest_pkg]
            )
        except OSError as err:
            raise ProcessorError(
                f"pkgutil execution failed with error code {err.errno}: {err.strerror}"
            )
        except subprocess.CalledProcessError as err:
            raise ProcessorError(f"{err} flattening {source_dir}")

    def main(self) -> None:
        source_dir = self.env.get("source_flatpkg_dir")
        dest_pkg = self.env.get("destination_pkg")

        self.flatten(source_dir, dest_pkg)

        self.output(f"Flattened {source_dir} to {dest_pkg}")


if __name__ == "__main__":
    PROCESSOR = FlatPkgPacker()
    PROCESSOR.execute_shell()
