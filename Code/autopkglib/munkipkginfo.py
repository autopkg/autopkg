#!/usr/local/autopkg/python
"""Build a Munki pkginfo for a package or a disk image without Munki's tools.

The result is what makepkginfo 7.4.3 prints, except for _metadata.
Each step follows the same step in Munki's pkgutils.swift and pkginfolib.swift.
RestartAction follows what `installer -query RestartAction` reported for test packages.

installs_items does the same for makepkginfo's -f option.
"""

import getpass
import hashlib
import os
import platform
import plistlib
import re
import unicodedata
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from typing import Any

from autopkglib import get_autopkg_version, is_windows
from autopkglib.applefmt.dmg import DiskImageError, Volume, unpacked_image
from autopkglib.applefmt.xar import XarEntry, XarError, XarReader
from autopkglib.munkioptions import OptionError, parse_options
from lxml import etree

_CHUNK = 1024 * 1024
# Largest PackageInfo or Distribution member that is read.
MAX_METADATA_SIZE = 8 * 1024 * 1024
_SWIFT_INT = re.compile(r"([+-]?)([0-9]+)")
# Longest version read from a package. Longer ones make comparisons slow.
MAX_VERSION_LENGTH = 256
_INT64_DIGITS = 19
_INT64 = 2**63

# installer maps a component's postinstall-action, matched exactly.
_POSTINSTALL_ACTIONS = {
    "logout": "RequireLogout",
    "restart": "RequireRestart",
    "shutdown": "RequireShutdown",
}
# A product's pkg-ref onConclusion values, lowest first, matched ignoring case.
_ON_CONCLUSION = (
    "RecommendRestart",
    "RequireLogout",
    "RequireRestart",
    "RequireShutdown",
)

_PACKAGE_EXTENSIONS = (".pkg", ".mpkg")
IMAGE_EXTENSIONS = (".dmg", ".iso")
# makepkginfo's options, and the pkginfo keys they set as they are.
_EARLY_KEYS = {
    "catalog": "catalogs",
    "displayname": "display_name",
    "name": "name",
    "pkgvers": "version",
    "category": "category",
    "developer": "developer",
    "icon_name": "icon_name",
}
_LATE_KEYS = {
    "minimum_munki_version": "minimum_munki_version",
    "OnDemand": "OnDemand",
    "unattended_install": "unattended_install",
    "unattended_uninstall": "unattended_uninstall",
    "minimum_os_version": "minimum_os_version",
    "maximum_os_version": "maximum_os_version",
    "arch": "supported_architectures",
    "force_install_after_date": "force_install_after_date",
    "RestartAction": "RestartAction",
    "RestartActionForUninstall": "RestartActionForUninstall",
    "download_on_low_data": "download_on_low_data",
    "update_for": "update_for",
    "requires": "requires",
    "blocking_application": "blocking_applications",
    "uninstall_method": "uninstall_method",
}
_COPY_KEYS = {
    "destinationitemname": "destination_item",
    "owner": "user",
    "group": "group",
    "mode": "mode",
}
_SCRIPTS = (
    "installcheck_script",
    "uninstallcheck_script",
    "postinstall_script",
    "preinstall_script",
    "postuninstall_script",
    "preuninstall_script",
    "uninstall_script",
    "version_script",
)


class PkginfoError(Exception):
    """Raised when a pkginfo cannot be made for a package or disk image."""


class _NotXML(PkginfoError):
    """A member is not well-formed XML."""


def _swift_int(value: str | None) -> int | None:
    """Parse an integer the way Swift's Int(String) does, or return None."""
    match = _SWIFT_INT.fullmatch(value) if value is not None else None
    if match is None:
        return None
    sign, digits = match.groups()
    digits = digits.lstrip("0") or "0"
    if len(digits) > _INT64_DIGITS:
        return None
    number = int(sign + digits)
    if not -_INT64 <= number < _INT64:
        return None
    return number


def _split_version(version: str) -> list[str]:
    return [part for part in version.split(".") if part]


