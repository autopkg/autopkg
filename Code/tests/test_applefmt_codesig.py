#!/usr/local/autopkg/python

import hashlib
import os
import plistlib
import random
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

try:
    import asn1crypto  # noqa: F401
    import cryptography  # noqa: F401

    HAVE_CRYPTO = True
except ImportError:
    HAVE_CRYPTO = False

if HAVE_CRYPTO:
    from autopkglib.applefmt import codesig
    from autopkglib.applefmt.appledouble import write_appledouble
    from autopkglib.applefmt.codesig import (
        CodeSignatureError,
        RequirementNotMet,
        verify_code_signature,
    )
    from autopkglib.applefmt.requirement import (
        CodeIdentity,
        RequirementError,
        evaluate,
        parse_compiled,
        parse_requirement,
    )
    from cryptography.hazmat.primitives import hashes
    from tests import applefmt_codesigner as signer
    from tests.applefmt_testca import make_chain, make_tsa

NAMES = ["Test Leaf", "Test Intermediate CA", "Test Root CA"]
OWN = 'identifier "com.example.app" and certificate leaf[subject.OU] = ABCDE12345'
INFO = {"CFBundleIdentifier": "com.example.app", "CFBundleExecutable": "App"}
FRAMEWORK = "Contents/Frameworks/Kit.framework"


@unittest.skipUnless(HAVE_CRYPTO, "cryptography and asn1crypto are not installed")
class CodeSignatureTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.chain = signer.make_signer()

    def setUp(self):
        # The real path, since a link in it would be resolved in messages.
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def path(self, *parts):
        return os.path.join(self.tmp, *(p for part in parts for p in part.split("/")))

    def verify(self, path, requirement="always", chain=None, **kwargs):
        anchors = [(chain or self.chain).root_der]
        return verify_code_signature(path, requirement, anchors=anchors, **kwargs)

    def refused(self, path, reason, *args, **kwargs):
        with self.assertRaisesRegex(CodeSignatureError, reason):
            self.verify(path, *args, **kwargs)


