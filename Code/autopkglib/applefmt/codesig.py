#!/usr/local/autopkg/python
"""Verify the signatures of apps, other bundles and tools without codesign.

This follows "codesign --verify --deep --strict --test-requirement".
Every architecture, every sealed file and all nested code is checked.
The top level must be signed with a certificate that Apple issued.
There is no revocation check, and codesign does not check notarization either.
Anything that is not understood raises CodeSignatureError.
"""

import hashlib
import mmap
import os
import plistlib
import re
import stat
import struct
import unicodedata
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any

from autopkglib import match_path_case
from autopkglib.applefmt import pkgsig
from autopkglib.applefmt.apple_roots import apple_root_ders
from autopkglib.applefmt.appledouble import (
    SIGNATURE_PREFIX,
    AppleDouble,
    AppleDoubleError,
    lacks_finder_info,
    read_appledouble,
)
from autopkglib.applefmt.macho import (
    MachOError,
    Slice,
    is_macho,
    is_unlinked,
    read_slices,
)
from autopkglib.applefmt.pkgsig import SignatureError
from autopkglib.applefmt.requirement import (
    CodeIdentity,
    RequirementError,
    evaluate,
    parse_compiled,
    parse_requirement,
)
from cryptography import x509
from cryptography.x509.oid import ExtendedKeyUsageOID

__all__ = ["CodeSignatureError", "RequirementNotMet", "verify_code_signature"]

_CHUNK = 1024 * 1024
_MAX_FILE_SIZE = 64 * 1024 * 1024
_MAX_NESTING = 20
# Real signatures have about ten.
_MAX_PARTS = 64

_SUPERBLOB, _DIRECTORY, _REQUIREMENTS, _REQUIREMENT, _CMS = (
    0xFADE0CC0,
    0xFADE0C02,
    0xFADE0C01,
    0xFADE0C00,
    0xFADE0B01,
)
# Slots of a signature. The first ones are also numbers of hashes in a directory.
_INFO, _REQUIREMENTS_SLOT, _RESOURCES, _APPLICATION = 1, 2, 3, 4
_ALTERNATES = range(0x1000, 0x1005)
_CMS_SLOT = 0x10000
_LAST_HASHED_SLOT = 0xFFF
_DESIGNATED = 3
# Hash types of a code directory: name, stored length and preference.
_HASHES = {
    1: ("sha1", 20, 0),
    3: ("sha256", 20, 1),
    2: ("sha256", 32, 2),
    4: ("sha384", 48, 3),
}
_CDHASH_LENGTH = 20
_CDHASHES_PLIST = "1.2.840.113635.100.9.1"
_CDHASHES = "1.2.840.113635.100.9.2"
_DEVELOPER_ID = x509.ObjectIdentifier("1.2.840.113635.100.6.1.13")
# Signatures of code without a Mach-O file are kept in files or attributes.
_SIGNATURE_FILES = {
    0: "CodeDirectory",
    _REQUIREMENTS_SLOT: "CodeRequirements",
    5: "CodeEntitlements",
    7: "CodeEntitlementDER",
    # Apple's tools give other code directories this name, as odd as it looks.
    0x1000: "CodeRequirements-1",
    0x1001: "CodeRequirements-2",
    _CMS_SLOT: "CodeSignature",
}
# The only rules that may leave files out of the seal, as codesign --strict has it.
_ALLOWED_OMISSIONS = {
    r"^(.*/)?\.DS_Store$",
    r"^.*\.lproj/locversion.plist$",
    r"^Resources/.*\.lproj/locversion.plist$",
    r"^(Resources/)?.*\.lproj/locversion.plist$",
    r"^Info\.plist$",
    r"^PkgInfo$",
    r"^Resources/Info\.plist$",
    r"^version\.plist$",
}
# What macOS skips before the first element of a property list, whatever is in it.
_PLIST_SKIPPED = ((b"<!--", b"-->"), (b"<?", b"?>"), (b"<!DOCTYPE", b">"))
_BYTE_ORDER_MARK = b"\xef\xbb\xbf"
_META_DIRECTORIES = ("_CodeSignature", "_MASReceipt")
_SYSTEM_LINKS = ("/System/", "/Library/")


class CodeSignatureError(Exception):
    """Raised for code that is not signed, or whose signature is not valid."""


class RequirementNotMet(CodeSignatureError):
    """Raised for a valid signature that is not the expected one."""


@dataclass
class _Code:
    """A bundle or a single file, and where the parts its signature covers are."""

    path: str
    executable: str
    info_path: str | None = None
    # The directory whose files are sealed, for a bundle.
    root: str | None = None
    info: dict[str, Any] = field(default_factory=dict)


