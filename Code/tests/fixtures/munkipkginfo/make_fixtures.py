#!/usr/bin/env python3
"""Rebuild the disk image fixtures, and what makepkginfo says about them.

This needs macOS with Munki. The arguments in CASES have FILES for the folder with the images, packages and script.sh.
"""

import os
import plistlib
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
APPLEFMT = os.path.join(HERE, "..", "applefmt")
SCRIPT = "#!/bin/sh\r\necho é\n\n"
BUNDLE_INFO = {
    "CFBundleIdentifier": "com.example.app",
    "CFBundleShortVersionString": "1.0",
    "CFBundleVersion": "10",
    "CFBundlePackageType": "APPL",
    "CFBundleExecutable": "x",
    "LSMinimumSystemVersion": "11.0",
}
PRODUCT, COMPONENT = "FILES/product.pkg", "FILES/component.pkg"
APPS, FOLDER, ITEMS = "FILES/apps.dmg", "FILES/folder.dmg", "FILES/items.dmg"
PACKAGES = "FILES/packages.dmg"
UTILITIES = "/Applications/Utilities"
CASES = [
    # What is chosen without any options.
    *([path] for path in (APPS, FOLDER, ITEMS, PACKAGES, PRODUCT, COMPONENT)),
    ["FILES/apps-apfs.dmg"],
    ["FILES/packages-apfs.dmg"],
    ["FILES/empty.dmg"],
    # What is chosen by name.
    [APPS, "--itemname", "Zed.app"],
    [APPS, "--appname", "zed.app"],
    [APPS, "-i=Beta.app"],
    [APPS, "-a", "Sub/Inner.app"],
    [APPS, "-i", "Sub"],
    [FOLDER, "-i", "Suite 17.0v2"],
    [FOLDER, "-i", "Suite 17.0v2/N1.app"],
    *(
        [ITEMS, "-i", name]
        for name in (
            "No extension",
            "Weird.app",
            "No version.app",
            "Pane.prefPane",
            "Pre 1.5.app",
            "Weird.app/",
            "plain",
            "plain/deep",
            "plain/f.txt",
            "tool",
            "\u00c9t\u00e9.app",
            "E\u0301te\u0301.app",
        )
    ),
    *(
        [PACKAGES, "--pkgname", name]
        for name in ("Thing-2.3.pkg", "comp.pkg", "sub/In.pkg", "M.mpkg", "Not.pkg")
    ),
    [PACKAGES, "-i", "Zed.app"],
    # Where it is copied to.
    [
        *(APPS, "-i", "Zed.app", "-d", UTILITIES, "--destinationitemname", "Other.app"),
        *("--owner", "root", "-g", "wheel", "--mode", "a+rX,go-w"),
    ],
    [APPS, "-i", "Zed.app", "-d", f"{UTILITIES}/", "--user=me", "-m=u+x"],
    [FOLDER, "-d", "/Opt", "--destinationitem", "Suite 17.1", "--owner=root"],
    [ITEMS, "-i", "plain", "--destinationitemname", "x/y"],
    [ITEMS, "-i", "plain/deep", "--destinationitemname", "x/y"],
    # All other options.
    [
        *(PRODUCT, "--name", "N", "--displayname", "D", "--description", "words"),
        *("--pkgvers", "9.1", "--category=C", "--developer=De", "--icon=I"),
        *("--notes=no",),
    ],
    [PRODUCT, "--description", "FILES/script.sh", "--notes=FILES/script.sh"],
    [
        *(PRODUCT, "--RestartAction", "RequireLogout"),
        *("--RestartActionForUninstall=RequireRestart", "--uninstall_method", "x"),
    ],
    *(
        [PRODUCT, f"--{name}_script=FILES/script.sh"]
        for name in (
            *("installcheck", "uninstallcheck", "preinstall", "postinstall"),
            *("preuninstall", "postuninstall", "uninstall", "version"),
        )
    ),
    [
        *(APPS, "--uninstall-script", "FILES/script.sh"),
        *("--postuninstall-script", "FILES/script.sh"),
    ],
    [
        *(APPS, "--minimum_os_version=10.1", "--maximum-os-version", "14.0"),
        *("--minimum_munki_version", "6.0"),
    ],
    [
        *(APPS, "--unattended_install", "--unattended-uninstall", "--autoremove"),
        "--OnDemand",
    ],
    [
        *(APPS, "--requires", "A", "-r", "B", "-u", "C", "--update_for", "D"),
        *("-b", "E", "--blocking-application=F", "-c", "one", "--catalog", "two"),
        *("--arch", "arm64", "--arch=x86_64"),
    ],
    [
        *(PRODUCT, "--force_install_after_date", "2026-01-31T17:00:00Z"),
        *("--download_on_low_data", "never"),
    ],
    [PRODUCT, "--force_install_after_date", "2026-01-31T17:00:00-05:00"],
    [PRODUCT, "--force_install_after_date", "2026-01-31T17:00:00-0500"],
    [PRODUCT, "-E", "A=b=c", "-E", "D="],
    [PRODUCT, "-U", COMPONENT],
    [APPS, f"--uninstallerpkg={COMPONENT}"],
    [PRODUCT, "-f", "/missing"],
    [PRODUCT, "--displayname", "a", "--displayname", "b=c"],
    # What is refused.
    [PRODUCT, "--RestartAction", "bad"],
    [PRODUCT, "--pkgvers", "v1"],
    [PRODUCT, "--mode", "755"],
    [PRODUCT, "--arch", "ppc"],
    [PRODUCT, "--minimum_os_version", "x"],
    [PRODUCT, "--force_install_after_date", "2026-01-31 17:00:00"],
    [PRODUCT, "-E", "A=1", "-E", "A=2"],
    [PRODUCT, "-E", "bad"],
    [PRODUCT, "-U", "/missing"],
    [PRODUCT, "--uninstall_script", "/missing"],
    [PRODUCT, "extra"],
    [PRODUCT, "--unknown"],
    [PRODUCT, "--name"],
    [PRODUCT, "--name="],
    [PRODUCT, "--name", "-x"],
    [PRODUCT, "-m a+rX"],
    [PRODUCT, "--autoremove=1"],
]


