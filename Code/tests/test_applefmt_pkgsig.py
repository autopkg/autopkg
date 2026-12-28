#!/usr/local/autopkg/python

import hashlib
import os
import shutil
import struct
import tempfile
import unittest
import zipfile
import zlib
from datetime import datetime, timedelta, timezone
from unittest import mock

from autopkglib.applefmt import apple_roots
from autopkglib.applefmt.apple_roots import APPLE_ROOT_SHA256, apple_root_ders
from autopkglib.applefmt.xar import XarReader

try:
    import asn1crypto  # noqa: F401
    import cryptography  # noqa: F401

    HAVE_CRYPTO = True
except ImportError:
    HAVE_CRYPTO = False

if HAVE_CRYPTO:
    from asn1crypto import cms as asn1_cms
    from autopkglib.applefmt import pkgsig
    from autopkglib.applefmt.pkgsig import SignatureError, verify_package_signature
    from cryptography import x509
    from tests.applefmt_testca import make_chain, make_tsa, sign_package

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "applefmt")
COMPONENT = os.path.join(FIXTURES, "component.pkg")
NAMES = ["Test Leaf", "Test Intermediate CA", "Test Root CA"]
OTHER_NAMES = ["Other Leaf", "Other Intermediate CA", "Other Root CA"]
_HEADER = struct.Struct(">4sHHQQI")


def split_xar(path):
    """Return (header fields, compressed TOC, heap) of a xar file."""
    with open(path, "rb") as fh:
        data = fh.read()
    fields = list(_HEADER.unpack(data[: _HEADER.size]))
    header_size, toc_clen = fields[1], fields[3]
    toc = data[header_size : header_size + toc_clen]
    return fields, toc, data[header_size + toc_clen :]


def join_xar(path, fields, toc_compressed, toc_len, heap):
    """Write a xar file from its parts, with a header that matches the TOC."""
    fields = list(fields)
    fields[1] = _HEADER.size
    fields[3] = len(toc_compressed)
    fields[4] = toc_len
    with open(path, "wb") as fh:
        fh.write(_HEADER.pack(*fields))
        fh.write(toc_compressed)
        fh.write(heap)


def rewrite_toc(src, dst, edit, recompute_checksum=True):
    """Edit the TOC XML of src, recompute its sha1 checksum, keep the signatures.

    With recompute_checksum=False the old, validly signed stored checksum stays in the heap, which is the attack only the stored-versus-computed comparison catches.
    """
    fields, toc, heap = split_xar(src)
    xml = zlib.decompress(toc)
    new_xml = edit(xml)
    assert new_xml != xml, "the edit did not change the TOC"
    packed = zlib.compress(new_xml)
    if recompute_checksum:
        # XarWriter puts the sha1 TOC checksum at heap offset 0.
        heap = hashlib.sha1(packed).digest() + heap[20:]
    join_xar(dst, fields, packed, len(new_xml), heap)