@dataclass
class _Directory:
    """A parsed code directory, which lists the hashes of everything signed."""

    blob: bytes
    identifier: str
    team: str
    platform: int
    hash_type: int
    hash_name: str
    hash_length: int
    rank: int
    page_size: int
    limit: int
    special: dict[int, bytes]
    pages: list[bytes]

    @property
    def cdhash(self) -> bytes:
        return self.full_hash[:_CDHASH_LENGTH]

    @property
    def full_hash(self) -> bytes:
        return hashlib.new(self.hash_name, self.blob).digest()

    def matches(self, data: bytes | memoryview, wanted: bytes) -> bool:
        digest = hashlib.new(self.hash_name, data).digest()
        return digest[: self.hash_length] == wanted

    @property
    def seal_key(self) -> str:
        """The name that a resource seal has for this kind of hash."""
        return "hash" if self.hash_type == 1 else f"hash{self.hash_type}"


@dataclass
class _Rule:
    pattern: re.Pattern
    weight: float
    omit: bool
    nested: bool


def verify_code_signature(
    path: str,
    requirement: str,
    strict: bool = True,
    deep: bool = True,
    anchors: Sequence[bytes] | None = None,
    at: datetime | None = None,
) -> list[str]:
    """Verify path and return the signer's certificate names, from leaf to root.

    requirement is the text that codesign takes after "--test-requirement =".
    It has to be met by each architecture before anything else is looked at.
    Without strict, a few checks of the bundle's layout are left out.
    Without deep, nested code needs the right signer, but its files are not checked.
    anchors and at are as for pkgsig.verify_package_signature().
    """
    try:
        wanted = parse_requirement(requirement)
    except RequirementError as err:
        raise CodeSignatureError(f"The requirement is not valid: {err}") from err
    try:
        verifier = _Verifier(strict, deep, anchors, at)
        return verifier.verify(os.path.realpath(path), wanted)
    except CodeSignatureError:
        raise
    except Exception as err:
        # Fail closed on anything unexpected, since this reads untrusted files.
        raise CodeSignatureError(f"Cannot verify {path}: {err}") from err


def _read_file(path: str) -> bytes:
    """Read a small file that must not be a link."""
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode):
        raise CodeSignatureError(f"{path} is not a file")
    if info.st_size > _MAX_FILE_SIZE:
        raise CodeSignatureError(f"{path} is too large")
    with open(path, "rb") as f:
        return f.read()


_TWO_KEYS = re.compile(rb"(<key>[^<]*</key>\s*)<key>([^<]*)</key>")


def _inside_plist(data: bytes) -> bytes:
    """Return the contents of a property list's first element, as macOS finds it."""
    at = len(_BYTE_ORDER_MARK) if data.startswith(_BYTE_ORDER_MARK) else 0
    while True:
        while data[at : at + 1].isspace():
            at += 1
        for start, end in _PLIST_SKIPPED:
            if data.startswith(start, at):
                stop = data.index(end, at + len(start))
                if start == b"<!DOCTYPE" and b"[" in data[at:stop]:
                    raise ValueError("it declares entities")
                at = stop + len(end)
                break
        else:
            break
    if not data.startswith(b"<plist", at):
        raise ValueError("it has no plist element")
    inside = data[data.index(b">", at) + 1 : data.index(b"</plist>", at)].strip()
    if not inside.startswith(b"<"):
        raise ValueError("it has text in the wrong place")
    return inside


def _read_plist(data: bytes, what: str) -> dict[str, Any]:
    # The name of a custom icon's file ends in a return, which XML turns into a newline.
    data = data.replace(b"Icon\r<", b"Icon&#13;<")
    try:
        plist = plistlib.loads(data)
    except Exception as err:
        # macOS is not as strict about what comes before and after the contents.
        # It also takes a second key in a row as the value of the first.
        try:
            inside = _TWO_KEYS.sub(rb"\1<string>\2</string>", _inside_plist(data))
            clean = b"<plist>" + inside + b"</plist>"
            plist = plistlib.loads(clean, fmt=plistlib.FMT_XML)
        except Exception:
            raise CodeSignatureError(f"{what} is not a property list: {err}") from err
    if not isinstance(plist, dict):
        raise CodeSignatureError(f"{what} is not a dictionary")
    return plist


def _mapped(path: str) -> memoryview:
    """Map a file into memory. It is unmapped once nothing uses it any more."""
    if not stat.S_ISREG(os.lstat(path).st_mode):
        raise CodeSignatureError(f"{path} is not a file")
    with open(path, "rb") as f:
        if os.fstat(f.fileno()).st_size == 0:
            return memoryview(b"")
        return memoryview(mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ))


def _blob(data: bytes | memoryview, magic: int | None = None) -> bytes:
    """Return the blob at the start of data, checking its magic number and size."""
    if len(data) < 8:
        raise CodeSignatureError("A part of the signature is cut off")
    found, length = struct.unpack_from(">2I", data)
    if magic is not None and found != magic:
        raise CodeSignatureError("A part of the signature has the wrong type")
    if not 8 <= length <= len(data):
        raise CodeSignatureError("A part of the signature is cut off")
    return bytes(data[:length])


