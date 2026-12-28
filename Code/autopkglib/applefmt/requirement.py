#!/usr/local/autopkg/python
"""Code signing requirements, as text and in the compiled form found in signatures.

Both forms are parsed into the same tree of tuples, which evaluate() checks.
A part that is not supported raises RequirementError when its value is needed.
It never counts as false, since a "!" would turn that into true.
"""

import re
import struct
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.x509.oid import NameOID

__all__ = [
    "CodeIdentity",
    "RequirementError",
    "evaluate",
    "parse_compiled",
    "parse_requirement",
]

_MAX_LENGTH = 64 * 1024
_MAX_DEPTH = 100
_TOKEN = re.compile(
    r"""(?P<skip>\s+|/\*.*?\*/|//[^\n]*|\#[^\n]*)
    |(?P<hash>H"[0-9A-Fa-f]*")
    |"(?P<string>(?:[^"\\]|\\.)*)"
    |(?P<word>[A-Za-z0-9_][A-Za-z0-9_.\-]*)
    |(?P<sign><=|>=|[=<>!()\[\]*\-])""",
    re.DOTALL | re.VERBOSE,
)
_SUBJECT = {
    "subject.CN": NameOID.COMMON_NAME,
    "subject.C": NameOID.COUNTRY_NAME,
    "subject.L": NameOID.LOCALITY_NAME,
    "subject.O": NameOID.ORGANIZATION_NAME,
    "subject.OU": NameOID.ORGANIZATIONAL_UNIT_NAME,
}
_APPLE_CODE_SIGNING_CA = "Apple Code Signing Certification Authority"


class RequirementError(Exception):
    """Raised for a requirement that is malformed or not supported."""


@dataclass
class CodeIdentity:
    """What a requirement is checked against.

    certificates run from the leaf to a trusted Apple root.
    They are empty for code that is not signed with a certificate.
    trusted is false for a certificate that signed itself, which is then the only one.
    Without hashes, a certificate never counts as the one that a requirement names.
    """

    identifier: str
    certificates: Sequence[x509.Certificate] = ()
    cdhashes: frozenset[bytes] = frozenset()
    platform: int = 0
    info: dict[str, Any] = field(default_factory=dict)
    trusted: bool = True
    hashes: bool = True


