#!/usr/local/autopkg/python
"""Verify the signatures of flat installer packages without pkgutil.

verify_package_signature() checks the TOC checksum and the CMS signature.
Packages without one can have an RSA signature, which is checked instead.
It returns the certificate common names from leaf to root.
That is the list pkgutil --check-signature prints.
The CMS signature may carry a trusted RFC 3161 timestamp.
If it does, certificates are checked at the timestamp's genTime.
Otherwise they are checked at the time that the signer says, or at the current time.
Anything that cannot be fully verified raises SignatureError.
"""

import functools
import hashlib
import warnings
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from asn1crypto import cms as asn1_cms
from asn1crypto import core as asn1_core
from asn1crypto import parser as asn1_parser
from asn1crypto import tsp as asn1_tsp
from asn1crypto import x509 as asn1_x509
from autopkglib.applefmt.apple_roots import apple_intermediate_ders, apple_root_ders
from autopkglib.applefmt.xar import XarError, XarReader, XarSignature
from cryptography import x509
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import Prehashed
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID, SignatureAlgorithmOID

MAX_CHAIN_LENGTH = 8
MAX_SIGNATURE_SIZE = 1024 * 1024
# How far a timestamp's genTime may lie ahead of this machine's clock.
MAX_CLOCK_SKEW = timedelta(minutes=5)
_TIMESTAMP_ATTRIBUTE = "signature_time_stamp_token"

_HASHES = {
    "sha1": hashes.SHA1,
    "sha256": hashes.SHA256,
    "sha384": hashes.SHA384,
    "sha512": hashes.SHA512,
}
_CHECKSUM_STYLES = ("sha1", "sha256", "sha512")
_RSA_PKCS1_OIDS = (
    SignatureAlgorithmOID.RSA_WITH_SHA1,
    SignatureAlgorithmOID.RSA_WITH_SHA256,
    SignatureAlgorithmOID.RSA_WITH_SHA384,
    SignatureAlgorithmOID.RSA_WITH_SHA512,
)
_ECDSA_OIDS = (
    SignatureAlgorithmOID.ECDSA_WITH_SHA1,
    SignatureAlgorithmOID.ECDSA_WITH_SHA256,
    SignatureAlgorithmOID.ECDSA_WITH_SHA384,
    SignatureAlgorithmOID.ECDSA_WITH_SHA512,
)


class SignatureError(Exception):
    """Raised when a package signature is missing, invalid or untrusted."""


class _ExplicitKeyIdSignerIdentifier(asn1_core.Choice):
    """A SignerIdentifier whose key identifier has an explicit [0] tag.

    RFC 5652 tags subjectKeyIdentifier implicitly.
    Apple's signing tools wrap it in an explicit [0] around an OCTET STRING.
    """

    _alternatives = [
        ("issuer_and_serial_number", asn1_cms.IssuerAndSerialNumber),
        ("subject_key_identifier", asn1_core.OctetString, {"explicit": 0}),
    ]


class _ExplicitKeyIdSignerInfo(asn1_cms.SignerInfo):
    """A SignerInfo whose sid uses _ExplicitKeyIdSignerIdentifier."""

    _fields = [
        ("sid", _ExplicitKeyIdSignerIdentifier) if f[0] == "sid" else f
        for f in asn1_cms.SignerInfo._fields
    ]


@dataclass
class _Cert:
    """A certificate with its original DER bytes and its parsed names."""

    der: bytes
    cert: x509.Certificate
    subject: x509.Name
    issuer: x509.Name
    name: str


def _load_cert(der: bytes) -> _Cert:
    """Parse a certificate and its names once.

    cryptography warns about attributes longer than X.509's upper bounds.
    Apple's certificates have some, so those warnings are silenced.
    """
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            cert = x509.load_der_x509_certificate(der)
            subject, issuer = cert.subject, cert.issuer
            names = subject.get_attributes_for_oid(NameOID.COMMON_NAME)
            if names and isinstance(names[0].value, str):
                name = names[0].value
            else:
                name = subject.rfc4514_string()
    except (ValueError, TypeError) as err:
        raise SignatureError(f"Invalid certificate: {err}") from err
    return _Cert(der=bytes(der), cert=cert, subject=subject, issuer=issuer, name=name)


