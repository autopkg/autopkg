#!/usr/local/autopkg/python
"""A throwaway certificate authority for signing test flat packages.

make_chain() builds a leaf, intermediates and a self-signed root, and sign_package() re-writes a package with RSA and CMS signatures made by that chain, the way productsign lays them out. Nothing here is a test; it requires cryptography and asn1crypto.
"""

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from asn1crypto import cms as asn1_cms
from asn1crypto import core as asn1_core
from asn1crypto import tsp as asn1_tsp
from asn1crypto import x509 as asn1_x509
from autopkglib.applefmt.xar import SignatureSlot, XarError, XarReader, XarWriter
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import Prehashed
from cryptography.hazmat.primitives.serialization import pkcs7
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

DEFAULT_NAMES = ("Test Leaf", "Test Intermediate CA", "Test Root CA")
_CMS_ATTEMPTS = 64


@dataclass
class TestChain:
    """Certificates and private keys of a test chain, leaf first, root last."""

    __test__ = False

    certs: list = field(default_factory=list)
    keys: list = field(default_factory=list)

    @property
    def ders(self) -> list[bytes]:
        return [c.public_bytes(serialization.Encoding.DER) for c in self.certs]

    @property
    def root_der(self) -> bytes:
        return self.ders[-1]

    @property
    def leaf_key(self):
        return self.keys[0]


def _new_key(key_type):
    if key_type == "rsa":
        return rsa.generate_private_key(public_exponent=65537, key_size=2048)
    if key_type == "ec":
        return ec.generate_private_key(ec.SECP256R1())
    raise ValueError(f"Unknown key type: {key_type}")


def _name(common_name, unit=None):
    attributes = [
        x509.NameAttribute(NameOID.COMMON_NAME, common_name),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "AutoPkg Test"),
    ]
    if unit:
        attributes.append(x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, unit))
    return x509.Name(attributes)


def make_chain(
    names=DEFAULT_NAMES,
    *,
    not_after=None,
    intermediate_is_ca=True,
    key_type="rsa",
    ca_not_after_days=3650,
    not_before=None,
    leaf_unit=None,
    leaf_extensions=(),
):
    """Build a chain from leaf to self-signed root, one certificate per name.

    not_after is the leaf's expiry (default a year from now); the CAs expire ca_not_after_days from now. not_before applies to every certificate (default a day ago). A single name makes one self-signed CA certificate. leaf_unit is the leaf's organizational unit, and leaf_extensions are added to it.
    """
    names = list(names)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    not_before = not_before or now - timedelta(days=1)
    keys = [_new_key(key_type) for _ in names]
    certs = [None] * len(names)
    # Sign from the root down, so each issuer exists before its subject.
    for i in reversed(range(len(names))):
        is_root = i == len(names) - 1
        is_leaf = i == 0 and not is_root
        issuer = i if is_root else i + 1
        if is_leaf:
            ca = False
            expires = not_after or now + timedelta(days=365)
        else:
            ca = is_root or intermediate_is_ca
            expires = now + timedelta(days=ca_not_after_days)
        builder = (
            x509.CertificateBuilder()
            .subject_name(_name(names[i], leaf_unit if is_leaf else None))
            .issuer_name(_name(names[issuer]))
            .public_key(keys[i].public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(not_before)
            .not_valid_after(expires)
            .add_extension(
                x509.BasicConstraints(ca=ca, path_length=None), critical=True
            )
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(keys[i].public_key()),
                critical=False,
            )
        )
        if not is_root:
            builder = builder.add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(
                    keys[issuer].public_key()
                ),
                critical=False,
            )
        for extension in leaf_extensions if i == 0 else ():
            builder = builder.add_extension(extension, critical=False)
        certs[i] = builder.sign(keys[issuer], hashes.SHA256())
    return TestChain(certs=certs, keys=keys)


def make_tsa(
    issuer,
    name="Test TSA",
    *,
    timestamping_eku=True,
    not_before=None,
    not_after=None,
):
    """Issue an RFC 3161 timestamping certificate from issuer's root.

    Returns a TestChain of the TSA certificate and that root. timestamping_eku=False leaves out the id-kp-timeStamping extended key usage.
    """
    now = datetime.now(timezone.utc).replace(microsecond=0)
    root, root_key = issuer.certs[-1], issuer.keys[-1]
    key = _new_key("rsa")
    builder = (
        x509.CertificateBuilder()
        .subject_name(_name(name))
        .issuer_name(root.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_before or now - timedelta(days=1))
        .not_valid_after(not_after or now + timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(root_key.public_key()),
            critical=False,
        )
    )
    if timestamping_eku:
        builder = builder.add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.TIME_STAMPING]), critical=True
        )
    cert = builder.sign(root_key, hashes.SHA256())
    return TestChain(certs=[cert, root], keys=[key, root_key])