class _Parser:
    """A recursive descent parser for the text form."""

    def __init__(self, text: str):
        if len(text) > _MAX_LENGTH:
            raise RequirementError("The requirement is too long")
        self._tokens: list[tuple[str, str]] = []
        self._depth = 0
        at = 0
        while at < len(text):
            match = _TOKEN.match(text, at)
            if match is None:
                raise RequirementError(f"Unexpected text {text[at : at + 20]!r}")
            at = match.end()
            kind = match.lastgroup or ""
            value = match.group(kind)
            if kind == "string":
                value = re.sub(r"\\(.)", r"\1", value, flags=re.DOTALL)
            if kind != "skip":
                self._tokens.append((kind, value))
        self._tokens.reverse()

    def _accept(self, *values: str) -> str | None:
        """Take the next token if it is one of these words or signs."""
        if self._tokens and self._tokens[-1][0] in ("word", "sign"):
            if self._tokens[-1][1] in values:
                return self._tokens.pop()[1]
        return None

    def _expect(self, value: str) -> None:
        if self._accept(value) is None:
            raise RequirementError(f"Expected {value!r}, found {self._next_text()}")

    def _next_text(self) -> str:
        return repr(self._tokens[-1][1]) if self._tokens else "the end"

    def _take(self, *kinds: str) -> str:
        if not self._tokens or self._tokens[-1][0] not in kinds:
            raise RequirementError(f"Expected a value, found {self._next_text()}")
        return self._tokens.pop()[1]

    def _hash(self) -> bytes:
        try:
            return bytes.fromhex(self._take("hash")[2:-1])
        except ValueError as err:
            raise RequirementError("Invalid hash") from err

    def parse(self) -> tuple:
        tree = self._either()
        if self._tokens:
            raise RequirementError(f"Unexpected {self._next_text()}")
        return tree

    def _either(self) -> tuple:
        tree = self._both()
        while self._accept("or"):
            tree = ("or", tree, self._both())
        return tree

    def _both(self) -> tuple:
        tree = self._single()
        while self._accept("and"):
            tree = ("and", tree, self._single())
        return tree

    def _single(self) -> tuple:
        self._depth += 1
        if self._depth > _MAX_DEPTH:
            raise RequirementError("The requirement is nested too deeply")
        try:
            return self._primary()
        finally:
            self._depth -= 1

    def _primary(self) -> tuple:
        if self._accept("("):
            tree = self._either()
            self._expect(")")
            return tree
        if self._accept("!"):
            return ("not", self._single())
        word = self._take("word")
        if word in ("always", "true"):
            return ("true",)
        if word in ("never", "false"):
            return ("false",)
        if word == "identifier":
            self._accept("=")
            return ("identifier", self._take("string", "word"))
        if word == "cdhash":
            self._accept("=")
            return ("cdhash", self._hash())
        if word == "platform":
            self._accept("=")
            return ("platform", self._integer())
        if word == "anchor":
            return self._anchor()
        if word in ("certificate", "cert"):
            return self._certificate(self._slot())
        if word == "info":
            self._expect("[")
            key = self._take("string", "word")
            self._expect("]")
            return ("info", key, *self._match())
        if word in ("notarized", "legacy"):
            return ("unsupported", word)
        raise RequirementError(f"Unexpected {word!r}")

    def _integer(self) -> int:
        sign = -1 if self._accept("-") else 1
        word = self._take("word")
        if not re.fullmatch(r"[0-9]{1,9}", word):
            raise RequirementError(f"Expected a number, found {word!r}")
        return sign * int(word)

    def _slot(self) -> int:
        named = self._accept("leaf", "root", "anchor")
        if named:
            return 0 if named == "leaf" else -1
        return self._integer()

    def _anchor(self) -> tuple:
        if self._accept("apple"):
            return ("apple generic",) if self._accept("generic") else ("apple",)
        if self._accept("trusted"):
            return ("trusted",)
        return self._certificate(-1)

    def _certificate(self, slot: int) -> tuple:
        if self._accept("trusted"):
            return ("trusted", slot)
        if self._accept("["):
            name = self._take("word", "string")
            self._expect("]")
            return ("certificate", slot, name, *self._match())
        self._accept("=")
        return ("certificate hash", slot, self._hash())

    def _value(self) -> str:
        """Take a value. codesign writes one that is not ASCII as hexadecimal bytes."""
        quoted = bool(self._tokens) and self._tokens[-1][0] == "string"
        value = self._take("string", "word")
        if quoted or not value.startswith("0x"):
            return value
        if value == "0x":
            raise RequirementError("Invalid value '0x'")
        try:
            # Bytes that are not UTF-8 are allowed, but no text has them.
            return bytes.fromhex(value[2:]).decode(errors="surrogateescape")
        except ValueError as err:
            raise RequirementError(f"Invalid value {value!r}") from err

    def _match(self) -> tuple[str, str]:
        """Parse what follows a field. Nothing means that the field exists."""
        if self._accept("exists"):
            return ("exists", "")
        if order := self._accept("<", ">", "<=", ">="):
            return (order, self._value())
        if not self._accept("="):
            return ("exists", "")
        starts = self._accept("*")
        value = self._value()
        ends = self._accept("*")
        if starts and ends:
            return ("contains", value)
        return ("ends" if starts else "begins" if ends else "equals", value)


def parse_requirement(text: str) -> tuple:
    """Parse the text form, such as 'identifier "a.b" and anchor apple generic'."""
    return _Parser(text).parse()


_MATCHES = {
    0: "exists",
    1: "equals",
    2: "contains",
    3: "begins",
    4: "ends",
    5: "<",
    6: ">",
    7: "<=",
    8: ">=",
}