def _parts(data: bytes | memoryview, magic: int) -> dict[int, bytes]:
    """Split a blob that holds other blobs into them, by slot number."""
    whole = _blob(data, magic)
    if len(whole) < 12:
        raise CodeSignatureError("A part of the signature is cut off")
    count = struct.unpack_from(">I", whole, 8)[0]
    if count > _MAX_PARTS:
        # Each part is copied, and they could all be the same large one.
        raise CodeSignatureError("The signature has too many parts")
    if 12 + 8 * count > len(whole):
        raise CodeSignatureError("The signature's index is cut off")
    parts: dict[int, bytes] = {}
    for i in range(count):
        slot, offset = struct.unpack_from(">2I", whole, 12 + 8 * i)
        if slot in parts or offset < 12 + 8 * count:
            raise CodeSignatureError("The signature's index is not valid")
        parts[slot] = _blob(memoryview(whole)[offset:])
    return parts


def _parse_directory(blob: bytes) -> _Directory:
    _blob(blob, _DIRECTORY)
    if len(blob) < 44:
        raise CodeSignatureError("The code directory is cut off")
    version, _, hashes_at, identifier_at, special_count, count, limit = (
        struct.unpack_from(">7I", blob, 8)
    )
    hash_length, hash_type, platform, page_bits = struct.unpack_from(">4B", blob, 36)
    team_at = 0
    if version >= 0x20100 and struct.unpack_from(">I", blob, 44)[0]:
        raise CodeSignatureError("Scattered code directories are not supported")
    if version >= 0x20200:
        team_at = struct.unpack_from(">I", blob, 48)[0]
    if version >= 0x20300:
        limit = struct.unpack_from(">Q", blob, 56)[0] or limit
    if hash_type not in _HASHES or _HASHES[hash_type][1] != hash_length:
        raise CodeSignatureError(f"Unsupported code directory hash type {hash_type}")
    if page_bits and not 12 <= page_bits <= 16:
        raise CodeSignatureError("The code directory has an invalid page size")
    first = hashes_at - special_count * hash_length
    if first < 44 or hashes_at + count * hash_length > len(blob):
        raise CodeSignatureError("The code directory's hashes are out of place")
    hashes = [
        blob[at : at + hash_length]
        for at in range(first, hashes_at + count * hash_length, hash_length)
    ]
    # Special slots are stored before the pages, in reverse. Zeros mean not used.
    special = {
        special_count - i: value
        for i, value in enumerate(hashes[:special_count])
        if any(value)
    }
    name, _, rank = _HASHES[hash_type]
    return _Directory(
        blob,
        _text(blob, identifier_at),
        _text(blob, team_at) if team_at else "",
        platform,
        hash_type,
        name,
        hash_length,
        rank,
        1 << page_bits if page_bits else 0,
        limit,
        special,
        hashes[special_count:],
    )


def _text(blob: bytes, at: int) -> str:
    end = blob.find(b"\0", at)
    if at < 44 or end < 0:
        raise CodeSignatureError("The code directory has invalid text")
    try:
        return blob[at:end].decode()
    except UnicodeDecodeError as err:
        raise CodeSignatureError("The code directory has invalid text") from err


def _signed_cdhashes(signer: Any) -> tuple[set[bytes], bool]:
    """Return the hashes of code directories that the signer lists."""
    found: set[bytes] = set()
    present = False
    for attribute in signer["signed_attrs"]:
        name = attribute["type"].native
        if name == _CDHASHES_PLIST:
            for value in attribute["values"]:
                # Some signing tools leave out the header that plistlib looks for.
                plist = plistlib.loads(value.native, fmt=plistlib.FMT_XML)
                listed = plist.get("cdhashes", [])
                found.update(item for item in listed if isinstance(item, bytes))
                present = True
        elif name == _CDHASHES:
            for value in attribute["values"]:
                found.add(bytes(value.parse()[1].native)[:_CDHASH_LENGTH])
                present = True
    return found, present


def _compile_rules(rules: Mapping[str, Any], strict: bool) -> list[_Rule]:
    compiled = []
    for text, value in rules.items():
        options = value if isinstance(value, dict) else {}
        if isinstance(value, dict):
            weight = value.get("weight", 1)
        elif isinstance(value, bool):
            if not value:
                raise CodeSignatureError(f"Unsupported resource rule {text!r}")
            weight = 1
        else:
            weight = value
        if not isinstance(weight, (int, float)):
            raise CodeSignatureError(f"Unsupported resource rule {text!r}")
        omit = options.get("omit") is True
        if omit and strict and text not in _ALLOWED_OMISSIONS:
            raise CodeSignatureError(f"The signature leaves out files, by {text!r}")
        nested = options.get("nested") is True
        # In Python "$" also matches before a newline at the end of a name.
        pattern = re.sub(r"(?<!\\)\$$", r"\\Z", text)
        compiled.append(_Rule(re.compile(pattern, re.DOTALL), weight, omit, nested))
    return compiled


