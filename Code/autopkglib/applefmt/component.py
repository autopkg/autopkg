#!/usr/local/autopkg/python
"""Build a component package, the way macOS's pkgbuild does."""

import io
import os
import plistlib
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass

from autopkglib.applefmt.bom import write_bom
from autopkglib.applefmt.cpio import CpioError, write_archive, write_entries
from autopkglib.applefmt.tree import Entry
from autopkglib.applefmt.xar import XarError, XarWriter
from lxml import etree

__all__ = ["Bundle", "find_bundles", "install_kbytes", "package_info", "write_package"]

_MAX_PLIST_SIZE = 16 * 1024 * 1024
_VERSION_KEYS = ("CFBundleShortVersionString", "CFBundleVersion")
# Attributes of an info file that the package's own values replace.
_OWN_ATTRIBUTES = ("format-version", "identifier", "version", "generator-version")


@dataclass
class Bundle:
    """A bundle in the payload. nested is true for one inside another bundle."""

    path: str
    attributes: dict[str, str]
    nested: bool


def _read_info(path: str) -> dict | None:
    try:
        if not os.path.isfile(path) or os.path.getsize(path) > _MAX_PLIST_SIZE:
            return None
        with open(path, "rb") as f:
            info = plistlib.load(f)
    except Exception:
        # plistlib raises many kinds of errors, and pkgbuild ignores bad files too.
        return None
    return info if isinstance(info, dict) else None


def _bundle_attributes(directory: str, name: str) -> dict[str, str] | None:
    """Return a bundle's identifier and versions, or None if it is not a bundle."""
    layouts = ["Contents/Info.plist", "Resources/Info.plist"]
    if os.path.splitext(name)[1]:
        layouts.append("Info.plist")
    for layout in layouts:
        path = os.path.join(directory, layout)
        if os.path.isfile(path):
            info = _read_info(path)
            if info is None or "CFBundleIdentifier" not in info:
                return None
            attributes = {"id": str(info["CFBundleIdentifier"])}
            attributes.update({k: str(info[k]) for k in _VERSION_KEYS if k in info})
            return attributes
    return None


def find_bundles(root: str, entries: Sequence[Entry]) -> list[Bundle]:
    """Find the bundles that pkgbuild --analyze finds."""
    bundles: list[Bundle] = []
    inside: set[str] = set()
    for entry in entries:
        above, _, name = entry.path.rpartition("/")
        nested = above in inside
        if nested:
            inside.add(entry.path)
        # A framework's versions are parts of it.
        if entry.kind != "directory" or not above or above.endswith("/Versions"):
            continue
        attributes = _bundle_attributes(os.path.join(root, entry.path), name)
        if attributes is not None:
            bundles.append(Bundle(entry.path, attributes, nested))
            inside.add(entry.path)
    return bundles


def install_kbytes(entries: Sequence[Entry]) -> int:
    """Return the installed size as pkgbuild counts it, in blocks of 512 bytes.

    The "._" files that hold another file's attributes do not count.
    """
    paths = {entry.path for entry in entries}
    blocks = 0
    for entry in entries:
        folder, _, name = entry.path.rpartition("/")
        if not (name.startswith("._") and f"{folder}/{name[2:]}" in paths):
            blocks += (entry.size + 511) // 512
    return blocks // 2


def _template(info_file: str):
    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        remove_blank_text=True,
        remove_comments=True,
    )
    try:
        root = etree.parse(info_file, parser).getroot()
    except (OSError, etree.XMLSyntaxError) as err:
        raise XarError(f"Cannot read info file {info_file}: {err}") from err
    if root.tag != "pkg-info":
        raise XarError(f"Info file {info_file} has no pkg-info element")
    # These describe the payload, so they are made again.
    for tag in ("payload", "bundle"):
        for element in root.findall(tag):
            root.remove(element)
    for name in _OWN_ATTRIBUTES:
        root.attrib.pop(name, None)
    return root