def _numeric_compare(a: str, b: str) -> int:
    """Compare strings with runs of ASCII digits compared as numbers."""
    tokens_a = re.findall(r"[0-9]+|[^0-9]", a)
    tokens_b = re.findall(r"[0-9]+|[^0-9]", b)
    for ta, tb in zip(tokens_a, tokens_b, strict=False):
        if ta.isascii() and ta.isdigit() and tb.isascii() and tb.isdigit():
            # Compare as numbers without int(), which refuses long digit runs.
            na, nb = ta.lstrip("0"), tb.lstrip("0")
            key_a, key_b = (len(na), na), (len(nb), nb)
            if key_a != key_b:
                return -1 if key_a < key_b else 1
        elif ta != tb:
            return -1 if ta < tb else 1
    return (len(tokens_a) > len(tokens_b)) - (len(tokens_a) < len(tokens_b))


def compare_versions(a: str, b: str) -> int:
    """Compare two versions as Munki's MunkiVersion does.

    Both are padded with ".0" to the same number of parts first.
    """
    count = max(len(_split_version(a)), len(_split_version(b)))
    parts_a = _split_version(a)
    parts_b = _split_version(b)
    parts_a += ["0"] * (count - len(parts_a))
    parts_b += ["0"] * (count - len(parts_b))
    return _numeric_compare(".".join(parts_a), ".".join(parts_b))


def _max_version(versions: list[str]) -> str:
    """Return the first of the highest versions, or "" for none."""
    best = None
    for version in versions:
        if best is None or compare_versions(version, best) > 0:
            best = version
    return best if best is not None else ""


def stem(name: str) -> str:
    """Drop an extension the way macOS does, which has no spaces in extensions."""
    short, extension = os.path.splitext(name)
    return name if " " in extension or extension == "." else short


def _name_from_filename(name: str) -> str:
    """Drop a trailing version, as Munki's nameAndVersion does by default."""
    for delim in ("--", "-"):
        if delim in name:
            parts = name.split(delim)
            version = parts.pop()
            if version and version[0] in "0123456789":
                return delim.join(parts)
    return name


def _parse_xml(raw: bytes, what: str):
    parser = etree.XMLParser(
        resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False
    )
    try:
        root = etree.fromstring(raw, parser)
    except etree.XMLSyntaxError as err:
        raise _NotXML(f"Cannot parse {what}: {err}") from err
    if root.getroottree().docinfo.doctype:
        raise PkginfoError(f"{what} must not declare a DOCTYPE")
    return root


def _read_xml(reader: XarReader, entry: XarEntry, what: str):
    data = entry.data
    if entry.type != "file" or data is None:
        raise PkginfoError(f"{what} is not a file with contents")
    if data.length > MAX_METADATA_SIZE or data.size > MAX_METADATA_SIZE:
        raise PkginfoError(f"{what} is too large")
    try:
        raw = reader.read_file(entry.path)
    except XarError as err:
        raise PkginfoError(f"Cannot read {what}: {err}") from err
    return _parse_xml(raw, what)


def _is_component_info(path: str) -> bool:
    """True for a component's own PackageInfo, at the top or one level down."""
    return path == "PackageInfo" or (
        path.count("/") == 1 and path.endswith(".pkg/PackageInfo")
    )


def _pkg_info_element(root):
    """Return the first pkg-info with an identifier and a version.

    makepkginfo takes its receipt from this element.
    So the restart action is read from it too.
    """
    for element in root.iter("pkg-info"):
        if element.get("identifier") is not None and element.get("version") is not None:
            return element
    return None


def _version_attr(element, name: str) -> str | None:
    """Return a version attribute, refusing one too long to compare."""
    value = element.get(name)
    if value is not None and len(value) > MAX_VERSION_LENGTH:
        raise PkginfoError(
            f"<{element.tag}> {name} is longer than {MAX_VERSION_LENGTH} characters"
        )
    return value


def _receipt_from_package_info(root) -> dict | None:
    element = _pkg_info_element(root)
    if element is None:
        return None
    receipt = {
        "packageid": element.get("identifier"),
        "version": _version_attr(element, "version"),
    }
    min_os = _version_attr(element, "minimumSystemVersion")
    if min_os is not None:
        receipt["minimum_os_version"] = min_os
    payload = element.find("payload")
    if payload is not None:
        size = _swift_int(payload.get("installKBytes"))
        if size is not None:
            receipt["installed_size"] = size
    return receipt