@unittest.skipUnless(HAVE_CRYPTO, "cryptography and asn1crypto are not installed")
class TestPackageSignature(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.chain = make_chain()

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)

    def signed(self, chain=None, name="signed.pkg", **kwargs):
        out = os.path.join(self.tmp, name)
        sign_package(COMPONENT, out, chain or self.chain, **kwargs)
        return out

    def verify(self, path, chain=None, **kwargs):
        anchors = kwargs.pop("anchors", [(chain or self.chain).root_der])
        return verify_package_signature(path, anchors=anchors, **kwargs)

    def test_rsa_signature_returns_chain_names(self):
        pkg = self.signed(kinds=("RSA",))
        self.assertEqual(self.verify(pkg), NAMES)

    def test_cms_signature_returns_chain_names(self):
        pkg = self.signed(kinds=("CMS",))
        self.assertEqual(self.verify(pkg), NAMES)

    def test_both_signatures_verify_and_agree(self):
        pkg = self.signed(kinds=("RSA", "CMS"))
        with XarReader(pkg) as reader:
            self.assertEqual(
                [(s.kind, s.style) for s in reader.signatures()],
                [("signature", "RSA"), ("x-signature", "CMS")],
            )
        self.assertEqual(self.verify(pkg), NAMES)

    def test_only_the_cms_signature_counts_if_there_is_one(self):
        """As with pkgutil, which accepts a package whose RSA signature is damaged."""
        other = make_chain(OTHER_NAMES)
        anchors = [self.chain.root_der, other.root_der]
        pkg = self.signed(kinds=("RSA", "CMS"), cms_chain=other)
        self.assertEqual(self.verify(pkg, anchors=anchors), OTHER_NAMES)
        for damaged, valid in (("RSA", True), ("CMS", False)):
            with self.subTest(damaged=damaged):
                pkg = self.signed(name=f"{damaged}.pkg", kinds=("RSA", "CMS"))
                with XarReader(pkg) as reader:
                    (sig,) = [s for s in reader.signatures() if s.style == damaged]
                    blob = reader.read_heap(sig.offset, sig.size)
                with open(pkg, "rb") as f:
                    data = f.read()
                self.assertEqual(data.count(blob), 1)
                with open(pkg, "wb") as f:
                    f.write(data.replace(blob, bytes(len(blob))))
                if valid:
                    self.assertEqual(self.verify(pkg), NAMES)
                else:
                    with self.assertRaises(SignatureError):
                        self.verify(pkg)

    def test_unsigned_package_raises(self):
        with self.assertRaisesRegex(SignatureError, "not signed"):
            self.verify(COMPONENT)

    def test_resigned_toc_with_old_signature_raises(self):
        for kind in ("RSA", "CMS"):
            with self.subTest(kind=kind):
                pkg = self.signed(name=f"{kind}.pkg", kinds=(kind,))
                tampered = os.path.join(self.tmp, f"{kind}-tampered.pkg")
                rewrite_toc(
                    pkg,
                    tampered,
                    lambda xml: xml.replace(
                        b"<mode>0644</mode>", b"<mode>4755</mode>", 1
                    ),
                )
                with XarReader(tampered) as reader:
                    # The TOC checksum is consistent, only the signature is stale.
                    self.assertEqual(
                        reader.computed_checksum(), reader.stored_checksum()
                    )
                with self.assertRaisesRegex(
                    SignatureError,
                    "RSA signature does not match|message digest does not match",
                ):
                    self.verify(tampered)

    def test_toc_checksum_mismatch_raises(self):
        pkg = self.signed(kinds=("RSA", "CMS"))
        fields, toc, heap = split_xar(pkg)
        heap = bytes([heap[0] ^ 0x01]) + heap[1:]
        bad = os.path.join(self.tmp, "bad.pkg")
        join_xar(bad, fields, toc, fields[4], heap)
        with self.assertRaisesRegex(
            SignatureError, "TOC checksum does not match the table of contents$"
        ):
            self.verify(bad)

    def test_edited_toc_with_old_signed_checksum_raises(self):
        for kinds in (("RSA",), ("CMS",), ("RSA", "CMS")):
            with self.subTest(kinds=kinds):
                name = "-".join(kinds)
                pkg = self.signed(name=f"{name}.pkg", kinds=kinds)
                tampered = os.path.join(self.tmp, f"{name}-tampered.pkg")
                rewrite_toc(
                    pkg,
                    tampered,
                    lambda xml: xml.replace(
                        b"<mode>0644</mode>", b"<mode>4755</mode>", 1
                    ),
                    recompute_checksum=False,
                )
                with self.assertRaisesRegex(
                    SignatureError,
                    "TOC checksum does not match the table of contents$",
                ):
                    self.verify(tampered)

    def test_tampered_signature_bytes_raise(self):
        for kind in ("RSA", "CMS"):
            with self.subTest(kind=kind):
                pkg = self.signed(name=f"{kind}.pkg", kinds=(kind,))
                with XarReader(pkg) as reader:
                    sig = reader.signatures()[0]
                fields, toc, heap = split_xar(pkg)
                # Flip the last byte of the blob, inside the signature value itself.
                pos = sig.offset + sig.size - 1
                heap = heap[:pos] + bytes([heap[pos] ^ 0x01]) + heap[pos + 1 :]
                bad = os.path.join(self.tmp, f"{kind}-bad.pkg")
                join_xar(bad, fields, toc, fields[4], heap)
                with self.assertRaisesRegex(
                    SignatureError,
                    "RSA signature does not match|CMS signature does not verify",
                ):
                    self.verify(bad)

    def test_untrusted_root_raises(self):
        other = make_chain(OTHER_NAMES)
        for kind in ("RSA", "CMS"):
            with self.subTest(kind=kind):
                pkg = self.signed(name=f"{kind}.pkg", kinds=(kind,))
                with self.assertRaisesRegex(
                    SignatureError, "'Test Root CA' is not trusted"
                ):
                    self.verify(pkg, anchors=[other.root_der])

    def test_same_name_root_with_other_key_raises(self):
        impostor = make_chain(NAMES)
        pkg = self.signed(kinds=("RSA", "CMS"))
        with self.assertRaisesRegex(SignatureError, "'Test Root CA' is not trusted"):
            self.verify(pkg, anchors=[impostor.root_der])

    def test_default_anchors_reject_test_chain(self):
        pkg = self.signed(kinds=("RSA", "CMS"))
        with self.assertRaisesRegex(SignatureError, "'Test Root CA' is not trusted"):
            verify_package_signature(pkg)

    def test_expired_leaf_raises(self):
        pkg = self.signed(kinds=("RSA", "CMS"))
        leaf = self.chain.certs[0]
        self.assertEqual(
            self.verify(pkg, at=leaf.not_valid_after_utc - timedelta(days=1)), NAMES
        )
        with self.assertRaisesRegex(SignatureError, "not valid"):
            self.verify(pkg, at=leaf.not_valid_after_utc + timedelta(days=1))

    def test_not_yet_valid_raises(self):
        pkg = self.signed(kinds=("RSA", "CMS"))
        leaf = self.chain.certs[0]
        with self.assertRaisesRegex(SignatureError, "not valid"):
            self.verify(pkg, at=leaf.not_valid_before_utc - timedelta(days=1))

    def test_expired_intermediate_raises(self):
        chain = make_chain(ca_not_after_days=30)
        pkg = self.signed(chain, kinds=("RSA", "CMS"))
        leaf, intermediate = chain.certs[0], chain.certs[1]
        at = intermediate.not_valid_after_utc + timedelta(days=1)
        self.assertLess(at, leaf.not_valid_after_utc)
        with self.assertRaisesRegex(SignatureError, "Test Intermediate CA.*not valid"):
            self.verify(pkg, chain, at=at)

    def test_naive_time_is_utc(self):
        pkg = self.signed(kinds=("RSA",))
        leaf = self.chain.certs[0]
        inside = (leaf.not_valid_after_utc - timedelta(days=1)).replace(tzinfo=None)
        self.assertEqual(self.verify(pkg, at=inside), NAMES)
        outside = (leaf.not_valid_after_utc + timedelta(days=1)).replace(tzinfo=None)
        with self.assertRaisesRegex(SignatureError, "not valid"):
            self.verify(pkg, at=outside)

    def test_non_ca_intermediate_raises(self):
        chain = make_chain(intermediate_is_ca=False)
        for kind in ("RSA", "CMS"):
            with self.subTest(kind=kind):
                pkg = self.signed(chain, name=f"{kind}.pkg", kinds=(kind,))
                with self.assertRaisesRegex(
                    SignatureError, "not a certificate authority"
                ):
                    self.verify(pkg, chain)

    def test_out_of_order_and_extra_certificates_verify(self):
        unrelated = make_chain(["Unrelated Self-Signed"])
        pkg = self.signed(
            kinds=("RSA", "CMS"), shuffle=True, extra_certs=unrelated.certs
        )
        with XarReader(pkg) as reader:
            for sig in reader.signatures():
                self.assertEqual(len(sig.certificates), 4)
                self.assertEqual(sig.certificates[0], self.chain.ders[0])
                self.assertEqual(
                    sig.certificates[1:],
                    [unrelated.root_der, self.chain.ders[2], self.chain.ders[1]],
                )
            cms = reader.signatures()[1]
            blob = reader.read_heap(cms.offset, cms.size)
        embedded = [
            c.chosen.dump()
            for c in asn1_cms.ContentInfo.load(blob)["content"]["certificates"]
        ]
        # The CMS certificate set is out of order too, with the signer last.
        self.assertEqual(len(embedded), 4)
        self.assertEqual(embedded[-1], self.chain.ders[0])
        self.assertEqual(self.verify(pkg), NAMES)

    def test_missing_intermediate_raises(self):
        pkg = self.signed(kinds=("RSA", "CMS"), omit_intermediate=True)
        with self.assertRaisesRegex(SignatureError, "issuer"):
            self.verify(pkg)

    def test_missing_intermediate_that_apple_uses_is_filled_in(self):
        pkg = self.signed(kinds=("RSA", "CMS"), omit_intermediate=True)
        known = pkgsig._load_cert(self.chain.ders[1])
        with mock.patch.object(pkgsig, "_intermediates", return_value=[known]):
            self.assertEqual(self.verify(pkg), NAMES)
            # It is not trusted by itself.
            with self.assertRaisesRegex(SignatureError, "not trusted"):
                self.verify(pkg, anchors=[make_chain(OTHER_NAMES).root_der])

    def test_self_signed_leaf_not_anchor_raises(self):
        alone = make_chain(["Lonely Self-Signed"])
        pkg = self.signed(alone, kinds=("RSA", "CMS"))
        with self.assertRaisesRegex(
            SignatureError,
            "Self-signed certificate 'Lonely Self-Signed' is not trusted",
        ):
            self.verify(pkg, anchors=[self.chain.root_der])
        # The same certificate as an anchor is a one-link chain.
        self.assertEqual(self.verify(pkg, alone), ["Lonely Self-Signed"])

    def test_cms_over_other_content_raises(self):
        pkg = self.signed(kinds=("CMS",), cms_content=b"x" * 20)
        with self.assertRaisesRegex(SignatureError, "digest"):
            self.verify(pkg)

    def test_cms_without_signed_attributes(self):
        """The Heroku CLI package is signed like this, and pkgutil accepts it."""
        for key_type in ("rsa", "ec"):
            with self.subTest(key_type=key_type):
                chain = make_chain(key_type=key_type)
                pkg = self.signed(chain, kinds=("CMS",), cms_attributes=False)
                self.assertEqual(self.verify(pkg, chain), NAMES)

    def test_cms_without_signed_attributes_over_other_content_raises(self):
        pkg = self.signed(kinds=("CMS",), cms_attributes=False, cms_content=b"x" * 20)
        with self.assertRaisesRegex(SignatureError, "does not verify"):
            self.verify(pkg)

    def test_signed_attributes_are_needed_elsewhere(self):
        """Apps and timestamps have to have them."""
        pkg = self.signed(kinds=("CMS",), cms_attributes=False)
        verify = pkgsig._verify_signer
        with mock.patch.object(pkgsig, "_verify_signer", side_effect=verify) as spy:
            self.verify(pkg)
        with self.assertRaisesRegex(SignatureError, "no signed attributes"):
            verify(*spy.call_args.args)

    def test_cms_zero_padding_in_slot_verifies(self):
        # Apple and productsign reserve a fixed CMS slot and zero-fill the rest.
        pkg = self.signed(kinds=("CMS",), cms_padding=b"\0" * 700)
        self.assertEqual(self.verify(pkg), NAMES)

    def test_cms_nonzero_padding_raises(self):
        pkg = self.signed(kinds=("CMS",), cms_padding=b"\0" * 10 + b"\x01")
        with self.assertRaisesRegex(SignatureError, "unexpected data"):
            self.verify(pkg)

    def test_cms_key_identifier_signer_verifies(self):
        # Apple's CLT packages name the signer by an explicitly tagged key identifier.
        ski = (
            self.chain.certs[0]
            .extensions.get_extension_for_class(x509.SubjectKeyIdentifier)
            .value.digest
        )
        wire = {"ski": b"\x80\x14" + ski, "ski_explicit": b"\xa0\x16\x04\x14" + ski}
        for sid in ("ski", "ski_explicit"):
            with self.subTest(sid=sid):
                pkg = self.signed(
                    name=f"{sid}.pkg", kinds=("CMS",), cms_sid=sid, shuffle=True
                )
                with XarReader(pkg) as reader:
                    sig = reader.signatures()[0]
                    blob = reader.read_heap(sig.offset, sig.size)
                self.assertIn(wire[sid], blob)
                self.assertEqual(self.verify(pkg), NAMES)

    def test_cms_key_identifier_of_absent_certificate_raises(self):
        for sid in ("ski", "ski_explicit"):
            with self.subTest(sid=sid):
                pkg = self.signed(
                    name=f"{sid}.pkg",
                    kinds=("CMS",),
                    cms_sid=sid,
                    cms_sid_ski=b"\x01" * 20,
                )
                with self.assertRaisesRegex(
                    SignatureError, "signer's certificate is not in the signature"
                ):
                    self.verify(pkg)

    def test_ecdsa_chain_verifies(self):
        chain = make_chain(key_type="ec")
        pkg = self.signed(chain, kinds=("CMS",))
        self.assertEqual(self.verify(pkg, chain), NAMES)

    def test_not_a_flat_package_raises(self):
        zipped = os.path.join(self.tmp, "a.zip")
        with zipfile.ZipFile(zipped, "w") as zf:
            zf.writestr("hello.txt", "hello")
        for path in (self.tmp, zipped, os.path.join(self.tmp, "missing.pkg")):
            with self.subTest(path=path):
                with self.assertRaisesRegex(SignatureError, "not a flat package"):
                    self.verify(path)

    def test_garbage_signature_blob_raises(self):
        pkg = self.signed(kinds=("RSA", "CMS"))
        with XarReader(pkg) as reader:
            sigs = reader.signatures()
        fields, toc, heap = split_xar(pkg)
        cms = sigs[1]
        heap = heap[: cms.offset] + b"\xff" * cms.size + heap[cms.offset + cms.size :]
        bad = os.path.join(self.tmp, "bad.pkg")
        join_xar(bad, fields, toc, fields[4], heap)
        with self.assertRaisesRegex(SignatureError, "Cannot parse CMS signature"):
            self.verify(bad)

    def test_garbage_certificate_raises(self):
        pkg = self.signed(kinds=("RSA",))
        bad = os.path.join(self.tmp, "bad.pkg")
        # Valid base64 that is not a certificate, as the first KeyInfo entry.
        rewrite_toc(
            pkg,
            bad,
            lambda xml: xml.replace(b"<X509Certificate>", b"<X509Certificate>AAAA", 1),
        )
        with self.assertRaisesRegex(SignatureError, "Invalid certificate"):
            self.verify(bad)

    def test_repeated_signature_kind_raises_before_reading_blobs(self):
        # Many signature elements can all point at one large heap range, so a repeat is refused before any blob is read.
        for kinds in (("RSA", "RSA"), ("CMS", "CMS"), ("RSA", "CMS", "RSA")):
            with self.subTest(kinds=kinds):
                pkg = self.signed(kinds=kinds, name="-".join(kinds) + ".pkg")
                real = XarReader.read_heap
                with mock.patch.object(
                    XarReader, "read_heap", autospec=True, side_effect=real
                ) as read_heap:
                    with self.assertRaisesRegex(SignatureError, "more than one"):
                        self.verify(pkg)
                # Only the TOC checksum, at heap offset 0, may have been read.
                self.assertEqual({c.args[1] for c in read_heap.call_args_list}, {0})