def _section(root, tag: str):
    """Return an empty element of root, reusing the one from the info file."""
    element = root.find(tag)
    if element is None:
        return etree.SubElement(root, tag)
    for child in list(element):
        element.remove(child)
    return element


def package_info(
    identifier: str,
    version: str,
    entries: Sequence[Entry],
    bundles: Sequence[Bundle] = (),
    scripts: Sequence[str] = (),
    info_file: str = "",
    install_location: str = "",
    minimum_os: str = "",
) -> bytes:
    """Return a PackageInfo file. No bundle in it can be relocated.

    scripts has the names of the scripts installer runs.
    Attributes and elements of info_file are kept, unless they describe the payload.
    """
    if info_file:
        root = _template(info_file)
    else:
        root = etree.Element("pkg-info")
        root.set("overwrite-permissions", "true")
        root.set("relocatable", "false")
        root.set("postinstall-action", "none")
    root.set("format-version", "2")
    root.set("generator-version", "AutoPkg")
    root.set("auth", "root")
    if install_location:
        root.set("install-location", install_location)
    if minimum_os:
        root.set("minimumSystemVersion", minimum_os)
    try:
        root.set("identifier", identifier)
        root.set("version", version)
        payload = etree.SubElement(root, "payload")
        payload.set("numberOfFiles", str(len(entries)))
        payload.set("installKBytes", str(install_kbytes(entries)))
        for bundle in bundles:
            element = etree.SubElement(root, "bundle", path=bundle.path)
            for name, value in bundle.attributes.items():
                element.set(name, value)
        outer = [b for b in bundles if not b.nested]
        apps = [b for b in bundles if b.path.endswith(".app")]
        for tag, listed in (
            ("bundle-version", outer),
            ("upgrade-bundle", outer),
            ("update-bundle", []),
            ("atomic-update-bundle", []),
            ("strict-identifier", apps),
            ("relocate", []),
        ):
            section = _section(root, tag)
            for bundle in listed:
                etree.SubElement(section, "bundle", id=bundle.attributes["id"])
        if scripts:
            section = root.find("scripts")
            if section is None:
                section = etree.SubElement(root, "scripts")
            for name in scripts:
                etree.SubElement(section, name, file=f"./{name}", timeout="600")
    except ValueError as err:
        raise XarError(f"Cannot write PackageInfo: {err}") from err
    return etree.tostring(
        root, xml_declaration=True, encoding="utf-8", pretty_print=True
    )


def write_package(
    destination: str,
    root: str,
    entries: Sequence[Entry],
    identifier: str,
    version: str,
    scripts: str = "",
    info_file: str = "",
    install_location: str = "",
    minimum_os: str = "",
) -> None:
    """Write a component package that installs entries, which are files under root.

    scripts is a directory that may hold preinstall and postinstall.
    An existing destination is replaced once the new package is complete.
    """
    folder = os.path.dirname(os.path.abspath(destination))
    run = [
        name
        for name in ("preinstall", "postinstall")
        if scripts and os.path.isfile(os.path.join(scripts, name))
    ]
    info = package_info(
        identifier,
        version,
        entries,
        find_bundles(root, entries),
        run,
        info_file,
        install_location,
        minimum_os,
    )
    try:
        with (
            XarWriter(destination) as writer,
            tempfile.TemporaryFile(dir=folder) as payload,
        ):
            # This also sets the checksums that the Bom needs.
            write_entries(entries, payload)
            payload.seek(0)
            writer.add_bytes("Bom", write_bom(entries))
            writer.add_stream("Payload", payload, compress=False)
            if scripts:
                archive = io.BytesIO()
                write_archive(scripts, archive)
                writer.add_bytes("Scripts", archive.getvalue(), compress=False)
            writer.add_bytes("PackageInfo", info)
    except (CpioError, OSError) as err:
        raise XarError(f"Cannot build {destination}: {err}") from err