def verify_package_signature(
    path: str,
    anchors: Sequence[bytes] | None = None,
    at: datetime | None = None,
    allow_signing_time: bool = True,
) -> list[str]:
    """Verify a flat package's signature and return its chain's common names.

    anchors are the DER encodings of the trusted roots, Apple's by default.
    at is the time certificates must be valid at. A naive at is taken as UTC.
    Without at, a trusted timestamp on the CMS signature sets the time.
    Without a timestamp, it is the signing time that the signer wrote down.
    That is what pkgutil does.
    A package with neither is checked at the current time.
    allow_signing_time=False does that for every package without a timestamp.
    A timestamp that is present is always verified, even when at is given.
    """
    try:
        return _verify(path, anchors, at, allow_signing_time)
    except SignatureError:
        raise
    except Exception as err:
        # Fail closed on anything unexpected from the parsers or crypto backends.
        raise SignatureError(f"Cannot verify the signature of {path}: {err}") from err


def _verify(path: str, anchors, at, allow_signing_time: bool) -> list[str]:
    if anchors is None:
        anchors = apple_root_ders()
    anchor_certs = [_load_cert(a) for a in anchors]
    if not anchor_certs:
        raise SignatureError("No trusted root certificates were given")
    if at is not None and at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    try:
        reader = XarReader(path)
    except XarError as err:
        raise SignatureError(f"{path} is not a flat package: {err}") from err
    with reader:
        try:
            return _verify_reader(path, reader, anchor_certs, at, allow_signing_time)
        except XarError as err:
            raise SignatureError(f"Cannot read {path}: {err}") from err


def _verify_reader(
    path, reader: XarReader, anchors, at, allow_signing_time: bool
) -> list[str]:
    style = reader.checksum_style
    if style not in _CHECKSUM_STYLES:
        raise SignatureError(f"Unsupported TOC checksum style: {style!r}")
    # The reader already compared this with the table of contents.
    stored = reader.stored_checksum()
    signatures = reader.signatures()
    if not signatures:
        raise SignatureError(f"{path} is not signed")
    for sig in signatures:
        if sig.size > MAX_SIGNATURE_SIZE:
            raise SignatureError(f"Signature is too large: {sig.size} bytes")
        if (sig.kind, sig.style) not in (("signature", "RSA"), ("x-signature", "CMS")):
            raise SignatureError(f"Unsupported signature: {sig.kind} {sig.style!r}")
    # Checked before any blob is read, so repeats cannot multiply the reads.
    kinds = [sig.kind for sig in signatures]
    if len(set(kinds)) != len(kinds):
        raise SignatureError(f"{path} has more than one signature of the same kind")
    found = {
        sig.style: (sig, reader.read_heap(sig.offset, sig.size)) for sig in signatures
    }
    now = datetime.now(timezone.utc)
    # Like pkgutil, use only the CMS signature if there is one. Some packages have an
    # RSA signature next to it that signs something else than the checksum.
    if "CMS" not in found:
        return _verify_rsa(*found["RSA"], stored, style, anchors, at or now)
    signer, certs = _package_signer(*found["CMS"])
    # A broken timestamp is an error, even if at says which time to use.
    stamped = _signer_timestamp(signer, anchors)
    when = at or stamped
    if when is None and allow_signing_time:
        when = _signing_time(signer)
    # The signature is detached CMS over the TOC checksum.
    leaf = _verify_signer(
        signer, certs, "data", stored, "the TOC checksum", needs_attributes=False
    )
    return _chain_names(leaf, certs, anchors, when or now)


def _verify_rsa(sig: XarSignature, blob, stored, style, anchors, at) -> list[str]:
    """Verify a <signature style="RSA">: PKCS#1 v1.5 over the TOC checksum."""
    certs = [_load_cert(der) for der in sig.certificates]
    if not certs:
        raise SignatureError("RSA signature has no certificates")
    leaf = certs[0]
    key = leaf.cert.public_key()
    if not isinstance(key, rsa.RSAPublicKey):
        raise SignatureError("RSA signature's certificate does not have an RSA key")
    try:
        key.verify(blob, stored, padding.PKCS1v15(), Prehashed(_HASHES[style]()))
    except InvalidSignature:
        raise SignatureError("RSA signature does not match the TOC checksum") from None
    return _chain_names(leaf, certs, anchors, at)


def _package_signer(sig: XarSignature, blob):
    """Parse a package's detached CMS signature into its signer and certificates."""
    signer, certs, _content = _load_signed_data(
        _strip_padding(blob), "data", detached=True
    )
    # The x-signature's KeyInfo certificates may also help to build the chain.
    certs += [_load_cert(der) for der in sig.certificates]
    return signer, certs