def _product_version(dist) -> str:
    for product in dist.iter("product"):
        return _version_attr(product, "version") or ""
    return ""


def _min_os_from_dist(dist) -> str:
    for volume_check in dist.iter("volume-check"):
        allowed = volume_check.find("allowed-os-versions")
        if allowed is None:
            return ""
        mins = [
            _version_attr(el, "min")
            for el in allowed.findall("os-version")
            if el.get("min") is not None
        ]
        return _max_version(mins)
    return ""


def _receipts_from_dist(dist) -> list[dict]:
    """Receipts from pkg-refs that have both a version and a file reference.

    makepkginfo lists these in no fixed order; document order is used here.
    """
    refs: dict[str, dict] = {}
    for element in dist.iter("pkg-ref"):
        pkgid = element.get("id")
        if pkgid is None:
            continue
        ref = refs.setdefault(pkgid, {"packageid": pkgid})
        version = _version_attr(element, "version")
        if version is not None:
            ref["version"] = version
        size_text = element.get("installKBytes")
        if size_text is not None:
            size = _swift_int(size_text)
            if size is None:
                ref.pop("installed_size", None)
            else:
                ref["installed_size"] = size
        text = (element.text or "") + "".join(c.tail or "" for c in element)
        if text:
            ref["file"] = True
    return [
        {k: v for k, v in ref.items() if k != "file"}
        for ref in refs.values()
        if "file" in ref and "version" in ref
    ]


def _restart_action(dist, component_info) -> str | None:
    if dist is not None:
        best = -1
        for element in dist.iter("pkg-ref"):
            value = (element.get("onConclusion") or "").lower()
            for rank, name in enumerate(_ON_CONCLUSION):
                if value == name.lower():
                    best = max(best, rank)
        return _ON_CONCLUSION[best] if best >= 0 else None
    element = _pkg_info_element(component_info)
    if element is None:
        raise PkginfoError(
            "PackageInfo has no <pkg-info> element with an identifier and a version"
        )
    return _POSTINSTALL_ACTIONS.get(element.get("postinstall-action", ""))


def _xar_tool_order(entries: list[XarEntry]) -> list[XarEntry]:
    """Return entries in the order `xar -tf` lists them.

    libxar lists a directory's members in reverse TOC order.
    Each member is followed by its own members.
    makepkginfo reads PackageInfo files in that order, so it sets the receipt order.
    """
    children: dict[str, list[XarEntry]] = {}
    for entry in entries:
        children.setdefault(entry.path.rpartition("/")[0], []).append(entry)
    ordered: list[XarEntry] = []
    stack = children.get("", [])
    while stack:
        entry = stack.pop()
        ordered.append(entry)
        stack.extend(children.get(entry.path, []))
    return ordered


def _package_info(reader: XarReader) -> dict:
    """Return receipts, product version, minimum OS and restart action."""
    entries = _xar_tool_order(reader.entries())
    receipts: list[dict] = []
    product_version = ""
    component_info = None
    for entry in entries:
        if not entry.path.endswith("PackageInfo"):
            continue
        what = f"{entry.path} in {reader.path}"
        if _is_component_info(entry.path):
            root = _read_xml(reader, entry, what)
            if entry.path == "PackageInfo":
                component_info = root
        else:
            # makepkginfo skips other names ending in PackageInfo that are not XML.
            if entry.type != "file" or entry.data is None:
                continue
            try:
                root = _read_xml(reader, entry, what)
            except _NotXML:
                continue
        receipt = _receipt_from_package_info(root)
        if receipt is None:
            continue
        if "installed_size" in receipt:
            receipts.append(receipt)
        if compare_versions(receipt["version"], product_version) > 0:
            product_version = receipt["version"]

    dist = None
    min_os = ""
    dist_entry = next((e for e in entries if e.path.endswith("Distribution")), None)
    if dist_entry is not None:
        if dist_entry.path != "Distribution":
            raise PkginfoError(
                f"{reader.path} has {dist_entry.path} before any top-level Distribution"
            )
        dist = _read_xml(reader, dist_entry, f"Distribution in {reader.path}")
        product_version = _product_version(dist)
        min_os = _min_os_from_dist(dist)
        if not receipts:
            receipts = _receipts_from_dist(dist)
    elif component_info is None:
        raise PkginfoError(f"{reader.path} has no Distribution or PackageInfo")
    elif reader.path.endswith(".mpkg"):
        raise PkginfoError(f"{reader.path} has no Distribution, so it is not an .mpkg")

    if not min_os:
        min_os = _max_version(
            [r["minimum_os_version"] for r in receipts if "minimum_os_version" in r]
        )
        if compare_versions(min_os, "") <= 0:
            min_os = ""
    return {
        "receipts": receipts,
        "product_version": product_version,
        "minimum_os_version": min_os,
        "RestartAction": _restart_action(dist, component_info),
    }


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _user_name() -> str:
    try:
        return getpass.getuser()
    except (KeyError, OSError):
        return ""