def _timestamp_token(tsa, gen_time, imprinted, tamper):
    """Make an RFC 3161 timestamp token over imprinted, signed by tsa.

    tamper makes the signed messageDigest cover other bytes than the TSTInfo.
    """
    tst = asn1_tsp.TSTInfo(
        {
            "version": "v1",
            "policy": "1.2.3.4",
            "message_imprint": {
                "hash_algorithm": {"algorithm": "sha256"},
                "hashed_message": hashlib.sha256(imprinted).digest(),
            },
            "serial_number": 1,
            "gen_time": gen_time,
        }
    )
    tst_der = tst.dump()
    digest = hashlib.sha256(b"tampered" if tamper else tst_der).digest()
    attrs = asn1_cms.CMSAttributes(
        [
            {"type": "content_type", "values": ["tst_info"]},
            {"type": "message_digest", "values": [digest]},
        ]
    )
    signature = tsa.leaf_key.sign(attrs.dump(), padding.PKCS1v15(), hashes.SHA256())
    leaf = asn1_x509.Certificate.load(_der(tsa.certs[0]))
    signer = asn1_cms.SignerInfo(
        {
            "version": "v1",
            "sid": asn1_cms.SignerIdentifier(
                name="issuer_and_serial_number",
                value={"issuer": leaf.issuer, "serial_number": leaf.serial_number},
            ),
            "digest_algorithm": {"algorithm": "sha256"},
            "signed_attrs": attrs,
            "signature_algorithm": {"algorithm": "rsassa_pkcs1v15"},
            "signature": signature,
        }
    )
    signed = asn1_cms.SignedData(
        {
            "version": "v3",
            "digest_algorithms": [{"algorithm": "sha256"}],
            "encap_content_info": {
                "content_type": "tst_info",
                "content": asn1_core.ParsableOctetString(tst_der),
            },
            "certificates": [asn1_x509.Certificate.load(_der(c)) for c in tsa.certs],
            "signer_infos": [signer],
        }
    )
    return asn1_cms.ContentInfo({"content_type": "signed_data", "content": signed})


class _ExplicitKeyIdSid(asn1_core.Choice):
    """A SignerIdentifier with an explicit [0] key identifier, as Apple writes it."""

    _alternatives = [
        ("issuer_and_serial_number", asn1_cms.IssuerAndSerialNumber),
        ("subject_key_identifier", asn1_core.OctetString, {"explicit": 0}),
    ]


class _ExplicitKeyIdSignerInfo(asn1_cms.SignerInfo):
    _fields = [
        ("sid", _ExplicitKeyIdSid) if f[0] == "sid" else f
        for f in asn1_cms.SignerInfo._fields
    ]


def _rebuild_signer(blob, spec=asn1_cms.SignerInfo, **changes):
    """Rebuild a CMS blob with some SignerInfo fields replaced.

    The sid and unsigned attributes are not signed, so the signature stays valid. Parsed children are reused, so the signed attributes keep their exact bytes.
    """
    info = asn1_cms.ContentInfo.load(blob)
    signed = info["content"]
    old = signed["signer_infos"][0]
    fields = {
        name: old[name]
        for name in (
            "version",
            "sid",
            "digest_algorithm",
            "signed_attrs",
            "signature_algorithm",
            "signature",
        )
    }
    if not isinstance(old["unsigned_attrs"], asn1_core.Void):
        fields["unsigned_attrs"] = old["unsigned_attrs"]
    fields.update(changes)
    new = spec({name: value for name, value in fields.items() if value is not None})
    outer = {
        name: signed[name]
        for name in (
            "version",
            "digest_algorithms",
            "encap_content_info",
            "certificates",
        )
    }
    outer["signer_infos"] = asn1_cms.SignerInfos([new])
    return asn1_cms.ContentInfo(
        {"content_type": "signed_data", "content": asn1_cms.SignedData(outer)}
    ).dump()


