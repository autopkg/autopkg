#!/usr/local/autopkg/python

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from autopkglib.applefmt.product import (
    ProductError,
    build_product_archive,
    read_component,
    rewrite_distribution,
)
from autopkglib.applefmt.xar import SignatureSlot, XarError, XarReader, XarWriter
from lxml import etree

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "applefmt")
COMPONENT = os.path.join(FIXTURES, "component.pkg")
DIST = os.path.join(FIXTURES, "component.dist")
PRODUCT = os.path.join(FIXTURES, "product.pkg")


def canonical(xml):
    """C14N with whitespace-only text removed, so layout differences vanish."""
    parser = etree.XMLParser(remove_blank_text=True, strip_cdata=False)
    root = etree.fromstring(xml, parser)
    for el in root.iter():
        for attr in ("text", "tail"):
            if not (getattr(el, attr) or "").strip():
                setattr(el, attr, None)
    return etree.tostring(root, method="c14n")


class TestXarWriter(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="applefmt_product_")
        self.addCleanup(shutil.rmtree, self.tmpdir, ignore_errors=True)
        self.out = os.path.join(self.tmpdir, "out.pkg")

    def leftovers(self):
        return os.listdir(self.tmpdir)

    def test_writer_round_trip(self):
        with XarWriter(self.out) as w:
            w.add_directory("d")
            w.add_bytes("d/f", b"hello")
        with XarReader(self.out) as r:
            self.assertEqual(r.entry("d").type, "directory")
            self.assertEqual(r.read_file("d/f"), b"hello")
            self.assertEqual(r.stored_checksum(), r.computed_checksum())
            self.assertEqual(r.checksum_style, "sha1")
            with open(self.out, "rb") as f:
                header = f.read(28)
            self.assertEqual(header[:4], b"xar!")
            self.assertEqual(int.from_bytes(header[24:28], "big"), 1)
            self.assertEqual(r.entry("d").user, "root")
            self.assertEqual(r.entry("d").group, "wheel")
        self.assertEqual(self.leftovers(), ["out.pkg"])

    @unittest.skipIf(sys.platform == "win32", "Windows has no POSIX modes")
    def test_output_mode_follows_umask(self):
        old = os.umask(0o022)
        self.addCleanup(os.umask, old)
        with XarWriter(self.out) as w:
            w.add_bytes("a", b"a")
        self.assertEqual(os.stat(self.out).st_mode & 0o777, 0o644)
        os.umask(0o077)
        other = os.path.join(self.tmpdir, "other.pkg")
        with XarWriter(other) as w:
            w.add_bytes("a", b"a")
        self.assertEqual(os.stat(other).st_mode & 0o777, 0o600)

    def test_empty_member_and_modes(self):
        with XarWriter(self.out) as w:
            w.add_bytes("empty", b"", mode=0o755)
        with XarReader(self.out) as r:
            self.assertEqual(r.read_file("empty"), b"")
            self.assertEqual(r.entry("empty").mode, 0o755)

    def test_add_copied_keeps_stored_bytes_and_checksums(self):
        with XarReader(COMPONENT) as src:
            entry = src.entry("Payload")
            with XarWriter(self.out) as w:
                w.add_copied("Payload", src, entry)
            with XarReader(self.out) as r:
                copy = r.entry("Payload")
                self.assertEqual(copy.data.encoding, entry.data.encoding)
                self.assertEqual(copy.data.length, entry.data.length)
                self.assertEqual(copy.data.size, entry.data.size)
                self.assertEqual(
                    copy.data.archived_checksum, entry.data.archived_checksum
                )
                self.assertEqual(
                    copy.data.extracted_checksum, entry.data.extracted_checksum
                )
                self.assertEqual(copy.mode, entry.mode)
                self.assertEqual(
                    r.read_heap(copy.data.offset, copy.data.length),
                    src.read_heap(entry.data.offset, entry.data.length),
                )
                self.assertEqual(r.read_file("Payload"), src.read_file("Payload"))

    def corrupt_component(self):
        bad = os.path.join(self.tmpdir, "bad.pkg")
        shutil.copy(COMPONENT, bad)
        with XarReader(bad) as r:
            where = r.heap_start + r.entry("Payload").data.offset
        with open(bad, "r+b") as f:
            f.seek(where)
            byte = f.read(1)
            f.seek(where)
            f.write(bytes([byte[0] ^ 0xFF]))
        return bad

    def test_add_copied_rejects_corrupt_source_and_removes_output(self):
        bad = self.corrupt_component()
        with XarReader(bad) as src:
            with self.assertRaisesRegex(XarError, "checksum"):
                with XarWriter(self.out) as w:
                    w.add_bytes("first", b"x")
                    w.add_copied("Payload", src, src.entry("Payload"))
        self.assertFalse(os.path.exists(self.out))
        self.assertEqual(self.leftovers(), ["bad.pkg"])

    def test_add_copied_failure_can_be_handled(self):
        bad = self.corrupt_component()
        with XarReader(bad) as src, XarWriter(self.out) as w:
            with self.assertRaises(XarError):
                w.add_copied("Payload", src, src.entry("Payload"))
            w.add_bytes("ok", b"fine")
        with XarReader(self.out) as r:
            self.assertEqual([e.path for e in r.entries()], ["ok"])
            self.assertEqual(r.read_file("ok"), b"fine")

    def test_add_copied_directory_entry_raises(self):
        with XarReader(PRODUCT) as src:
            with self.assertRaises(XarError):
                with XarWriter(self.out) as w:
                    w.add_copied("x", src, src.entry("component.pkg"))
        self.assertFalse(os.path.exists(self.out))

    def test_with_block_error_removes_output(self):
        with self.assertRaises(RuntimeError):
            with XarWriter(self.out) as w:
                w.add_bytes("a", b"a")
                raise RuntimeError("boom")
        self.assertEqual(self.leftovers(), [])

    def test_hostile_paths_raise_xar_error(self):
        for path in ("", "/abs", "a//b", "../x", "a/./b", "a/..", "no/parent"):
            with self.subTest(path=path):
                with self.assertRaises(XarError):
                    with XarWriter(self.out) as w:
                        w.add_bytes(path, b"x")
                self.assertEqual(self.leftovers(), [])

    def test_bad_names_raise_xar_error(self):
        with self.assertRaises(XarError):
            with XarWriter(self.out) as w:
                w.add_bytes("bad\x00name", b"x")
        self.assertEqual(self.leftovers(), [])

    def test_duplicate_path_raises(self):
        with self.assertRaisesRegex(XarError, "Duplicate"):
            with XarWriter(self.out) as w:
                w.add_directory("d")
                w.add_directory("d")
        self.assertEqual(self.leftovers(), [])

    def test_unwritable_directory_raises_xar_error(self):
        with self.assertRaises(XarError):
            XarWriter(os.path.join(self.tmpdir, "missing", "out.pkg"))

    def test_invalid_slot_raises(self):
        with self.assertRaises(XarError):
            XarWriter(self.out, [SignatureSlot("bogus", "RSA", 8)])
        with self.assertRaises(XarError):
            XarWriter(self.out, [SignatureSlot("signature", "RSA", 0)])
        self.assertEqual(self.leftovers(), [])

    def test_signature_slots_filled_by_sign(self):
        slots = [
            SignatureSlot("signature", "RSA", 8, [b"cert-one", b"cert-two"]),
            SignatureSlot("x-signature", "CMS", 4, [b"cms-cert"]),
        ]
        seen = []

        def sign(checksum):
            seen.append(checksum)
            return [b"A" * 8, b"B" * 4]

        w = XarWriter(self.out, slots)
        w.add_bytes("f", b"data")
        w.close(sign=sign)
        with XarReader(self.out) as r:
            self.assertEqual(seen, [r.computed_checksum()])
            self.assertEqual(r.stored_checksum(), r.computed_checksum())
            first, second = r.signatures()
            self.assertEqual((first.kind, first.style), ("signature", "RSA"))
            self.assertEqual(first.certificates, [b"cert-one", b"cert-two"])
            self.assertEqual((second.kind, second.style), ("x-signature", "CMS"))
            self.assertEqual(second.certificates, [b"cms-cert"])
            self.assertEqual(r.read_heap(first.offset, first.size), b"A" * 8)
            self.assertEqual(r.read_heap(second.offset, second.size), b"B" * 4)
            self.assertEqual(r.read_file("f"), b"data")

    def test_bad_signer_output_raises_and_removes_output(self):
        slots = [SignatureSlot("signature", "RSA", 8)]
        for blobs in ([], [b"short"], [b"A" * 8, b"A" * 8], ["A" * 8], None):
            with self.subTest(blobs=blobs):
                w = XarWriter(self.out, slots)
                w.add_bytes("f", b"data")
                with self.assertRaises(XarError):
                    w.close(sign=lambda checksum, b=blobs: b)
                self.assertEqual(self.leftovers(), [])

    def test_slots_without_signer_raises(self):
        w = XarWriter(self.out, [SignatureSlot("signature", "RSA", 8)])
        with self.assertRaises(XarError):
            w.close()
        self.assertEqual(self.leftovers(), [])

    def test_signer_exception_removes_output(self):
        w = XarWriter(self.out, [SignatureSlot("signature", "RSA", 8)])

        def sign(checksum):
            raise RuntimeError("no key")

        with self.assertRaises(RuntimeError):
            w.close(sign=sign)
        self.assertEqual(self.leftovers(), [])

    def test_use_after_close_raises(self):
        w = XarWriter(self.out)
        w.close()
        with self.assertRaises(XarError):
            w.add_bytes("a", b"a")
        with self.assertRaises(XarError):
            w.close()
        self.assertTrue(os.path.exists(self.out))

    def test_write_failure_raises_xar_error(self):
        w = XarWriter(self.out)
        w.add_bytes("a", b"a")
        with mock.patch("autopkglib.applefmt.xar.os.replace", side_effect=OSError("x")):
            with self.assertRaises(XarError):
                w.close()
        self.assertEqual(self.leftovers(), [])

    def test_heap_flush_failure_raises_xar_error(self):
        w = XarWriter(self.out)
        w.add_bytes("a", b"a")
        heap = mock.Mock(wraps=w._heap)
        heap.flush.side_effect = OSError(28, "No space left on device")
        w._heap = heap
        with self.assertRaisesRegex(XarError, "No space"):
            w.close()
        self.assertEqual(self.leftovers(), [])

    def test_aborted_write_keeps_preexisting_output(self):
        with open(self.out, "wb") as f:
            f.write(b"previous build")
        with self.assertRaises(RuntimeError):
            with XarWriter(self.out) as w:
                w.add_bytes("a", b"a")
                raise RuntimeError("boom")
        w = XarWriter(self.out, [SignatureSlot("signature", "RSA", 8)])
        with self.assertRaises(XarError):
            w.close()
        with open(self.out, "rb") as f:
            self.assertEqual(f.read(), b"previous build")
        self.assertEqual(self.leftovers(), ["out.pkg"])


