#!/usr/local/autopkg/python
"""Build packages without pkgbuild, for the processors that ask autopkgserver to.

A package only records who owns its files, so none of this needs root.
"""

import logging
import os
import stat
from typing import Any

from autopkglib.applefmt.component import write_package
from autopkglib.applefmt.tree import Entry, TreeError, scan_tree
from autopkglib.applefmt.xar import XarError
from autopkgserver.packager import Packager, PackagerError

__all__ = ["PackagerError", "PythonPackager"]

# macOS's own accounts. This machine's accounts have other numbers.
_USERS = {"root": 0, "daemon": 1, "_www": 70, "_mysql": 74, "_postgres": 216}
_GROUPS = {
    "wheel": 0,
    "daemon": 1,
    "kmem": 2,
    "sys": 3,
    "tty": 4,
    "operator": 5,
    "mail": 6,
    "bin": 7,
    "everyone": 12,
    "staff": 20,
    "_www": 70,
    "_mysql": 74,
    "admin": 80,
    "_postgres": 216,
}
# pkgbuild leaves these out unless it is told otherwise.
_SKIPPED = (".DS_Store", ".git", ".hg", ".svn", "CVS")
_ARGUMENTS = {
    "--install-location": "install_location",
    "--min-os-version": "minimum_os",
}


def _account(value: Any, known: dict[str, int], what: str) -> int:
    if isinstance(value, str):
        if value not in known:
            raise PackagerError(
                f"Unknown chown {what} {value}. "
                "Use its number, since this machine does not know macOS's accounts."
            )
        return known[value]
    try:
        number = int(value)
    except (TypeError, ValueError) as err:
        raise PackagerError(f"Invalid chown {what} {value!r}") from err
    if number < 0:
        raise PackagerError(f"Invalid chown {what} {number}")
    return number


class PythonPackager(Packager):
    """Answer a packaging request in Python.

    Files that chown does not name are owned by root:wheel.
    pkgbuild would keep the owner they have on this machine.
    """

    def __init__(self, log: logging.Logger, request: dict[str, Any]) -> None:
        super().__init__(log, request, "", os.getuid(), os.getgid())
        self.entries: list[Entry] = []
        self.options: dict[str, str] = {}

    def package(self) -> str:
        self.verify_request()
        try:
            self.entries = scan_tree(self.request["pkgroot"], _SKIPPED)
        except TreeError as err:
            raise PackagerError(str(err)) from err
        for entry in self.entries:
            if entry.path == ".":
                # Packager copies the files into a folder that it makes like this.
                entry.mode = stat.S_IFDIR | 0o1775
                entry.uid, entry.gid = 0, 80
        self.apply_chown()
        return self.create_pkg()

    def verify_request(self) -> None:
        for key in ("pkgroot", "pkgdir"):
            path = self.request[key]
            if os.path.islink(path) or not os.path.isdir(path):
                raise PackagerError(f"{path} is not a directory")
        self.verify_details()
        if self.request["pkgtype"] != "flat":
            raise PackagerError(f"Unsupported pkgtype {self.request['pkgtype']}")
        arguments = list(self.request.get("pkgbuild_args") or [])
        while arguments:
            name = arguments.pop(0)
            if name not in _ARGUMENTS:
                raise PackagerError(
                    f"The pkgbuild argument {name} is only supported on macOS"
                )
            if not arguments:
                raise PackagerError(f"The pkgbuild argument {name} needs a value")
            self.options[_ARGUMENTS[name]] = str(arguments.pop(0))

    def apply_chown(self) -> None:
        """Set owners, and modes if asked to, as Packager does on the real files."""
        by_path = {entry.path: entry for entry in self.entries}
        for item in self.request["chown"]:
            if not item["path"]:
                raise PackagerError("Empty chown path")
            # Nothing is left of "/", which means the whole package.
            parts = item["path"].strip("/").split("/")
            if "." in parts or ".." in parts:
                raise PackagerError(". and .. is not allowed in chown path")
            path = "."
            for part in filter(None, parts):
                path += f"/{part}"
                if path not in by_path:
                    raise PackagerError(f"chown path {path[2:]} does not exist")
                if by_path[path].kind == "symlink":
                    raise PackagerError(f"chown path {path[2:]} is a soft link")
            uid = _account(item["user"], _USERS, "user")
            gid = _account(item["group"], _GROUPS, "group")
            mode = None
            if "mode" in item:
                try:
                    mode = int(item["mode"], 8)
                except (TypeError, ValueError) as err:
                    raise PackagerError(f"Invalid mode {item['mode']!r}") from err
                if not 0 <= mode <= 0o7777:
                    raise PackagerError(f"Invalid mode {item['mode']!r}")
            for entry in self.entries:
                if entry.path != path and not entry.path.startswith(path + "/"):
                    continue
                entry.uid, entry.gid = uid, gid
                # A directory's mode applies to what is in it, not to itself.
                named = entry.path == path and entry.kind == "directory"
                if mode is not None and not named:
                    entry.mode = entry.mode & ~0o7777 | mode
        self.log.info("Chown applied")

    def create_pkg(self) -> str:
        path = os.path.join(self.request["pkgdir"], self.request["pkgname"] + ".pkg")
        if os.path.isdir(path):
            raise PackagerError(f"Can't replace {path}, which is a directory")
        try:
            write_package(
                path,
                self.request["pkgroot"],
                self.entries,
                self.request["id"],
                self.request["version"],
                self.request["scripts"],
                self.request["infofile"],
                **self.options,
            )
        except (TreeError, XarError) as err:
            raise PackagerError(str(err)) from err
        self.log.info("Created package at %s", path)
        return path