class TestTool(CodeSignatureTestCase):
    def tool(self, chain=None, name="tool", **options):
        path = self.path(name)
        signer.sign_tool(path, "com.example.app", chain or self.chain, **options)
        return path

    def test_valid_tool_returns_certificate_names(self):
        self.assertEqual(self.verify(self.tool(), OWN), NAMES)

    def test_every_hash_type_and_several_architectures(self):
        for kinds in ((1,), (2,), (3,), (4,), (1, 2), (2, 4)):
            with self.subTest(kinds=kinds):
                path = self.tool(kinds=kinds, architectures=2)
                self.assertEqual(self.verify(path, OWN), NAMES)

    def test_application_part_is_signed_without_its_wrapper(self):
        """codesign does not add one, but FoldingText has it, for example."""
        path = self.tool(application=b"some data")
        self.assertEqual(self.verify(path, OWN), NAMES)
        content = signer.read(path)
        signer.write(path, content.replace(b"some data", b"other one"))
        self.refused(path, "signature part 4 was changed")

    def test_embedded_info_plist_is_checked(self):
        info = plistlib.dumps({"CFBundleVersion": "7"})
        path = self.tool(info=info)
        self.assertEqual(self.verify(path, "info[CFBundleVersion] = 7"), NAMES)
        self.refused(self.tool(info=info, embed=False), "missing its Info.plist")

    def test_requirement_not_met(self):
        path = self.tool()
        for text in ("identifier other", "anchor apple", "never"):
            with self.subTest(text=text), self.assertRaises(RequirementNotMet):
                self.verify(path, text)

    def test_invalid_requirement(self):
        for text in ("", "identifier", "always always", "(always", 'identifier "a'):
            with self.subTest(text=text):
                self.refused(self.tool(), "requirement is not valid", text)

    def test_own_requirement_has_to_be_met(self):
        self.refused(self.tool(own="com.example.other"), "its own requirement")

    def test_any_changed_byte_is_refused(self):
        path = self.tool()
        good = signer.read(path)
        end = signer.PAGE * 3 + 3
        # The size of the signature, in its bytes 4 to 7, may include unused space.
        # The certificates at the end are copies, which are not needed if damaged.
        rest = good.index(b"\xfa\xde\x0b\x01") + 8
        for at in [*range(0, 232, 3), signer.PAGE - 1, end - 1, *range(end + 8, rest)]:
            data = bytearray(good)
            data[at] ^= 1
            signer.write(path, data)
            with self.subTest(at=at), self.assertRaises(CodeSignatureError):
                self.verify(path)

    def test_data_that_is_not_signed_is_refused(self):
        one, two = self.tool(), self.tool(architectures=2, name="two")
        for path in (one, two):
            good = signer.read(path)
            for extra in (b"x", b"\0" * 16):
                signer.write(path, good + extra)
                self.refused(path, "has data after")
        data = bytearray(good)
        data[0x3000] = 1
        signer.write(two, data)
        self.refused(two, "between its architectures")

    def test_part_of_the_code_is_not_signed(self):
        self.refused(self.tool(limit=100), "not signed as a whole")

    def test_architectures_from_several_signers(self):
        def slice_by(name, identifier="com.example.app"):
            chain = self.chain if name is None else other
            path = self.path("one")
            signer.sign_tool(path, identifier, chain)
            return signer.read(path)

        other = signer.make_signer(names=("Other", "Other CA", "Other Root"))
        path = self.path("tool")
        signer.write(path, signer.fat(slice_by(None), slice_by("other")))
        anchors = [self.chain.root_der, other.root_der]
        with self.assertRaisesRegex(CodeSignatureError, "several signers"):
            verify_code_signature(path, "always", anchors=anchors)
        # The requirement is for every architecture.
        signer.write(path, signer.fat(slice_by(None), slice_by(None, "other")))
        with self.assertRaises(RequirementNotMet):
            self.verify(path, OWN)

    def test_every_code_directory_has_to_be_signed(self):
        for listed in ((0,), (1,), ()):
            with self.subTest(listed=listed):
                path = self.tool(kinds=(1, 2), listed=listed)
                self.refused(path, "the code directories that were signed")

    def test_every_signed_code_directory_has_to_be_there(self):
        """Without the one for SHA-256, only the hashes of SHA-1 would be checked."""
        path = self.tool(kinds=(1, 2))
        good = signer.read(path)
        # Rename its slot in the signature's index.
        at = good.index(struct.pack(">I", 0x1000), good.index(b"\xfa\xde\x0c\xc0"))
        signer.write(path, good[:at] + struct.pack(">I", 0x2000) + good[at + 4 :])
        self.refused(path, "the code directories that were signed")

    def test_list_of_code_directories_without_an_xml_declaration(self):
        """Some signing tools other than codesign write it like this."""
        path = self.tool(kinds=(1, 2), header=False)
        self.assertEqual(self.verify(path, OWN), NAMES)

    def test_signature_of_the_code_directory_itself(self):
        """As in a part of Xcode from 2016 that Malwarebytes has."""
        path = self.tool(bare=True)
        self.assertEqual(self.verify(path, OWN), NAMES)
        good = signer.read(path)
        at = good.index(b"com.example.app", good.index(b"\xfa\xde\x0c\x02"))
        signer.write(path, good[:at] + b"C" + good[at + 1 :])
        self.refused(path, "does not verify")
        # Nothing would say that both belong to the signature.
        self.refused(self.tool(bare=True, kinds=(1, 2)), "directories that were signed")

    def test_ad_hoc_and_unsigned_code(self):
        path = self.path("tool")
        signer.sign_tool(path, "com.example.app", None)
        self.refused(path, "not signed with a certificate")
        for content in (b"", b"#!/bin/sh\n", b"\xca\xfe\xba\xbe\0\0\0\x34"):
            signer.write(path, content)
            with self.subTest(content=content):
                self.refused(path, "not signed|no signature")

    def test_ad_hoc_code_can_be_named_by_its_hash(self):
        path = self.path("tool")
        cdhash = signer.sign_tool(path, "com.example.app", None).hex()
        pin = f'cdhash H"{cdhash}"'
        for requirement in (pin, f"identifier com.example.app and {pin}"):
            with self.subTest(requirement):
                self.assertEqual(self.verify(path, requirement), [])
        for requirement in (
            "always",
            "identifier com.example.app",
            f"identifier com.example.app or {pin}",
            f"identifier other and {pin}",
            f'cdhash H"{"00" * 20}"',
        ):
            with self.subTest(requirement):
                self.refused(path, "not signed with a cert", requirement=requirement)

    def test_untrusted_or_unsuitable_certificates(self):
        other = signer.make_signer()
        self.refused(self.tool(other), "No trusted issuer|not trusted|signature")
        plain = make_chain()
        self.refused(self.tool(plain), "not for code", chain=plain)
        unit = signer.make_signer(leaf_unit="OTHER12345")
        self.refused(self.tool(unit), "names a team", chain=unit)

    def test_self_signed_certificate_has_to_be_named_by_its_hash(self):
        """Anyone can make one with the same names, so nothing else tells it apart."""
        plain = {"names": ["My Own"], "leaf_extensions": (signer.CODE_SIGNING,)}
        mine, other = (signer.make_signer(**plain) for _ in range(2))
        path = self.tool(mine)
        pin = f'H"{mine.certs[0].fingerprint(hashes.SHA1()).hex()}"'
        for text in (
            f"certificate leaf = {pin}",
            f"identifier com.example.app and certificate root = {pin}",
            f"anchor apple generic or certificate leaf = {pin}",
        ):
            with self.subTest(text=text):
                self.assertEqual(self.verify(path, text), ["My Own"])
        for text in (
            "always",
            "identifier com.example.app",
            'certificate leaf[subject.CN] = "My Own"',
            f"always or certificate leaf = {pin}",
            f"! certificate leaf = {pin.replace(pin[2:6], '0000')}",
        ):
            with self.subTest(text=text):
                self.refused(path, "Self-signed certificate 'My Own' is not", text)
        for text in ("apple generic", "trusted", "apple"):
            with self.subTest(text=text), self.assertRaises(RequirementNotMet):
                self.verify(path, f"anchor {text} and certificate leaf = {pin}")
        with self.assertRaises(RequirementNotMet):
            self.verify(self.tool(other), f"certificate leaf = {pin}")

    def test_expired_certificate(self):
        """codesign accepts one that has expired, if there is no timestamp."""
        now = datetime.now(timezone.utc)
        old = signer.make_signer(
            not_before=now - timedelta(days=90), not_after=now - timedelta(days=30)
        )
        self.assertEqual(self.verify(self.tool(old), chain=old), NAMES)
        self.refused(self.tool(old), "not valid at", chain=old, at=now)

    def test_timestamp(self):
        """With one, the certificates have to be valid at that time."""
        now = datetime.now(timezone.utc).replace(microsecond=0)
        days = timedelta(days=1)
        old = signer.make_signer(not_before=now - 90 * days, not_after=now - 30 * days)
        tsa = make_tsa(old, not_before=now - 90 * days, not_after=now + 30 * days)
        for time, damaged, reason in (
            (now - 60 * days, False, None),
            (now - 10 * days, False, "not valid at"),
            (now - 60 * days, True, "."),
        ):
            with self.subTest(time=time, damaged=damaged):
                path = self.tool(old, stamp=(tsa, time, damaged))
                if reason:
                    self.refused(path, reason, chain=old)
                else:
                    self.assertEqual(self.verify(path, chain=old), NAMES)

    def test_missing_hashes(self):
        self.refused(self.tool(missing=1), "wrong number of hashes")

    def test_too_many_parts(self):
        """They could all be the same large one, which would fill the memory."""
        data = signer.index(1, [(slot, b"") for slot in range(65)])
        with self.assertRaisesRegex(CodeSignatureError, "too many parts"):
            codesig._parts(data, 1)

    def test_damaged_files_only_raise_our_error(self):
        path = self.tool(architectures=2, kinds=(1, 2))
        good = signer.read(path)
        rng = random.Random(1)
        starts = [0, 0x4000, 0x4000 + signer.PAGE * 3 + 3]
        for _ in range(300):
            data = bytearray(good)
            for _ in range(rng.randint(1, 4)):
                at = rng.choice(starts) + rng.randrange(256)
                data[at] = rng.choice((0, 1, 0x7F, 0x80, 0xFF))
            if rng.random() < 0.2:
                del data[rng.randrange(len(data)) :]
            signer.write(path, data)
            try:
                self.verify(path)
            except CodeSignatureError:
                pass