def bundle(*path: str, **changes: object) -> None:
    contents = os.path.join(*path, "Contents")
    os.makedirs(os.path.join(contents, "MacOS"))
    with open(os.path.join(contents, "MacOS", "x"), "w"):
        pass
    name = os.path.splitext(path[-1])[0]
    info = {"CFBundleName": name, **BUNDLE_INFO, **changes}
    with open(os.path.join(contents, "Info.plist"), "wb") as f:
        plistlib.dump({k: v for k, v in info.items() if v is not None}, f)


def text(*path: str) -> None:
    os.makedirs(os.path.dirname(os.path.join(*path)), exist_ok=True)
    with open(os.path.join(*path), "w") as f:
        f.write("text")


def make_folders(work: str) -> None:
    apps, folder, items, packages, empty = (
        os.path.join(work, name)
        for name in ("apps", "folder", "items", "packages", "empty")
    )
    for name in ("Zed.app", "alpha.app", "Beta.app", "Uninstall X.app"):
        bundle(apps, name, CFBundleShortVersionString=f"2.{len(name)}")
    bundle(apps, "Sub", "Inner.app")
    os.symlink("/Applications", os.path.join(apps, "Applications"))

    text(folder, "A folder", "readme.txt")
    suite = (folder, "Suite 17.0v2")
    bundle(*suite, "N1.app", CFBundleShortVersionString="17.0.2")
    bundle(
        *suite,
        "N2.app",
        CFBundleShortVersionString="17.0.10",
        LSMinimumSystemVersion="9.1",
    )
    bundle(*suite, "N3.app", CFBundleShortVersionString="beta", CFBundleVersion="99")

    bundle(items, "No extension", CFBundleShortVersionString=None)
    bundle(
        items,
        "Weird.app",
        CFBundleShortVersionString="beta 3",
        CFBundleVersion=None,
        LSMinimumSystemVersion=None,
        LSMinimumSystemVersionByArchitecture={"x86_64": "10.13", "arm64": "11.0"},
    )
    bundle(
        items,
        "No version.app",
        CFBundleName=None,
        CFBundleShortVersionString=None,
        CFBundleVersion=None,
    )
    bundle(items, "Pane.prefPane", CFBundlePackageType="BNDL")
    bundle(items, "Pre 1.5.app", CFBundleName=None)
    bundle(items, "\u00c9t\u00e9.app")
    bundle(items, "plain", "deep", "Deep.app")
    text(items, "plain", "f.txt")
    text(items, "tool")

    bundle(packages, "Zed.app")
    os.makedirs(os.path.join(packages, "sub"))
    for source, name in (
        ("product.pkg", "Thing-2.3.pkg"),
        ("product.pkg", "M.mpkg"),
        ("component.pkg", "Comp.pkg"),
        ("component.pkg", "sub/In.pkg"),
    ):
        shutil.copy(os.path.join(APPLEFMT, source), os.path.join(packages, name))
    text(empty, "readme.txt")


def make_image(source: str, image: str, filesystem: str, kind: str) -> None:
    subprocess.run(
        [
            *("hdiutil", "create", "-quiet", "-ov", "-srcfolder", source),
            *("-fs", filesystem, "-format", kind, "-volname", "Test"),
            image,
        ],
        check=True,
    )


def run_makepkginfo(arguments: list[str], files: str) -> dict:
    # Each gets its own copy, since an image can only be mounted once at a time.
    with tempfile.TemporaryDirectory() as folder:
        shutil.copytree(files, folder, dirs_exist_ok=True)
        done = subprocess.run(
            [
                "/usr/local/munki/makepkginfo",
                *(argument.replace("FILES", folder) for argument in arguments),
            ],
            capture_output=True,
        )
    case: dict = {"arguments": arguments}
    if done.returncode == 0:
        case["pkginfo"] = plistlib.loads(done.stdout)
        del case["pkginfo"]["_metadata"]
    return case


def main() -> None:
    with tempfile.TemporaryDirectory() as work:
        make_folders(work)
        for name, filesystem, kind in (
            ("apps", "HFS+", "UDZO"),
            ("folder", "HFS+", "UDZO"),
            ("items", "HFS+", "UDZO"),
            ("packages", "HFS+", "UDZO"),
            ("empty", "HFS+", "UDZO"),
            ("apps-apfs", "APFS", "UDZO"),
            ("packages-apfs", "APFS", "UDZO"),
        ):
            source = os.path.join(work, name.removesuffix("-apfs"))
            make_image(source, os.path.join(HERE, f"{name}.dmg"), filesystem, kind)
        files = os.path.join(work, "files")
        os.mkdir(files)
        for folder in (HERE, APPLEFMT):
            for name in os.listdir(folder):
                if name.endswith((".dmg", ".pkg")):
                    shutil.copy(os.path.join(folder, name), files)
        with open(os.path.join(files, "script.sh"), "w", newline="") as f:
            f.write(SCRIPT)
        with open(os.path.join(HERE, "cases.plist"), "wb") as f:
            with ThreadPoolExecutor(4) as pool:
                cases = list(pool.map(run_makepkginfo, CASES, [files] * len(CASES)))
            plistlib.dump({"script": SCRIPT, "cases": cases}, f)


if __name__ == "__main__":
    main()