def _metadata() -> dict:
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    return {
        "created_by": _user_name(),
        "creation_date": now,
        "munki_version": f"AutoPkg {get_autopkg_version()}",
        "os_version": platform.release(),
    }


def make_pkginfo(
    path: str,
    arguments: Sequence[str] = (),
    folder: str | None = None,
    log: Callable[[str], None] = lambda message: None,
) -> dict:
    """Return the pkginfo that makepkginfo would print for a package or disk image.

    arguments are makepkginfo's options. Disk images are unpacked inside folder.
    log is called with each warning.

    Raises PkginfoError for anything that cannot be imported on this platform.
    """
    try:
        return _make_pkginfo(path, parse_options(arguments), folder, log)
    except PkginfoError:
        raise
    except (OptionError, DiskImageError) as err:
        raise PkginfoError(str(err)) from err
    except Exception as err:
        # The item is untrusted input, so no other error may escape.
        raise PkginfoError(f"Cannot make a pkginfo for {path}: {err!r}") from err


def check_file_name(pkginfo: dict) -> None:
    """Refuse a name or version that would change the path of the pkginfo file."""
    for key in ("name", "version"):
        value = str(pkginfo.get(key, ""))
        # Windows also has the other slash between folders.
        if re.search(r"[/\\\0]", value) or value.strip() in (".", ".."):
            raise PkginfoError(f"The {key} {value!r} cannot be used in a file name")


def _make_pkginfo(
    path: str,
    options: dict[str, Any],
    folder: str | None,
    log: Callable[[str], None],
) -> dict:
    if not os.path.exists(path):
        raise PkginfoError(f"There is no file at {path}")
    extension = os.path.splitext(path)[1].lower()
    if extension in IMAGE_EXTENSIONS:
        if is_windows():
            raise PkginfoError("Disk images are only supported on macOS and Linux")
        with unpacked_image(path, folder) as volume:
            pkginfo = _pkginfo_from_volume(volume, options)
        if _is_writable_image(path):
            log(f"{path} is a writable disk image, so Munki cannot verify its checksum")
            pkginfo["installer_item_hash"] = "N/A"
        else:
            pkginfo["installer_item_hash"] = _sha256(path)
        pkginfo["installer_item_size"] = os.path.getsize(path) // 1024
    elif extension in _PACKAGE_EXTENSIONS:
        pkginfo = _pkginfo_from_package(path)
        pkginfo["installer_item_hash"] = _sha256(path)
        pkginfo["installer_item_size"] = os.path.getsize(path) // 1024
    else:
        raise PkginfoError(f"{path} is not a package or a disk image")
    pkginfo["installer_item_location"] = os.path.basename(path)

    uninstaller = options.get("uninstalleritem")
    if uninstaller:
        if not os.path.isfile(uninstaller):
            raise PkginfoError(f"There is no uninstaller at {uninstaller}")
        pkginfo["uninstallable"] = True
        pkginfo["uninstall_method"] = "uninstall_package"
        pkginfo["uninstaller_item_location"] = os.path.basename(uninstaller)
        pkginfo["uninstaller_item_hash"] = _sha256(uninstaller)
        pkginfo["uninstaller_item_size"] = os.path.getsize(uninstaller) // 1024
    elif "uninstall_method" not in pkginfo and pkginfo.get("receipts"):
        pkginfo["uninstallable"] = True
        pkginfo["uninstall_method"] = "removepackages"
    pkginfo["_metadata"] = _metadata()
    _apply_options(pkginfo, options, log)
    checks = ("OnDemand", "installcheck_script", "version_script")
    if not any(pkginfo.get(key) for key in (*checks, "installs", "receipts")):
        log(
            f"The pkginfo for {pkginfo['name']} has nothing that tells Munki whether "
            "it is installed. Add an installs item or an installcheck_script"
        )
    return pkginfo


