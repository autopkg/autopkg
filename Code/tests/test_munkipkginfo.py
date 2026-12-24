#!/usr/local/autopkg/python
"""
Tests for autopkglib.munkipkginfo.

The golden plists in fixtures/munkipkginfo are what Munki 7.4.3's makepkginfo printed for fixtures/applefmt/component.pkg and product.pkg, with _metadata removed.

The expected values in the crafted-package tests come from running that makepkginfo on packages built with pkgbuild and productbuild that carry the same PackageInfo and Distribution content as the archives built here.

Set AUTOPKG_MUNKIPKGINFO_CORPUS to a directory of .pkg files, each next to the makepkginfo output for it in a .plist of the same name, to compare every one of them.
"""

import datetime
import hashlib
import os
import plistlib
import shutil
import sys
import tempfile
import threading
import unittest
import zipfile
from contextlib import nullcontext
from unittest import mock
from xml.sax.saxutils import quoteattr

from autopkglib import munkipkginfo
from autopkglib.applefmt.dmg import Volume
from autopkglib.applefmt.xar import XarWriter
from autopkglib.munkipkginfo import PkginfoError, make_pkginfo
from tests.test_applefmt_dmg import has_7zip

HERE = os.path.dirname(__file__)
APPLEFMT = os.path.join(HERE, "fixtures", "applefmt")
GOLDEN = os.path.join(HERE, "fixtures", "munkipkginfo")
COMPONENT = os.path.join(APPLEFMT, "component.pkg")
PRODUCT = os.path.join(APPLEFMT, "product.pkg")
CORPUS = os.environ.get("AUTOPKG_MUNKIPKGINFO_CORPUS")
# Space-separated names of corpus packages whose receipts come from the Distribution.
UNORDERED_RECEIPTS = os.environ.get("AUTOPKG_MUNKIPKGINFO_UNORDERED", "").split()


def golden(name):
    with open(os.path.join(GOLDEN, name), "rb") as fh:
        return plistlib.load(fh)


def without_metadata(pkginfo):
    return {k: v for k, v in pkginfo.items() if k != "_metadata"}


def package_info(identifier, version, extra="", payload=True, kbytes="2"):
    payload_el = (
        f'<payload numberOfFiles="4" installKBytes={quoteattr(kbytes)}/>'
        if payload
        else ""
    )
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        f'<pkg-info overwrite-permissions="true" relocatable="false" identifier={quoteattr(identifier)} postinstall-action="none" version={quoteattr(version)} format-version="2" generator-version="InstallCmds-1001 (25A1)" auth="root" {extra}>\n'
        f"    {payload_el}\n"
        "    <bundle-version/>\n"
        "</pkg-info>\n"
    ).encode()


def distribution(body):
    return (
        '<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n'
        '<installer-gui-script minSpecVersion="2">\n'
        f"{body}\n"
        "</installer-gui-script>\n"
    ).encode()


TWO_REFS = """    <choices-outline><line choice="c1"/><line choice="c2"/></choices-outline>
    <choice id="c1" visible="false" {c1}><pkg-ref id="com.example.rs"/></choice>
    <choice id="c2" visible="false"><pkg-ref id="com.example.rs2"/></choice>
    <pkg-ref id="com.example.rs" version="2.0" installKBytes="2" updateKBytes="0" {ref1}>#comp.pkg</pkg-ref>
    <pkg-ref id="com.example.rs2" version="3.0" installKBytes="2" updateKBytes="0" {ref2}>#base2.pkg</pkg-ref>"""


class PackageBuilder:
    """Writes small flat packages with XarWriter."""

    def __init__(self, test):
        self.dir = tempfile.mkdtemp(prefix="munkipkginfo_")
        test.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def component(self, name, info):
        path = os.path.join(self.dir, name)
        with XarWriter(path) as writer:
            writer.add_bytes("Bom", b"bom")
            writer.add_bytes("Payload", b"payload")
            writer.add_bytes("PackageInfo", info)
        return path

    def product(self, name, dist, components):
        path = os.path.join(self.dir, name)
        with XarWriter(path) as writer:
            writer.add_bytes("Distribution", dist)
            for comp_name, info in components:
                writer.add_directory(comp_name)
                writer.add_bytes(f"{comp_name}/Bom", b"bom")
                writer.add_bytes(f"{comp_name}/Payload", b"payload")
                writer.add_bytes(f"{comp_name}/PackageInfo", info)
        return path

    def two_ref_product(self, name, c1="", ref1="", ref2="", info1=None):
        dist = distribution(TWO_REFS.format(c1=c1, ref1=ref1, ref2=ref2))
        return self.product(
            name,
            dist,
            [
                ("comp.pkg", info1 or package_info("com.example.rs", "2.0")),
                ("base2.pkg", package_info("com.example.rs2", "3.0")),
            ],
        )