@unittest.skipIf(sys.platform == "win32", "Bundles are not verified on Windows")
class TestSignedFile(CodeSignatureTestCase):
    """Files that are not programs have their signature in extended attributes."""

    def setUp(self):
        super().setUp()
        self.file = self.path("script")
        self.beside = self.path("._script")
        signer.sign_file(self.file, b"#!/bin/sh\n", "script", self.chain, kinds=(1, 2))

    def test_valid_file(self):
        self.assertEqual(self.verify(self.file, "identifier script"), NAMES)

    def test_changed_file_is_refused(self):
        for content in (b"#!/bin/zs\n", b"#!/bin/sh\n\n", b""):
            with self.subTest(content):
                signer.write(self.file, content)
                self.refused(self.file, "changed|signed|match")

    def test_object_file(self):
        """codesign signs an object file like a script, and not like a program."""
        thin = struct.pack("<8I", 0xFEEDFACF, 0x0100000C, 0, 1, 0, 0, 0, 0) + b"code"
        fat = struct.pack(">7I", 0xCAFEBABE, 1, 0x0100000C, 0, 28, len(thin), 0) + thin
        for content in (thin, fat):
            with self.subTest(content[:4]):
                signer.sign_file(self.file, content, "object", self.chain)
                self.assertEqual(self.verify(self.file, "identifier object"), NAMES)
                signer.write(self.file, content[:-1] + b"x")
                self.refused(self.file, "was changed")
                # A program needs its signature inside.
                program = content.replace(thin[:16], thin[:12] + b"\2\0\0\0")
                signer.sign_file(self.file, program, "object", self.chain)
                self.refused(self.file, "The code is not signed")

    def test_empty_file(self):
        """Files that only mark something are signed too."""
        path = self.path("empty")
        signer.sign_file(path, b"", "mark", self.chain)
        self.assertEqual(self.verify(path, "identifier mark"), NAMES)
        signer.write(path, b"x")
        self.refused(path, "not signed as a whole")
        signer.write(self.path("other"))
        self.refused(self.path("other"), "no signature")

    def test_changed_attributes_are_refused(self):
        good = signer.read(self.beside)
        for i in range(len(good) - 1, 0, -7):
            changed = bytearray(good)
            changed[i] ^= 0x20
            signer.write(self.beside, bytes(changed))
            try:
                names = self.verify(self.file, "identifier script")
            except CodeSignatureError:
                continue
            # Some bytes of the container and of the message have no meaning.
            self.assertEqual(names, NAMES)

    def test_missing_or_damaged_attributes(self):
        good = signer.read(self.beside)
        for content in (b"", good[:-1], write_appledouble({"com.example": b"x"})):
            with self.subTest(content[:4]):
                signer.write(self.beside, content)
                self.refused(self.file, "no signature")
        os.remove(self.beside)
        self.refused(self.file, "no signature")

    def test_attributes_through_a_link_are_not_read(self):
        os.rename(self.beside, self.path("other"))
        os.symlink("other", self.beside)
        self.refused(self.file, "no signature")