def _read_text(path: str) -> str:
    path = os.path.expanduser(path)
    try:
        # Munki also leaves out a byte order mark, and a script with one does not run.
        with open(path, encoding="utf-8-sig", newline="") as f:
            return f.read()
    except (OSError, UnicodeDecodeError) as err:
        raise PkginfoError(f"Cannot read {path}: {err}") from err


def _text_or_file(value: str) -> str:
    return _read_text(value) if os.path.exists(os.path.expanduser(value)) else value


def _apply_options(
    pkginfo: dict, options: dict[str, Any], log: Callable[[str], None]
) -> None:
    """Change the pkginfo in the same order as makepkginfo."""
    for option, key in _EARLY_KEYS.items():
        if option in options:
            pkginfo[key] = options[option]
    for option in ("description", "notes"):
        if option in options:
            pkginfo[option] = _text_or_file(options[option])

    installs, missing = installs_items(options.get("file", []))
    for path in missing:
        log(f"There is no file at {path}, so it is not in the installs items")
    if installs:
        pkginfo["installs"] = installs
    minimums = [item.get("minosversion") for item in pkginfo.get("installs", [])]
    minimums = [version for version in minimums if version is not None]
    if minimums:
        if "minimum_os_version" in pkginfo:
            minimums.append(pkginfo["minimum_os_version"])
        pkginfo["minimum_os_version"] = _max_version(minimums)

    for key in _SCRIPTS:
        if key in options:
            pkginfo[key] = _read_text(options[key])
    if "uninstall_script" in options:
        pkginfo["uninstall_method"] = "uninstall_script"
        pkginfo["uninstallable"] = True
    pkginfo["autoremove"] = options.get("autoremove", False)
    pkginfo.setdefault("catalogs", ["testing"])
    for option, key in _LATE_KEYS.items():
        if option in options:
            pkginfo[key] = options[option]
    if "uninstall_method" in options:
        pkginfo["uninstallable"] = True
    if "installer_environment" in options:
        pkginfo["installer_environment"] = dict(options["installer_environment"])


def _pkginfo_from_package(path: str, name: str | None = None) -> dict:
    """Return the package's part of a pkginfo. name replaces its file name."""
    if os.path.isdir(path):
        raise PkginfoError(
            f"{path} is a bundle-style package, which is only supported on macOS"
        )
    if not path.endswith(_PACKAGE_EXTENSIONS):
        raise PkginfoError(f"{path} is not a .pkg or .mpkg file")
    try:
        with XarReader(path) as reader:
            info = _package_info(reader)
    except XarError as err:
        raise PkginfoError(f"Cannot read {path}: {err}") from err

    receipts = info["receipts"]
    pkginfo: dict = {}
    if receipts:
        pkginfo["receipts"] = receipts
    for key in ("minimum_os_version", "RestartAction"):
        if info[key]:
            pkginfo[key] = info[key]
    version = info["product_version"]
    if not version and receipts:
        version = _max_version([r["version"] for r in receipts])
    pkginfo["version"] = version or "0.0.0.0.0"
    pkginfo["name"] = _name_from_filename(stem(os.path.basename(name or path)))
    installed_size = sum(r.get("installed_size", 0) for r in receipts)
    if installed_size > 0:
        pkginfo["installed_size"] = installed_size
    return pkginfo


def _is_writable_image(path: str) -> bool:
    """True for an image without the trailer that all read-only formats have."""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        f.seek(max(0, f.tell() - 512))
        if f.read(4) == b"koly":
            return False
        f.seek(0x8001)
        return not (path.lower().endswith(".iso") and f.read(5) == b"CD001")