def _raw_signature(key, content):
    if isinstance(key, rsa.RSAPrivateKey):
        return key.sign(content, padding.PKCS1v15(), hashes.SHA256())
    return key.sign(content, ec.ECDSA(hashes.SHA256()))


def _signer_signature(blob):
    return asn1_cms.ContentInfo.load(blob)["content"]["signer_infos"][0][
        "signature"
    ].native


def _der(cert):
    return cert.public_bytes(serialization.Encoding.DER)


def _cert_list(chain, extra_certs, shuffle, omit_intermediate):
    """Return the certificates a signature carries: the leaf first, then the rest."""
    rest = list(chain.certs[1:])
    if omit_intermediate:
        rest = rest[-1:]
    rest += list(extra_certs)
    if shuffle:
        # Deterministically out of order: extras first, then root before intermediates.
        rest = list(extra_certs) + [c for c in reversed(rest) if c not in extra_certs]
    return [chain.certs[0]] + rest


def _rsa_blob(chain, checksum):
    key = chain.leaf_key
    if not isinstance(key, rsa.RSAPrivateKey):
        raise ValueError("RSA signatures need an RSA leaf key")
    return key.sign(checksum, padding.PKCS1v15(), Prehashed(hashes.SHA1()))


def _cms_blob(chain, content, certs, shuffle, opts):
    """Make a detached CMS blob; opts holds sign_package's cms_* and tsa* options."""
    builder = pkcs7.PKCS7SignatureBuilder().set_data(content)
    builder = builder.add_signer(chain.certs[0], chain.leaf_key, hashes.SHA256())
    for cert in certs[1:]:
        builder = builder.add_certificate(cert)
    blob = builder.sign(
        serialization.Encoding.DER,
        [pkcs7.PKCS7Options.DetachedSignature, pkcs7.PKCS7Options.Binary],
    )
    if shuffle:
        # DER sorts the certificate SET OF, so the builder's order is arbitrary. The set is not signed, so splice its contents into reverse order instead: the length does not change, and the signer ends up last.
        certset = asn1_cms.ContentInfo.load(blob)["content"]["certificates"]
        old = certset.contents
        dumps = [choice.dump() for choice in certset]
        signer = _der(chain.certs[0])
        new = b"".join([d for d in reversed(dumps) if d != signer] + [signer])
        if len(new) != len(old) or blob.count(old) != 1:
            raise ValueError("Cannot reorder the CMS certificate set")
        blob = blob.replace(old, new)
    changes = {}
    if opts["cms_signing_time"]:
        old = asn1_cms.ContentInfo.load(blob)["content"]["signer_infos"][0]
        attributes = asn1_cms.CMSAttributes(
            [
                {"type": a["type"], "values": a["values"]}
                for a in old["signed_attrs"]
                if a["type"].native != "signing_time"
            ]
            + [
                {
                    "type": "signing_time",
                    "values": [asn1_core.UTCTime(time)],
                }
                for time in opts["cms_signing_time"]
            ]
        )
        signature = _raw_signature(chain.leaf_key, attributes.dump())
        blob = _rebuild_signer(blob, signed_attrs=attributes, signature=signature)
    if not opts["cms_attributes"]:
        signature = _raw_signature(chain.leaf_key, content)
        changes = {"signed_attrs": None, "signature": signature}
        blob = _rebuild_signer(blob, **changes)
    spec = asn1_cms.SignerInfo
    sid = opts["cms_sid"]
    if sid in ("ski", "ski_explicit"):
        ski = (
            opts["cms_sid_ski"]
            or chain.certs[0]
            .extensions.get_extension_for_class(x509.SubjectKeyIdentifier)
            .value.digest
        )
        sid_spec = asn1_cms.SignerIdentifier
        if sid == "ski_explicit":
            spec, sid_spec = _ExplicitKeyIdSignerInfo, _ExplicitKeyIdSid
        changes["sid"] = sid_spec(name="subject_key_identifier", value=ski)
    elif sid != "issuer_serial":
        raise ValueError(f"Unknown signer identifier form: {sid}")
    if opts["tsa"] is not None:
        imprinted = opts["tsa_imprint"] or _signer_signature(blob)
        gen_time = opts["tsa_gen_time"] or datetime.now(timezone.utc).replace(
            microsecond=0
        )
        token = _timestamp_token(opts["tsa"], gen_time, imprinted, opts["tsa_tamper"])
        changes["unsigned_attrs"] = asn1_cms.CMSAttributes(
            [
                {
                    "type": "signature_time_stamp_token",
                    "values": [token] * opts["tsa_tokens"],
                }
            ]
        )
    if changes:
        blob = _rebuild_signer(blob, spec, **changes)
    return blob + opts["cms_padding"]


