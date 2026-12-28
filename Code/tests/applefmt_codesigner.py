#!/usr/local/autopkg/python
"""Make small signed Mach-O files and bundles, laid out the way codesign does it.

Nothing here is a test. It requires cryptography and asn1crypto.
"""

import hashlib
import os
import plistlib
import re
import struct

from asn1crypto import cms as asn1_cms
from asn1crypto import core as asn1_core
from asn1crypto import x509 as asn1_x509
from autopkglib import match_path_case
from autopkglib.applefmt.appledouble import write_appledouble
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.x509.oid import ExtendedKeyUsageOID
from tests.applefmt_testca import _timestamp_token, make_chain

PAGE = 4096
TEAM = "ABCDE12345"
CODE_SIGNING = x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CODE_SIGNING])
DEVELOPER_ID = x509.UnrecognizedExtension(
    x509.ObjectIdentifier("1.2.840.113635.100.6.1.13"), b"\5\0"
)
RULES = {
    "^.*": True,
    r"^.*\.lproj/locversion.plist$": {"omit": True, "weight": 1100.0},
    r"^(.*/)?\.DS_Store$": {"omit": True, "weight": 2000.0},
    r"^Info\.plist$": {"omit": True, "weight": 20.0},
    r"^PkgInfo$": {"omit": True, "weight": 20.0},
    r"^[^/]+$": {"nested": True, "weight": 10.0},
    r"^(Frameworks|PlugIns|Helpers|MacOS)/": {"nested": True, "weight": 10.0},
}
_HASHES = {1: "sha1", 2: "sha256", 3: "sha256", 4: "sha384"}
_LENGTHS = {1: 20, 2: 32, 3: 20, 4: 48}


SIGNATURE_FILES = {
    0: "CodeDirectory",
    2: "CodeRequirements",
    0x1000: "CodeRequirements-1",
    0x10000: "CodeSignature",
}


_CMS_OPTIONS = ("header", "bare", "stamp")


def make_signer(**kwargs):
    """Make a chain whose leaf may sign code, like a Developer ID certificate."""
    kwargs.setdefault("leaf_unit", TEAM)
    kwargs.setdefault("leaf_extensions", (CODE_SIGNING, DEVELOPER_ID))
    return make_chain(**kwargs)


def blob(magic, content):
    return struct.pack(">2I", magic, 8 + len(content)) + content


def index(magic, parts):
    """Make a blob that holds other blobs, given as (slot, blob) pairs."""
    at = 12 + 8 * len(parts)
    entries = b""
    for slot, part in parts:
        entries += struct.pack(">2I", slot, at)
        at += len(part)
    body = b"".join(part for _, part in parts)
    return blob(magic, struct.pack(">I", len(parts)) + entries + body)


def identifier_requirement(identifier):
    """Return the requirements blob with a designated requirement."""
    text = identifier.encode()
    packed = struct.pack(">I", len(text)) + text + b"\0" * (-len(text) % 4)
    requirement = blob(0xFADE0C00, struct.pack(">2I", 1, 2) + packed)
    return index(0xFADE0C01, [(3, requirement)])


def directory(content, identifier, special, kind=2, team=TEAM, limit=None, missing=0):
    """Make a code directory. special has the content of the special slots.

    missing is how many hashes to leave out at the end.
    """

    def digest(data):
        return hashlib.new(_HASHES[kind], data).digest()[: _LENGTHS[kind]]

    names = identifier.encode() + b"\0"
    header = 52
    team_at = header + len(names) if team else 0
    names += team.encode() + b"\0" if team else b""
    count = max(special, default=0)
    hashed = b"".join(
        digest(special[slot]) if slot in special else b"\0" * _LENGTHS[kind]
        for slot in range(count, 0, -1)
    )
    pages = [content[i : i + PAGE] for i in range(0, len(content), PAGE)]
    pages = pages[: len(pages) - missing]
    hashed += b"".join(digest(page) for page in pages)
    fields = struct.pack(
        ">7I4B4I",
        0x20200,
        0,
        header + len(names) + count * _LENGTHS[kind],
        header,
        count,
        len(pages),
        len(content) if limit is None else limit,
        _LENGTHS[kind],
        kind,
        0,
        12,
        0,
        0,
        team_at,
        0,
    )[: header - 8]
    return blob(0xFADE0C02, fields + names + hashed)