@unittest.skipIf(sys.platform == "win32", "Bundles are not verified on Windows")
class TestBundle(CodeSignatureTestCase):
    def setUp(self):
        super().setUp()
        self.app = self.path("App.app")
        self.build()

    def build(self, rules=None, **info):
        """Make an app with a framework, an ad hoc tool and a bundle without code."""
        shutil.rmtree(self.app, ignore_errors=True)
        kit = f"{FRAMEWORK}/Versions/A"
        info_plist = plistlib.dumps({"CFBundleExecutable": "Kit"})
        self.write(f"{kit}/Resources/Info.plist", info_plist)
        self.write(f"{kit}/Resources/kit.txt", b"kit")
        links = {
            f"{FRAMEWORK}/Versions/Current": "A",
            f"{FRAMEWORK}/Kit": "Versions/Current/Kit",
            f"{FRAMEWORK}/Resources": "Versions/Current/Resources",
            "Contents/Resources/link": "a.txt",
        }
        self.write("Contents/Info.plist", plistlib.dumps({**INFO, **info}))
        self.write("Contents/Resources/a.txt", b"a")
        self.write("Contents/Resources/en.lproj/b.txt", b"b")
        self.write("Contents/PlugIns/Data.bundle/Contents/Info.plist", b"<plist/>")
        self.write(
            "Contents/PlugIns/Data.bundle/Contents/Info.plist", plistlib.dumps({})
        )
        for path, target in links.items():
            os.symlink(target, self.inside(path))
        signer.sign_bundle(self.inside(kit), "kit", self.chain, "Kit", kinds=(1, 2))
        data = self.inside("Contents/PlugIns/Data.bundle/Contents")
        signer.sign_bundle(data, "data", self.chain, kinds=(1, 2))
        tool = signer.sign_tool(self.inside("Contents/MacOS/tool"), "tool", None)
        self.nested = {
            "Frameworks/Kit.framework": "identifier kit and certificate leaf "
            "[subject.OU] = ABCDE12345",
            "MacOS/tool": f'cdhash H"{tool.hex()}"',
            "PlugIns/Data.bundle": "identifier data and anchor apple generic",
        }
        self.sign(rules)

    def sign(self, rules=None, **options):
        signer.sign_bundle(
            self.inside("Contents"),
            "com.example.app",
            self.chain,
            "MacOS/App",
            self.nested,
            rules,
            **options,
        )

    def inside(self, relative):
        return os.path.join(self.app, *relative.split("/"))

    def write(self, relative, content=b"x"):
        signer.write(self.inside(relative), content)

    def move_out(self, relative):
        """Replace something with a link to a copy of it outside the app."""
        outside = self.path("outside")
        shutil.move(self.inside(relative), outside)
        os.symlink(outside, self.inside(relative))

    def relink(self, relative, target):
        os.remove(self.inside(relative))
        os.symlink(target, self.inside(relative))

    def test_valid_app(self):
        for options in ({}, {"deep": False}, {"strict": False}):
            with self.subTest(options=options):
                self.assertEqual(self.verify(self.app, OWN, **options), NAMES)
        self.assertEqual(self.verify(self.app, "info[CFBundleExecutable] = App"), NAMES)

    def test_changes_that_codesign_allows(self):
        for name in (
            ".DS_Store",
            "Contents/PkgInfo",
            "Contents/.DS_Store",
            "Contents/CodeResources",
            "Contents/_MASReceipt/receipt",
            "Contents/Resources/en.lproj/locversion.plist",
            f"{FRAMEWORK}/.DS_Store",
        ):
            self.write(name)
        os.mkdir(self.inside("Contents/Resources/empty"))
        self.assertEqual(self.verify(self.app), NAMES)

    def test_script_among_the_nested_code(self):
        path = self.inside("Contents/MacOS/script")
        signer.sign_file(path, b"#!/bin/sh\n", "script", self.chain)
        self.nested["MacOS/script"] = "identifier script"
        self.sign()
        self.assertEqual(self.verify(self.app), NAMES)
        self.write("Contents/MacOS/script", b"#!/bin/zs\n")
        self.refused(self.app, "script")

    def test_attributes_that_codesign_ignores(self):
        double = write_appledouble({"com.apple.quarantine": b"x"})
        for name in (
            "Contents/._MacOS",
            "Contents/MacOS/._App",
            "Contents/._Info.plist",
            "Contents/_CodeSignature/._CodeResources",
            "Contents/Resources/._a.txt",
            "Contents/Resources/._link",
            "Contents/Resources/._en.lproj",
            "._Contents",
            f"{FRAMEWORK}/Versions/._A",
            f"{FRAMEWORK}/._Versions",
        ):
            self.write(name, double)
        self.write("../._App.app", double)
        self.assertEqual(self.verify(self.app), NAMES)

    def test_files_that_only_look_like_attributes(self):
        double = write_appledouble({"com.example": b"x"})
        for name, content in (
            ("Contents/Resources/._a.txt", b"x"),
            ("Contents/Resources/._none.txt", double),
            ("Contents/_CodeSignature/._none", double),
            ("._none", double),
        ):
            with self.subTest(name):
                self.write(name, content)
                self.refused(self.app, "was added|not covered")
                os.remove(self.inside(name))

    def test_sealed_file_that_looks_like_attributes(self):
        name = "Contents/Resources/._a.txt"
        self.write(name, write_appledouble({"com.example": b"x"}))
        self.sign()
        self.assertEqual(self.verify(self.app), NAMES)
        self.write(name, write_appledouble({"com.example": b"y"}))
        self.refused(self.app, "was changed")

    def test_finder_information_and_resource_forks(self):
        """codesign --strict only looks for these at what it has a hash of."""
        for double in (
            write_appledouble({}, b"TEXTttxt"),
            write_appledouble({}, b"", b"fork"),
        ):
            for name, is_allowed in (
                ("../._App.app", False),
                ("Contents/MacOS/._App", False),
                ("Contents/MacOS/._tool", False),
                ("Contents/Resources/._a.txt", False),
                ("Contents/._Resources", True),
                ("Contents/._Info.plist", True),
                ("Contents/_CodeSignature/._CodeResources", True),
            ):
                with self.subTest(name):
                    self.write(name, double)
                    self.assertEqual(self.verify(self.app, strict=False), NAMES)
                    if is_allowed:
                        self.assertEqual(self.verify(self.app), NAMES)
                    else:
                        self.refused(self.app, "resource fork or Finder information")
                    os.remove(self.inside(name))

    def test_finder_information_on_a_framework(self):
        double = write_appledouble({}, b"\0" * 8 + b"\x20")
        for folder, is_allowed in (
            ("", False),
            ("Versions/A", False),
            ("Versions", True),
            ("Versions/A/Resources", True),
        ):
            above, name = os.path.split(os.path.normpath(f"{FRAMEWORK}/{folder}"))
            with self.subTest(folder):
                self.write(f"{above}/._{name}", double)
                if is_allowed:
                    self.assertEqual(self.verify(self.app), NAMES)
                else:
                    self.refused(self.app, "resource fork or Finder information")
                os.remove(self.inside(f"{above}/._{name}"))

    def test_custom_icon_of_a_folder_in_an_app(self):
        icon = "Contents/Resources/Folder/Icon\r"
        self.write(icon, b"")
        self.sign()
        self.assertEqual(self.verify(self.app), NAMES)
        self.write(icon, b"x")
        self.refused(self.app, "was changed")
        os.rename(self.inside(icon), self.inside(icon[:-1]))
        self.refused(self.app, "was added")

    def test_custom_icon_of_an_app(self):
        self.sign()
        icon = self.inside("Icon\r")
        self.write("Icon\r", b"x")
        self.refused(self.app, "may have Finder information")
        with patch.object(codesig, "lacks_finder_info", return_value=True) as lacks:
            self.assertEqual(self.verify(self.app), NAMES)
            lacks.assert_called_once_with(self.app)
            os.chmod(icon, 0o755)
            self.refused(self.app, "not covered by the signature")
            os.remove(icon)
            os.symlink("Contents", icon)
            self.refused(self.app, "not covered by the signature")
            os.remove(icon)
            os.mkdir(icon)
            self.refused(self.app, "not covered by the signature")

    def test_custom_icon_of_a_framework(self):
        self.write(f"{FRAMEWORK}/Icon\r", b"")
        with patch.object(codesig, "lacks_finder_info", return_value=True):
            self.refused(self.app, "not covered by the signature")

    def test_names_with_accents_match_however_they_are_stored(self):
        composed, decomposed = "Contents/Resources/\u00fc", "Contents/Resources/u\u0308"
        self.write(composed)
        self.sign()
        os.rename(self.inside(composed), self.inside(decomposed))
        self.assertEqual(self.verify(self.app), NAMES)
        self.write(composed)
        if len(os.listdir(self.inside("Contents/Resources"))) == 5:
            # Linux can have both, and only one of them is what was signed.
            self.refused(self.app, "was added")

    def test_added_files_are_refused(self):
        kit = f"{FRAMEWORK}/Versions"
        for name in (
            "x",
            "Icon\r",
            "Contents/x",
            "Contents/._Info.plist",
            "Contents/MacOS/x",
            "Contents/Resources/x",
            "Contents/Resources/.DS_Store\n",
            "Contents/Frameworks/x.framework/x",
            "Contents/_CodeSignature/x",
            f"{FRAMEWORK}/x",
            f"{FRAMEWORK}/Icon\r",
            f"{kit}/x",
            f"{kit}/B/x",
            f"{kit}/A/Resources/x",
            "Contents/PlugIns/Data.bundle/x",
            "Contents/PlugIns/Data.bundle/Contents/x",
        ):
            with self.subTest(name=name):
                self.build()
                self.write(name)
                self.refused(self.app, ".")

    def test_seals_need_every_kind_of_hash_that_was_signed(self):
        one, two = (hashlib.new(n, b"a").digest() for n in ("sha1", "sha256"))
        for kinds, value, valid in (
            ((2,), {"hash2": two}, True),
            ((2,), {"hash": two}, True),
            ((2,), two, True),
            ((2,), {"hash": one, "hash2": two}, True),
            ((2,), {"hash": one}, False),
            ((2,), one, False),
            ((2,), {}, False),
            ((1, 2), {"hash": one, "hash2": two}, True),
            ((1, 2), {"hash": two, "hash2": two}, False),
            ((1, 2), {"hash2": two}, False),
            ((1,), {"hash": one}, True),
            ((3,), {"hash3": two[:20]}, True),
        ):
            with self.subTest(kinds=kinds, value=value):
                self.sign(kinds=kinds, change={"Resources/a.txt": value})
                if valid:
                    self.verify(self.app)
                else:
                    self.refused(self.app, "a.txt was changed")

    def test_property_list_with_something_after_its_end(self):
        info = signer.read(self.inside("Contents/Info.plist"))
        self.write("Contents/Info.plist", info + b"list>\n")
        self.sign()
        self.verify(self.app)
        self.write("Contents/Info.plist", info[:-20])
        self.sign()
        self.refused(self.app, "not a property list")

    def test_property_lists_that_only_macos_reads(self):
        """macOS skips whatever comes before the first element, and its attributes."""
        good = plistlib.dumps(INFO)
        start, end = good.index(b"<plist"), good.index(b"<dict>")
        for name, head in {
            "comment first": b"<!-- <plist> -->\n<!-- b -->\n" + good[:end],
            "space first": b"\n " + good[:end],
            "escaped quotes": good[:end].replace(b'"', b'\\"'),
            "byte order mark": b"\xef\xbb\xbf<!-- a -->" + good[:end],
            "no declaration": b"<!-- a -->" + good[start:end],
        }.items():
            with self.subTest(name=name):
                self.write("Contents/Info.plist", head + good[end:])
                self.sign()
                self.verify(self.app, "info[CFBundleExecutable] = App")
        for name, content in {
            "text first": b"x" + good,
            "open comment": b"<!-- " + good.replace(b"-->", b""),
            "many comments": b"<!---->" * 50000 + b"<" + good,
            "entities": good.replace(b"PUBLIC", b'[ <!ENTITY a "b"> ] PUBLIC'),
        }.items():
            with self.subTest(name=name):
                self.write("Contents/Info.plist", content)
                self.sign()
                self.refused(self.app, "not a property list")

    def test_property_list_with_two_keys_in_a_row(self):
        """macOS takes the second one as the value of the first."""
        good = plistlib.dumps(INFO)
        for keys, is_valid in (
            (b"<key>A</key>\n<key>B</key>", True),
            (b"<key>A</key><key>B</key><key>C</key><key>D</key>", True),
            (b"<key>A</key><key>B</key><key>C</key>", False),
        ):
            with self.subTest(keys):
                info = good.replace(b"<dict>", b"<dict>" + keys, 1)
                self.write("Contents/Info.plist", info)
                self.sign()
                if is_valid:
                    self.verify(
                        self.app, "info[A] = B and info[CFBundleExecutable] = App"
                    )
                else:
                    self.refused(self.app, "not a property list")

    def test_changed_files_are_refused(self):
        for name in (
            "Contents/Info.plist",
            "Contents/MacOS/App",
            "Contents/MacOS/tool",
            "Contents/Resources/a.txt",
            "Contents/Resources/en.lproj/b.txt",
            "Contents/_CodeSignature/CodeResources",
            f"{FRAMEWORK}/Versions/A/Kit",
            f"{FRAMEWORK}/Versions/A/Resources/kit.txt",
            f"{FRAMEWORK}/Versions/A/Resources/Info.plist",
            "Contents/PlugIns/Data.bundle/Contents/Info.plist",
            "Contents/PlugIns/Data.bundle/Contents/_CodeSignature/CodeSignature",
        ):
            for change in ("changed", "removed", "moved out"):
                with self.subTest(name=name, change=change):
                    self.build()
                    if change == "changed":
                        self.write(name, signer.read(self.inside(name)) + b" ")
                    elif change == "removed":
                        os.remove(self.inside(name))
                    else:
                        os.path.exists(self.path("outside")) and os.remove(
                            self.path("outside")
                        )
                        self.move_out(name)
                    self.refused(self.app, ".")

    def test_replaced_folders_are_refused(self):
        for name in ("Contents", "Contents/Resources", FRAMEWORK):
            with self.subTest(name=name):
                self.build()
                shutil.rmtree(self.path("outside"), ignore_errors=True)
                self.move_out(name)
                self.refused(self.app, ".")

    def test_changed_links_are_refused(self):
        for name, target in (
            ("Contents/Resources/link", "en.lproj/b.txt"),
            (f"{FRAMEWORK}/Kit", "Versions/A/Resources"),
            (f"{FRAMEWORK}/Kit", "/usr/lib/dyld"),
            (f"{FRAMEWORK}/Versions/Current", "../../../Resources"),
        ):
            with self.subTest(name=name, target=target):
                self.build()
                self.relink(name, target)
                self.refused(self.app, ".")

    def test_links_and_files_that_replace_each_other(self):
        link = "Contents/Resources/link"
        os.remove(self.inside(link))
        self.write(link, b"a.txt")
        self.refused(self.app, "link was changed")
        self.build()
        os.rename(self.inside("Contents/MacOS/tool"), self.path("tool"))
        os.symlink(self.path("tool"), self.inside("Contents/MacOS/tool"))
        self.refused(self.app, "was replaced by a link")

    def test_links_that_lead_outside_are_refused(self):
        for target, allowed in (
            ("/etc/hosts", False),
            ("../../../x", False),
            ("gone", False),
            ("/System/Library/x", True),
            ("/System/../etc/hosts", False),
        ):
            with self.subTest(target=target):
                self.relink("Contents/Resources/link", target)
                self.sign()
                self.assertEqual(self.verify(self.app, strict=False), NAMES)
                if allowed:
                    self.assertEqual(self.verify(self.app), NAMES)
                else:
                    self.refused(self.app, "leads")

    def test_names_with_another_case(self):
        """As in SnapGene, Acrobat 2020 and BrightPay, which codesign accepts."""
        self.write("Contents/Resources/Folder/File.txt")
        self.relink("Contents/Resources/link", "../resources/folder/FILE.txt")
        kit = self.inside(f"{FRAMEWORK}/Versions/A/Resources")
        os.rename(os.path.join(kit, "Info.plist"), os.path.join(kit, "info.plist"))
        signer.sign_bundle(os.path.dirname(kit), "kit", self.chain, "Kit")
        self.sign()
        self.assertEqual(self.verify(self.app), NAMES)
        self.write("Contents/Resources/Folder/File.txt", b"changed")
        self.refused(self.app, "File.txt was changed")
        self.relink("Contents/Resources/link", "../resources/folder/other.txt")
        self.sign()
        self.refused(self.app, "leads to nothing")

    def test_nested_code_can_link_into_the_app_around_it(self):
        """As Carbon Copy Cloner's helper app does."""
        kit = self.inside(f"{FRAMEWORK}/Versions/A")
        link = os.path.join(kit, "Resources", "link")
        os.symlink("../../../../../Resources/a.txt", link)
        signer.sign_bundle(kit, "kit", self.chain, "Kit", kinds=(1, 2))
        self.sign()
        self.assertEqual(self.verify(self.app), NAMES)
        self.refused(self.inside(FRAMEWORK), "leads outside")

    def test_only_the_outermost_code_has_to_meet_its_own_requirement(self):
        kit = self.inside(f"{FRAMEWORK}/Versions/A")
        signer.sign_bundle(kit, "kit", self.chain, "Kit", own="com.example.other")
        self.assertEqual(self.verify(self.app), NAMES)
        self.refused(self.inside(FRAMEWORK), "its own requirement")

    def test_main_file_of_a_bundle_stands_for_the_bundle(self):
        """A folder without a dot in its name is not nested code, but its files are."""
        jre = "Contents/PlugIns/jre/Contents"
        info = {"CFBundleIdentifier": "jre", "CFBundleExecutable": "java"}
        self.write(f"{jre}/Info.plist", plistlib.dumps(info))
        self.write(f"{jre}/Resources/a.txt")
        signer.sign_bundle(self.inside(jre), "jre", self.chain, "MacOS/java")
        main = self.inside(f"{jre}/MacOS/java")
        self.assertEqual(self.verify(main, "info[CFBundleIdentifier] = jre"), NAMES)
        self.write(f"{jre}/Resources/a.txt", b"changed")
        self.refused(main, "a.txt was changed")
        other = signer.sign_tool(self.inside(f"{jre}/MacOS/other"), "o", self.chain)
        self.assertEqual(len(other), 20)
        self.assertEqual(self.verify(self.inside(f"{jre}/MacOS/other")), NAMES)

    def test_nested_code_from_someone_else(self):
        other = signer.make_signer(leaf_unit="OTHER12345")
        kit = self.inside(f"{FRAMEWORK}/Versions/A")
        for chain in (other, None):
            for deep in (True, False):
                with self.subTest(ad_hoc=chain is None, deep=deep):
                    signer.sign_bundle(kit, "kit", chain, "Kit", team="OTHER12345")
                    self.refused(self.app, ".", deep=deep)

    def test_without_deep_only_the_signer_of_nested_code_is_checked(self):
        self.write(f"{FRAMEWORK}/Versions/A/Resources/x")
        self.refused(self.app, "was added")
        self.assertEqual(self.verify(self.app, deep=False), NAMES)

    def test_framework_that_does_not_name_its_code(self):
        """codesign then has the code as one of the sealed files."""
        kit = f"{FRAMEWORK}/Versions/A"
        shutil.rmtree(self.inside(f"{kit}/_CodeSignature"))
        self.write(f"{kit}/Resources/Info.plist", plistlib.dumps({"a": "b"}))
        signer.sign_tool(self.inside(f"{kit}/Kit"), "code", self.chain)
        nested = {"Kit": "identifier code"}
        signer.sign_bundle(self.inside(kit), "kit", self.chain, nested=nested)
        self.sign()
        self.assertEqual(self.verify(self.app), NAMES)
        signer.sign_tool(self.inside(f"{kit}/Kit"), "other", self.chain)
        self.refused(self.app, "does not meet the requirement")

    def test_framework_whose_code_is_not_where_it_says(self):
        """As the copy of R in JASP."""
        kit = f"{FRAMEWORK}/Versions/A"
        shutil.rmtree(self.inside(f"{kit}/_CodeSignature"))
        os.remove(self.inside(f"{FRAMEWORK}/Kit"))
        os.remove(self.inside(f"{kit}/Kit"))
        info = plistlib.dumps({"CFBundleExecutable": "lib/kit.dylib"})
        self.write(f"{kit}/Resources/Info.plist", info)
        self.write(f"{kit}/Resources/lib/kit.dylib", b"code")
        signer.sign_bundle(self.inside(kit), "kit", self.chain)
        self.sign()
        self.assertEqual(self.verify(self.app), NAMES)
        self.write(f"{kit}/Resources/lib/kit.dylib", b"changed")
        self.refused(self.app, "kit.dylib was changed")
        self.write(f"{kit}/lib/kit.dylib", b"code")
        self.refused(self.app, "invalid CFBundleExecutable")

    def test_framework_without_code_whose_info_plist_has_another_case(self):
        """As the copy of Mono in BrightPay. codesign has it as one of the files."""
        kit = f"{FRAMEWORK}/Versions/A"
        shutil.rmtree(self.inside(f"{kit}/_CodeSignature"))
        os.remove(self.inside(f"{kit}/Resources/Info.plist"))
        self.write(f"{kit}/Resources/info.plist", plistlib.dumps({"a": "b"}))
        signer.sign_bundle(self.inside(kit), "kit", self.chain)
        sealed = signer.read(self.inside(f"{kit}/_CodeSignature/CodeResources"))
        self.assertIn(b"info.plist", sealed)
        self.sign()
        self.assertEqual(self.verify(self.app), NAMES)

    def test_without_strict_the_layout_is_not_checked(self):
        self.write("x")
        self.write(f"{FRAMEWORK}/x")
        self.refused(self.app, "not covered")
        self.assertEqual(self.verify(self.app, strict=False), NAMES)

    def test_without_strict_the_current_version_can_be_a_copy(self):
        """As in atemOSC, whose image was made without links."""
        for name in ("Versions/Current", "Kit", "Resources"):
            path = self.inside(f"{FRAMEWORK}/{name}")
            source = os.path.realpath(path)
            os.remove(path)
            (shutil.copytree if os.path.isdir(source) else shutil.copy)(source, path)
        self.sign()
        self.refused(self.app, "current version somewhere else")
        self.assertEqual(self.verify(self.app, strict=False), NAMES)
        self.write(f"{FRAMEWORK}/Versions/Current/Resources/kit.txt", b"changed")
        self.refused(self.app, "kit.txt was changed", strict=False)
        shutil.rmtree(self.inside(f"{FRAMEWORK}/Versions/Current"))
        os.symlink(self.tmp, self.inside(f"{FRAMEWORK}/Versions/Current"))
        self.refused(self.app, "version somewhere else", strict=False)

    @unittest.skipIf(os.name == "nt", "Windows has no executable bit")
    def test_files_beside_the_sealed_part_that_codesign_allows(self):
        for name in (
            ".DS_Store",
            f"{FRAMEWORK}/.DS_Store",
            f"{FRAMEWORK}/Versions/.DS_Store",
            f"{FRAMEWORK}/module.map",
        ):
            with self.subTest(name=name):
                self.write(name)
                self.assertEqual(self.verify(self.app), NAMES)
                os.chmod(self.inside(name), 0o755)
                self.refused(self.app, "not covered|not a|no signature")
                os.remove(self.inside(name))
        for name in (
            "module.map",
            f"{FRAMEWORK}/Versions/module.map",
            f"{FRAMEWORK}/module.modulemap",
        ):
            with self.subTest(name=name):
                self.write(name)
                self.refused(self.app, ".")
                os.remove(self.inside(name))

    def test_rules_that_leave_out_files_are_refused(self):
        rules = {**signer.RULES, "^Resources/": {"omit": True, "weight": 5000.0}}
        self.build(rules)
        self.refused(self.app, "leaves out files")
        self.assertEqual(self.verify(self.app, strict=False), NAMES)

    def test_outdated_seal_is_refused(self):
        path = self.inside("Contents/_CodeSignature/CodeResources")
        sealed = plistlib.dumps({"files": {}, "rules": {}})
        signer.write(path, sealed)
        info = signer.read(self.inside("Contents/Info.plist"))
        signer.sign_tool(
            self.inside("Contents/MacOS/App"),
            "com.example.app",
            self.chain,
            info,
            seal=sealed,
            embed=False,
        )
        self.refused(self.app, "outdated resource seal")

    def test_bad_executable_names(self):
        for name in ("../../x", "..", 5, "x/App", "MacOS/../x", "MacOS/no", "MacOS/"):
            with self.subTest(name=name):
                info = plistlib.dumps({**INFO, "CFBundleExecutable": name})
                self.write("Contents/Info.plist", info)
                self.refused(self.app, "invalid CFBundleExecutable")

    def test_executable_names_that_macos_understands(self):
        self.write("Contents/Info.plist", plistlib.dumps({"CFBundleExecutable": ""}))
        self.sign()
        self.assertEqual(self.verify(self.app), NAMES)
        info = plistlib.dumps({"CFBundleExecutable": "MacOS/App"})
        self.write("Contents/Info.plist", info)
        self.sign()
        self.assertEqual(self.verify(self.app), NAMES)
        self.write("Contents/MacOS/MacOS/App")
        self.refused(self.app, "invalid CFBundleExecutable")

    def test_script_next_to_the_info_plist(self):
        """The language packs of LibreOffice have their script there."""
        app = self.path("Pack.app")
        contents = os.path.join(app, "Contents")
        info = plistlib.dumps({"CFBundleExecutable": "Pack"})
        script = b"#!/bin/sh\n"
        signer.write(os.path.join(contents, "Info.plist"), info)
        signer.sign_library(contents, "pack", self.chain, "Pack", script)
        self.assertEqual(self.verify(app, "identifier pack"), NAMES)
        signer.write(os.path.join(contents, "Pack"), b"#!/bin/zs\n")
        self.refused(app, "was changed")
        signer.write(os.path.join(contents, "Pack"), script)
        signer.write(os.path.join(contents, "MacOS", "Pack"), script)
        self.refused(app, "was added|not covered")
        shutil.rmtree(os.path.join(contents, "MacOS"))
        program = signer.macho(lambda *_: b"", b"code")
        signer.sign_library(contents, "pack", self.chain, "Pack", program)
        self.refused(app, ".")

    def test_bundle_without_an_info_plist(self):
        """The plugins of SketchUp 2019 are like this, inside its app."""
        plugin = "Contents/PlugIns/Export.plugin"
        root = self.inside(f"{plugin}/Contents")
        self.write(f"{plugin}/Contents/Resources/a.txt", b"a")
        signer.sign_bundle(root, "export", self.chain, "MacOS/Export")
        self.nested["PlugIns/Export.plugin"] = "identifier export"
        self.sign()
        self.assertEqual(self.verify(self.app), NAMES)
        program = self.inside(f"{plugin}/Contents/MacOS/Export")
        for path in (self.inside(plugin), program):
            self.assertEqual(self.verify(path, "identifier export"), NAMES)

        self.write(f"{plugin}/Contents/Resources/b.txt")
        for path in (self.app, self.inside(plugin), program):
            self.refused(path, "b.txt was added")
        os.remove(self.inside(f"{plugin}/Contents/Resources/b.txt"))
        self.write(f"{plugin}/Contents/Info.plist", plistlib.dumps(INFO))
        self.refused(self.app, ".")
        os.remove(self.inside(f"{plugin}/Contents/Info.plist"))
        os.rename(program, f"{program}er")
        self.refused(self.app, "no Info.plist")
        os.symlink(f"{program}er", program)
        self.refused(self.app, "is a link")

    def test_info_plist_in_the_code_of_a_bundle_without_one(self):
        """codesign does not look at it there, unlike in a tool."""
        root = self.path("Export.plugin", "Contents")
        program = os.path.join(root, "MacOS", "Export")
        signer.sign_bundle(root, "export", self.chain, "MacOS/Export")
        sealed = signer.read(os.path.join(root, "_CodeSignature", "CodeResources"))

        def sign(content):
            parts = signer.signature(content, "export", self.chain, None, sealed)
            return signer.embedded(parts)

        signer.write(program, signer.macho(sign, b"code", plistlib.dumps(INFO)))
        plugin = self.path("Export.plugin")
        self.assertEqual(self.verify(plugin), NAMES)
        with self.assertRaises(RequirementNotMet):
            self.verify(plugin, "info[CFBundleExecutable] exists")

    def test_bundle_whose_info_plist_was_removed(self):
        root = self.path("Export.plugin", "Contents")
        info = plistlib.dumps({"CFBundleExecutable": "Export"})
        signer.write(os.path.join(root, "Info.plist"), info)
        signer.sign_bundle(root, "export", self.chain, "MacOS/Export")
        self.assertEqual(self.verify(self.path("Export.plugin")), NAMES)
        os.remove(os.path.join(root, "Info.plist"))
        self.refused(self.path("Export.plugin"), "missing its Info.plist")

    def test_other_places_without_an_info_plist(self):
        root = self.path("Flat.bundle")
        signer.sign_bundle(root, "flat", self.chain, "Flat")
        self.assertEqual(self.verify(root, "identifier flat"), NAMES)
        kit = self.path("Kit.framework")
        version = os.path.join(kit, "Versions", "A")
        signer.sign_bundle(version, "kit", self.chain, "Kit")
        os.symlink("A", os.path.join(kit, "Versions", "Current"))
        self.refused(kit, "no Info.plist")

    def test_file_with_archives_for_code(self):
        """A static library with a header for several architectures is no Mach-O file."""
        kit = f"{FRAMEWORK}/Versions/A"
        library = b"!<arch>\n" + b"x" * 64
        header = struct.pack(">7I", 0xCAFEBABE, 1, 7, 3, 28, len(library), 0)
        signer.sign_library(
            self.inside(kit), "kit", self.chain, "Kit", header + library
        )
        self.assertEqual(self.verify(self.app), NAMES)
        self.write(f"{kit}/Kit", header + library[:-1] + b"y")
        self.refused(self.app, "was changed")
        self.write(f"{kit}/Kit", header + b"!<arch>x" + library[8:])
        self.refused(self.app, "Mach-O")

    def test_bundles_that_are_not_clear(self):
        os.mkdir(self.inside(f"{FRAMEWORK}/Contents"))
        self.refused(self.app, "app or a framework")
        shutil.rmtree(self.inside("Contents/_CodeSignature"))
        self.refused(self.app, ".")
        os.mkdir(self.path("Empty.app"))
        self.refused(self.path("Empty.app"), "no Info.plist")


