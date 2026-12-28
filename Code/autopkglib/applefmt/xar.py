#!/usr/local/autopkg/python
"""A pure-Python reader and writer for the xar format used by flat installer packages.

Every parse, decompression, range and write error is reported as XarError.
"""

import base64
import bz2
import hashlib
import io
import os
import struct
import tempfile
import zlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import BinaryIO

from lxml import etree

XAR_MAGIC = b"xar!"
_HEADER = struct.Struct(">4sHHQQI")
_CHUNK = 1024 * 1024
_CKSUM_NONE, _CKSUM_SHA1, _CKSUM_MD5, _CKSUM_NAMED = 0, 1, 2, 3
MAX_DECODED_SIZE = 64 * 1024 * 1024
# Parsing a TOC costs far more memory than its size, so it has a lower cap.
MAX_TOC_SIZE = 16 * 1024 * 1024
MAX_CHECKSUM_SIZE = 64
_SIGNATURE_KINDS = ("signature", "x-signature")
# shake_* digests need a length, and nothing else is used by xar tools.
_HASH_STYLES = ("md5", "sha1", "sha256", "sha512")


class XarError(Exception):
    """Raised for any malformed, truncated or inconsistent xar archive."""


@dataclass
class XarData:
    """Location and checksums of one member's data in the heap."""

    offset: int
    length: int
    size: int
    encoding: str
    archived_checksum: tuple[str, str]
    extracted_checksum: tuple[str, str]


@dataclass
class XarEntry:
    """One <file> element of the table of contents."""

    id: int
    path: str
    name: str
    type: str
    mode: int
    uid: int
    gid: int
    user: str
    group: str
    data: XarData | None
    link: str = ""


@dataclass
class XarSignature:
    """A <signature> or <x-signature> element."""

    kind: str
    style: str
    offset: int
    size: int
    certificates: list[bytes] = field(default_factory=list)


def _local(element) -> str:
    """Return an element's tag without any XML namespace."""
    tag = element.tag
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _child(element, name: str):
    for child in element:
        if _local(child) == name:
            return child
    return None


def _text(element, name: str, default: str = "") -> str:
    child = _child(element, name)
    if child is None or child.text is None:
        return default
    return child.text.strip()


def _name(element, name: str) -> str:
    """Return a file's name or what a link leads to, with any spaces around it."""
    child = _child(element, name)
    if child is None or child.text is None:
        return ""
    encoding = child.get("enctype")
    if encoding == "base64":
        try:
            return base64.b64decode(child.text).decode()
        except ValueError as err:
            raise XarError(f"Invalid {name} in table of contents: {err}") from err
    if encoding:
        raise XarError(f"Unsupported encoding of a {name}: {encoding!r}")
    return child.text


def _int(value: str, what: str, base: int = 10) -> int:
    """Parse a non-negative integer from the table of contents."""
    try:
        number = int(value, base)
    except ValueError:
        raise XarError(f"Invalid {what} in table of contents: {value!r}") from None
    if number < 0:
        raise XarError(f"Negative {what} in table of contents: {value!r}")
    return number


def _check_decoded_size(expected: int, what: str, limit: int | None = None) -> None:
    """Refuse declared sizes that are negative or unreasonably large."""
    if limit is None:
        limit = MAX_DECODED_SIZE
    if not 0 <= expected <= limit:
        raise XarError(f"Declared size of {what} is out of range: {expected}")


def _hasher(style: str):
    if style not in _HASH_STYLES:
        raise XarError(f"Unsupported checksum style: {style!r}")
    try:
        return hashlib.new(style)
    except ValueError:
        raise XarError(f"Unsupported checksum style: {style!r}") from None


