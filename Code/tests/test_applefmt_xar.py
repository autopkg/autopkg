#!/usr/local/autopkg/python

import bz2
import hashlib
import io
import os
import shutil
import struct
import tempfile
import unittest
import zlib
from unittest import mock

from autopkglib.applefmt import xar
from autopkglib.applefmt.xar import XarError, XarReader

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "applefmt")
COMPONENT = os.path.join(FIXTURES, "component.pkg")
PRODUCT = os.path.join(FIXTURES, "product.pkg")


CKSUM = '<checksum style="sha1"><offset>0</offset><size>20</size></checksum>'


def sha1(data):
    return hashlib.sha1(data).hexdigest()


def member(
    stored,
    decoded=None,
    size=None,
    encoding="application/x-gzip",
    offset="20",
    length=None,
    size_text=None,
    archived="auto",
    extracted="auto",
):
    """Return a <file> TOC element describing stored bytes in the heap."""
    decoded = stored if decoded is None else decoded
    length = len(stored) if length is None else length
    size_text = (
        str(size if size is not None else len(stored))
        if size_text is None
        else size_text
    )
    arch = f'<archived-checksum style="sha1">{sha1(stored)}</archived-checksum>'
    ext = f'<extracted-checksum style="sha1">{sha1(decoded)}</extracted-checksum>'
    arch = "" if archived is None else arch
    ext = "" if extracted is None else ext
    return (
        '<file id="1"><name>m</name><type>file</type><data>'
        f"<offset>{offset}</offset><length>{length}</length><size>{size_text}</size>"
        f"<encoding style={encoding!r}/>{arch}{ext}</data></file>"
    )


def build_xar(toc_body=None, heap=b"", toc_raw=None, toc_ulen=None, toc_clen=None):
    """Craft a small xar: header, zlib TOC, then a heap that starts with the TOC sha1."""
    if toc_raw is None:
        toc_raw = f"<xar><toc>{CKSUM}{toc_body or ''}</toc></xar>".encode()
    toc = zlib.compress(toc_raw)
    header = struct.pack(
        ">4sHHQQI",
        b"xar!",
        28,
        1,
        len(toc) if toc_clen is None else toc_clen,
        len(toc_raw) if toc_ulen is None else toc_ulen,
        1,
    )
    return header + toc + hashlib.sha1(toc).digest() + heap