class _Verifier:
    def __init__(self, strict: bool, deep: bool, anchors, at: datetime | None):
        ders = apple_root_ders() if anchors is None else anchors
        self._anchors = [pkgsig._load_cert(der) for der in ders]
        if not self._anchors:
            raise CodeSignatureError("No trusted root certificates were given")
        if at is not None and at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        self._at = at
        self._strict = strict
        self._deep = deep
        # What verify() was first called with, which nested code may link into.
        self._top = ""

    def verify(self, path: str, requirement: tuple, depth: int = 0) -> list[str]:
        """Verify code at path. Return no names if it has no certificate."""
        if depth > _MAX_NESTING:
            raise CodeSignatureError(f"{path} is nested too deeply")
        # Whether to check the code and files, besides who signed them.
        whole = self._deep or depth == 0
        code = _open_code(path, self._strict)
        if depth == 0:
            self._top = code.path
        self._check_attributes(code.path)
        self._check_attributes(code.executable)
        chains = []
        resources: dict[str, Any] | None = None
        kinds: dict[str, _Directory] = {}
        for parts, content, info in _signatures(code, _mapped(code.executable)):
            chain, sealed, directories = self._verify_one(
                code, parts, content if whole else None, info, requirement, depth
            )
            chains.append([link.name for link in chain])
            kinds.update({d.seal_key: d for d in directories})
            if sealed is not None:
                resources = _read_plist(sealed, f"{path}'s resource seal")
        if any(names != chains[0] for names in chains[1:]):
            raise CodeSignatureError(f"{path} has architectures from several signers")
        if code.root is not None:
            if resources is None:
                raise CodeSignatureError(f"{path} does not seal its files")
            if self._strict:
                _check_layout(code)
                if os.path.basename(os.path.dirname(code.root)) == "Versions":
                    self._check_attributes(code.root)
                for version in _other_versions(code):
                    self.verify(version, requirement, depth + 1)
            if whole:
                self._verify_resources(code, resources, kinds, depth)
        return chains[0]

    def _verify_one(
        self,
        code: _Code,
        parts: dict[int, bytes],
        content: memoryview | None,
        info: bytes | None,
        requirement: tuple,
        depth: int,
    ) -> tuple[list[Any], bytes | None, list[_Directory]]:
        """Verify one architecture.

        Return the signer's chain, the resource seal and the code directories.
        """
        if 0 not in parts:
            raise CodeSignatureError(f"{code.path} has no code directory")
        directories = [_parse_directory(parts[0])]
        for slot in _ALTERNATES:
            if slot in parts:
                directories.append(_parse_directory(parts[slot]))
        if len({d.hash_name + str(d.hash_length) for d in directories}) != len(
            directories
        ):
            raise CodeSignatureError(f"{code.path} has two directories of one kind")
        best = max(directories, key=lambda d: d.rank)
        chain, trusted = self._verify_signer(
            code, parts.get(_CMS_SLOT, b""), directories
        )

        # Only the hashes that are checked below count, unless a signer lists more.
        hashes = {d.cdhash for d in (directories if chain else [best])}
        if any(d.identifier != best.identifier for d in directories):
            raise CodeSignatureError(f"{code.path} has several identifiers")
        identity = CodeIdentity(
            best.identifier,
            [link.cert for link in chain],
            frozenset(hashes),
            best.platform,
            code.info if code.root else _embedded_info(info),
            trusted=trusted,
        )
        is_met = evaluate(requirement, identity)
        # Without a certificate, only a hash says which code this is.
        if not chain and depth == 0:
            unnamed = replace(identity, cdhashes=frozenset())
            if not is_met or evaluate(requirement, unnamed):
                raise CodeSignatureError(
                    f"{code.path} is not signed with a certificate"
                )
        if not is_met:
            raise RequirementNotMet(
                f"{code.path} is validly signed, but does not meet the requirement"
            )
        # Anyone can make a certificate with the same names, but not the same hash.
        if not trusted and evaluate(requirement, replace(identity, hashes=False)):
            raise CodeSignatureError(
                f"{code.path}: Self-signed certificate {chain[0].name!r} is not named "
                "by its hash in the requirement"
            )
        # What holds nested code says which requirement that has to meet instead.
        if depth == 0:
            self._check_own_requirement(code, parts, identity)

        if content is not None:
            self._verify_pages(code, best, content)
        sealed = None
        if code.root is not None:
            seal_path = os.path.join(code.root, "_CodeSignature", "CodeResources")
            if os.path.lexists(seal_path):
                sealed = _read_file(seal_path)
        self._verify_special(code, best, parts, info, sealed)
        return chain, sealed, directories

    def _verify_signer(
        self, code: _Code, blob: bytes, directories: list[_Directory]
    ) -> tuple[list[Any], bool]:
        """Verify the certificate signature, and return its chain.

        The chain is empty for ad hoc code.
        It is not trusted if it is one certificate that signed itself.
        """
        if not blob:
            return [], True
        try:
            signer, certs, _ = pkgsig._load_signed_data(
                pkgsig._strip_padding(blob), "data", detached=True
            )
            # Old signatures can be without attributes. A code directory starts with a
            # number that a set of attributes never has, so it cannot stand for one.
            leaf = pkgsig._verify_signer(
                signer,
                certs,
                "data",
                directories[0].blob,
                "the code directory",
                needs_attributes=False,
            )
            when = self._at or pkgsig._signer_timestamp(signer, self._anchors)
            # Without a timestamp codesign accepts certificates that have expired.
            # App Store apps are like this. The leaf still has to be issued properly.
            when = when or leaf.cert.not_valid_before_utc
            trusted = not pkgsig._issued_by(leaf, leaf)
            if trusted:
                chain = pkgsig._chain(leaf, certs, self._anchors, when)
            else:
                chain = [leaf]
        except SignatureError as err:
            raise CodeSignatureError(f"{code.path}: {err}") from err
        self._check_leaf(code, leaf, directories)

        listed, present = _signed_cdhashes(signer)
        if present or len(directories) > 1:
            # A missing one could leave only a directory with weaker hashes.
            if listed != {d.cdhash for d in directories}:
                raise CodeSignatureError(
                    f"{code.path} does not have the code directories that were signed"
                )
        return chain, trusted

    @staticmethod
    def _check_leaf(code: _Code, leaf: Any, directories: list[_Directory]) -> None:
        extensions = leaf.cert.extensions
        try:
            usages = extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
        except x509.ExtensionNotFound:
            usages = []
        if ExtendedKeyUsageOID.CODE_SIGNING not in usages:
            raise CodeSignatureError(
                f"{code.path} is signed by {leaf.name!r}, which is not for code"
            )
        if any(e.oid == _DEVELOPER_ID for e in extensions):
            units = leaf.subject.get_attributes_for_oid(
                x509.NameOID.ORGANIZATIONAL_UNIT_NAME
            )
            teams = {d.team for d in directories if d.team}
            if teams - {unit.value for unit in units}:
                raise CodeSignatureError(
                    f"{code.path} names a team that did not sign it"
                )

    @staticmethod
    def _check_own_requirement(
        code: _Code, parts: dict[int, bytes], identity: CodeIdentity
    ) -> None:
        """Check the designated requirement, which code sets for itself."""
        if _REQUIREMENTS_SLOT not in parts:
            return
        own = _parts(parts[_REQUIREMENTS_SLOT], _REQUIREMENTS).get(_DESIGNATED)
        if own is None:
            return
        blob = _blob(own, _REQUIREMENT)
        if len(blob) < 12 or struct.unpack_from(">I", blob, 8)[0] != 1:
            raise CodeSignatureError(f"{code.path} has an unsupported requirement")
        if not evaluate(parse_compiled(blob[12:]), identity):
            raise CodeSignatureError(f"{code.path} does not meet its own requirement")

    @staticmethod
    def _verify_pages(code: _Code, best: _Directory, content: memoryview) -> None:
        if best.limit != len(content):
            raise CodeSignatureError(f"{code.executable} is not signed as a whole")
        size = best.page_size or len(content) or 1
        if len(best.pages) != (len(content) + size - 1) // size:
            raise CodeSignatureError(
                f"{code.executable} has the wrong number of hashes"
            )
        for i, wanted in enumerate(best.pages):
            if not best.matches(content[i * size : (i + 1) * size], wanted):
                raise CodeSignatureError(f"{code.executable} was changed")

    @staticmethod
    def _verify_special(
        code: _Code,
        best: _Directory,
        parts: dict[int, bytes],
        info: bytes | None,
        sealed: bytes | None,
    ) -> None:
        """Check everything that is signed besides the code itself."""
        present: dict[int, bytes] = {
            slot: blob for slot, blob in parts.items() if 0 < slot <= _LAST_HASHED_SLOT
        }
        for slot, value in ((_INFO, info), (_RESOURCES, sealed)):
            present.pop(slot, None)
            if value is not None:
                present[slot] = value
        for slot in sorted({*present, *best.special}):
            what = {_INFO: "Info.plist", _RESOURCES: "resource seal"}.get(
                slot, f"signature part {slot}"
            )
            if slot not in best.special:
                raise CodeSignatureError(f"{code.path} has a {what} that is not signed")
            if slot not in present:
                raise CodeSignatureError(f"{code.path} is missing its {what}")
            if not best.matches(present[slot], best.special[slot]):
                raise CodeSignatureError(f"{code.path}: its {what} was changed")

    def _verify_resources(
        self,
        code: _Code,
        resources: dict[str, Any],
        kinds: Mapping[str, _Directory],
        depth: int,
    ) -> None:
        """Check that the sealed files are all there, unchanged, and nothing else."""
        files, rules = resources.get("files2"), resources.get("rules2")
        if not isinstance(files, dict) or not isinstance(rules, dict):
            raise CodeSignatureError(f"{code.path} has an outdated resource seal")
        compiled = _compile_rules(rules, self._strict)
        left = {_plain(name): seal for name, seal in files.items()}
        if len(left) != len(files):
            raise CodeSignatureError(f"{code.path} seals two files with one name")
        root = code.root or ""
        executable = os.path.relpath(code.executable, root).replace(os.sep, "/")
        if code.executable == code.info_path:
            # codesign leaves out this name, so a file named info.plist is sealed.
            executable = f"{executable[: -len('Info.plist')]}Info.plist"
        pending = [""]
        while pending:
            directory = pending.pop()
            prefix = f"{directory}/" if directory else ""
            names = _names(
                os.path.join(root, directory),
                lambda name, prefix=prefix: _plain(prefix + name) in left,
            )
            for name in names:
                relative = prefix + name
                if relative in (*_META_DIRECTORIES, "CodeResources", executable):
                    continue
                path = os.path.join(root, relative)
                mode = os.lstat(path).st_mode
                rule = _best_rule(compiled, relative)
                if stat.S_ISDIR(mode):
                    # Directories in these places are bundles if their name has a dot.
                    if not (rule and rule.nested and "." in name):
                        pending.append(relative)
                        continue
                elif rule is None:
                    raise CodeSignatureError(f"{path} is not covered by the signature")
                if rule and rule.omit:
                    continue
                key = _plain(relative)
                if key not in left:
                    raise CodeSignatureError(f"{path} was added")
                self._verify_item(code, path, mode, left.pop(key), kinds, depth)
        for relative, seal in left.items():
            if not (isinstance(seal, dict) and seal.get("optional") is True):
                raise CodeSignatureError(f"{os.path.join(root, relative)} is missing")

    def _verify_item(
        self,
        code: _Code,
        path: str,
        mode: int,
        seal: Any,
        kinds: Mapping[str, _Directory],
        depth: int,
    ) -> None:
        if isinstance(seal, bytes):
            seal = {"hash": seal}
        if not isinstance(seal, dict):
            raise CodeSignatureError(f"{path} has an unsupported seal")
        if "symlink" in seal:
            if not stat.S_ISLNK(mode) or os.readlink(path) != seal["symlink"]:
                raise CodeSignatureError(f"{path} was changed")
            if self._strict:
                _check_link(self._top, path)
        elif "requirement" in seal:
            if stat.S_ISLNK(mode):
                raise CodeSignatureError(f"{path} was replaced by a link")
            self.verify(path, parse_requirement(seal["requirement"]), depth + 1)
        else:
            if not stat.S_ISREG(mode):
                raise CodeSignatureError(f"{path} was changed")
            # A seal needs a hash of each kind that the code directories have.
            # One without a kind in its name can be of any.
            digests = {kind: hashlib.new(d.hash_name) for kind, d in kinds.items()}
            with open(path, "rb") as f:
                while chunk := f.read(_CHUNK):
                    for digest in digests.values():
                        digest.update(chunk)
            for kind, digest in digests.items():
                wanted = seal.get(kind, seal.get("hash"))
                if digest.digest()[: kinds[kind].hash_length] != wanted:
                    raise CodeSignatureError(f"{path} was changed")
            self._check_attributes(path)

    def _check_attributes(self, path: str) -> None:
        """Refuse what codesign --strict does not allow besides a file's contents."""
        double = _read_double(path) if self._strict else None
        if double and (double.finder_info or double.resource_fork):
            raise CodeSignatureError(
                f"{path} has a resource fork or Finder information, "
                "which are not allowed"
            )