class XarReader:
    """Read the table of contents and members of a xar archive."""

    def __init__(self, path: str):
        self.path = path
        try:
            self._fh = open(path, "rb")
        except OSError as err:
            raise XarError(f"Cannot open {path}: {err}") from err
        try:
            self._load()
        except BaseException:
            self._fh.close()
            raise
        self._entries: list[XarEntry] | None = None

    def __enter__(self) -> "XarReader":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def close(self) -> None:
        self._fh.close()

    def _load(self) -> None:
        self._fh.seek(0, 2)
        self._file_size = self._fh.tell()
        self._fh.seek(0)
        raw = self._fh.read(_HEADER.size)
        if len(raw) < _HEADER.size:
            raise XarError("File is too short to be a xar archive")
        magic, header_size, _version, toc_clen, toc_ulen, cksum_alg = _HEADER.unpack(
            raw
        )
        if magic != XAR_MAGIC:
            raise XarError("Not a xar archive: bad magic")
        if header_size < _HEADER.size:
            raise XarError("Invalid xar header size")
        self._header_checksum_name = ""
        if cksum_alg == _CKSUM_NAMED:
            extra = self._fh.read(header_size - _HEADER.size)
            self._header_checksum_name = extra.split(b"\0", 1)[0].decode(
                "ascii", "replace"
            )
        if toc_clen > MAX_TOC_SIZE:
            raise XarError(f"Compressed table of contents is too large: {toc_clen}")
        self.heap_start = header_size + toc_clen
        if self.heap_start > self._file_size:
            raise XarError("Truncated xar archive: table of contents is cut off")
        self._fh.seek(header_size)
        self.toc_compressed = self._fh.read(toc_clen)
        self.toc_xml = self._inflate(
            self.toc_compressed, toc_ulen, "table of contents", MAX_TOC_SIZE
        )
        if len(self.toc_xml) != toc_ulen:
            raise XarError("Table of contents length does not match the header")
        self._toc = self._parse_toc(self.toc_xml)
        self._parse_checksum(cksum_alg)

    @staticmethod
    def _inflate(data: bytes, expected: int, what: str, limit: int):
        """Inflate a zlib stream, refusing to exceed the expected size."""
        _check_decoded_size(expected, what, limit)
        d = zlib.decompressobj()
        try:
            out = d.decompress(data, expected + 1)
        except (zlib.error, OverflowError, ValueError) as err:
            raise XarError(f"Cannot decompress {what}: {err}") from err
        if len(out) > expected:
            raise XarError(f"{what} is larger than its declared size")
        return out

    @staticmethod
    def _parse_toc(xml: bytes):
        parser = etree.XMLParser(
            resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False
        )
        try:
            root = etree.fromstring(xml, parser)
        except etree.XMLSyntaxError as err:
            raise XarError(f"Cannot parse table of contents: {err}") from err
        if _local(root) != "xar":
            raise XarError("Table of contents has no <xar> root")
        toc = _child(root, "toc")
        if toc is None:
            raise XarError("Table of contents has no <toc> element")
        return toc

    def _parse_checksum(self, cksum_alg: int) -> None:
        node = _child(self._toc, "checksum")
        if node is None:
            raise XarError("Table of contents has no checksum")
        style = (node.get("style") or "").lower()
        expected = {
            _CKSUM_NONE: "none",
            _CKSUM_SHA1: "sha1",
            _CKSUM_MD5: "md5",
            _CKSUM_NAMED: self._header_checksum_name.lower(),
        }.get(cksum_alg)
        if expected is None or style != expected:
            raise XarError("Checksum style does not match the xar header")
        self.checksum_style = style
        self._checksum_offset = _int(_text(node, "offset", "0"), "checksum offset")
        self._checksum_size = _int(_text(node, "size", "0"), "checksum size")
        if self._checksum_size > MAX_CHECKSUM_SIZE:
            raise XarError(f"TOC checksum is too large: {self._checksum_size} bytes")
        if style != "none" and self.stored_checksum() != self.computed_checksum():
            raise XarError("TOC checksum does not match the table of contents")

    def stored_checksum(self) -> bytes:
        """Return the TOC checksum as stored in the heap."""
        return self.read_heap(self._checksum_offset, self._checksum_size)

    def computed_checksum(self) -> bytes:
        """Hash the compressed TOC with the archive's checksum style."""
        h = _hasher(self.checksum_style)
        h.update(self.toc_compressed)
        return h.digest()

    def read_heap(self, offset: int, size: int) -> bytes:
        """Read size bytes at a heap-relative offset."""
        self._check_range(offset, size)
        self._fh.seek(self.heap_start + offset)
        data = self._fh.read(size)
        if len(data) != size:
            raise XarError("Truncated xar archive: heap data is cut off")
        return data

    def _check_range(self, offset: int, size: int) -> None:
        if offset < 0 or size < 0 or self.heap_start + offset + size > self._file_size:
            raise XarError("Heap range lies outside the archive")

    def entries(self) -> list[XarEntry]:
        """Return every file, directory and link in TOC order."""
        if self._entries is None:
            found: list[XarEntry] = []
            self._walk(self._toc, "", found, set())
            self._entries = found
        return self._entries

    def _walk(self, parent, prefix: str, found: list[XarEntry], seen: set) -> None:
        for node in parent:
            if _local(node) != "file":
                continue
            name = _name(node, "name")
            path = f"{prefix}{name}"
            if name in ("", ".", "..") or "/" in name:
                raise XarError(f"Invalid member name {path!r}")
            if path in seen:
                raise XarError(f"Duplicate member path {path!r}")
            seen.add(path)
            found.append(
                XarEntry(
                    id=_int(node.get("id", "0"), "file id"),
                    path=path,
                    name=name,
                    type=_text(node, "type"),
                    mode=_int(_text(node, "mode", "0"), "mode", 8),
                    uid=_int(_text(node, "uid", "0"), "uid"),
                    gid=_int(_text(node, "gid", "0"), "gid"),
                    user=_text(node, "user"),
                    group=_text(node, "group"),
                    data=self._parse_data(node),
                    link=_name(node, "link"),
                )
            )
            self._walk(node, f"{path}/", found, seen)

    @staticmethod
    def _parse_data(node) -> XarData | None:
        data = _child(node, "data")
        if data is None:
            return None
        enc = _child(data, "encoding")

        def checksum(*names: str) -> tuple[str, str]:
            found = (_child(data, name) for name in names)
            el = next((child for child in found if child is not None), None)
            if el is None:
                return ("", "")
            return ((el.get("style") or "").lower(), (el.text or "").strip().lower())

        return XarData(
            offset=_int(_text(data, "offset", "0"), "data offset"),
            length=_int(_text(data, "length", "0"), "data length"),
            size=_int(_text(data, "size", "0"), "data size"),
            encoding=(enc.get("style") if enc is not None else "")
            or "application/octet-stream",
            archived_checksum=checksum("archived-checksum"),
            extracted_checksum=checksum("extracted-checksum", "unarchived-checksum"),
        )

    def entry(self, path: str) -> XarEntry:
        """Return the entry at a slash-joined path."""
        for e in self.entries():
            if e.path == path:
                return e
        raise XarError(f"No such entry in archive: {path}")

    def signatures(self) -> list[XarSignature]:
        """Return the <signature> and <x-signature> elements, if any."""
        found = []
        for node in self._toc:
            kind = _local(node)
            if kind not in _SIGNATURE_KINDS:
                continue
            certs = []
            for cert in node.iter():
                if _local(cert) != "X509Certificate":
                    continue
                try:
                    certs.append(
                        base64.b64decode(
                            "".join((cert.text or "").split()), validate=True
                        )
                    )
                except ValueError as err:
                    raise XarError(f"Invalid certificate encoding: {err}") from err
            found.append(
                XarSignature(
                    kind=kind,
                    style=node.get("style") or "",
                    offset=_int(_text(node, "offset", "0"), "signature offset"),
                    size=_int(_text(node, "size", "0"), "signature size"),
                    certificates=certs,
                )
            )
        return found

    def copy_stored(self, entry: XarEntry, out: BinaryIO) -> None:
        """Stream a member's stored bytes to out, then verify the archived checksum.

        Bytes are written before the check finishes.
        If XarError is raised, callers must discard the output.
        """
        data = self._require_data(entry)
        style, expected = data.archived_checksum
        if not style or not expected:
            raise XarError(f"{entry.path} has no archived checksum to verify")
        h = _hasher(style)
        self._check_range(data.offset, data.length)
        self._fh.seek(self.heap_start + data.offset)
        remaining = data.length
        while remaining:
            chunk = self._fh.read(min(_CHUNK, remaining))
            if not chunk:
                raise XarError("Truncated xar archive: heap data is cut off")
            h.update(chunk)
            out.write(chunk)
            remaining -= len(chunk)
        if h.hexdigest() != expected:
            raise XarError(f"Archived checksum mismatch for {entry.path}")

    def extract(self, entry: XarEntry, out: BinaryIO) -> None:
        """Stream a member's decoded contents to out, verifying both checksums.

        Bytes are written before the checks finish.
        If XarError is raised, callers must discard the output.
        """
        data = entry.data
        if data is None:
            return
        for label, (style, expected) in (
            ("archived", data.archived_checksum),
            ("extracted", data.extracted_checksum),
        ):
            if not style or not expected:
                raise XarError(f"{entry.path} has no {label} checksum to verify")
        stored_hash = _hasher(data.archived_checksum[0])
        decoded_hash = _hasher(data.extracted_checksum[0])
        decode = self._stream_decoder(data.encoding, entry.path)
        self._check_range(data.offset, data.length)
        self._fh.seek(self.heap_start + data.offset)
        remaining, written = data.length, 0
        while remaining:
            chunk = self._fh.read(min(_CHUNK, remaining))
            if not chunk:
                raise XarError("Truncated xar archive: heap data is cut off")
            remaining -= len(chunk)
            stored_hash.update(chunk)
            for piece in decode(chunk):
                written += len(piece)
                if written > data.size:
                    raise XarError(f"{entry.path} is larger than its declared size")
                decoded_hash.update(piece)
                out.write(piece)
        if written != data.size:
            raise XarError(f"Decoded size of {entry.path} does not match the TOC")
        if stored_hash.hexdigest() != data.archived_checksum[1]:
            raise XarError(f"Archived checksum mismatch for {entry.path}")
        if decoded_hash.hexdigest() != data.extracted_checksum[1]:
            raise XarError(f"Extracted checksum mismatch for {entry.path}")

    @staticmethod
    def _stream_decoder(encoding: str, path: str):
        """Return a function that turns a stored chunk into decoded pieces."""
        if encoding == "application/octet-stream":
            return lambda chunk: (chunk,)
        if encoding == "application/x-gzip":
            inflate = zlib.decompressobj()

            def decode(chunk):
                while chunk:
                    yield inflate.decompress(chunk, _CHUNK)
                    chunk = inflate.unconsumed_tail
                yield inflate.flush()

        elif encoding == "application/x-bzip2":
            bunzip = bz2.BZ2Decompressor()

            def decode(chunk):
                yield bunzip.decompress(chunk, _CHUNK)
                while not bunzip.needs_input and not bunzip.eof:
                    yield bunzip.decompress(b"", _CHUNK)

        else:
            raise XarError(f"Unsupported encoding for {path}: {encoding}")

        def checked(chunk):
            try:
                yield from decode(chunk)
            except (zlib.error, OSError, EOFError, ValueError) as err:
                raise XarError(f"Cannot decompress {path}: {err}") from err

        return checked

    @staticmethod
    def _require_data(entry: XarEntry) -> XarData:
        if entry.data is None:
            raise XarError(f"{entry.path} has no data")
        return entry.data

    def read_file(self, path: str) -> bytes:
        """Return a member's decoded contents. Meant for small members."""
        entry = self.entry(path)
        data = self._require_data(entry)
        _check_decoded_size(data.length, f"stored {path}")
        _check_decoded_size(data.size, path)
        decoded = io.BytesIO()
        self.extract(entry, decoded)
        return decoded.getvalue()