def cms(chain, directories, listed=None, header=True, bare=False, stamp=None):
    """Sign the first code directory, and list the hashes of all of them.

    Without header, that list is a property list with no XML declaration.
    A bare signature is of the code directory itself, and has no such list.
    stamp has the signer and time of a timestamp, and whether it is damaged.
    """
    listed = directories if listed is None else listed
    kinds = {1: "sha1", 2: "sha256", 3: "sha256", 4: "sha384"}
    hashed = [hashlib.new(kinds[d[37]], d).digest()[:20] for d in listed]
    plist = plistlib.dumps({"cdhashes": hashed})
    if not header:
        plist = b"\n" + plist[plist.index(b"<!DOCTYPE") :]
    attributes = asn1_cms.CMSAttributes(
        [
            {"type": "content_type", "values": ["data"]},
            {
                "type": "message_digest",
                "values": [hashlib.sha256(directories[0]).digest()],
            },
            {
                "type": "1.2.840.113635.100.9.1",
                "values": [asn1_core.OctetString(plist)],
            },
        ]
    )
    ders = [c.public_bytes(serialization.Encoding.DER) for c in chain.certs]
    certificates = [asn1_x509.Certificate.load(der) for der in ders]
    leaf = certificates[0]
    signer = {
        "version": "v1",
        "sid": asn1_cms.SignerIdentifier(
            name="issuer_and_serial_number",
            value={"issuer": leaf.issuer, "serial_number": leaf.serial_number},
        ),
        "digest_algorithm": {"algorithm": "sha256"},
        "signed_attrs": attributes,
        "signature_algorithm": {"algorithm": "rsassa_pkcs1v15"},
        "signature": chain.leaf_key.sign(
            directories[0] if bare else attributes.dump(),
            padding.PKCS1v15(),
            hashes.SHA256(),
        ),
    }
    if bare:
        del signer["signed_attrs"]
    if stamp:
        tsa, time, damaged = stamp
        token = _timestamp_token(tsa, time, signer["signature"], damaged)
        signer["unsigned_attrs"] = asn1_cms.CMSAttributes(
            [{"type": "signature_time_stamp_token", "values": [token]}]
        )
    signed = {
        "version": "v1",
        "digest_algorithms": [{"algorithm": "sha256"}],
        "encap_content_info": {"content_type": "data"},
        "certificates": certificates,
        "signer_infos": [signer],
    }
    return asn1_cms.ContentInfo(
        {"content_type": "signed_data", "content": asn1_cms.SignedData(signed)}
    ).dump()


def sign_file(path, content, identifier, chain, **options):
    """Sign a file that is not a program, with attributes next to it as in a zip."""
    write(path, content)
    parts = signature(content, identifier, chain, **options)
    attributes = {
        f"com.apple.cs.{SIGNATURE_FILES[slot]}": parts[slot] for slot in parts
    }
    folder, name = os.path.split(path)
    write(os.path.join(folder, f"._{name}"), write_appledouble(attributes))
    return hashlib.sha256(parts[0]).digest()[:20]


def signature(content, identifier, chain, info=None, seal=None, kinds=(2,), **options):
    """Return the parts of a signature by slot number, with the CMS part bare.

    Without a chain the signature is ad hoc.
    listed limits which code directories the signer lists.
    """
    listed = options.pop("listed", None)
    how = {name: options.pop(name) for name in _CMS_OPTIONS if name in options}
    requirements = identifier_requirement(options.pop("own", identifier))
    application = options.pop("application", None)
    special = {1: info, 2: requirements, 3: seal, 4: application}
    special = {slot: data for slot, data in special.items() if data is not None}
    made = [directory(content, identifier, special, kind, **options) for kind in kinds]
    parts = {0: made[0], 2: requirements}
    if application is not None:
        parts[4] = blob(0xFADE0B01, application)
    parts.update({0x1000 + i: extra for i, extra in enumerate(made[1:])})
    if chain is not None:
        chosen = None if listed is None else [made[i] for i in listed]
        parts[0x10000] = cms(chain, made, chosen, **how)
    return parts


def embedded(parts):
    """Pack the parts of a signature the way they are stored in a Mach-O file."""
    wrapped = [
        (slot, blob(0xFADE0B01, part) if slot == 0x10000 else part)
        for slot, part in parts.items()
    ]
    return index(0xFADE0CC0, wrapped)


def macho(sign, body=b"code", info=None, room=16384):
    """Make a 64-bit Mach-O file. sign gets its content and returns the signature."""
    plist = info or b""
    segment = struct.pack(
        "<2I16s4Q4I", 0x19, 152, b"__TEXT", 0, 0, 0, 0, 0, 0, 1, 0
    ) + struct.pack(
        "<16s16s2Q8I",
        b"__info_plist" if info else b"__text",
        b"__TEXT",
        0,
        len(plist),
        PAGE,
        *[0] * 7,
    )
    content = body.ljust(PAGE * 2, b"\1") + b"end"
    size = PAGE + len(plist) + len(content)
    command = struct.pack("<4I", 0x1D, 16, size, room)
    header = struct.pack("<8I", 0xFEEDFACF, 0x100000C, 0, 2, 2, 168, 0, 0)
    start = (header + segment + command).ljust(PAGE, b"\0")
    signed = start + plist + content
    made = sign(signed)
    if len(made) > room:
        raise ValueError("The signature does not fit")
    return signed + made.ljust(room, b"\0")