def _plain(path: str) -> str:
    """Return a path as macOS compares it, however its accents are stored."""
    return unicodedata.normalize("NFC", path)


def _read_double(path: str) -> AppleDouble | None:
    """Return the attributes of a file on a Mac, from the "._" file next to it."""
    folder, name = os.path.split(os.path.normpath(path))
    beside = os.path.join(folder, f"._{name}")
    if not os.path.lexists(beside) or not stat.S_ISREG(os.lstat(beside).st_mode):
        return None
    try:
        return read_appledouble(_read_file(beside))
    except AppleDoubleError:
        return None


def _names(folder: str, is_sealed: Callable[[str], bool] | None = None) -> list[str]:
    """Return what is in a folder, without files that only hold attributes.

    On a Mac those are not files, and codesign ignores attributes it does not use.
    """
    names = set(os.listdir(folder))
    return sorted(
        name
        for name in names
        if not (name.startswith("._") and name[2:] in names)
        or (is_sealed is not None and is_sealed(name))
        or _read_double(os.path.join(folder, name[2:])) is None
    )


def _best_rule(rules: list[_Rule], path: str) -> _Rule | None:
    best = None
    for rule in rules:
        if rule.pattern.search(path) and (best is None or rule.weight > best.weight):
            best = rule
    return best


