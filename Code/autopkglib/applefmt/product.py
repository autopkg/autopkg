#!/usr/local/autopkg/python
"""Build a product archive from a distribution file and component packages.

This is what productbuild --distribution does on macOS. A product archive is a package that holds other packages, and a Distribution file that says which of them to install, on which Macs, and what the installer shows. PkgCreator makes only the component packages that go into one.

No core processor uses this. It is for custom processors that need a product archive on Linux, such as ones that put Apple's software updates together from the packages and the Distribution that Apple publishes for them:

    build_product_archive("product.dist", ["Tools.pkg", "SDK.pkg"], "Update.pkg")

The distribution rewrite follows what productbuild does. Component packages are copied into the archive without being unpacked. The product archive is not signed, and as with productbuild, the components' own signatures are not kept.
"""

import copy
import os
from collections.abc import Sequence
from dataclasses import dataclass
from urllib.parse import quote, unquote

from autopkglib.applefmt.xar import MAX_DECODED_SIZE, XarError, XarReader, XarWriter
from lxml import etree


class ProductError(Exception):
    """Raised when a component or distribution cannot be used."""


@dataclass
class ComponentInfo:
    """What the distribution needs to know about one component package."""

    name: str
    path: str
    identifier: str
    version: str
    install_kbytes: int
    bundle_version: "etree._Element | None"


def _parser() -> "etree.XMLParser":
    return etree.XMLParser(
        strip_cdata=False, resolve_entities=False, no_network=True, load_dtd=False
    )


def _parse(xml: bytes, what: str):
    try:
        root = etree.fromstring(xml, _parser())
    except etree.XMLSyntaxError as err:
        raise ProductError(f"Cannot parse {what}: {err}") from err
    if root.getroottree().docinfo.doctype:
        raise ProductError(f"{what} must not declare a DOCTYPE")
    return root


def read_component(path: str) -> ComponentInfo:
    """Read a component package's PackageInfo."""
    try:
        with XarReader(path) as reader:
            raw = reader.read_file("PackageInfo")
    except XarError as err:
        raise ProductError(f"Cannot read PackageInfo of {path}: {err}") from err
    root = _parse(raw, f"PackageInfo of {path}")
    if root.tag != "pkg-info":
        raise ProductError(f"PackageInfo of {path} has no <pkg-info> root")
    identifier = root.get("identifier")
    if not identifier:
        raise ProductError(f"PackageInfo of {path} has no identifier")
    payload = root.find("payload")
    kbytes = payload.get("installKBytes", "0") if payload is not None else "0"
    try:
        install_kbytes = int(kbytes)
    except ValueError:
        raise ProductError(f"Invalid installKBytes in {path}: {kbytes!r}") from None
    if install_kbytes < 0:
        raise ProductError(f"Invalid installKBytes in {path}: {kbytes!r}")
    bundle_version = root.find("bundle-version")
    return ComponentInfo(
        name=os.path.basename(path),
        path=path,
        identifier=identifier,
        version=root.get("version", ""),
        install_kbytes=install_kbytes,
        bundle_version=(
            copy.deepcopy(bundle_version) if bundle_version is not None else None
        ),
    )


def _rewrite(
    dist: bytes, components: Sequence[ComponentInfo]
) -> tuple[bytes, list[ComponentInfo]]:
    """Rewrite the distribution and return it with the components it names."""
    by_name: dict[str, ComponentInfo] = {}
    for comp in components:
        if comp.name in by_name:
            raise ProductError(f"Two components are named {comp.name}")
        by_name[comp.name] = comp
    root = _parse(dist, "distribution")
    if root.tag != "installer-gui-script":
        raise ProductError("Distribution has no <installer-gui-script> root")
    named: set[str] = set()
    for ref in list(root.iter("pkg-ref")):
        text = (ref.text or "").strip()
        # "#name" already points into the archive, but name must still be embedded.
        text = text[1:] if text.startswith("#") else text
        if not text or "://" in text:
            continue
        # The text is a URL, so a space in a name may be written as "%20".
        text = unquote(text)
        comp = by_name.get(text)
        if comp is None:
            raise ProductError(f"Distribution names {text}, which was not supplied")
        named.add(text)
        ref.text = "#" + quote(comp.name, safe="!$&'()*+,;=:@")
        ref.set("installKBytes", str(comp.install_kbytes))
        if ref.get("updateKBytes") is None:
            ref.set("updateKBytes", "0")
    embedded = [c for c in components if c.name in named]
    for comp in embedded:
        _add_bundle_version(root, comp)
    out = etree.tostring(root, xml_declaration=True, encoding="utf-8", standalone=True)
    return out, embedded


def _add_bundle_version(root, comp: ComponentInfo) -> None:
    for ref in root.iter("pkg-ref"):
        if ref.get("id") == comp.identifier and ref.find("bundle-version") is not None:
            return
    prev = root[-1] if len(root) else None
    ref = etree.SubElement(root, "pkg-ref", id=comp.identifier)
    if comp.bundle_version is not None:
        bundle = copy.deepcopy(comp.bundle_version)
        bundle.tail = None
    else:
        bundle = etree.Element("bundle-version")
    ref.append(bundle)
    if prev is not None and not (prev.tail or "").strip():
        prev.tail = "\n    "
        ref.text = "\n        "
        bundle.tail = "\n    "
        ref.tail = "\n"


def rewrite_distribution(dist: bytes, components: Sequence[ComponentInfo]) -> bytes:
    """Point the distribution at embedded components, as productbuild does."""
    return _rewrite(dist, components)[0]


def _copy_component(writer: XarWriter, comp: ComponentInfo) -> None:
    writer.add_directory(comp.name)
    with XarReader(comp.path) as reader:
        for entry in reader.entries():
            path = f"{comp.name}/{entry.path}"
            if entry.type == "directory":
                writer.add_directory(path, entry.mode)
            elif entry.type == "file":
                writer.add_copied(path, reader, entry)
            else:
                raise ProductError(
                    f"{comp.name} has {entry.type!r} member {entry.path}, "
                    "which cannot be embedded"
                )


def build_product_archive(
    dist_path: str, component_paths: Sequence[str], output_path: str
) -> None:
    """Write a product archive holding the distribution and its components.

    Raises ProductError, or XarError when copying a damaged component.
    No output file is left behind on failure.
    """
    try:
        if os.path.getsize(dist_path) > MAX_DECODED_SIZE:
            raise ProductError(f"Distribution {dist_path} is too large")
        with open(dist_path, "rb") as fh:
            dist = fh.read()
    except OSError as err:
        raise ProductError(f"Cannot read distribution {dist_path}: {err}") from err
    components = [read_component(p) for p in component_paths]
    rewritten, embedded = _rewrite(dist, components)
    with XarWriter(output_path) as writer:
        writer.add_bytes("Distribution", rewritten)
        for comp in embedded:
            _copy_component(writer, comp)