@unittest.skipUnless(HAVE_CRYPTO, "cryptography and asn1crypto are not installed")
class TestRequirement(unittest.TestCase):
    def setUp(self):
        self.code = CodeIdentity(
            "com.example.app",
            signer.make_signer().certs,
            frozenset({b"\1" * 20}),
            info={"CFBundleVersion": "1.2.3"},
        )

    def check(self, text, code=None):
        return evaluate(parse_requirement(text), code or self.code)

    def test_true(self):
        for text in (
            "always",
            "identifier com.example.app",
            'identifier = "com.example.app" /* comment */ # more',
            "! identifier other",
            "never or always and always",
            "always or never and never",
            f'cdhash H"{"01" * 20}"',
            "platform = 0",
            "info[CFBundleVersion] = 1.2*",
            "info[CFBundleVersion] = *2.3",
            "info [CFBundleVersion] exists",
            "info[CFBundleVersion] > 1.2",
            "info[CFBundleVersion] >= 1.2.3 and info[CFBundleVersion] <= 1.2.3",
            "info[CFBundleVersion] < 1.10 and info[CFBundleVersion] > 01.2.1",
            "info[CFBundleVersion] < 99999999999999999999",
            "certificate leaf[subject.OU] > ABCDE12344",
            "certificate leaf[subject.OU] = ABCDE12345",
            "certificate leaf[subject.OU] = 0x41424344453132333435",
            "certificate leaf[subject.OU] = 0x414243*",
            'cert root[subject.CN] = "Test Root CA"',
            'certificate 1[subject.CN] = *"Intermediate"*',
            "certificate leaf[field.1.2.840.113635.100.6.1.13] exists",
            "certificate leaf[field.1.2.840.113635.100.6.1.13] /* exists */",
            "! certificate 1[field.1.2.840.113635.100.6.2.6] exists",
            "! certificate 5[subject.CN] exists",
            "anchor trusted",
            "certificate root trusted",
            "! certificate leaf trusted",
            "! certificate 1 trusted",
            "! certificate 5 trusted",
        ):
            with self.subTest(text=text):
                self.assertTrue(self.check(text))

    def test_false(self):
        for text in (
            "never",
            "anchor apple",
            "identifier COM.EXAMPLE.APP",
            "(always or always) and never",
            f'certificate leaf = H"{"00" * 20}"',
            "certificate leaf[subject.OU] = ABCDE1234",
            "certificate leaf[subject.OU] = abcde12345",
            'certificate leaf[subject.OU] = "0x41424344453132333435"',
            "certificate leaf[subject.OU] = 0x41ff",
            "info[Other] exists",
            "info[CFBundleVersion] > 1.2.3",
            "info[CFBundleVersion] < 1.2.3",
            "info[CFBundleVersion] >= 1.2.a",
            "info[Other] >= 0",
            "info[Other] < 9",
        ):
            with self.subTest(text=text):
                self.assertFalse(self.check(text))

    def test_code_without_a_certificate(self):
        code = CodeIdentity("com.example.app")
        self.assertTrue(self.check("identifier com.example.app", code))
        self.assertTrue(self.check("! certificate leaf[subject.CN] exists", code))
        for text in (
            "anchor apple",
            "anchor apple generic",
            "anchor trusted",
            "cert root trusted",
            "cert leaf[subject.CN]",
        ):
            with self.subTest(text=text):
                self.assertFalse(self.check(text, code))

    def test_hexadecimal_values(self):
        """codesign shows a requirement's text like this if it is not ASCII."""
        for text, value in (
            ("0x48c3a475", "H\u00e4u"),
            ("0xC3A4", "\u00e4"),
            ('"0x4142"', "0x4142"),
        ):
            with self.subTest(text=text):
                tree = parse_requirement(f"certificate leaf[subject.CN] = {text}")
                self.assertEqual(
                    tree, ("certificate", 0, "subject.CN", "equals", value)
                )
        for text in ("0x", "0x414", "0xzz"):
            with self.subTest(text=text), self.assertRaises(RequirementError):
                parse_requirement(f"certificate leaf[subject.CN] = {text}")

    def test_unsupported_parts_never_count_as_false(self):
        for text in (
            "notarized",
            'info[CFBundleVersion] > "1.\u00e9"',
            "certificate leaf[timestamp.1.2.3] exists",
        ):
            for form in ("{}", "!{}", "always and {}"):
                with self.subTest(text=text, form=form):
                    with self.assertRaises(RequirementError):
                        self.check(form.format(text))

    def test_unknown_words_are_refused(self):
        for text in ("identifier a or nonsense", "never and host", "nonsense"):
            with (
                self.subTest(text),
                self.assertRaisesRegex(
                    RequirementError, "Unexpected '(nonsense|host)'"
                ),
            ):
                parse_requirement(text)

    def test_compiled_form(self):
        self.assertEqual(
            parse_compiled(bytes.fromhex("000000020000000161000000")),
            ("identifier", "a"),
        )
        self.assertEqual(parse_compiled(bytes.fromhex("0000000d")), ("trusted",))
        at_least = "0000000a" + "0000000161000000" + "00000008" + "0000000131000000"
        self.assertEqual(
            parse_compiled(bytes.fromhex(at_least)), ("info", "a", ">=", "1")
        )
        self.assertEqual(
            parse_compiled(bytes.fromhex("0000000cffffffff")), ("trusted", -1)
        )
        for data in (
            "",
            "00000002",
            "0000000200000005610000",
            "000000ff",
            "0000000100",
        ):
            with self.subTest(data=data), self.assertRaises(RequirementError):
                parse_compiled(bytes.fromhex(data))

    def test_deep_nesting_is_refused(self):
        for text in ("(" * 5000 + "always" + ")" * 5000, "!" * 5000 + "always"):
            with self.assertRaises(RequirementError):
                parse_requirement(text)
        with self.assertRaises(RequirementError):
            parse_compiled(b"\0\0\0\x09" * 5000 + b"\0\0\0\1")


