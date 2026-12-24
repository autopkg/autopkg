# Running AutoPkg on Linux

AutoPkg is a macOS tool, but parts of it run on Linux in pure Python. Downloads and the other cross-platform processors work, `CodeSignatureVerifier` verifies the signatures of flat `.pkg` files, apps, other bundles and command line tools, `MunkiImporter` imports flat `.pkg` files into a file-based Munki repo, `MunkiInfoCreator` and `MunkiInstallsItemsCreator` make pkginfo files and installs items, `FlatPkgUnpacker`, `PkgPayloadUnpacker` and `PkgExtractor` unpack packages, `FlatPkgPacker` packs them again, and `PkgCreator` and `AppPkgCreator` build new ones. Processors that need macOS tools or frameworks (disk images, `.mpkg`, `.xip` and so on) raise an error that says they are only supported on macOS.

## Installing

On Debian or Ubuntu, install the build tools and headers first (the pinned requirements are built from source, except `cryptography` and `pytokens`, which use prebuilt wheels), and have Python 3.11 with the `venv` module available as `python3.11` (from your distribution, the deadsnakes PPA, `uv`, or python.org):

```
sudo apt-get update
sudo apt-get install -y git build-essential libffi-dev libxml2-dev libxslt1-dev zlib1g-dev
```

Then create a virtual environment from a checkout of AutoPkg and install the requirements:

```
git clone https://github.com/autopkg/autopkg.git
cd autopkg
python3.11 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python Code/autopkg version
```

On Linux AutoPkg reads its preferences from `~/.config/Autopkg/config.json` (honoring `XDG_CONFIG_HOME`). AutoPkg runs without the file, but you can create it as an empty JSON object to start from (this is also how the upstream CI is set up):

```
mkdir -p ~/.config/Autopkg
echo '{}' > ~/.config/Autopkg/config.json
```

## Upper and lower case in paths

Upper and lower case matter in paths on Linux, unlike on most Macs. About one in a hundred recipes has a path that only differs in case from the real one, such as `SourceTree.app` for `Sourcetree.app`. If a path in a step's input does not exist in the recipe's cache folder or its own folder, AutoPkg uses the one that is the same except for case, and says so with `-v`. It does not do this for names after a wildcard, for several files with names that differ only in case, or for paths that a processor puts together itself.

## Servers with an incomplete certificate chain

Some web servers leave out part of their certificate chain. macOS and browsers download the missing certificates themselves, but `curl` on Linux refuses the server with error 60. AutoPkg then downloads them from the address in the server's certificate, and uses them for that request only if they lead to a root certificate that your system trusts. It says so in the output. This needs `curl` 7.88 or later, and is skipped if the recipe's `curl_opts` say what to trust, for example with `--cacert`. Certificates that have expired, are for another name, or lead to a root that your distribution does not trust still fail.

## Signatures

Package signatures are checked against Apple's root certificates, which are pinned in AutoPkg. AutoPkg on Linux does not check revocation. As with `pkgutil`, a certificate has to be valid at the time of the package's trusted timestamp, or without one, at the signing time that the signer wrote in the signature. A package with neither fails once its certificate has expired. Nobody but the signer confirms a signing time, so set `allow_unconfirmed_signing_time` to `False` to accept only trusted timestamps for expired certificates.

Apps, other bundles and command line tools are checked the way `codesign --verify --deep --strict` does it: the recipe's `requirement`, every architecture, every sealed file and all nested code. `requirement` is needed, as it is on macOS, and `codesign_additional_arguments` is not supported. Certificates that have expired are accepted when the signature has no timestamp, as `codesign` does. A self-signed certificate is accepted only if the `requirement` names it by its hash, such as `certificate leaf = H"..."`. A few things that `codesign` accepts are refused:

- Code with no certificate (ad hoc signatures), unless it is nested in an app that has one, or `requirement` names it by its `cdhash`.
- Files signed through extended attributes, such as scripts and other files that are not Mach-O code in an app's `Contents/MacOS` folder. Unpacking on Linux does not keep those attributes, or leaves them in `._` files, which are refused as added files.
- Resource seals from before OS X 10.9.5, and data in the main executable outside its architectures, even when `strict_verification` is `False`.

Setting `DISABLE_CODE_SIGNATURE_VERIFICATION` turns code signature verification off entirely wherever it is set, not only for what cannot be verified on Linux.

## Munki

`MunkiImporter` on Linux builds the pkginfo itself instead of running Munki's `makepkginfo`, for flat `.pkg` files and the `FileRepo` plugin only. `munkiimport_appname`, `additional_makepkginfo_options` and `uninstaller_pkg_path` are macOS-only, and `extract_icon` is skipped with a warning. Its check for an item that is already in the repo reads `catalogs/all`, which Munki's `makecatalogs` writes (Munki ships a Linux build of `makecatalogs`). Without running `makecatalogs` after an import, repeated runs import the same package again.

## Building packages

`PkgCreator` and `AppPkgCreator` build packages in pure Python on Linux, without `autopkgserver` or root. The packages have the same file list, installed size and bundle information as the ones `pkgbuild` makes on macOS. A few things differ from macOS:

- Files that `chown` does not name are owned by `root:wheel`. On macOS they keep the owner they have on the Mac that builds the package.
- User and group names in `chown` are looked up in a short list of macOS's own accounts. Use numbers for any others.
- `pkgbuild_args` can only have `--install-location` and `--min-os-version`. Anything else, such as signing, raises an error.

Custom processors that run `productbuild --distribution` can use `build_product_archive` from `autopkglib.applefmt.product` on Linux instead. It puts component packages and a Distribution file together in one package, which is how Apple's software updates are made, for example. No core processor needs it.

## Unpacking archives

`Unarchiver` on Linux uses Python's own zip and tar extraction. Tar extraction relies on the `tarfile` data filter and refuses to run without it. The filter had bypasses (CVE-2025-4517 and related) that were fixed in Python 3.10.18, 3.11.13, 3.12.11 and 3.13.4, so those are the recommended minimum patch levels for native extraction.

## Known gaps

- No certificate revocation checking.
- No check of a package's leaf certificate for its extended key usage, so safety relies on the recipe's `expected_authority_names`.
- The signatures of disk images, `.mpkg` and `.xip` files are not verified.
- `MunkiImporter` and `MunkiInfoCreator` accept only flat `.pkg` files, and `MunkiImporter` imports only into a `FileRepo` repo.
- Unpacking a package does not restore extended attributes, and cannot read Apple Archive payloads.
- Built packages are not signed, and hold no extended attributes. Files that `chown` does not name are owned by `root:wheel`.

## Windows

Some of this works on Windows too:

- `FlatPkgUnpacker`, `PkgPayloadUnpacker`, `PkgExtractor` and `FlatPkgPacker`
- `MunkiImporter` and `MunkiInfoCreator` for flat packages, and `MunkiInstallsItemsCreator`
- `CodeSignatureVerifier` for flat packages, after `pip install cryptography asn1crypto`

Building packages, checking the signatures of apps, and disk images don't work there.