class TestGolden(unittest.TestCase):
    def test_component_pkginfo_matches_makepkginfo(self):
        result = make_pkginfo(COMPONENT)
        self.assertEqual(without_metadata(result), golden("component.plist"))

    def test_product_pkginfo_matches_makepkginfo(self):
        result = make_pkginfo(PRODUCT)
        self.assertEqual(without_metadata(result), golden("product.plist"))

    def test_pkgname_does_not_change_a_flat_package(self):
        # makepkginfo's --pkgname only picks a package inside a disk image.
        result = make_pkginfo(COMPONENT, ["--pkgname", "Other"])
        self.assertEqual(result["name"], "component")
        self.assertEqual(without_metadata(result), golden("component.plist"))

    def test_metadata_present(self):
        before = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
        metadata = make_pkginfo(COMPONENT)["_metadata"]
        self.assertEqual(
            set(metadata),
            {"created_by", "creation_date", "munki_version", "os_version"},
        )
        self.assertIsInstance(metadata["created_by"], str)
        self.assertIsInstance(metadata["creation_date"], datetime.datetime)
        self.assertIsNone(metadata["creation_date"].tzinfo)
        self.assertGreaterEqual(
            metadata["creation_date"], before.replace(microsecond=0)
        )
        self.assertTrue(metadata["munki_version"].startswith("AutoPkg "))
        self.assertIsInstance(metadata["os_version"], str)
        plistlib.dumps(metadata)

    def test_not_a_flat_package_raises(self):
        tmp = tempfile.mkdtemp(prefix="munkipkginfo_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        bundle = os.path.join(tmp, "Bundle.pkg")
        os.makedirs(os.path.join(bundle, "Contents"))
        zipped = os.path.join(tmp, "Zipped.pkg")
        with zipfile.ZipFile(zipped, "w") as zf:
            zf.writestr("PackageInfo", "<pkg-info/>")
        zip_name = os.path.join(tmp, "Archive.zip")
        shutil.copy(COMPONENT, zip_name)
        missing = os.path.join(tmp, "Missing.pkg")
        # makepkginfo also fails on these copies of a valid component, since installer -query rejects them.
        upper = os.path.join(tmp, "Upper.PKG")
        shutil.copy(COMPONENT, upper)
        mpkg = os.path.join(tmp, "Flat.mpkg")
        shutil.copy(COMPONENT, mpkg)
        cases = {
            bundle: "is a bundle-style package",
            zipped: "Cannot read .*Zipped.pkg",
            zip_name: "is not a package or a disk image",
            missing: "There is no file at",
            upper: "is not a .pkg or .mpkg file",
            mpkg: "has no Distribution",
        }
        for path, message in cases.items():
            with self.subTest(path=os.path.basename(path)):
                with self.assertRaisesRegex(PkginfoError, message):
                    make_pkginfo(path)

    def test_hash_and_size_come_from_the_file(self):
        result = make_pkginfo(PRODUCT)
        with open(PRODUCT, "rb") as fh:
            digest = hashlib.sha256(fh.read()).hexdigest()
        self.assertEqual(result["installer_item_hash"], digest)
        self.assertEqual(
            result["installer_item_size"], os.path.getsize(PRODUCT) // 1024
        )
        self.assertEqual(result["installer_item_location"], "product.pkg")


@unittest.skipIf(sys.platform == "win32", "Disk images need macOS or Linux")
class TestSameAsMakepkginfo(unittest.TestCase):
    """The arguments in cases.plist give what makepkginfo gave for them."""

    def setUp(self):
        self.folder = tempfile.mkdtemp(prefix="munkipkginfo_")
        self.addCleanup(shutil.rmtree, self.folder)
        for folder in (GOLDEN, APPLEFMT):
            for name in os.listdir(folder):
                if name.endswith((".dmg", ".pkg")):
                    shutil.copy(os.path.join(folder, name), self.folder)
        self.golden = golden("cases.plist")
        with open(os.path.join(self.folder, "script.sh"), "w", newline="") as f:
            f.write(self.golden["script"])

    def check(self, *, with_images: bool) -> None:
        checked = 0
        for case in self.golden["cases"]:
            if case["arguments"][0].endswith(".dmg") != with_images:
                continue
            checked += 1
            arguments = [a.replace("FILES", self.folder) for a in case["arguments"]]
            with self.subTest(arguments=case["arguments"]):
                if "pkginfo" not in case:
                    with self.assertRaises(PkginfoError):
                        make_pkginfo(arguments[0], arguments[1:], self.folder)
                    continue
                pkginfo = make_pkginfo(arguments[0], arguments[1:], self.folder)
                # Compare what ends up in the file, with its types.
                pkginfo = plistlib.loads(plistlib.dumps(without_metadata(pkginfo)))
                self.assertEqual(pkginfo, case["pkginfo"])
        self.assertGreater(checked, 30)

    def test_packages(self):
        self.check(with_images=False)

    @unittest.skipUnless(has_7zip(), "Requires 7-Zip 25.01 or later")
    def test_disk_images(self):
        self.check(with_images=True)


@unittest.skipIf(sys.platform == "win32", "Disk images need macOS or Linux")
class TestVolumes(unittest.TestCase):
    """What is on a disk image, without needing 7-Zip."""

    def setUp(self):
        self.folder = tempfile.mkdtemp(prefix="munkipkginfo_")
        self.addCleanup(shutil.rmtree, self.folder)
        self.image = os.path.join(self.folder, "Image.dmg")
        self.volume = os.path.join(self.folder, "volume")
        os.mkdir(self.volume)

    def make(self, *arguments: str, trailer: bytes = b"koly") -> dict:
        with open(self.image, "wb") as f:
            f.write(bytes(1024) + trailer.ljust(512, b"\0"))
        self.logged: list[str] = []
        volume = Volume(self.volume, sorted(os.listdir(self.volume)))
        with mock.patch.object(
            munkipkginfo, "unpacked_image", return_value=nullcontext(volume)
        ):
            return make_pkginfo(self.image, arguments, log=self.logged.append)

    def test_writable_image_has_no_hash(self):
        os.mkdir(os.path.join(self.volume, "A.app"))
        self.assertEqual(len(self.make()["installer_item_hash"]), 64)
        self.assertEqual(self.logged, [])
        self.assertEqual(self.make(trailer=b"")["installer_item_hash"], "N/A")
        self.assertIn("writable", self.logged[0])

    def test_item_that_is_not_there(self):
        # makepkginfo makes a pkginfo that cannot be installed.
        for arguments in (("-i", "A.app"), ("-p", "A.pkg"), ("-p", "A.app")):
            with self.subTest(arguments=arguments):
                with self.assertRaisesRegex(PkginfoError, "There is no|not a package"):
                    self.make(*arguments)

    def test_item_outside_the_image(self):
        os.mkdir(os.path.join(self.folder, "A.app"))
        with self.assertRaisesRegex(PkginfoError, "not a valid path"):
            self.make("-i", "../A.app")
        with self.assertRaisesRegex(PkginfoError, "There is no"):
            self.make("-i", os.path.join(self.folder, "A.app"))

    def test_macos_only_items(self):
        os.makedirs(os.path.join(self.volume, "A.pkg", "Contents"))
        with self.assertRaisesRegex(PkginfoError, "only supported on macOS"):
            self.make()
        resources = os.path.join(self.volume, "Install.app/Contents/Resources")
        os.makedirs(resources)
        with open(os.path.join(resources, "startosinstall"), "w"):
            pass
        with self.assertRaisesRegex(PkginfoError, "needs macOS"):
            self.make("-i", "Install.app")

    def test_windows(self):
        with mock.patch.object(munkipkginfo, "is_windows", return_value=True):
            with self.assertRaisesRegex(PkginfoError, "macOS and Linux"):
                self.make()

    def test_nothing_to_find_an_installed_item_with(self):
        with zipfile.ZipFile(self.image, "w"):
            pass
        os.mkdir(os.path.join(self.volume, "A.app"))
        self.make()
        self.assertEqual(self.logged, [])
        with mock.patch.object(
            munkipkginfo,
            "_pkginfo_from_volume",
            return_value={"name": "A", "version": "1"},
        ):
            self.make()
        self.assertIn("nothing that tells Munki", self.logged[0])


class TestCraftedPackages(unittest.TestCase):
    def setUp(self):
        self.build = PackageBuilder(self)

    def test_component_postinstall_action(self):
        # makepkginfo (through installer -query) maps only these exact lowercase values.
        cases = {
            "restart": "RequireRestart",
            "logout": "RequireLogout",
            "shutdown": "RequireShutdown",
            "none": None,
            "Restart": None,
            "RequireRestart": None,
            "recommendrestart": None,
            "bogus": None,
        }
        for action, expected in cases.items():
            with self.subTest(action=action):
                info = package_info("com.example.rs", "2.0").replace(
                    b'postinstall-action="none"',
                    f"postinstall-action={quoteattr(action)}".encode(),
                )
                path = self.build.component(f"comp-{action}-{len(action)}.pkg", info)
                result = make_pkginfo(path)
                self.assertEqual(result.get("RestartAction"), expected)

    def test_product_on_conclusion(self):
        # (ref1 attrs, ref2 attrs, choice c1 attrs) -> RestartAction from makepkginfo.
        cases = [
            (
                'onConclusion="RecommendRestart"',
                'onConclusion="RequireLogout"',
                "",
                "RequireLogout",
            ),
            (
                'onConclusion="RequireRestart"',
                'onConclusion="RecommendRestart"',
                "",
                "RequireRestart",
            ),
            (
                'onConclusion="RequireShutdown"',
                'onConclusion="RequireRestart"',
                "",
                "RequireShutdown",
            ),
            (
                'onConclusion="RequireLogout"',
                'onConclusion="RequireRestart"',
                "",
                "RequireRestart",
            ),
            (
                'onConclusion="RequireRestart"',
                'onConclusion="RequireLogout"',
                "",
                "RequireRestart",
            ),
            ('onConclusion="RecommendRestart"', "", "", "RecommendRestart"),
            ('onConclusion="requirerestart"', "", "", "RequireRestart"),
            ('onConclusion="requirelogout"', "", "", "RequireLogout"),
            (
                'onConclusion="RequireRestart"',
                "",
                'start_selected="false"',
                "RequireRestart",
            ),
            ('onConclusion="RequireRestart"', "", 'selected="false"', "RequireRestart"),
            ('onConclusion="Bogus"', "", "", None),
            ('onConclusion="None"', "", "", None),
            ('onConclusion=" RequireRestart "', "", "", None),
            ("", "", "", None),
        ]
        for index, (ref1, ref2, c1, expected) in enumerate(cases):
            with self.subTest(ref1=ref1, ref2=ref2, c1=c1):
                path = self.build.two_ref_product(
                    f"p{index}.pkg", c1=c1, ref1=ref1, ref2=ref2
                )
                result = make_pkginfo(path)
                self.assertEqual(result.get("RestartAction"), expected)

    def test_product_on_conclusion_on_a_ref_outside_choices(self):
        dist = distribution(
            """    <pkg-ref id="com.example.rs" onConclusion="RequireRestart"/>
    <choices-outline><line choice="c2"/></choices-outline>
    <choice id="c2" visible="false"><pkg-ref id="com.example.rs2"/></choice>
    <pkg-ref id="com.example.rs" version="2.0" installKBytes="2">#comp.pkg</pkg-ref>
    <pkg-ref id="com.example.rs2" version="3.0" installKBytes="2">#base2.pkg</pkg-ref>"""
        )
        path = self.build.product(
            "outside.pkg",
            dist,
            [
                ("comp.pkg", package_info("com.example.rs", "2.0")),
                ("base2.pkg", package_info("com.example.rs2", "3.0")),
            ],
        )
        self.assertEqual(make_pkginfo(path)["RestartAction"], "RequireRestart")

    def test_product_ignores_component_postinstall_action(self):
        info = package_info("com.example.rs", "2.0").replace(
            b'postinstall-action="none"', b'postinstall-action="restart"'
        )
        path = self.build.two_ref_product("embedded-restart.pkg", info1=info)
        self.assertNotIn("RestartAction", make_pkginfo(path))

    def test_receipts_follow_xar_tool_order(self):
        """
        makepkginfo reads PackageInfo files in the order `xar -tf` lists them, which reverses the TOC order of each directory's members.

        For productbuild's pvf-mac.pkg (TOC order Distribution, MXFPlugIns.pkg, ProVideoFormats.pkg) and the Linux-built CLT product it listed the receipts in the reverse of the TOC order.
        """
        path = self.build.two_ref_product("order.pkg")
        receipts = make_pkginfo(path)["receipts"]
        self.assertEqual(
            [r["packageid"] for r in receipts], ["com.example.rs2", "com.example.rs"]
        )

    def test_component_minimum_os_version(self):
        info = package_info(
            "com.example.minos", "0.9", extra='minimumSystemVersion="12.0"'
        )
        result = make_pkginfo(self.build.component("m-comp-minos.pkg", info))
        self.assertEqual(
            result["receipts"],
            [
                {
                    "installed_size": 2,
                    "minimum_os_version": "12.0",
                    "packageid": "com.example.minos",
                    "version": "0.9",
                }
            ],
        )
        self.assertEqual(result["minimum_os_version"], "12.0")
        self.assertEqual(result["version"], "0.9")
        self.assertEqual(result["name"], "m-comp-minos")
        self.assertEqual(result["installed_size"], 2)

    def test_payload_free_component(self):
        info = package_info("com.example.nopay", "4.0", payload=False)
        result = make_pkginfo(self.build.component("m-comp-nopay.pkg", info))
        self.assertEqual(
            without_metadata(result).keys()
            - {"installer_item_hash", "installer_item_size"},
            {"autoremove", "catalogs", "installer_item_location", "name", "version"},
        )
        self.assertEqual(result["version"], "4.0")

    def test_version_zero_component(self):
        info = package_info("com.example.zero", "0")
        result = make_pkginfo(self.build.component("m-comp-zero.pkg", info))
        self.assertEqual(result["version"], "0")
        self.assertEqual(
            result["receipts"],
            [{"installed_size": 2, "packageid": "com.example.zero", "version": "0"}],
        )

    def test_product_without_product_element(self):
        dist = distribution(
            """    <choices-outline><line choice="c1"/></choices-outline>
    <choice id="c1" visible="false"><pkg-ref id="com.example.minos"/><pkg-ref id="com.example.nopay"/></choice>
    <pkg-ref id="com.example.minos" version="0.9" installKBytes="2" updateKBytes="0">#a.pkg</pkg-ref>
    <pkg-ref id="com.example.nopay" version="4.0" installKBytes="0" updateKBytes="0">#b.pkg</pkg-ref>"""
        )
        path = self.build.product(
            "m-prod-noproduct.pkg",
            dist,
            [
                (
                    "a.pkg",
                    package_info(
                        "com.example.minos", "0.9", extra='minimumSystemVersion="12.0"'
                    ),
                ),
                ("b.pkg", package_info("com.example.nopay", "4.0", payload=False)),
            ],
        )
        result = make_pkginfo(path)
        self.assertEqual(result["version"], "0.9")
        self.assertEqual(result["minimum_os_version"], "12.0")
        self.assertEqual(
            result["receipts"],
            [
                {
                    "installed_size": 2,
                    "minimum_os_version": "12.0",
                    "packageid": "com.example.minos",
                    "version": "0.9",
                }
            ],
        )
        self.assertEqual(result["installed_size"], 2)
        self.assertEqual(result["uninstall_method"], "removepackages")

    def test_product_version_and_volume_check(self):
        dist = distribution(
            """    <product id="x" version="7.1"/>
    <volume-check><allowed-os-versions><os-version min="10.15"/><os-version min="11.0.1"/><os-version min="9.9"/></allowed-os-versions></volume-check>
    <choices-outline><line choice="c1"/></choices-outline>
    <choice id="c1" visible="false"><pkg-ref id="com.example.minos"/></choice>
    <pkg-ref id="com.example.minos" version="0.9" installKBytes="2" updateKBytes="0">#a.pkg</pkg-ref>"""
        )
        path = self.build.product(
            "m-prod-volcheck.pkg",
            dist,
            [
                (
                    "a.pkg",
                    package_info(
                        "com.example.minos", "0.9", extra='minimumSystemVersion="12.0"'
                    ),
                )
            ],
        )
        result = make_pkginfo(path)
        self.assertEqual(result["version"], "7.1")
        self.assertEqual(result["minimum_os_version"], "11.0.1")

    def test_receipts_from_distribution(self):
        # The Distribution productbuild wrote for a product whose only component has no payload.
        dist = distribution("""    <choices-outline>
        <line choice="c1"/>
    </choices-outline>
    <choice id="c1" visible="false">
        <pkg-ref id="com.example.nopay"/>
        <pkg-ref id="com.example.extra"/>
    </choice>
    <pkg-ref id="com.example.nopay" version="4.0" installKBytes="0" updateKBytes="0">#c.pkg</pkg-ref>
    <pkg-ref id="com.example.extra" version="5.0" installKBytes="x"><![CDATA[#extra.pkg]]></pkg-ref>
    <pkg-ref id="com.example.noversion">#nov.pkg</pkg-ref>
    <pkg-ref id="com.example.nopay">
        <bundle-version/>
    </pkg-ref>""")
        path = self.build.product(
            "m-prod-distreceipts.pkg",
            dist,
            [("c.pkg", package_info("com.example.nopay", "4.0", payload=False))],
        )
        result = make_pkginfo(path)
        self.assertEqual(
            result["receipts"],
            [
                {
                    "installed_size": 0,
                    "packageid": "com.example.nopay",
                    "version": "4.0",
                },
                {"packageid": "com.example.extra", "version": "5.0"},
            ],
        )
        self.assertEqual(result["version"], "5.0")
        self.assertNotIn("installed_size", result)
        self.assertTrue(result["uninstallable"])

    def test_name_splits_off_a_version(self):
        # makepkginfo printed these names for copies of component.pkg with these file names.
        info = package_info("com.example.n", "1.0")
        cases = {
            "Foo-1.2.pkg": "Foo",
            "Foo--2.pkg": "Foo",
            "Foo-Bar-3.pkg": "Foo-Bar",
            "Foo-Bar.pkg": "Foo-Bar",
            "Foo 1.2.pkg": "Foo 1.2",
            "Foo-.pkg": "Foo-",
            "Foo--Bar-2.pkg": "Foo--Bar",
        }
        for filename, expected in cases.items():
            with self.subTest(filename=filename):
                path = self.build.component(filename, info)
                self.assertEqual(make_pkginfo(path)["name"], expected)

    def test_malformed_xml_raises(self):
        path = self.build.component("bad.pkg", b"<pkg-info identifier='x'")
        with self.assertRaisesRegex(PkginfoError, "Cannot parse PackageInfo in"):
            make_pkginfo(path)
        dist = b"<installer-gui-script>"
        path = self.build.product("bad-dist.pkg", dist, [])
        with self.assertRaisesRegex(PkginfoError, "Cannot parse Distribution in"):
            make_pkginfo(path)

    def test_doctype_raises(self):
        info = b'<?xml version="1.0"?>\n<!DOCTYPE x [<!ENTITY e "v">]>\n<pkg-info identifier="&e;" version="1"><payload installKBytes="1"/></pkg-info>'
        path = self.build.component("doctype.pkg", info)
        with self.assertRaisesRegex(PkginfoError, "must not declare a DOCTYPE"):
            make_pkginfo(path)

    def test_package_without_package_info_or_distribution_raises(self):
        path = os.path.join(self.build.dir, "empty.pkg")
        with XarWriter(path) as writer:
            writer.add_bytes("Payload", b"payload")
        with self.assertRaisesRegex(PkginfoError, "has no Distribution or PackageInfo"):
            make_pkginfo(path)

    def test_oversized_member_raises(self):
        path = self.build.component("big.pkg", package_info("com.example.big", "1.0"))
        with mock.patch.object(munkipkginfo, "MAX_METADATA_SIZE", 10):
            with self.assertRaisesRegex(PkginfoError, "PackageInfo in .* is too large"):
                make_pkginfo(path)

    def test_member_just_over_the_metadata_cap_raises(self):
        info = package_info("com.example.big", "1.0")
        padding = munkipkginfo.MAX_METADATA_SIZE + 1 - len(info)
        at_cap = self.build.component("at-cap.pkg", info + b" " * (padding - 1))
        self.assertEqual(make_pkginfo(at_cap)["version"], "1.0")
        over_cap = self.build.component("over-cap.pkg", info + b" " * padding)
        with self.assertRaisesRegex(PkginfoError, "too large"):
            make_pkginfo(over_cap)

    def test_restart_action_and_receipt_use_the_same_pkg_info(self):
        # The receipt comes from the first pkg-info with an identifier and a version, so the restart action does too.
        info = b"""<?xml version="1.0" encoding="utf-8"?>
<wrapper>
    <pkg-info postinstall-action="restart"/>
    <pkg-info identifier="com.example.second" version="2.0" postinstall-action="logout"><payload installKBytes="3"/></pkg-info>
</wrapper>"""
        result = make_pkginfo(self.build.component("nested.pkg", info))
        self.assertEqual(
            result["receipts"],
            [
                {
                    "installed_size": 3,
                    "packageid": "com.example.second",
                    "version": "2.0",
                }
            ],
        )
        self.assertEqual(result["RestartAction"], "RequireLogout")
        no_usable = (
            b'<pkg-info postinstall-action="restart" identifier="com.example.x"/>'
        )
        with self.assertRaisesRegex(
            PkginfoError, "no <pkg-info> element with an identifier and a version"
        ):
            make_pkginfo(self.build.component("no-version.pkg", no_usable))

    def test_unsafe_version_raises(self):
        for version in ("../../etc", "1.0/x", "..", ".", " .. "):
            with self.subTest(version=version):
                dist = distribution(
                    f"""    <product id="x" version={quoteattr(version)}/>
    <pkg-ref id="com.example.rs" version="2.0" installKBytes="2">#comp.pkg</pkg-ref>"""
                )
                path = self.build.product(
                    f"unsafe{len(version)}{version.count('.')}.pkg",
                    dist,
                    [("comp.pkg", package_info("com.example.rs", "2.0"))],
                )
                pkginfo = make_pkginfo(path)
                with self.assertRaisesRegex(PkginfoError, "file name"):
                    munkipkginfo.check_file_name(pkginfo)
        # A NUL cannot appear in XML, so check the rule directly.
        with self.assertRaisesRegex(PkginfoError, "cannot be used in a file name"):
            munkipkginfo.check_file_name({"version": "1\x00"})
        with self.assertRaisesRegex(PkginfoError, "cannot be used in a file name"):
            munkipkginfo.check_file_name({"version": "1\\..\\x"})
        munkipkginfo.check_file_name({"name": "a", "version": "1.0.2"})

    def test_script_with_a_byte_order_mark(self):
        path = self.build.component("script.pkg", package_info("com.example.s", "1"))
        script = os.path.join(os.path.dirname(path), "script")
        with open(script, "wb") as f:
            f.write(b"\xef\xbb\xbf#!/bin/sh\r\n")
        pkginfo = make_pkginfo(path, ["--postinstall_script", script])
        self.assertEqual(pkginfo["postinstall_script"], "#!/bin/sh\r\n")

    def test_info_plist_that_cannot_be_read(self):
        with tempfile.TemporaryDirectory() as folder:
            contents = os.path.join(folder, "A.app", "Contents")
            os.makedirs(contents)
            with open(os.path.join(contents, "Info.plist"), "w") as f:
                f.write('{ CFBundleShortVersionString = "1.2"; }')
            with self.assertRaisesRegex(PkginfoError, "the format from before XML"):
                munkipkginfo.installs_items([os.path.dirname(contents)])

    def test_unexpected_errors_become_pkginfo_errors(self):
        with mock.patch.object(
            munkipkginfo, "_package_info", side_effect=RuntimeError("boom")
        ):
            with self.assertRaisesRegex(PkginfoError, "boom"):
                make_pkginfo(COMPONENT)


class TestLongNumbers(unittest.TestCase):
    """Digit runs too long for int() (over 4300 digits) must not raise ValueError."""

    LONG = "9" * 5000

    def setUp(self):
        self.build = PackageBuilder(self)

    def test_swift_int(self):
        self.assertIsNone(munkipkginfo._swift_int(self.LONG))
        self.assertIsNone(munkipkginfo._swift_int("-" + self.LONG))
        self.assertEqual(munkipkginfo._swift_int("0" * 5000 + "42"), 42)
        self.assertEqual(munkipkginfo._swift_int("+12"), 12)
        self.assertEqual(munkipkginfo._swift_int("9223372036854775807"), 2**63 - 1)
        self.assertIsNone(munkipkginfo._swift_int("9223372036854775808"))
        self.assertEqual(munkipkginfo._swift_int("-9223372036854775808"), -(2**63))
        self.assertIsNone(munkipkginfo._swift_int("12a"))

    def test_compare_versions(self):
        self.assertEqual(munkipkginfo.compare_versions(self.LONG, "1"), 1)
        self.assertEqual(munkipkginfo.compare_versions("1", self.LONG), -1)
        self.assertEqual(munkipkginfo.compare_versions("0" * 5000 + "7", "7"), 0)
        self.assertEqual(
            munkipkginfo.compare_versions("1." + self.LONG, "1." + self.LONG + "0"), -1
        )
        self.assertEqual(munkipkginfo.compare_versions("10.2", "9.10"), 1)
        self.assertEqual(munkipkginfo.compare_versions("1.02", "1.2"), 0)

    def test_long_install_kbytes_end_to_end(self):
        info = package_info("com.example.long", "1.0", kbytes=self.LONG)
        result = make_pkginfo(self.build.component("long-kbytes.pkg", info))
        # Swift's Int() gives nil, so the receipt has no size and is dropped as payload-free.
        self.assertNotIn("receipts", result)
        self.assertNotIn("installed_size", result)
        self.assertEqual(result["version"], "1.0")

    def test_long_version_end_to_end(self):
        # Versions longer than MAX_VERSION_LENGTH are refused before any comparison.
        info = package_info("com.example.long", self.LONG)
        with self.assertRaisesRegex(
            PkginfoError, "<pkg-info> version is longer than 256 characters"
        ):
            make_pkginfo(self.build.component("long-version.pkg", info))

    def test_version_at_the_length_limit_is_kept(self):
        version = "1." + "2" * (munkipkginfo.MAX_VERSION_LENGTH - 2)
        info = package_info("com.example.long", version)
        result = make_pkginfo(self.build.component("limit.pkg", info))
        self.assertEqual(result["version"], version)

    def test_zeros_then_junk_is_linear(self):
        # A regex with overlapping 0* and [0-9]+ backtracked quadratically on this.
        value = "0" * 1_000_000 + "x"
        outcome = run_with_timeout(self, lambda: munkipkginfo._swift_int(value))
        self.assertEqual(outcome, {"value": None})
        info = package_info("com.example.zeros", "1.0", kbytes=value)
        path = self.build.component("zeros.pkg", info)
        outcome = run_with_timeout(self, lambda: make_pkginfo(path))
        self.assertNotIn("receipts", outcome["value"])
        self.assertEqual(munkipkginfo._swift_int("0" * 1000 + "7"), 7)
        self.assertEqual(munkipkginfo._swift_int("-000"), 0)

    def test_huge_versions_are_refused_quickly(self):
        huge = "1." * 1_000_000
        cases = {
            "pkginfo-version.pkg": (
                "<pkg-info> version",
                lambda: self.build.component(
                    "pkginfo-version.pkg", package_info("com.example.v", huge)
                ),
            ),
            "min-os.pkg": (
                "<pkg-info> minimumSystemVersion",
                lambda: self.build.component(
                    "min-os.pkg",
                    package_info(
                        "com.example.v",
                        "1.0",
                        extra=f"minimumSystemVersion={quoteattr(huge)}",
                    ),
                ),
            ),
            "product.pkg": (
                "<product> version",
                lambda: self.build.product(
                    "product.pkg",
                    distribution(f"<product id='x' version={quoteattr(huge)}/>"),
                    [("a.pkg", package_info("com.example.v", "1.0"))],
                ),
            ),
            "os-version.pkg": (
                "<os-version> min",
                lambda: self.build.product(
                    "os-version.pkg",
                    distribution(
                        f"<volume-check><allowed-os-versions><os-version min={quoteattr(huge)}/></allowed-os-versions></volume-check>"
                    ),
                    [("a.pkg", package_info("com.example.v", "1.0"))],
                ),
            ),
            "dist-refs.pkg": (
                "<pkg-ref> version",
                lambda: self.build.product(
                    "dist-refs.pkg",
                    distribution(
                        "".join(
                            f"<pkg-ref id='r{i}' version={quoteattr(huge)}>#r{i}.pkg</pkg-ref>"
                            for i in range(2)
                        )
                    ),
                    [],
                ),
            ),
        }
        for name, (message, make) in cases.items():
            with self.subTest(case=name):
                path = make()
                outcome = run_with_timeout(self, lambda path=path: make_pkginfo(path))
                self.assertIsInstance(outcome.get("error"), PkginfoError)
                self.assertRegex(
                    str(outcome["error"]), f"{message} is longer than 256 characters"
                )


def run_with_timeout(test, func, timeout=20):
    """Run func in a thread, so a regression that loops fails instead of hanging."""
    outcome = {}

    def target():
        try:
            outcome["value"] = func()
        except BaseException as err:  # noqa: B036
            outcome["error"] = err

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(timeout)
    test.assertFalse(thread.is_alive(), "make_pkginfo did not finish")
    return outcome


class TestHostileArchives(unittest.TestCase):
    """Archives with member names XarWriter refuses, written with its check bypassed. XarReader rejects them before munkipkginfo sees them."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="munkipkginfo_hostile_")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def archive(self, name, members, duplicate=None):
        path = os.path.join(self.dir, name)
        info = package_info("com.example.h", "1.0")
        with mock.patch(
            "autopkglib.applefmt.xar._check_member_path", lambda p: p.split("/")
        ):
            with XarWriter(path) as writer:
                for member in members:
                    if member.endswith("/"):
                        writer.add_directory(member[:-1])
                    else:
                        writer.add_bytes(member, info)
                if duplicate is not None:
                    writer._paths.discard(duplicate)
                    writer.add_bytes(duplicate, info)
        return path

    def assert_rejected(self, path, message):
        outcome = run_with_timeout(self, lambda: make_pkginfo(path))
        self.assertNotIn("value", outcome)
        self.assertIsInstance(outcome.get("error"), PkginfoError)
        self.assertRegex(str(outcome["error"]), message)

    def test_empty_member_name(self):
        self.assert_rejected(
            self.archive("empty.pkg", ["PackageInfo", ""]), "(?i)invalid member name ''"
        )

    def test_dot_component(self):
        self.assert_rejected(
            self.archive("dot.pkg", ["PackageInfo", "."]),
            r"(?i)invalid member name '\.'",
        )
        self.assert_rejected(
            self.archive(
                "dot2.pkg", ["PackageInfo", "x.pkg/", "x.pkg/./", "x.pkg/./PackageInfo"]
            ),
            r"(?i)invalid member name 'x\.pkg/\.'",
        )

    def test_dot_dot_component(self):
        self.assert_rejected(
            self.archive("dotdot.pkg", ["PackageInfo", "a/", "a/.."]),
            r"(?i)invalid member name 'a/\.\.'",
        )

    def test_duplicate_path(self):
        self.assert_rejected(
            self.archive("dup.pkg", ["PackageInfo"], duplicate="PackageInfo"),
            "Duplicate member path 'PackageInfo'",
        )


@unittest.skipUnless(CORPUS, "AUTOPKG_MUNKIPKGINFO_CORPUS is not set")
class TestMakepkginfoCorpus(unittest.TestCase):
    def test_corpus(self):
        packages = sorted(n for n in os.listdir(CORPUS) if n.endswith(".pkg"))
        self.assertTrue(packages, f"no .pkg files in {CORPUS}")
        for name in packages:
            with self.subTest(package=name):
                with open(os.path.join(CORPUS, name[:-4] + ".plist"), "rb") as fh:
                    expected = without_metadata(plistlib.load(fh))
                result = without_metadata(make_pkginfo(os.path.join(CORPUS, name)))
                if (
                    result.get("receipts") != expected.get("receipts")
                    and name in UNORDERED_RECEIPTS
                ):
                    # makepkginfo lists receipts taken from a Distribution in a different order on each run.
                    key = lambda r: r["packageid"]  # noqa: E731
                    self.assertEqual(
                        sorted(result["receipts"], key=key),
                        sorted(expected["receipts"], key=key),
                    )
                    result["receipts"] = expected["receipts"]
                self.assertEqual(result, expected)


if __name__ == "__main__":
    unittest.main()