def _load_signed_data(der: bytes, content_type: str, detached: bool):
    """Parse CMS SignedData with one signer.

    Returns the SignerInfo, the embedded certificates and the embedded content.
    The content is None for a detached signature.
    """
    try:
        info = asn1_cms.ContentInfo.load(der, strict=True)
        if info["content_type"].native != "signed_data":
            raise SignatureError("CMS signature is not SignedData")
        signed = info["content"]
        encap = signed["encap_content_info"]
    except (ValueError, TypeError, KeyError) as err:
        raise SignatureError(f"Cannot parse CMS signature: {err}") from err
    if encap["content_type"].native != content_type:
        raise SignatureError(f"CMS content type is not {content_type}")
    content = encap["content"]
    if detached:
        if not isinstance(content, asn1_core.Void):
            raise SignatureError("CMS signature is not detached")
        econtent = None
    else:
        if isinstance(content, asn1_core.Void):
            raise SignatureError("CMS signature has no embedded content")
        if content.method != 0:
            raise SignatureError("CMS embedded content is not a plain OCTET STRING")
        econtent = content.contents
    if len(signed["signer_infos"]) != 1:
        raise SignatureError("CMS signature must have exactly one signer")
    signer = _signer_info(signed["signer_infos"][0])
    certs = []
    if not isinstance(signed["certificates"], asn1_core.Void):
        for choice in signed["certificates"]:
            if choice.name == "certificate":
                certs.append(_load_cert(choice.chosen.dump()))
    return signer, certs, econtent


def _signed_attributes(
    attrs, digest_name: str, content_type: str, content: bytes, what: str
) -> bytes:
    """Check that the signed attributes are for content, and return their signed form."""
    if _single_attribute(attrs, "content_type").native != content_type:
        raise SignatureError(f"CMS content type attribute is not {content_type}")
    message_digest = _single_attribute(attrs, "message_digest")
    if message_digest.native != hashlib.new(digest_name, content).digest():
        raise SignatureError(f"CMS message digest does not match {what}")

    # The signature covers the attributes as a SET OF, not as the [0] field.
    signed_bytes = bytearray(attrs.dump())
    if signed_bytes[0] != 0xA0:
        raise SignatureError("CMS signed attributes are not encoded as expected")
    signed_bytes[0] = 0x31
    return bytes(signed_bytes)


def _verify_signer(
    signer,
    certs,
    content_type: str,
    content: bytes,
    what: str,
    needs_attributes: bool = True,
):
    """Verify a SignerInfo over content and return the signer's certificate.

    CMS allows plain data to be signed without signed attributes, and pkgutil accepts it.
    needs_attributes=False is only safe for content that can never look like a set of them.
    """
    leaf = _find_signer(signer["sid"], certs)
    digest_name = signer["digest_algorithm"]["algorithm"].native
    if digest_name not in _HASHES:
        raise SignatureError(f"Unsupported CMS digest algorithm: {digest_name}")
    attrs = signer["signed_attrs"]
    if not isinstance(attrs, asn1_core.Void) and len(attrs):
        signed_bytes = _signed_attributes(
            attrs, digest_name, content_type, content, what
        )
    elif needs_attributes:
        raise SignatureError("CMS signature has no signed attributes")
    else:
        signed_bytes = content
    algorithm = signer["signature_algorithm"]
    sig_algo = algorithm.signature_algo
    try:
        named_hash = algorithm.hash_algo
    except ValueError:
        named_hash = None
    if named_hash is not None and named_hash != digest_name:
        raise SignatureError("CMS signature and digest algorithms disagree")
    hash_algo = _HASHES[digest_name]()
    key = leaf.cert.public_key()
    value = signer["signature"].native
    try:
        if sig_algo == "rsassa_pkcs1v15" and isinstance(key, rsa.RSAPublicKey):
            key.verify(value, signed_bytes, padding.PKCS1v15(), hash_algo)
        elif sig_algo == "ecdsa" and isinstance(key, ec.EllipticCurvePublicKey):
            key.verify(value, signed_bytes, ec.ECDSA(hash_algo))
        else:
            raise SignatureError(f"Unsupported CMS signature algorithm: {sig_algo}")
    except InvalidSignature:
        raise SignatureError("CMS signature does not verify") from None
    return leaf