@unittest.skipUnless(HAVE_CRYPTO, "cryptography and asn1crypto are not installed")
class TestTimestamp(unittest.TestCase):
    """A trusted RFC 3161 timestamp on the CMS signature moves the validity check to its genTime, as pkgutil does."""

    @classmethod
    def setUpClass(cls):
        cls.now = datetime.now(timezone.utc).replace(microsecond=0)
        cls.long_ago = cls.now - timedelta(days=30)
        cls.gen_time = cls.now - timedelta(days=20)
        # The leaf expired ten days ago, and so did the TSA certificate, like Apple's short-lived timestamp signers.
        cls.chain = make_chain(
            not_before=cls.long_ago, not_after=cls.now - timedelta(days=10)
        )
        cls.tsa = make_tsa(
            cls.chain, not_before=cls.long_ago, not_after=cls.now - timedelta(days=15)
        )

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)

    def signed(self, name="ts.pkg", kinds=("RSA", "CMS"), chain=None, **kwargs):
        kwargs.setdefault("tsa", self.tsa)
        kwargs.setdefault("tsa_gen_time", self.gen_time)
        out = os.path.join(self.tmp, name)
        sign_package(COMPONENT, out, chain or self.chain, kinds, **kwargs)
        return out

    def verify(self, path, **kwargs):
        return verify_package_signature(path, anchors=[self.chain.root_der], **kwargs)

    def test_expired_leaf_with_valid_timestamp_verifies(self):
        for kinds in (("CMS",), ("RSA", "CMS")):
            with self.subTest(kinds=kinds):
                pkg = self.signed(name=f"{len(kinds)}.pkg", kinds=kinds)
                self.assertEqual(self.verify(pkg), NAMES)

    def test_expired_leaf_without_timestamp_raises(self):
        for kinds in (("RSA",), ("CMS",), ("RSA", "CMS")):
            with self.subTest(kinds=kinds):
                pkg = self.signed(name=f"{'-'.join(kinds)}.pkg", kinds=kinds, tsa=None)
                with self.assertRaisesRegex(
                    SignatureError, "^Certificate 'Test Leaf' is not valid at"
                ):
                    self.verify(pkg)

    def test_expired_leaf_with_only_a_signing_time(self):
        """pkgutil believes the signer about when a package was signed."""
        for kinds in (("CMS",), ("RSA", "CMS")):
            with self.subTest(kinds=kinds):
                pkg = self.signed(
                    name=f"{len(kinds)}.pkg",
                    kinds=kinds,
                    tsa=None,
                    cms_signing_time=[self.gen_time],
                )
                self.assertEqual(self.verify(pkg), NAMES)
                with self.assertRaisesRegex(SignatureError, "'Test Leaf' is not valid"):
                    self.verify(pkg, allow_signing_time=False)
                with self.assertRaisesRegex(SignatureError, "'Test Leaf' is not valid"):
                    self.verify(pkg, at=self.now)

    def test_signing_times_that_do_not_count(self):
        for name, times in {
            "after the end": [self.now - timedelta(days=5)],
            "before the start": [self.long_ago - timedelta(days=5)],
            "in the future": [self.now + timedelta(days=5)],
            "two": [self.gen_time, self.gen_time - timedelta(days=1)],
        }.items():
            with self.subTest(name):
                pkg = self.signed(tsa=None, cms_signing_time=times)
                with self.assertRaisesRegex(SignatureError, "'Test Leaf' is not valid"):
                    self.verify(pkg)

    def test_timestamp_counts_more_than_signing_time(self):
        late = [self.now - timedelta(days=5)]
        self.assertEqual(self.verify(self.signed(cms_signing_time=late)), NAMES)

    def test_timestamp_imprint_over_other_bytes_raises(self):
        pkg = self.signed(tsa_imprint=b"some other signature")
        with self.assertRaisesRegex(
            SignatureError,
            "^Timestamp token is invalid: Timestamp message imprint does not match the signature$",
        ):
            self.verify(pkg)

    def test_timestamp_from_untrusted_tsa_raises(self):
        other = make_chain(OTHER_NAMES, not_before=self.long_ago)
        pkg = self.signed(tsa=make_tsa(other, not_before=self.long_ago))
        with self.assertRaisesRegex(
            SignatureError,
            "^Timestamp token is invalid: Self-signed certificate 'Other Root CA' is not trusted$",
        ):
            self.verify(pkg)

    def test_tsa_without_timestamping_eku_raises(self):
        pkg = self.signed(
            tsa=make_tsa(self.chain, not_before=self.long_ago, timestamping_eku=False)
        )
        with self.assertRaisesRegex(
            SignatureError,
            "^Timestamp token is invalid: Timestamp signer 'Test TSA' is not a timestamping certificate$",
        ):
            self.verify(pkg)

    def test_tsa_not_valid_at_gen_time_raises(self):
        tsa = make_tsa(self.chain, not_before=self.gen_time + timedelta(days=1))
        pkg = self.signed(tsa=tsa)
        with self.assertRaisesRegex(
            SignatureError,
            "^Timestamp token is invalid: Certificate 'Test TSA' is not valid at",
        ):
            self.verify(pkg)

    def test_future_gen_time_raises(self):
        chain = make_chain()
        tsa = make_tsa(chain)
        pkg = self.signed(
            chain=chain,
            tsa=tsa,
            tsa_gen_time=datetime.now(timezone.utc).replace(microsecond=0)
            + timedelta(hours=1),
        )
        with self.assertRaisesRegex(
            SignatureError,
            "^Timestamp token is invalid: Timestamp genTime .* is in the future$",
        ):
            verify_package_signature(pkg, anchors=[chain.root_der])

    def test_gen_time_within_clock_skew_verifies(self):
        chain = make_chain()
        tsa = make_tsa(chain)
        pkg = self.signed(
            chain=chain,
            tsa=tsa,
            tsa_gen_time=datetime.now(timezone.utc).replace(microsecond=0)
            + timedelta(minutes=2),
        )
        self.assertEqual(verify_package_signature(pkg, anchors=[chain.root_der]), NAMES)

    def test_tampered_tst_info_raises(self):
        pkg = self.signed(tsa_tamper=True)
        with self.assertRaisesRegex(
            SignatureError,
            "^Timestamp token is invalid: CMS message digest does not match the timestamp content$",
        ):
            self.verify(pkg)

    def test_explicit_at_overrides_timestamp(self):
        pkg = self.signed()
        with self.assertRaisesRegex(
            SignatureError, "^Certificate 'Test Leaf' is not valid at"
        ):
            self.verify(pkg, at=self.now)
        self.assertEqual(self.verify(pkg, at=self.gen_time), NAMES)

    def test_broken_timestamp_fails_even_with_explicit_at(self):
        pkg = self.signed(tsa_imprint=b"some other signature")
        with self.assertRaisesRegex(SignatureError, "^Timestamp token is invalid"):
            self.verify(pkg, at=self.gen_time)

    def test_two_timestamp_tokens_raise(self):
        pkg = self.signed(tsa_tokens=2)
        with self.assertRaisesRegex(
            SignatureError,
            "^Timestamp token is invalid: CMS signature must have exactly one timestamp token$",
        ):
            self.verify(pkg)