def _check_link(top: str, path: str) -> None:
    """Check that a link stays inside the outermost bundle, or leads to the system."""
    target = os.readlink(path)
    if target.startswith("/"):
        if os.path.normpath(target).startswith(_SYSTEM_LINKS):
            return
        raise CodeSignatureError(f"{path} leads outside the bundle")
    base = os.path.realpath(top)
    folder = os.path.realpath(os.path.dirname(path))
    # A link can have another case than the file, which works on most Macs' disks.
    target = match_path_case(os.path.join(folder, target), folder)
    where = os.path.realpath(target)
    if where != base and not where.startswith(base + os.sep):
        raise CodeSignatureError(f"{path} leads outside the bundle")
    if not os.path.exists(where):
        raise CodeSignatureError(f"{path} leads to nothing")


def _is_data(path: str) -> bool:
    """Whether this is a file that cannot be run."""
    mode = os.lstat(path).st_mode
    return stat.S_ISREG(mode) and (os.name == "nt" or not mode & 0o111)


def _check_layout(code: _Code) -> None:
    """Check that nothing lies outside the part of the bundle that is sealed."""
    top, root = code.path, code.root or ""
    for name in _names(os.path.join(root, "_CodeSignature")):
        if name not in ("CodeResources", *_SIGNATURE_FILES.values()):
            raise CodeSignatureError(f"{root}/_CodeSignature/{name} was added")
    if root == top:
        return
    versions = os.path.join(top, "Versions")
    versioned = os.path.dirname(root) == versions
    for name in _names(top):
        path = os.path.join(top, name)
        if name == ("Versions" if versioned else "Contents"):
            continue
        if name in (".DS_Store", *["module.map"] * versioned) and _is_data(path):
            continue
        if name == "Icon\r" and not versioned and _is_data(path):
            # codesign allows the file, but not the Finder information that most icons
            # have on the app's folder. Few ways to unpack an app keep that.
            if lacks_finder_info(top):
                continue
            raise CodeSignatureError(
                f"{top} has a custom icon, and may have Finder information "
                "that was lost when it was unpacked"
            )
        # A framework's root has links to what has the same name in this version.
        if not (
            versioned
            and os.path.islink(path)
            and os.path.normpath(os.readlink(path))
            in (f"Versions/Current/{name}", f"Versions/{os.path.basename(root)}/{name}")
        ):
            raise CodeSignatureError(f"{path} is not covered by the signature")