@dataclass
class SignatureSlot:
    """A reserved signature in the heap, filled in when the archive is closed."""

    kind: str
    style: str
    size: int
    certificates: list[bytes] = field(default_factory=list)


_EPOCH = "1970-01-01T00:00:00Z"
_DSIG = "http://www.w3.org/2000/09/xmldsig#"
_SHA1_SIZE = 20


def _current_umask() -> int:
    """Read the process umask, restoring it immediately."""
    mask = os.umask(0)
    try:
        return mask
    finally:
        os.umask(mask)


def _check_member_path(path: str) -> list[str]:
    """Split a slash-joined member path, refusing anything unsafe to extract."""
    parts = path.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise XarError(f"Invalid member path: {path!r}")
    return parts


class XarWriter:
    """Write a xar archive with a sha1 checksum and optional signature slots.

    Member data goes to a temporary heap file next to the output.
    close() assembles header, table of contents, checksum, signatures and heap.
    The output is built under a temporary name and only appears on success.
    If the with block raises, or close() fails, no output file is left behind.
    """

    def __init__(self, path: str, signatures: Sequence[SignatureSlot] = ()):
        self.path = path
        self._slots = list(signatures)
        for slot in self._slots:
            if slot.kind not in _SIGNATURE_KINDS or slot.size <= 0:
                raise XarError(f"Invalid signature slot: {slot.kind!r} {slot.size}")
        # The heap starts with the TOC checksum, then the signature slots.
        self._prefix = _SHA1_SIZE + sum(s.size for s in self._slots)
        self._toc = etree.Element("toc")
        self._dirs: dict[str, etree._Element] = {}
        self._paths: set[str] = set()
        self._next_id = 1
        self._closed = False
        self._out_tmp = ""
        directory = os.path.dirname(os.path.abspath(path))
        try:
            fd, self._heap_path = tempfile.mkstemp(prefix=".xarheap-", dir=directory)
        except OSError as err:
            raise XarError(f"Cannot create output next to {path}: {err}") from err
        self._heap = os.fdopen(fd, "wb")

    def __enter__(self) -> "XarWriter":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if exc_type is not None:
            self._abort()
        elif not self._closed:
            self.close()

    def _abort(self) -> None:
        """Drop every file this writer may have created."""
        self._closed = True
        try:
            self._heap.close()
        except OSError:
            pass
        # self.path is only ever replaced on success, so it is never ours to remove.
        for leftover in (self._heap_path, self._out_tmp):
            if leftover:
                try:
                    os.unlink(leftover)
                except OSError:
                    pass

    def _check_open(self) -> None:
        if self._closed:
            raise XarError("The archive writer is already closed")

    def _new_file(self, path: str, ftype: str, mode: int):
        """Create the <file> element for path under its parent directory."""
        self._check_open()
        parts = _check_member_path(path)
        if path in self._paths:
            raise XarError(f"Duplicate member path: {path}")
        parent = self._toc
        if len(parts) > 1:
            parent = self._dirs.get("/".join(parts[:-1]))
            if parent is None:
                raise XarError(f"Parent directory of {path} was not added")
        node = etree.SubElement(parent, "file", id=str(self._next_id))
        self._next_id += 1
        try:
            etree.SubElement(node, "name").text = parts[-1]
        except ValueError as err:
            raise XarError(f"Invalid member name {path!r}: {err}") from err
        etree.SubElement(node, "type").text = ftype
        for tag in ("ctime", "mtime", "atime"):
            etree.SubElement(node, tag).text = _EPOCH
        etree.SubElement(node, "group").text = "wheel"
        etree.SubElement(node, "gid").text = "0"
        etree.SubElement(node, "user").text = "root"
        etree.SubElement(node, "uid").text = "0"
        etree.SubElement(node, "mode").text = f"{mode & 0o7777:04o}"
        self._paths.add(path)
        return node

    def add_directory(self, path: str, mode: int = 0o755) -> None:
        node = self._new_file(path, "directory", mode)
        self._dirs[path] = node

    def _add_data(
        self,
        node,
        offset: int,
        length: int,
        size: int,
        encoding: str,
        archived: tuple[str, str],
        extracted: tuple[str, str],
    ) -> None:
        data = etree.SubElement(node, "data")
        etree.SubElement(data, "length").text = str(length)
        etree.SubElement(data, "offset").text = str(self._prefix + offset)
        etree.SubElement(data, "size").text = str(size)
        etree.SubElement(data, "encoding", style=encoding)
        for tag, (style, digest) in (
            ("extracted-checksum", extracted),
            ("archived-checksum", archived),
        ):
            if style and digest:
                etree.SubElement(data, tag, style=style).text = digest

    def _write_heap(self, chunk: bytes) -> None:
        try:
            self._heap.write(chunk)
        except OSError as err:
            raise XarError(f"Cannot write archive data: {err}") from err

    def add_bytes(
        self, path: str, data: bytes, mode: int = 0o644, compress: bool = True
    ) -> None:
        """Add a small member, zlib-compressed or stored as it is."""
        self.add_stream(path, io.BytesIO(data), mode, compress)

    def add_stream(
        self, path: str, stream: BinaryIO, mode: int = 0o644, compress: bool = True
    ) -> None:
        """Add a member of any size, zlib-compressed or stored as it is."""
        node = self._new_file(path, "file", mode)
        offset = self._heap.tell()
        packer = zlib.compressobj() if compress else None
        archived, extracted = hashlib.sha1(), hashlib.sha1()
        size = 0
        try:
            while chunk := stream.read(_CHUNK):
                size += len(chunk)
                extracted.update(chunk)
                packed = packer.compress(chunk) if packer else chunk
                archived.update(packed)
                self._write_heap(packed)
            if packer:
                packed = packer.flush()
                archived.update(packed)
                self._write_heap(packed)
        except BaseException as err:
            self._undo(node, path, offset)
            if isinstance(err, OSError):
                raise XarError(f"Cannot read data for {path}: {err}") from err
            raise
        self._add_data(
            node,
            offset,
            self._heap.tell() - offset,
            size,
            "application/x-gzip" if compress else "application/octet-stream",
            ("sha1", archived.hexdigest()),
            ("sha1", extracted.hexdigest()),
        )

    def _undo(self, node, path: str, offset: int) -> None:
        """Leave the writer consistent in case the caller handles an error."""
        node.getparent().remove(node)
        self._paths.discard(path)
        self._heap.seek(offset)
        self._heap.truncate()

    def add_copied(self, path: str, reader: XarReader, entry: XarEntry) -> None:
        """Stream a member's stored bytes from another archive, unchanged.

        Encoding, lengths and checksums are kept.
        The source's archived checksum is verified while copying.
        """
        data = reader._require_data(entry)
        node = self._new_file(path, "file", entry.mode)
        offset = self._heap.tell()
        try:
            reader.copy_stored(entry, self._heap)
        except BaseException as err:
            self._undo(node, path, offset)
            if isinstance(err, OSError):
                raise XarError(f"Cannot write archive data: {err}") from err
            raise
        self._add_data(
            node,
            offset,
            data.length,
            data.size,
            data.encoding,
            data.archived_checksum,
            data.extracted_checksum,
        )

    def close(self, sign: Callable[[bytes], list[bytes]] | None = None) -> None:
        """Write the archive.

        sign receives the TOC checksum and returns one blob per signature slot.
        Each blob must be exactly its slot's size.
        """
        self._check_open()
        try:
            self._finish(sign)
        except BaseException:
            self._abort()
            raise
        self._closed = True

    def _blobs(self, sign, checksum: bytes) -> list[bytes]:
        if sign is None:
            if self._slots:
                raise XarError("Signature slots were reserved but no signer was given")
            return []
        blobs = sign(checksum)
        if not isinstance(blobs, (list, tuple)):
            raise XarError("Signer must return a list of blobs")
        if len(blobs) != len(self._slots):
            raise XarError(
                f"Signer returned {len(blobs)} blobs for {len(self._slots)} slots"
            )
        for slot, blob in zip(self._slots, blobs, strict=True):
            if not isinstance(blob, bytes) or len(blob) != slot.size:
                raise XarError(f"Signature blob does not match slot size {slot.size}")
        return blobs

    def _toc_xml(self) -> bytes:
        root = etree.Element("xar")
        toc = etree.SubElement(root, "toc")
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        etree.SubElement(toc, "creation-time").text = stamp
        checksum = etree.SubElement(toc, "checksum", style="sha1")
        etree.SubElement(checksum, "offset").text = "0"
        etree.SubElement(checksum, "size").text = str(_SHA1_SIZE)
        offset = _SHA1_SIZE
        for slot in self._slots:
            sig = etree.SubElement(toc, slot.kind, style=slot.style)
            etree.SubElement(sig, "offset").text = str(offset)
            etree.SubElement(sig, "size").text = str(slot.size)
            info = etree.SubElement(sig, f"{{{_DSIG}}}KeyInfo", nsmap={None: _DSIG})
            x509 = etree.SubElement(info, f"{{{_DSIG}}}X509Data")
            for cert in slot.certificates:
                text = base64.b64encode(cert).decode("ascii")
                etree.SubElement(x509, f"{{{_DSIG}}}X509Certificate").text = text
            offset += slot.size
        for child in list(self._toc):
            toc.append(child)
        return etree.tostring(root, xml_declaration=True, encoding="UTF-8")

    def _finish(self, sign) -> None:
        try:
            self._heap.flush()
        except OSError as err:
            raise XarError(f"Cannot write archive data: {err}") from err
        try:
            xml = self._toc_xml()
        except (ValueError, TypeError) as err:
            raise XarError(f"Cannot build table of contents: {err}") from err
        packed = zlib.compress(xml)
        checksum = hashlib.sha1(packed).digest()
        blobs = self._blobs(sign, checksum)
        header = _HEADER.pack(XAR_MAGIC, _HEADER.size, 1, len(packed), len(xml), 1)
        try:
            fd, self._out_tmp = tempfile.mkstemp(
                prefix=".xarout-", dir=os.path.dirname(os.path.abspath(self.path))
            )
            with os.fdopen(fd, "wb") as out:
                # mkstemp makes the file 0600.
                # A built package should get the umask-based mode of any output file.
                os.chmod(self._out_tmp, 0o666 & ~_current_umask())
                out.write(header)
                out.write(packed)
                out.write(checksum)
                for blob in blobs:
                    out.write(blob)
                self._heap.close()
                with open(self._heap_path, "rb") as heap:
                    while chunk := heap.read(_CHUNK):
                        out.write(chunk)
            os.replace(self._out_tmp, self.path)
            self._out_tmp = ""
        except OSError as err:
            raise XarError(f"Cannot write {self.path}: {err}") from err
        try:
            os.unlink(self._heap_path)
        except OSError:
            pass
        self._heap_path = ""