class TestXarReader(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="applefmt_xar_")
        self.addCleanup(shutil.rmtree, self.tmpdir, ignore_errors=True)

    def test_checksum_matches(self):
        with XarReader(COMPONENT) as r:
            self.assertEqual(r.checksum_style, "sha1")
            self.assertEqual(r.stored_checksum(), r.computed_checksum())

    def test_damaged_checksum_is_refused(self):
        path = os.path.join(self.tmpdir, "bad.xar")
        data = bytearray(build_xar())
        data[-1] ^= 1
        with open(path, "wb") as f:
            f.write(data)
        with self.assertRaisesRegex(XarError, "TOC checksum does not match"):
            XarReader(path)

    def test_names_as_apple_reads_them(self):
        path = os.path.join(self.tmpdir, "names.xar")
        for name, expected in (
            ("<name> a </name>", " a "),
            ('<name enctype="base64">cmVhbCBuYW1l</name>', "real name"),
            ('<name enctype="base64">!</name>', None),
            ('<name enctype="base64">Li4vYQ==</name>', None),
            ('<name enctype="other">a</name>', None),
        ):
            body = f'<file id="1">{name}<type>symlink</type><link>b </link></file>'
            with self.subTest(name), open(path, "wb") as f:
                f.write(build_xar(body))
                f.flush()
                with XarReader(path) as reader:
                    if expected is None:
                        self.assertRaises(XarError, reader.entries)
                        continue
                    (entry,) = reader.entries()
                self.assertEqual((entry.path, entry.link), (expected, "b "))

    def test_component_entries(self):
        with XarReader(COMPONENT) as r:
            paths = {e.path for e in r.entries()}
        self.assertTrue({"Bom", "Payload", "PackageInfo", "Scripts"} <= paths)

    def test_product_entries_are_nested(self):
        with XarReader(PRODUCT) as r:
            self.assertEqual(r.entry("component.pkg").type, "directory")
            self.assertIn("component.pkg/PackageInfo", {e.path for e in r.entries()})

    def test_entry_missing_raises(self):
        with XarReader(COMPONENT) as r:
            with self.assertRaises(XarError):
                r.entry("nope")

    def test_read_file_decodes(self):
        with XarReader(COMPONENT) as r:
            self.assertIn(b'identifier="com.example.comp"', r.read_file("PackageInfo"))

    def test_read_file_in_product(self):
        with XarReader(PRODUCT) as r:
            self.assertIn(b"installer-gui-script", r.read_file("Distribution"))

    def test_copy_stored_matches_heap(self):
        with XarReader(COMPONENT) as r:
            e = r.entry("Payload")
            out = io.BytesIO()
            r.copy_stored(e, out)
            self.assertEqual(out.getvalue(), r.read_heap(e.data.offset, e.data.length))

    def test_copy_stored_rejects_corrupt_data(self):
        bad = os.path.join(self.tmpdir, "bad.pkg")
        shutil.copy(COMPONENT, bad)
        with XarReader(bad) as r:
            heap_start = r.heap_start
            offset = r.entry("Payload").data.offset
        with open(bad, "r+b") as f:
            f.seek(heap_start + offset)
            byte = f.read(1)
            f.seek(heap_start + offset)
            f.write(bytes([byte[0] ^ 0xFF]))
        with XarReader(bad) as r:
            with self.assertRaisesRegex(XarError, "checksum"):
                r.copy_stored(r.entry("Payload"), io.BytesIO())

    def test_truncated_file_raises(self):
        short = os.path.join(self.tmpdir, "short.pkg")
        with open(COMPONENT, "rb") as f, open(short, "wb") as g:
            g.write(f.read(100))
        with self.assertRaises(XarError):
            with XarReader(short):
                pass

    def test_not_a_xar_raises(self):
        zipish = os.path.join(self.tmpdir, "x.zip")
        with open(zipish, "wb") as f:
            f.write(b"PK\x03\x04" + b"\0" * 100)
        with self.assertRaises(XarError):
            with XarReader(zipish):
                pass

    def test_unsigned_has_no_signatures(self):
        with XarReader(COMPONENT) as r:
            self.assertEqual(r.signatures(), [])

    def write(self, data, name="crafted.pkg"):
        path = os.path.join(self.tmpdir, name)
        with open(path, "wb") as f:
            f.write(data)
        return path

    def test_crafted_valid_archive_reads(self):
        stored = zlib.compress(b"hello")
        path = self.write(build_xar(member(stored, b"hello", size=5), stored))
        with XarReader(path) as r:
            self.assertEqual(r.stored_checksum(), r.computed_checksum())
            self.assertEqual(r.read_file("m"), b"hello")

    def assert_open_fails(self, data):
        with self.assertRaises(XarError):
            XarReader(self.write(data)).close()

    def assert_read_fails(self, data, regex=None):
        with XarReader(self.write(data)) as r:
            with self.assertRaisesRegex(XarError, regex or ""):
                r.read_file("m")

    def test_toc_not_xml(self):
        self.assert_open_fails(build_xar(toc_raw=b"this is not xml"))

    def test_toc_wrong_root(self):
        self.assert_open_fails(build_xar(toc_raw=b"<other><toc/></other>"))

    def test_toc_missing_toc_element(self):
        self.assert_open_fails(build_xar(toc_raw=b"<xar/>"))

    def test_toc_not_zlib(self):
        data = bytearray(build_xar())
        data[28:34] = b"\xff" * 6
        self.assert_open_fails(bytes(data))

    def test_header_toc_ulen_too_small_or_large(self):
        self.assert_open_fails(build_xar(toc_ulen=5))
        self.assert_open_fails(build_xar(toc_ulen=10_000))

    def test_header_toc_clen_past_end(self):
        self.assert_open_fails(build_xar(toc_clen=10_000))

    def test_header_toc_ulen_overflow(self):
        self.assert_open_fails(build_xar(toc_ulen=2**63))
        self.assert_open_fails(build_xar(toc_ulen=2**64 - 1))

    def test_bad_checksum_style(self):
        toc = b'<xar><toc><checksum style="bogus"><offset>0</offset><size>20</size></checksum></toc></xar>'
        self.assert_open_fails(build_xar(toc_raw=toc))

    def test_missing_checksum_element(self):
        self.assert_open_fails(build_xar(toc_raw=b"<xar><toc/></xar>"))

    def test_checksum_range_outside_archive(self):
        # 64 bytes is within the checksum size cap, but the heap holds only 20.
        toc = b'<xar><toc><checksum style="sha1"><offset>0</offset><size>64</size></checksum></toc></xar>'
        with self.assertRaisesRegex(XarError, "outside the archive"):
            XarReader(self.write(build_xar(toc_raw=toc)))

    def test_member_size_overflow(self):
        stored = zlib.compress(b"hello")
        for bad in (str(2**63), str(2**64), "-1", "-2", "-9999999999999999999"):
            with self.subTest(size=bad):
                self.assert_read_fails(
                    build_xar(member(stored, b"hello", size_text=bad), stored)
                )

    def test_member_size_over_cap(self):
        stored = zlib.compress(b"hello")
        self.assert_read_fails(
            build_xar(member(stored, b"hello", size_text=str(2**40)), stored)
        )

    def test_member_size_overflow_bz2(self):
        stored = bz2.compress(b"hello")
        for bad in (str(2**63), "-1", "-2"):
            with self.subTest(size=bad):
                self.assert_read_fails(
                    build_xar(
                        member(
                            stored,
                            b"hello",
                            size_text=bad,
                            encoding="application/x-bzip2",
                        ),
                        stored,
                    )
                )

    def test_member_numeric_fields_invalid(self):
        stored = zlib.compress(b"hello")
        for kwargs in (
            {"size_text": "abc"},
            {"size_text": ""},
            {"offset": "-1"},
            {"offset": "abc"},
            {"offset": "99999"},
            {"length": "-5"},
            {"length": "abc"},
            {"length": "99999"},
        ):
            with self.subTest(**kwargs):
                toc = member(stored, b"hello", **kwargs)
                path = self.write(build_xar(toc, stored))
                with self.assertRaises(XarError):
                    with XarReader(path) as r:
                        r.read_file("m")

    def test_member_size_smaller_than_real(self):
        stored = zlib.compress(b"hello world")
        self.assert_read_fails(
            build_xar(member(stored, b"hello world", size=3), stored)
        )

    def test_member_size_larger_than_real(self):
        stored = zlib.compress(b"hello")
        self.assert_read_fails(build_xar(member(stored, b"hello", size=50), stored))

    def test_member_corrupt_zlib(self):
        stored = b"\x78\x9c" + b"\xde\xad\xbe\xef" * 4
        self.assert_read_fails(
            build_xar(member(stored, b"hello", size=5), stored), "decompress"
        )

    def test_member_corrupt_bz2(self):
        stored = b"BZh9" + b"\xde\xad\xbe\xef" * 4
        toc = member(stored, b"hello", size=5, encoding="application/x-bzip2")
        self.assert_read_fails(build_xar(toc, stored), "decompress")

    def test_member_bz2_reads(self):
        stored = bz2.compress(b"hello")
        toc = member(stored, b"hello", size=5, encoding="application/x-bzip2")
        with XarReader(self.write(build_xar(toc, stored))) as r:
            self.assertEqual(r.read_file("m"), b"hello")

    def test_member_unsupported_encoding(self):
        toc = member(b"abc", size=3, encoding="application/x-lzma")
        self.assert_read_fails(build_xar(toc, b"abc"), "ncoding")

    def test_member_missing_archived_checksum(self):
        stored = zlib.compress(b"hello")
        toc = member(stored, b"hello", size=5, archived=None)
        data = build_xar(toc, stored)
        self.assert_read_fails(data, "checksum")
        with XarReader(self.write(data)) as r:
            with self.assertRaisesRegex(XarError, "checksum"):
                r.copy_stored(r.entry("m"), io.BytesIO())

    def test_member_missing_extracted_checksum(self):
        stored = zlib.compress(b"hello")
        toc = member(stored, b"hello", size=5, extracted=None)
        self.assert_read_fails(build_xar(toc, stored), "checksum")

    def test_checksum_with_its_old_name(self):
        """Packages from before OS X 10.11 or so call it "unarchived"."""
        stored = zlib.compress(b"hello")
        good = member(stored, b"hello", size=5).replace(
            "extracted-checksum", "unarchived-checksum"
        )
        with XarReader(self.write(build_xar(good, stored))) as r:
            self.assertEqual(r.read_file("m"), b"hello")
        bad = good.replace(sha1(b"hello"), "0" * 40)
        self.assert_read_fails(build_xar(bad, stored), "Extracted checksum")

    def test_member_bad_checksum_style(self):
        stored = zlib.compress(b"hello")
        toc = member(stored, b"hello", size=5).replace(
            'style="sha1"', 'style="bogus"', 1
        )
        self.assert_read_fails(build_xar(toc, stored))

    def test_member_extracted_checksum_mismatch(self):
        stored = zlib.compress(b"hello")
        toc = member(stored, b"hello", size=5).replace(
            f'extracted-checksum style="sha1">{sha1(b"hello")}',
            f'extracted-checksum style="sha1">{"0" * 40}',
        )
        self.assert_read_fails(build_xar(toc, stored), "Extracted checksum")

    def test_copy_stored_range_outside_archive(self):
        stored = zlib.compress(b"hello")
        toc = member(stored, b"hello", size=5, length=99999)
        with XarReader(self.write(build_xar(toc, stored))) as r:
            with self.assertRaises(XarError):
                r.copy_stored(r.entry("m"), io.BytesIO())

    def test_signature_with_bad_certificate_encoding(self):
        sig = (
            '<signature style="RSA"><offset>0</offset><size>0</size>'
            "<KeyInfo><X509Data><X509Certificate>!!!</X509Certificate>"
            "</X509Data></KeyInfo></signature>"
        )
        with XarReader(self.write(build_xar(sig))) as r:
            with self.assertRaises(XarError):
                r.signatures()

    def test_unsupported_hash_styles_raise_xar_error(self):
        # shake_* digests need a length, so hexdigest() would raise TypeError.
        stored = zlib.compress(b"hello")
        for style in ("shake_128", "shake_256", "sha384", "blake2b", "none"):
            with self.subTest(style=style):
                toc = member(stored, b"hello", size=5).replace(
                    'style="sha1"', f"style={style!r}"
                )
                with XarReader(self.write(build_xar(toc, stored))) as r:
                    with self.assertRaisesRegex(XarError, "Unsupported checksum"):
                        r.read_file("m")
                    with self.assertRaisesRegex(XarError, "Unsupported checksum"):
                        r.copy_stored(r.entry("m"), io.BytesIO())

    def test_supported_hash_styles_read(self):
        for style in ("md5", "sha1", "sha256", "sha512"):
            with self.subTest(style=style):
                toc = (
                    '<file id="1"><name>m</name><type>file</type><data>'
                    "<offset>20</offset><length>5</length><size>5</size>"
                    '<encoding style="application/octet-stream"/>'
                    f"<archived-checksum style={style!r}>"
                    f"{hashlib.new(style, b'hello').hexdigest()}</archived-checksum>"
                    f"<extracted-checksum style={style!r}>"
                    f"{hashlib.new(style, b'hello').hexdigest()}</extracted-checksum>"
                    "</data></file>"
                )
                with XarReader(self.write(build_xar(toc, b"hello"))) as r:
                    self.assertEqual(r.read_file("m"), b"hello")

    def test_toc_over_decoded_cap_raises(self):
        # An 8 MiB TOC of <file> nodes already costs hundreds of MB to parse, so the TOC gets its own cap, well below the member cap.
        self.assertEqual(xar.MAX_TOC_SIZE, 16 * 1024 * 1024)
        comment = b"<!--" + b"x" * (1024 * 1024) + b"-->"
        toc = b"<xar><toc>" + CKSUM.encode() + comment * 17 + b"</toc></xar>"
        with self.assertRaisesRegex(XarError, "out of range"):
            XarReader(self.write(build_xar(toc_raw=toc))).close()

    def test_toc_compressed_length_over_cap_raises_before_reading(self):
        cap = 16 * 1024 * 1024
        path = self.write(build_xar(toc_clen=cap + 1))
        with open(path, "r+b") as f:
            f.truncate(28 + cap + 1 + 20)
        with self.assertRaisesRegex(XarError, "too large"):
            XarReader(path).close()

    def test_stored_checksum_size_over_cap_raises(self):
        toc = b'<xar><toc><checksum style="sha1"><offset>0</offset><size>65</size></checksum></toc></xar>'
        self.assert_open_fails(build_xar(toc_raw=toc, heap=b"\0" * 45))

    def test_read_file_caps_stored_and_decoded_length(self):
        hi = zlib.compress(b"hi")
        cases = {
            "decoded": (
                member(b"hello", encoding="application/octet-stream"),
                b"hello",
            ),
            "stored": (member(hi, b"hi", size=2), hi),
        }
        for what, (toc, heap) in cases.items():
            with self.subTest(what):
                with XarReader(self.write(build_xar(toc, heap))) as r:
                    with mock.patch.object(xar, "MAX_DECODED_SIZE", 4):
                        with self.assertRaisesRegex(XarError, "out of range"):
                            r.read_file("m")

    def entries_of(self, body):
        with XarReader(self.write(build_xar(body))) as r:
            return [e.path for e in r.entries()]

    def test_hostile_member_names_raise(self):
        def node(name, inner=""):
            return (
                f'<file id="1"><name>{name}</name><type>directory</type>{inner}</file>'
            )

        bad = {
            "empty": node(""),
            "missing": '<file id="1"><type>file</type></file>',
            "slash": node("a/b"),
            "leading slash": node("/etc"),
            "dot": node("."),
            "dotdot": node(".."),
            "nested dotdot": node("d", node("..")),
            "duplicate": node("x") + node("x"),
            "nested duplicate": node("d", node("m") + node("m")),
        }
        for what, body in bad.items():
            with self.subTest(what):
                with self.assertRaisesRegex(XarError, "member"):
                    self.entries_of(body)

    def test_valid_nested_names_read(self):
        def node(name, inner=""):
            return (
                f'<file id="1"><name>{name}</name><type>directory</type>{inner}</file>'
            )

        body = node("d", node("m") + node("..x")) + node("m") + node("d.pkg")
        self.assertEqual(self.entries_of(body), ["d", "d/m", "d/..x", "m", "d.pkg"])


if __name__ == "__main__":
    unittest.main()