def _other_versions(code: _Code) -> list[str]:
    """Return the versions of a framework besides the current one."""
    versions = os.path.join(code.path, "Versions")
    if os.path.dirname(code.root or "") != versions:
        return []
    found = []
    for name in _names(versions):
        path = os.path.join(versions, name)
        if name == "Current" or path == code.root:
            continue
        if name == ".DS_Store" and _is_data(path):
            continue
        found.append(path)
    return found


def _embedded_info(info: bytes | None) -> dict[str, Any]:
    return {} if info is None else _read_plist(info, "The embedded Info.plist")


def _bundle_around(path: str) -> _Code | None:
    """Return the bundle that this file is the main file of."""
    folder = os.path.dirname(path)
    contents = os.path.dirname(folder)
    if [os.path.basename(p) for p in (contents, folder)] != ["Contents", "MacOS"]:
        return None
    try:
        code = _open_code(os.path.dirname(contents))
    except CodeSignatureError:
        return None
    return code if code.executable == path else None


def _is_script(path: str) -> bool:
    """Whether a path is a file that is not a program."""
    if not os.path.lexists(path) or not stat.S_ISREG(os.lstat(path).st_mode):
        return False
    with open(path, "rb") as f:
        return not is_macho(f.read(8))


def _open_code(path: str, strict: bool = True) -> _Code:
    """Work out what kind of code this is, as CoreFoundation does for bundles."""
    if os.path.islink(path) or not os.path.isdir(path):
        return _bundle_around(path) or _Code(path, path)
    current = os.path.join(path, "Versions", "Current")
    if os.path.lexists(os.path.join(path, "Contents")) and os.path.lexists(current):
        raise CodeSignatureError(f"{path} could be an app or a framework")
    plists = ["Info.plist"]
    folder = ""
    if os.path.isdir(os.path.join(path, "Contents")):
        root = os.path.join(path, "Contents")
        folder = "MacOS"
    elif os.path.isdir(current):
        root = os.path.realpath(current)
        inside = os.path.dirname(root) == os.path.join(path, "Versions")
        # Only codesign --strict minds if this is a copy of the version, not a link.
        if not inside or (strict and not os.path.islink(current)):
            raise CodeSignatureError(f"{path} has a current version somewhere else")
        plists = ["Resources/Info.plist", "Info.plist"]
    else:
        root = path
        plists = ["Info.plist", "Resources/Info.plist"]
    # A directory that leads elsewhere could be swapped for another one.
    if os.path.realpath(root) != root:
        raise CodeSignatureError(f"{root} is a link")
    default = os.path.splitext(os.path.basename(path))[0]
    is_framework = root != path and not folder
    for name in plists:
        info_path = match_path_case(os.path.join(root, name), root)
        if os.path.lexists(info_path):
            break
    else:
        # A program named after the bundle is enough, but not for a framework.
        # The plugins of SketchUp 2019 are like this.
        executable = os.path.join(root, folder, default)
        if default and not is_framework and os.path.lexists(executable):
            if os.path.realpath(executable) != executable:
                raise CodeSignatureError(f"{executable} is a link")
            return _Code(path, executable, None, root)
        raise CodeSignatureError(f"{path} has no Info.plist, so it is not a bundle")
    if os.path.realpath(info_path) != info_path:
        raise CodeSignatureError(f"{info_path} is a link")
    info = _read_plist(_read_file(info_path), info_path)
    name = info.get("CFBundleExecutable")
    if name == "":
        name = None
    if isinstance(name, str) and name.startswith("MacOS/") and folder:
        # macOS also looks for it from the folder above, but not first.
        if not os.path.lexists(os.path.join(root, folder, name)):
            if os.path.lexists(os.path.join(root, name)):
                name = name[len("MacOS/") :]
    chosen = default if name is None else name
    is_valid = isinstance(chosen, str) and chosen not in ("", ".", "..")
    if is_valid and "/" in chosen:
        # A framework whose code is not where it says counts as one without code.
        # The copy of R in JASP is like this.
        missing = not os.path.lexists(os.path.join(root, chosen))
        is_valid = is_framework and missing and ".." not in chosen.split("/")
    if not is_valid:
        raise CodeSignatureError(f"{info_path} has an invalid CFBundleExecutable")
    executable = os.path.join(root, folder, chosen)
    beside = os.path.join(root, chosen)
    if not os.path.lexists(executable) and _is_script(beside):
        # This is where macOS looks next. codesign refuses programs in that place.
        executable = beside
    if not os.path.lexists(executable) or (is_framework and name is None):
        # A bundle without code signs its Info.plist in place of an executable.
        # A framework that does not name its code counts as one, and seals the code.
        executable = info_path
    elif os.path.realpath(executable) != executable:
        raise CodeSignatureError(f"{executable} is a link")
    return _Code(path, executable, info_path, root, info)