def _same_name(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def find_inside(folder: str, item: str) -> str:
    """Return the full path of an item, whose case may differ as it may on a Mac."""
    path = folder
    for part in item.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise PkginfoError(f"{item!r} is not a valid path on the disk image")
        full = os.path.join(path, part)
        if not os.path.lexists(full) and os.path.isdir(path):
            for name in os.listdir(path):
                if _same_name(name) == _same_name(part):
                    full = os.path.join(path, name)
        path = full
    if not os.path.lexists(path):
        raise PkginfoError(f"There is no {item!r} on the disk image")
    return path


def first_package(volume: Volume) -> str | None:
    """Return the name of the package that is used if none is named."""
    for name in volume.names:
        if stem(name) != name and name.lower().endswith(_PACKAGE_EXTENSIONS):
            return name
    return None


def _pkginfo_from_volume(volume: Volume, options: dict[str, Any]) -> dict:
    if "pkgname" in options:
        pkgname = options["pkgname"]
        if not pkgname.lower().endswith(_PACKAGE_EXTENSIONS):
            raise PkginfoError(f"{pkgname!r} is not a package")
        pkginfo = _pkginfo_from_package(find_inside(volume.path, pkgname), pkgname)
        pkginfo["package_path"] = pkgname
        return pkginfo
    if "itemname" in options:
        return _pkginfo_from_item(volume, options["itemname"], options)
    package = first_package(volume)
    if package is not None:
        return _pkginfo_from_package(os.path.join(volume.path, package))
    for name in volume.names:
        if _is_app(os.path.join(volume.path, name)):
            return _pkginfo_from_item(volume, name, options)
    for name in _sorted(volume.names):
        path = os.path.join(volume.path, name)
        if is_folder(path) and apps_in(path):
            return _pkginfo_from_item(volume, name, options)
    raise PkginfoError("The disk image has no package or app that can be imported")


def _sorted(names: list[str]) -> list[str]:
    return sorted(names, key=lambda name: unicodedata.normalize("NFC", name))


def is_folder(path: str) -> bool:
    return os.path.isdir(path) and not os.path.islink(path)


def _is_app(path: str) -> bool:
    if path.endswith(".app"):
        return is_folder(path)
    info = _bundle_info(path)
    return info is not None and _is_application(path, info)


def apps_in(folder: str) -> list[str]:
    names = os.listdir(folder)
    return _sorted([name for name in names if _is_app(os.path.join(folder, name))])


def _item_version(item: dict, default: str) -> str:
    key = item.get("version_comparison_key", "CFBundleShortVersionString")
    return item.get(key, default)


def _pkginfo_from_item(volume: Volume, item: str, options: dict[str, Any]) -> dict:
    """Return a pkginfo that copies an app, a folder of apps or anything else."""
    path = find_inside(volume.path, item)
    if os.path.exists(os.path.join(path, "Contents/Resources/startosinstall")):
        raise PkginfoError(f"Importing {item!r}, a macOS installer, needs macOS")
    copied = {
        "source_item": item,
        "destination_path": options.get("destinationpath", "/Applications"),
    }
    for option, key in _COPY_KEYS.items():
        if option in options:
            copied[key] = options[option]
    destination = copied.get("destination_item", item).rstrip("/")
    lowest = "0.0.0.0.0"

    apps = apps_in(path) if is_folder(path) and not _is_app(path) else []
    if apps:
        installs = [_installs_item(os.path.join(path, app)) for app in apps]
        installed = os.path.join(copied["destination_path"], destination)
        for app, install in zip(apps, installs, strict=True):
            install["path"] = os.path.join(installed, app)
        name = stem(destination)
        version = _max_version([lowest, *(_item_version(i, lowest) for i in installs)])
    else:
        installs = [_installs_item(path)]
        installs[0]["path"] = os.path.join(
            copied["destination_path"], os.path.basename(destination)
        )
        name = installs[0].get("CFBundleName", stem(item.rstrip("/")))
        version = _item_version(installs[0], lowest)
    pkginfo = {
        "name": name,
        "version": version,
        "installs": installs,
        "installer_type": "copy_from_dmg",
        "items_to_copy": [copied],
        "uninstallable": True,
        "uninstall_method": "remove_copied_items",
    }
    minimums = [i["minosversion"] for i in installs if "minosversion" in i]
    if minimums:
        pkginfo["minimum_os_version"] = _max_version(minimums)
    return pkginfo


def read_plist(path: str) -> dict | None:
    """Return the dictionary in a property list file, or None."""
    try:
        if not os.path.isfile(path) or os.path.getsize(path) > MAX_METADATA_SIZE:
            return None
        with open(path, "rb") as f:
            plist = plistlib.load(f)
    except Exception:
        # plistlib raises many kinds of errors, and any file may be tried here.
        return None
    return plist if isinstance(plist, dict) else None


def _bundle_info(path: str) -> dict | None:
    info_path = os.path.join(path, "Contents", "Info.plist")
    if not os.path.exists(info_path):
        info_path = os.path.join(path, "Resources", "Info.plist")
    info = read_plist(info_path)
    if info is None and os.path.isfile(info_path):
        with open(info_path, "rb") as f:
            if f.read(1024).lstrip().startswith(b"{"):
                # macOS reads this too, so Munki has the version and we would not.
                raise PkginfoError(f"{info_path} has the format from before XML")
    return info


def _is_application(path: str, info: dict) -> bool:
    if os.path.islink(path) or not os.path.isdir(path):
        return False
    if path.endswith(".app"):
        return True
    name, extension = os.path.splitext(os.path.basename(path))
    if extension:
        return False
    package_type = info.get("CFBundlePackageType")
    if isinstance(package_type, str) and package_type != "APPL":
        return False
    for key in ("CFBundleExecutable", "CFBundleName"):
        if isinstance(info.get(key), str):
            name = info[key]
            break
    return os.path.exists(os.path.join(path, "Contents", "MacOS", name))


def _bundle_minimum_os(info: dict) -> str | None:
    version = info.get("LSMinimumSystemVersion")
    if isinstance(version, str):
        return version
    by_arch = info.get("LSMinimumSystemVersionByArchitecture")
    if isinstance(by_arch, dict) and all(isinstance(v, str) for v in by_arch.values()):
        return _max_version(list(by_arch.values())) if by_arch else None
    version = info.get("SystemVersionCheck:MinimumSystemVersion")
    return version if isinstance(version, str) else None


def _md5(path: str) -> str:
    # Munki compares this to find changed files. It is not used for security.
    digest = hashlib.md5(usedforsecurity=False)
    with open(path, "rb") as f:
        while chunk := f.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _installs_item(path: str) -> dict:
    item: dict = {}
    version_keys = ("CFBundleShortVersionString", "CFBundleVersion")
    plist = _bundle_info(path)
    if plist is not None:
        item["type"] = "application" if _is_application(path, plist) else "bundle"
        copied = ("CFBundleName", "CFBundleIdentifier", *version_keys)
        minimum_os = _bundle_minimum_os(plist)
        if minimum_os is not None:
            item["minosversion"] = minimum_os
    else:
        plist = read_plist(path) or {}
        item["type"] = "plist"
        copied = version_keys
    item.update({key: plist[key] for key in copied if isinstance(plist.get(key), str)})

    short_version = item.get("CFBundleShortVersionString", "")
    if short_version and short_version[0] in "0123456789":
        item["version_comparison_key"] = "CFBundleShortVersionString"
    elif "CFBundleVersion" in item:
        item["version_comparison_key"] = "CFBundleVersion"

    if not any(key in item for key in version_keys):
        item["type"] = "file"
        if os.path.isfile(path):
            item["md5checksum"] = _md5(path)
    item["path"] = path
    return item


def installs_items(paths: list[str]) -> tuple[list[dict], list[str]]:
    """Return the installs items "makepkginfo -f" makes, and the missing paths."""
    items, missing = [], []
    for path in paths:
        path = path if path == "/" else path.removesuffix("/")
        if not os.path.exists(path):
            missing.append(path)
            continue
        try:
            items.append(_installs_item(path))
        except OSError as err:
            raise PkginfoError(f"Cannot read {path}: {err}") from err
    return items, missing