class _Compiled:
    """A reader for the compiled form."""

    def __init__(self, data: bytes):
        self._data = data
        self._at = 0
        self._depth = 0

    def _integer(self) -> int:
        if self._at + 4 > len(self._data):
            raise RequirementError("The compiled requirement is cut off")
        self._at += 4
        return struct.unpack_from(">i", self._data, self._at - 4)[0]

    def _bytes(self) -> bytes:
        size = self._integer()
        if not 0 <= size <= len(self._data) - self._at:
            raise RequirementError("The compiled requirement is cut off")
        value = self._data[self._at : self._at + size]
        self._at += (size + 3) // 4 * 4
        return value

    def _text(self) -> str:
        try:
            return self._bytes().decode()
        except UnicodeDecodeError as err:
            raise RequirementError("Invalid text in a compiled requirement") from err

    def _oid(self) -> str:
        """Read an OID's DER contents."""
        numbers, value = [], 0
        for byte in self._bytes():
            value = value << 7 | byte & 0x7F
            if not byte & 0x80:
                numbers.append(value)
                value = 0
        if not numbers:
            raise RequirementError("Invalid OID in a compiled requirement")
        first = min(numbers[0] // 40, 2)
        return ".".join(map(str, (first, numbers[0] - 40 * first, *numbers[1:])))

    def _match(self) -> tuple[str, str]:
        kind = self._integer()
        if kind == 0:
            return ("exists", "")
        if kind == 14:
            return ("absent", "")
        if kind in (9, 10, 11, 12, 13):
            # A date, which takes eight bytes.
            self._integer()
            self._integer()
            return ("unsupported", "")
        value = self._text()
        return (_MATCHES.get(kind, "unsupported"), value)

    def parse(self) -> tuple:
        tree = self._expression()
        if self._at != len(self._data):
            raise RequirementError("Unexpected data after a compiled requirement")
        return tree

    def _expression(self) -> tuple:
        self._depth += 1
        if self._depth > _MAX_DEPTH:
            raise RequirementError("The requirement is nested too deeply")
        try:
            return self._operation(self._integer())
        finally:
            self._depth -= 1

    def _operation(self, code: int) -> tuple:
        simple = {
            0: "false",
            1: "true",
            3: "apple",
            13: "trusted",
            15: "apple generic",
        }
        if code in simple:
            return (simple[code],)
        if code == 2:
            return ("identifier", self._text())
        if code == 4:
            return ("certificate hash", self._integer(), self._bytes())
        if code == 5:
            return ("info", self._text(), "equals", self._text())
        if code in (6, 7):
            name = "and" if code == 6 else "or"
            return (name, self._expression(), self._expression())
        if code == 8:
            return ("cdhash", self._bytes())
        if code == 9:
            return ("not", self._expression())
        if code == 10:
            return ("info", self._text(), *self._match())
        if code == 11:
            return ("certificate", self._integer(), self._text(), *self._match())
        if code == 12:
            return ("trusted", self._integer())
        if code == 14:
            slot, name = self._integer(), f"field.{self._oid()}"
            return ("certificate", slot, name, *self._match())
        if code == 20:
            return ("platform", self._integer())
        # The size of anything else is not known, so nothing after it can be read.
        raise RequirementError(f"Unsupported operation {code} in a requirement")


def parse_compiled(data: bytes) -> tuple:
    """Parse the compiled form, without the header of the blob that holds it."""
    if len(data) > _MAX_LENGTH:
        raise RequirementError("The requirement is too long")
    return _Compiled(data).parse()


def _sort_key(text: str) -> list[tuple[int, int]]:
    """Order text like macOS does for "<" and ">", with numbers in it as numbers."""
    if not text.isascii():
        raise RequirementError("The requirement compares text that is not ASCII")
    # A number is where its digits are among other characters.
    return [
        (ord("0"), int(part)) if part.isdigit() else (ord(part), 0)
        for part in re.findall(r"[0-9]+|[^0-9]", text, re.DOTALL)
    ]


def _matches(kind: str, wanted: str, values: Sequence[Any]) -> bool:
    if kind == "exists":
        return bool(values)
    if kind == "absent":
        return not values
    texts = [value for value in values if isinstance(value, str)]
    if kind == "equals":
        return wanted in texts
    if kind == "contains":
        return any(wanted in text for text in texts)
    if kind == "begins":
        return any(text.startswith(wanted) for text in texts)
    if kind == "ends":
        return any(text.endswith(wanted) for text in texts)
    if kind in ("<", ">", "<=", ">="):
        limit = _sort_key(wanted)
        keys = [_sort_key(text) for text in texts]
        if kind[0] == "<":
            found = any(key < limit for key in keys)
        else:
            found = any(key > limit for key in keys)
        return found or (kind.endswith("=") and limit in keys)
    raise RequirementError("The requirement has a comparison that is not supported")


def _certificate_at(
    certificates: Sequence[x509.Certificate], slot: int
) -> x509.Certificate | None:
    """Return a certificate, counting from the leaf, or from the root if negative."""
    if -len(certificates) <= slot < len(certificates):
        return certificates[slot]
    return None


def _certificate_values(certificate: x509.Certificate, name: str) -> list[Any]:
    if name in _SUBJECT:
        found = certificate.subject.get_attributes_for_oid(_SUBJECT[name])
        return [attribute.value for attribute in found]
    if name.startswith("field."):
        wanted = name[len("field.") :]
        # Only whether an extension is there matters. Its value is not decoded.
        return [None for e in certificate.extensions if e.oid.dotted_string == wanted]
    raise RequirementError(f"The certificate field {name!r} is not supported")


def _has_hash(certificate: x509.Certificate, wanted: bytes) -> bool:
    """Compare with the certificate's SHA-1, the only hash requirements have."""
    return certificate.fingerprint(hashes.SHA1()) == wanted


def _is_apple_software(certificates: Sequence[x509.Certificate]) -> bool:
    """Whether Apple signed this as part of its own software."""
    issuer = _certificate_at(certificates, -2)
    return (
        len(certificates) > 2
        and issuer is not None
        and _APPLE_CODE_SIGNING_CA in _certificate_values(issuer, "subject.CN")
        and "Apple Inc." in _certificate_values(issuer, "subject.O")
    )


def evaluate(tree: tuple, code: CodeIdentity) -> bool:
    """Return whether code meets a requirement."""
    name = tree[0]
    if name == "and":
        return evaluate(tree[1], code) and evaluate(tree[2], code)
    if name == "or":
        return evaluate(tree[1], code) or evaluate(tree[2], code)
    if name == "not":
        return not evaluate(tree[1], code)
    if name in ("true", "false"):
        return name == "true"
    if name == "identifier":
        return code.identifier == tree[1]
    if name == "cdhash":
        return tree[1] in code.cdhashes
    if name == "platform":
        return code.platform == tree[1]
    if name == "apple generic":
        # Trusted certificates always end at one of Apple's roots.
        return code.trusted and bool(code.certificates)
    if name == "trusted":
        # A Mac trusts the roots, and nothing below them unless someone changes that.
        if not code.trusted:
            return False
        if len(tree) == 1:
            return bool(code.certificates)
        certificate = _certificate_at(code.certificates, tree[1])
        return certificate is not None and certificate == code.certificates[-1]
    if name == "apple":
        return _is_apple_software(code.certificates)
    if name == "info":
        values = [code.info[tree[1]]] if tree[1] in code.info else []
        return _matches(tree[2], tree[3], values)
    if name in ("certificate", "certificate hash"):
        certificate = _certificate_at(code.certificates, tree[1])
        if name == "certificate hash":
            return (
                code.hashes
                and certificate is not None
                and _has_hash(certificate, tree[2])
            )
        if certificate is None:
            return False
        return _matches(tree[3], tree[4], _certificate_values(certificate, tree[2]))
    raise RequirementError(f"The requirement {tree[1]!r} is not supported")