def _signing_time(signer) -> datetime | None:
    """Return when the signer says that the package was signed, if it is in the past.

    The signature covers this, but nobody else has confirmed it.
    """
    attributes = signer["signed_attrs"]
    if isinstance(attributes, asn1_core.Void):
        return None
    times = [
        value.native
        for attribute in attributes
        if attribute["type"].native == "signing_time"
        for value in attribute["values"]
    ]
    if len(times) == 1 and times[0] <= datetime.now(timezone.utc):
        return times[0]
    return None


def _signer_timestamp(signer, anchors) -> datetime | None:
    """Verify the RFC 3161 timestamp token on a package signer, if any."""
    try:
        unsigned = signer["unsigned_attrs"]
        if isinstance(unsigned, asn1_core.Void):
            return None
        tokens = [a for a in unsigned if a["type"].native == _TIMESTAMP_ATTRIBUTE]
        if not tokens:
            return None
        if len(tokens) != 1 or len(tokens[0]["values"]) != 1:
            raise SignatureError("CMS signature must have exactly one timestamp token")
        token = tokens[0]["values"][0].dump()
        return _verify_timestamp(token, signer["signature"].native, anchors)
    except SignatureError as err:
        raise SignatureError(f"Timestamp token is invalid: {err}") from err
    except (ValueError, TypeError, KeyError) as err:
        raise SignatureError(f"Timestamp token is invalid: {err}") from err


def _verify_timestamp(token: bytes, signature: bytes, anchors) -> datetime:
    """Verify a timestamp token over a signature value and return its genTime."""
    signer, certs, content = _load_signed_data(token, "tst_info", detached=False)
    leaf = _verify_signer(signer, certs, "tst_info", content, "the timestamp content")
    info = asn1_tsp.TSTInfo.load(content, strict=True)
    if info["version"].native != "v1":
        raise SignatureError("Unsupported timestamp version")
    imprint = info["message_imprint"]
    imprint_hash = imprint["hash_algorithm"]["algorithm"].native
    if imprint_hash not in _HASHES:
        raise SignatureError(f"Unsupported timestamp imprint hash: {imprint_hash}")
    expected = hashlib.new(imprint_hash, signature).digest()
    if imprint["hashed_message"].native != expected:
        raise SignatureError("Timestamp message imprint does not match the signature")
    gen_time = info["gen_time"].native
    if not isinstance(gen_time, datetime) or gen_time.tzinfo is None:
        raise SignatureError("Timestamp genTime is not a valid UTC time")
    if gen_time > datetime.now(timezone.utc) + MAX_CLOCK_SKEW:
        raise SignatureError(f"Timestamp genTime {gen_time} is in the future")
    try:
        usages = leaf.cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage)
        timestamping = ExtendedKeyUsageOID.TIME_STAMPING in usages.value
    except x509.ExtensionNotFound:
        timestamping = False
    if not timestamping:
        raise SignatureError(
            f"Timestamp signer {leaf.name!r} is not a timestamping certificate"
        )
    _chain_names(leaf, certs, anchors, gen_time)
    return gen_time


def _strip_padding(blob: bytes) -> bytes:
    """Return the CMS structure at the start of its slot.

    Signing tools reserve a fixed-size slot and pad the rest with zeros.
    Anything else after the structure is refused.
    """
    try:
        _class, _method, _tag, header, content, trailer = asn1_parser.parse(blob)
    except (ValueError, TypeError) as err:
        raise SignatureError(f"Cannot parse CMS signature: {err}") from err
    end = len(header) + len(content) + len(trailer)
    if blob[end:].strip(b"\0"):
        raise SignatureError("CMS signature is followed by unexpected data")
    return blob[:end]


def _signer_info(signer):
    """Parse a SignerInfo, accepting either tagging of a key identifier sid."""
    der = signer.dump()
    contents = asn1_parser.parse(der)[4]
    # Skip the version INTEGER, then look at the sid's tag.
    _class, _method, _tag, header, content, trailer = asn1_parser.parse(
        contents, strict=False
    )
    sid_class, sid_method, sid_tag, _h, _c, _t = asn1_parser.parse(
        contents[len(header) + len(content) + len(trailer) :], strict=False
    )
    spec = asn1_cms.SignerInfo
    if (sid_class, sid_method, sid_tag) == (2, 1, 0):
        spec = _ExplicitKeyIdSignerInfo
    return spec.load(der, strict=True)


def _single_attribute(attrs, name: str):
    """Return the one value of the one signed attribute of a type."""
    found = [a for a in attrs if a["type"].native == name]
    if len(found) != 1 or len(found[0]["values"]) != 1:
        raise SignatureError(f"CMS signature needs exactly one {name} attribute")
    return found[0]["values"][0]