def _signatures(
    code: _Code, data: memoryview
) -> Iterator[tuple[dict[int, bytes], memoryview, bytes | None]]:
    """Return each signature's parts, the code it covers and its Info.plist."""
    info = None if code.info_path is None else _read_file(code.info_path)
    if is_macho(bytes(data[:8])) and not is_unlinked(data):
        try:
            slices: list[Slice] = read_slices(data)
        except MachOError as err:
            raise CodeSignatureError(f"{code.executable}: {err}") from err
        for one in slices:
            # codesign ignores this copy in a bundle, even one without a file.
            embedded = one.info_plist if code.root is None else info
            parts = _parts(one.signature, _SUPERBLOB)
            # These have a header around them that is not part of what is signed.
            for slot in (_APPLICATION, _CMS_SLOT):
                if slot in parts:
                    parts[slot] = _blob(parts[slot], _CMS)[8:]
            yield parts, one.data, embedded
        return
    if code.root is None:
        double = _read_double(code.path) or AppleDouble()
        parts = {
            slot: double.attributes[SIGNATURE_PREFIX + name]
            for slot, name in _SIGNATURE_FILES.items()
            if SIGNATURE_PREFIX + name in double.attributes
        }
        if not parts:
            raise CodeSignatureError(f"{code.path} has no signature that can be read")
        yield parts, data, None
        return
    folder = os.path.join(code.root, "_CodeSignature")
    parts = {
        slot: _read_file(os.path.join(folder, name))
        for slot, name in _SIGNATURE_FILES.items()
        if os.path.lexists(os.path.join(folder, name))
    }
    if not parts:
        raise CodeSignatureError(f"{code.path} is not signed")
    yield parts, data, info