@unittest.skipUnless(HAVE_CRYPTO, "cryptography and asn1crypto are not installed")
@unittest.skipUnless(sys.platform == "darwin", "codesign is only on macOS")
class TestAgainstCodesign(unittest.TestCase):
    """Compare with codesign, using a tool that comes with macOS."""

    TOOL = "/usr/bin/true"

    def test_requirements(self):
        shown = subprocess.run(
            ["/usr/bin/codesign", "-d", "-r-", self.TOOL],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        for text in (
            shown.split("designated => ")[1].strip(),
            "anchor apple",
            "anchor apple generic",
            "! anchor apple",
            'certificate root[subject.CN] = "Apple Root CA"',
            'certificate leaf[subject.CN] = "Developer ID"*',
            'certificate -2[subject.O] = *"Inc"*',
            "certificate 3[subject.CN] exists",
            "certificate leaf[field.1.2.840.113635.100.6.1.13] exists",
            'anchor = H"611e5b662c593a08ff58d14ae22452d198df6c60"',
        ):
            command = ["/usr/bin/codesign", "--verify", f"-R={text}", self.TOOL]
            wanted = subprocess.run(command, capture_output=True).returncode == 0
            with self.subTest(text=text):
                try:
                    verify_code_signature(self.TOOL, text)
                    found = True
                except RequirementNotMet:
                    found = False
                self.assertEqual(found, wanted)


if __name__ == "__main__":
    unittest.main()