def fat(*slices):
    """Put Mach-O files for several architectures into one."""
    at, header, body = 0x4000, b"", b""
    for i, one in enumerate(slices):
        header += struct.pack(">5I", 0x1000007, i, at, len(one), 14)
        padded = one if i == len(slices) - 1 else one + b"\0" * (-len(one) % 0x4000)
        body += padded
        at += len(padded)
    return (struct.pack(">2I", 0xCAFEBABE, len(slices)) + header).ljust(
        0x4000, b"\0"
    ) + body


def write(path, content=b""):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(content)


def read(path):
    with open(path, "rb") as f:
        return f.read()


def sign_tool(
    path, identifier, chain, info=None, architectures=1, embed=True, **options
):
    """Write a signed command line tool, and return its first cdhash."""
    found = []

    def sign(content):
        parts = signature(content, identifier, chain, info, **options)
        found.append(parts[0])
        return embedded(parts)

    slices = [
        macho(sign, b"code %d" % i, info if embed else None)
        for i in range(architectures)
    ]
    write(path, slices[0] if architectures == 1 else fat(*slices))
    return hashlib.sha256(found[0]).digest()[:20]


def seal(root, executable, nested, rules, change=None):
    """Return the resource seal of the files in root.

    nested maps paths of nested code to requirements.
    change maps paths to what the seal says about them instead.
    """
    files = {}
    omitted = [
        text for text, rule in rules.items() if rule is not True and "omit" in rule
    ]
    for directory_, names, others in os.walk(root):
        for name in sorted(names + others):
            path = os.path.join(directory_, name)
            relative = os.path.relpath(path, root).replace(os.sep, "/")
            inside = any(relative.startswith(f"{one}/") for one in nested)
            if relative in nested:
                files[relative] = {"cdhash": b"", "requirement": nested[relative]}
            elif inside or relative == executable.replace("info.plist", "Info.plist"):
                continue
            elif relative.startswith("_CodeSignature/"):
                continue
            elif any(re.search(text, relative) for text in omitted):
                continue
            elif os.path.islink(path):
                files[relative] = {"symlink": os.readlink(path)}
            elif os.path.isfile(path):
                data = read(path)
                files[relative] = {
                    "hash": hashlib.sha1(data).digest(),
                    "hash2": hashlib.sha256(data).digest(),
                    "hash3": hashlib.sha256(data).digest()[:20],
                    "hash4": hashlib.sha384(data).digest(),
                }
    files.update(change or {})
    sealed = plistlib.dumps({"files": {}, "files2": files, "rules2": rules})
    # codesign writes a return as it is, and plistlib does not.
    return sealed.replace(b"Icon\n<", b"Icon\r<")


def sign_bundle(
    root,
    identifier,
    chain,
    name=None,
    nested=None,
    rules=None,
    change=None,
    **options,
):
    """Sign the bundle whose files are in root, such as "Foo.app/Contents".

    name is the executable, relative to root.
    Without it the bundle has no code, and its signature is kept in files.
    A bundle with code can do without an Info.plist.
    """
    plists = [
        match_path_case(os.path.join(root, *p), root)
        for p in (("Info.plist",), ("Resources", "Info.plist"))
    ]
    plist = next((p for p in plists if os.path.exists(p)), "")
    info = read(plist) if plist or not name else None
    folder = os.path.join(root, "_CodeSignature")
    main = name or os.path.relpath(plist, root).replace(os.sep, "/")
    rules = RULES if rules is None else rules
    sealed = seal(root, main, nested or {}, rules, change)
    write(os.path.join(folder, "CodeResources"), sealed)
    if name:
        path = os.path.join(root, *name.split("/"))
        return sign_tool(
            path, identifier, chain, info, seal=sealed, embed=False, **options
        )
    _write_parts(folder, signature(info, identifier, chain, info, sealed, **options))
    return hashlib.sha256(read(os.path.join(folder, "CodeDirectory"))).digest()[:20]


def sign_library(root, identifier, chain, name, content):
    """Sign a bundle whose code is not a Mach-O file, given as content."""
    write(os.path.join(root, name), content)
    plists = [os.path.join(root, *p, "Info.plist") for p in (("Resources",), ())]
    info = read(next(path for path in plists if os.path.exists(path)))
    sealed = seal(root, name, {}, RULES)
    folder = os.path.join(root, "_CodeSignature")
    write(os.path.join(folder, "CodeResources"), sealed)
    _write_parts(folder, signature(content, identifier, chain, info, sealed))


def _write_parts(folder, parts):
    """Keep the parts of a signature in files."""
    for slot, part in parts.items():
        write(os.path.join(folder, SIGNATURE_FILES[slot]), part)