class TestAppleRoots(unittest.TestCase):
    def test_apple_roots_match_pins(self):
        ders = apple_root_ders()
        self.assertEqual(len(ders), 3)
        for der in ders:
            self.assertIn(hashlib.sha256(der).hexdigest(), APPLE_ROOT_SHA256.values())
        self.assertEqual(
            set(apple_roots.APPLE_ROOT_PEMS),
            {"Apple Root CA", "Apple Root CA - G2", "Apple Root CA - G3"},
        )

    @unittest.skipUnless(HAVE_CRYPTO, "cryptography and asn1crypto are not installed")
    def test_known_intermediates_were_issued_by_the_root(self):
        root = pkgsig._load_cert(apple_root_ders()[0])
        self.assertEqual(len(pkgsig._intermediates()), 2)
        for known in pkgsig._intermediates():
            self.assertTrue(pkgsig._issued_by(known, root))

    def test_altered_root_pem_raises(self):
        other_pem = apple_roots.APPLE_ROOT_PEMS["Apple Root CA - G2"]
        with mock.patch.dict(apple_roots.APPLE_ROOT_PEMS, {"Apple Root CA": other_pem}):
            with self.assertRaises(RuntimeError):
                apple_root_ders()

    def test_malformed_root_pem_raises(self):
        with mock.patch.dict(
            apple_roots.APPLE_ROOT_PEMS, {"Apple Root CA": "not a pem"}
        ):
            with self.assertRaises(RuntimeError):
                apple_root_ders()

    @unittest.skipUnless(HAVE_CRYPTO, "cryptography and asn1crypto are not installed")
    def test_altered_root_pem_fails_verification(self):
        other_pem = apple_roots.APPLE_ROOT_PEMS["Apple Root CA - G2"]
        with mock.patch.dict(apple_roots.APPLE_ROOT_PEMS, {"Apple Root CA": other_pem}):
            with self.assertRaisesRegex(SignatureError, "does not match"):
                verify_package_signature(COMPONENT)


if __name__ == "__main__":
    unittest.main()
