#!/usr/local/autopkg/python
"""Find the icon that Munki would take from a package or a disk image.

The choice follows Munki 7's iconutils.swift and munkiimportlib.swift.
Munki converts images, and here only ones that are PNG files already are used.
"""

import os
import struct
import tempfile

from autopkglib.applefmt.cpio import CpioError, extract_archive
from autopkglib.applefmt.dmg import DiskImageError, Volume, remove_image, unpacked_image
from autopkglib.applefmt.pkg import expand_flat_package
from autopkglib.applefmt.xar import XarError
from autopkglib.munkipkginfo import (
    IMAGE_EXTENSIONS,
    PkginfoError,
    apps_in,
    find_inside,
    first_package,
    is_folder,
    read_plist,
    stem,
)

__all__ = ["IconError", "extract_icon"]

_MAX_ICON_SIZE = 64 * 1024**2
_HEIGHT = 512
_PNG = b"\x89PNG\r\n\x1a\n"
# These are twice as large as the size they are shown at, so they have 144 dpi.
_DOUBLE = (b"ic10", b"ic11", b"ic12", b"ic13", b"ic14")


class IconError(Exception):
    """Raised if there is no icon that can be used, with the reason."""


def extract_icon(path: str, pkginfo: dict, folder: str | None = None) -> bytes:
    """Return the PNG file for the item at path, for which pkginfo was made.

    Whatever has to be unpacked goes inside folder.
    """
    try:
        if path.lower().endswith(IMAGE_EXTENSIONS):
            with unpacked_image(path, folder) as volume:
                if "items_to_copy" in pkginfo:
                    icons = _icons_of_items(volume, pkginfo["items_to_copy"])[:1]
                else:
                    package = pkginfo.get("package_path") or first_package(volume)
                    package = find_inside(volume.path, package or "")
                    icons = _icons_of_package(package, folder)
        else:
            icons = _icons_of_package(path, folder)
    except (CpioError, DiskImageError, OSError, PkginfoError, XarError) as err:
        raise IconError(str(err)) from err
    if not icons:
        raise IconError("no app with an icon file was found")
    if len(icons) > 1:
        raise IconError(f"there are {len(icons)} apps with an icon")
    return _best_png(icons[0])


def _icons_of_items(volume: Volume, items: list[dict]) -> list[bytes]:
    icons = []
    for item in items:
        source = find_inside(volume.path, item["source_item"])
        if source.endswith(".app"):
            apps = [source]
        elif is_folder(source):
            apps = [os.path.join(source, name) for name in apps_in(source)]
        else:
            apps = []
        icons += _icons_of_apps(apps)
    return icons


def _icons_of_package(path: str, folder: str | None) -> list[bytes]:
    if os.path.isdir(path):
        raise IconError("bundle-style packages are only supported on macOS")
    if not folder or not os.path.isdir(folder):
        folder = None
    work = tempfile.mkdtemp(prefix=".icon-", dir=folder)
    try:
        expanded = os.path.join(work, "package")
        expand_flat_package(path, expanded)
        icons = []
        for name in ("", *sorted(os.listdir(expanded))):
            payload = os.path.join(expanded, name, "Payload")
            if not os.path.isfile(payload) or (name and not name.endswith(".pkg")):
                continue
            root = os.path.join(work, "root", name)
            os.makedirs(root)
            with open(payload, "rb") as f:
                extract_archive(f, root, drop_appledouble=True)
            apps = [
                os.path.dirname(directory)
                for directory, _, files in os.walk(root)
                if directory.endswith(os.path.join(".app", "Contents"))
                and "Info.plist" in files
            ]
            icons += _icons_of_apps(sorted(apps))
        return icons
    finally:
        remove_image(work)


def _icons_of_apps(apps: list[str]) -> list[bytes]:
    icons = []
    for app in apps:
        info = read_plist(os.path.join(app, "Contents", "Info.plist")) or {}
        names = [info.get(key) for key in ("CFBundleIconFile", "CFBundleIconName")]
        name = next((name for name in names if isinstance(name, str)), None)
        if not name:
            continue
        if stem(name) == name:
            name += ".icns"
        try:
            path = find_inside(app, f"Contents/Resources/{name}")
        except PkginfoError:
            continue
        if os.path.isfile(path) and os.path.getsize(path) <= _MAX_ICON_SIZE:
            with open(path, "rb") as f:
                icons.append(f.read())
    return icons


def _best_png(icon: bytes) -> bytes:
    """Return the image that Munki prefers out of an icon file."""
    images = []
    for kind, data in _images(icon):
        if data.startswith(_PNG) and data[12:16] == b"IHDR" and len(data) >= 24:
            height = struct.unpack(">I", data[20:24])[0]
            images.append((height, 144 if kind in _DOUBLE else 72, len(images), data))
    if not images:
        raise IconError("its icon has no PNG images, which need macOS to convert")
    exact = [image for image in images if image[0] == _HEIGHT]
    larger = sorted(image[:3] for image in images if image[0] > _HEIGHT)
    if exact:
        chosen = next((image for image in exact if image[1] == 72), exact[0])
        return chosen[3]
    if larger:
        single = [image for image in larger if image[1] == 72]
        return images[(single or larger)[0][2]][3]
    return max(images)[3]


def _images(icon: bytes) -> list[tuple[bytes, bytes]]:
    if icon[:4] != b"icns":
        raise IconError("its icon is not an icns file")
    images, offset = [], 8
    while offset + 8 <= len(icon):
        kind, length = struct.unpack(">4sI", icon[offset : offset + 8])
        if length < 8 or offset + length > len(icon):
            raise IconError("its icon file is damaged")
        images.append((kind, icon[offset + 8 : offset + length]))
        offset += length
    return images