class TestProduct(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="applefmt_product_")
        self.addCleanup(shutil.rmtree, self.tmpdir, ignore_errors=True)

    def component(self):
        return read_component(COMPONENT)

    def dist_bytes(self):
        with open(DIST, "rb") as f:
            return f.read()

    def test_read_component(self):
        comp = self.component()
        self.assertEqual(comp.name, "component.pkg")
        self.assertEqual(comp.identifier, "com.example.comp")
        self.assertEqual(comp.version, "1.0")
        self.assertEqual(comp.install_kbytes, 1)
        self.assertEqual(comp.bundle_version.tag, "bundle-version")

    def test_read_component_errors(self):
        junk = os.path.join(self.tmpdir, "junk.pkg")
        with open(junk, "wb") as f:
            f.write(b"not a xar")
        with self.assertRaises(ProductError):
            read_component(junk)
        with self.assertRaises(ProductError):
            read_component(os.path.join(self.tmpdir, "missing.pkg"))
        out = os.path.join(self.tmpdir, "no-info.pkg")
        with XarWriter(out) as w:
            w.add_bytes("Other", b"x")
        with self.assertRaises(ProductError):
            read_component(out)
        for name, body in (
            ("garbage", b"<pkg-info"),
            ("root", b"<other/>"),
            ("ident", b"<pkg-info/>"),
            (
                "kbytes",
                b'<pkg-info identifier="a"><payload installKBytes="x"/></pkg-info>',
            ),
            (
                "neg",
                b'<pkg-info identifier="a"><payload installKBytes="-1"/></pkg-info>',
            ),
            (
                "doctype",
                b'<!DOCTYPE pkg-info [<!ENTITY a "b">]><pkg-info identifier="a"/>',
            ),
        ):
            with self.subTest(name=name):
                path = os.path.join(self.tmpdir, f"{name}.pkg")
                with XarWriter(path) as w:
                    w.add_bytes("PackageInfo", body)
                with self.assertRaises(ProductError):
                    read_component(path)

    def test_rewrite_distribution_matches_productbuild(self):
        out = rewrite_distribution(self.dist_bytes(), [self.component()])
        with XarReader(PRODUCT) as r:
            expected = r.read_file("Distribution")
        self.assertEqual(canonical(out), canonical(expected))
        self.assertTrue(out.startswith(b"<?xml"))

    def test_rewrite_keeps_cdata_script(self):
        dist = (
            b"<installer-gui-script minSpecVersion='1'>"
            b"<script><![CDATA[ if (a < b && c) { return true; } ]]></script>"
            b"<pkg-ref id='x'>component.pkg</pkg-ref></installer-gui-script>"
        )
        out = rewrite_distribution(dist, [self.component()])
        self.assertIn(b"<![CDATA[ if (a < b && c) { return true; } ]]>", out)

    def test_rewrite_rejects_missing_component(self):
        dist = b"<installer-gui-script><pkg-ref id='x'>other.pkg</pkg-ref></installer-gui-script>"
        with self.assertRaisesRegex(ProductError, "other.pkg"):
            rewrite_distribution(dist, [self.component()])

    def test_rewrite_ignores_unnamed_components_and_urls(self):
        dist = (
            b"<installer-gui-script>"
            b"<pkg-ref id='x'>https://example.com/y.pkg</pkg-ref>"
            b"<pkg-ref id='w'/></installer-gui-script>"
        )
        out = rewrite_distribution(dist, [self.component()])
        self.assertEqual(canonical(out), canonical(dist))

    def test_rewrite_embeds_component_already_written_with_hash(self):
        dist = b"<installer-gui-script><pkg-ref id='i'>#component.pkg</pkg-ref></installer-gui-script>"
        out = etree.fromstring(rewrite_distribution(dist, [self.component()]))
        ref = out.find("pkg-ref[@id='i']")
        self.assertEqual(ref.text, "#component.pkg")
        self.assertEqual(ref.get("installKBytes"), "1")
        self.assertIsNotNone(out.find("pkg-ref[@id='com.example.comp']/bundle-version"))
        built = os.path.join(self.tmpdir, "built.pkg")
        hashed = os.path.join(self.tmpdir, "hashed.dist")
        with open(hashed, "wb") as f:
            f.write(dist)
        build_product_archive(hashed, [COMPONENT], built)
        with XarReader(built) as r:
            self.assertEqual(r.entry("component.pkg").type, "directory")

    def test_names_are_urls(self):
        """The references are the ones that productbuild writes for these names."""
        for name, texts, reference in (
            ("My App.pkg", ("My App.pkg", "My%20App.pkg", "#My%20App.pkg"), "My%20App"),
            ("A%20B.pkg", ("A%2520B.pkg",), "A%2520B"),
            ("a+b&c.pkg", ("a+b&amp;c.pkg",), "a+b&c"),
        ):
            package = os.path.join(self.tmpdir, name)
            shutil.copy(COMPONENT, package)
            for text in texts:
                with self.subTest(text):
                    dist = os.path.join(self.tmpdir, "named.dist")
                    with open(dist, "w") as f:
                        f.write(
                            "<installer-gui-script><pkg-ref id='i'>"
                            f"{text}</pkg-ref></installer-gui-script>"
                        )
                    built = os.path.join(self.tmpdir, "built.pkg")
                    build_product_archive(dist, [package], built)
                    with XarReader(built) as reader:
                        self.assertEqual(reader.entry(name).type, "directory")
                        out = etree.fromstring(reader.read_file("Distribution"))
                    ref = out.find("pkg-ref[@id='i']")
                    self.assertEqual(ref.text, f"#{reference}.pkg")

    def test_rewrite_rejects_missing_component_written_with_hash(self):
        dist = b"<installer-gui-script><pkg-ref id='z'>#already.pkg</pkg-ref></installer-gui-script>"
        with self.assertRaisesRegex(ProductError, "already.pkg"):
            rewrite_distribution(dist, [self.component()])

    def test_rewrite_keeps_existing_bundle_version(self):
        dist = (
            b"<installer-gui-script>"
            b"<pkg-ref id='com.example.comp' updateKBytes='9'>component.pkg</pkg-ref>"
            b"<pkg-ref id='com.example.comp'><bundle-version>"
            b"<bundle id='b'/></bundle-version></pkg-ref></installer-gui-script>"
        )
        out = etree.fromstring(rewrite_distribution(dist, [self.component()]))
        refs = out.findall("pkg-ref")
        self.assertEqual(len(refs), 2)
        self.assertEqual(refs[0].get("updateKBytes"), "9")
        self.assertEqual(refs[0].get("installKBytes"), "1")
        self.assertIsNotNone(refs[1].find("bundle-version/bundle"))

    def test_rewrite_copies_component_bundle_version(self):
        comp = self.component()
        comp.bundle_version = etree.fromstring(
            b"<bundle-version><bundle id='q'/></bundle-version>"
        )
        dist = b"<installer-gui-script><pkg-ref id='i'>component.pkg</pkg-ref></installer-gui-script>"
        out = etree.fromstring(rewrite_distribution(dist, [comp]))
        self.assertEqual(
            out.find("pkg-ref[@id='com.example.comp']/bundle-version/bundle").get("id"),
            "q",
        )

    def test_rewrite_rejects_bad_input(self):
        comp = self.component()
        for dist in (
            b"<unclosed",
            b"<other/>",
            b'<!DOCTYPE a [<!ENTITY e "x">]><installer-gui-script/>',
        ):
            with self.subTest(dist=dist):
                with self.assertRaises(ProductError):
                    rewrite_distribution(dist, [comp])
        dist = b"<installer-gui-script/>"
        with self.assertRaisesRegex(ProductError, "component.pkg"):
            rewrite_distribution(dist, [comp, comp])

    def test_rewrite_does_not_resolve_entities(self):
        dist = b"<installer-gui-script><title>a &amp; b</title></installer-gui-script>"
        self.assertIn(b"a &amp; b", rewrite_distribution(dist, []))

    def test_build_product_archive_layout(self):
        out = os.path.join(self.tmpdir, "built.pkg")
        build_product_archive(DIST, [COMPONENT], out)
        with XarReader(out) as built, XarReader(COMPONENT) as src:
            paths = {e.path for e in built.entries()}
            for want in (
                "Distribution",
                "component.pkg",
                "component.pkg/Bom",
                "component.pkg/Payload",
                "component.pkg/PackageInfo",
                "component.pkg/Scripts",
            ):
                self.assertIn(want, paths)
            for entry in src.entries():
                copy = built.entry(f"component.pkg/{entry.path}")
                self.assertEqual(copy.type, entry.type)
                if entry.data:
                    self.assertEqual(
                        copy.data.archived_checksum, entry.data.archived_checksum
                    )
                    self.assertEqual(
                        built.read_file(copy.path), src.read_file(entry.path)
                    )
            with open(DIST, "rb") as f:
                expected = rewrite_distribution(f.read(), [read_component(COMPONENT)])
            self.assertEqual(built.read_file("Distribution"), expected)
            self.assertEqual(built.stored_checksum(), built.computed_checksum())

    def test_build_leaves_unnamed_components_out(self):
        other = os.path.join(self.tmpdir, "other.pkg")
        shutil.copy(COMPONENT, other)
        out = os.path.join(self.tmpdir, "built.pkg")
        build_product_archive(DIST, [COMPONENT, other], out)
        with XarReader(out) as r:
            self.assertFalse([e for e in r.entries() if e.path.startswith("other.pkg")])

    def test_build_failure_leaves_no_output(self):
        out = os.path.join(self.tmpdir, "built.pkg")
        missing = os.path.join(self.tmpdir, "nope.dist")
        with self.assertRaises(ProductError):
            build_product_archive(missing, [COMPONENT], out)
        with self.assertRaises(ProductError):
            build_product_archive(DIST, [os.path.join(self.tmpdir, "nope.pkg")], out)
        bad_dist = os.path.join(self.tmpdir, "bad.dist")
        with open(bad_dist, "wb") as f:
            f.write(b"<installer-gui-script><pkg-ref id='a'>zzz.pkg</pkg-ref>")
        with self.assertRaises(ProductError):
            build_product_archive(bad_dist, [COMPONENT], out)
        self.assertEqual(os.listdir(self.tmpdir), ["bad.dist"])

    def test_build_with_corrupt_component_leaves_no_output(self):
        bad = os.path.join(self.tmpdir, "component.pkg")
        shutil.copy(COMPONENT, bad)
        with XarReader(bad) as r:
            where = r.heap_start + r.entry("Payload").data.offset
        with open(bad, "r+b") as f:
            f.seek(where)
            byte = f.read(1)
            f.seek(where)
            f.write(bytes([byte[0] ^ 0xFF]))
        out = os.path.join(self.tmpdir, "built.pkg")
        with self.assertRaises(XarError):
            build_product_archive(DIST, [bad], out)
        self.assertFalse(os.path.exists(out))
        self.assertEqual(sorted(os.listdir(self.tmpdir)), ["component.pkg"])

    def test_build_refuses_non_file_members(self):
        comp = os.path.join(self.tmpdir, "link.pkg")
        with XarWriter(comp) as w:
            w.add_bytes("PackageInfo", b'<pkg-info identifier="l" version="1"/>')
        with XarReader(comp) as r:
            entry = r.entry("PackageInfo")
        entry.type = "symlink"
        dist = os.path.join(self.tmpdir, "l.dist")
        with open(dist, "wb") as f:
            f.write(
                b"<installer-gui-script><pkg-ref id='l'>link.pkg</pkg-ref></installer-gui-script>"
            )
        out = os.path.join(self.tmpdir, "built.pkg")
        with mock.patch.object(XarReader, "entries", return_value=[entry]):
            with self.assertRaisesRegex(ProductError, "symlink"):
                build_product_archive(dist, [comp], out)
        self.assertFalse(os.path.exists(out))

    @unittest.skipUnless(sys.platform == "darwin", "needs macOS installer tools")
    def test_macos_tools_accept_built_product(self):
        out = os.path.join(self.tmpdir, "built.pkg")
        build_product_archive(DIST, [COMPONENT], out)
        expand = os.path.join(self.tmpdir, "x")
        subprocess.run(["pkgutil", "--expand", out, expand], check=True)
        # The fixture dist has no title, so compare with what productbuild's own archive prints rather than expecting a title.
        outputs = [
            subprocess.run(
                ["installer", "-pkginfo", "-pkg", pkg],
                check=True,
                capture_output=True,
                text=True,
            )
            for pkg in (out, PRODUCT)
        ]
        self.assertEqual(outputs[0].stdout, outputs[1].stdout)
        self.assertEqual(outputs[0].stderr, outputs[1].stderr)


if __name__ == "__main__":
    unittest.main()