def sign_package(
    src_pkg,
    out_pkg,
    chain,
    kinds=("RSA",),
    *,
    extra_certs=(),
    shuffle=False,
    cms_content=None,
    cms_chain=None,
    omit_intermediate=False,
    cms_sid="issuer_serial",
    cms_padding=b"",
    cms_sid_ski=None,
    cms_attributes=True,
    cms_signing_time=(),
    tsa=None,
    tsa_gen_time=None,
    tsa_imprint=None,
    tsa_tamper=False,
    tsa_tokens=1,
):
    """Re-write src_pkg's members into out_pkg, signed by chain.

    kinds lists "RSA" (a <signature>) and "CMS" (an <x-signature>), in TOC order. cms_chain signs the CMS signature instead of chain, and cms_content replaces the TOC checksum as the CMS signed content. cms_sid names the CMS signer by "issuer_serial", "ski" (implicit [0], as RFC 5652 says) or "ski_explicit" (explicit [0], as Apple writes it). cms_sid_ski overrides the key identifier the sid names. cms_padding is appended to the CMS blob inside its slot. cms_attributes=False signs the content itself, with no signed attributes. cms_signing_time lists the times to give as the signing time instead of now. tsa (from make_tsa) adds an RFC 3161 timestamp token to the CMS signer's unsigned attributes, made at tsa_gen_time (default now); tsa_imprint replaces the signature value the token's messageImprint covers, tsa_tamper breaks the token's messageDigest, and tsa_tokens sets how many tokens the attribute holds. ECDSA signatures vary in length, so a CMS blob is re-made until it fits its slot.
    """
    cms_chain = cms_chain or chain
    opts = {
        "cms_sid": cms_sid,
        "cms_padding": cms_padding,
        "cms_sid_ski": cms_sid_ski,
        "cms_attributes": cms_attributes,
        "cms_signing_time": cms_signing_time,
        "tsa": tsa,
        "tsa_gen_time": tsa_gen_time,
        "tsa_imprint": tsa_imprint,
        "tsa_tamper": tsa_tamper,
        "tsa_tokens": tsa_tokens,
    }
    dummy = b"\0" * 20
    plan = []
    for kind in kinds:
        signer = chain if kind == "RSA" else cms_chain
        certs = _cert_list(signer, extra_certs, shuffle, omit_intermediate)
        if kind == "RSA":
            size = len(_rsa_blob(signer, dummy))
            slot = SignatureSlot("signature", "RSA", size, [_der(c) for c in certs])
        elif kind == "CMS":
            # The usual length, as one signature could happen to be unusually short.
            sizes = [
                len(_cms_blob(signer, cms_content or dummy, certs, shuffle, opts))
                for _ in range(7)
            ]
            size = max(sizes, key=sizes.count)
            slot = SignatureSlot("x-signature", "CMS", size, [_der(c) for c in certs])
        else:
            raise ValueError(f"Unknown signature kind: {kind}")
        plan.append((kind, signer, certs, slot))

    def sign(checksum):
        blobs = []
        for kind, signer, certs, slot in plan:
            if kind == "RSA":
                blobs.append(_rsa_blob(signer, checksum))
                continue
            for _ in range(_CMS_ATTEMPTS):
                blob = _cms_blob(signer, cms_content or checksum, certs, shuffle, opts)
                if len(blob) == slot.size:
                    break
            else:
                raise XarError("Could not make a CMS signature that fits its slot")
            blobs.append(blob)
        return blobs

    with XarReader(src_pkg) as reader:
        with XarWriter(out_pkg, signatures=[p[3] for p in plan]) as writer:
            for entry in reader.entries():
                if entry.type == "directory":
                    writer.add_directory(entry.path, entry.mode)
                elif entry.type == "file":
                    writer.add_copied(entry.path, reader, entry)
                else:
                    raise ValueError(f"Unsupported entry type: {entry.type}")
            writer.close(sign=sign)