def _find_signer(sid, certs: list[_Cert]) -> _Cert:
    """Find the signer's certificate by issuer and serial, or by key identifier."""
    matches = []
    for c in certs:
        parsed = asn1_x509.Certificate.load(c.der)
        if sid.name == "issuer_and_serial_number":
            wanted = sid.chosen
            if (
                parsed.issuer.dump() == wanted["issuer"].dump()
                and parsed.serial_number == wanted["serial_number"].native
            ):
                matches.append(c)
        elif sid.name == "subject_key_identifier":
            if parsed.key_identifier == sid.chosen.native:
                matches.append(c)
        else:
            raise SignatureError(f"Unsupported CMS signer identifier: {sid.name}")
    if not matches:
        raise SignatureError("CMS signer's certificate is not in the signature")
    if any(m.der != matches[0].der for m in matches[1:]):
        raise SignatureError("CMS signer identifier matches several certificates")
    return matches[0]


def _issued_by(child: _Cert, issuer: _Cert) -> bool:
    """Return whether issuer's subject and key match child's issuer and signature."""
    if child.issuer != issuer.subject:
        return False
    cert = child.cert
    key = issuer.cert.public_key()
    oid = cert.signature_algorithm_oid
    try:
        hash_algo = cert.signature_hash_algorithm
        if hash_algo is None:
            return False
        if oid in _RSA_PKCS1_OIDS and isinstance(key, rsa.RSAPublicKey):
            key.verify(
                cert.signature,
                cert.tbs_certificate_bytes,
                padding.PKCS1v15(),
                hash_algo,
            )
        elif oid in _ECDSA_OIDS and isinstance(key, ec.EllipticCurvePublicKey):
            key.verify(cert.signature, cert.tbs_certificate_bytes, ec.ECDSA(hash_algo))
        else:
            return False
    except (InvalidSignature, UnsupportedAlgorithm, ValueError, TypeError):
        return False
    return True


@functools.cache
def _intermediates() -> list[_Cert]:
    return [_load_cert(der) for der in apple_intermediate_ders()]


def _chain_names(leaf: _Cert, certs: list[_Cert], anchors, at) -> list[str]:
    """Build the chain from leaf to a trusted root and return its common names."""
    return [link.name for link in _chain(leaf, certs, anchors, at)]


def _chain(leaf: _Cert, certs: list[_Cert], anchors, at) -> list[_Cert]:
    """Build the chain from leaf to a trusted root, checking every certificate."""
    anchor_ders = {a.der for a in anchors}
    # Prefer an anchor over a certificate carried in the package.
    # Some packages have only the signer's certificate, which macOS accepts.
    candidates = [*anchors, *certs, *_intermediates()]
    chain = [leaf]
    current = leaf
    while current.der not in anchor_ders:
        if len(chain) >= MAX_CHAIN_LENGTH:
            raise SignatureError("Certificate chain is too long")
        issuer = next((c for c in candidates if _issued_by(current, c)), None)
        if issuer is None:
            raise SignatureError(f"No trusted issuer found for {current.name!r}")
        if issuer.der == current.der:
            raise SignatureError(
                f"Self-signed certificate {current.name!r} is not trusted"
            )
        if any(issuer.der == c.der for c in chain):
            raise SignatureError("Certificate chain contains a loop")
        chain.append(issuer)
        current = issuer
    for depth, link in enumerate(chain):
        _check_link(link, depth, at)
    return chain


def _check_link(link: _Cert, depth: int, at: datetime) -> None:
    """Check a certificate's validity period, and that issuers are CAs."""
    cert = link.cert
    if not cert.not_valid_before_utc <= at <= cert.not_valid_after_utc:
        raise SignatureError(f"Certificate {link.name!r} is not valid at {at}")
    if depth == 0:
        return
    try:
        constraints = cert.extensions.get_extension_for_class(x509.BasicConstraints)
    except x509.ExtensionNotFound:
        raise SignatureError(
            f"Certificate {link.name!r} is not a certificate authority"
        ) from None
    if not constraints.value.ca:
        raise SignatureError(
            f"Certificate {link.name!r} is not a certificate authority"
        )
    # path_length limits the CA certificates below this one, the leaf excluded.
    limit = constraints.value.path_length
    if limit is not None and depth - 1 > limit:
        raise SignatureError(f"Certificate {link.name!r} path length is exceeded")
