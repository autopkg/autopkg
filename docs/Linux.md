# Running AutoPkg on Linux

AutoPkg is a macOS tool, but parts of it run on Linux in pure Python. Downloads and the other cross-platform processors work, processors that read from disk images work with 7-Zip, `CodeSignatureVerifier` verifies the signatures of flat packages, apps, other bundles and command line tools, `MunkiImporter` imports packages and disk images into a file-based Munki repo, `MunkiInfoCreator` and `MunkiInstallsItemsCreator` make pkginfo files and installs items, `FlatPkgUnpacker`, `PkgPayloadUnpacker` and `PkgExtractor` unpack packages, `FlatPkgPacker` packs them again, `PkgCreator` and `AppPkgCreator` build new ones, and `DmgCreator` makes disk images. Processors that need macOS tools or frameworks (`.xip`, bundle-style packages and so on) raise an error that says they are only supported on macOS.

## Docker

The easiest way to run it is with Docker, since the image has all the programs that disk images need. The steps without Docker are [below](#without-docker).

```sh
git clone https://github.com/autopkg/autopkg.git
cd autopkg
docker build -t autopkg .
docker run --rm -v autopkg:/home/autopkg autopkg repo-add recipes
docker run --rm -v autopkg:/home/autopkg -v /path/to/munki_repo:/munki_repo autopkg run -v Firefox.munki -k MUNKI_REPO=/munki_repo
```

Everything after the name of the image goes to `autopkg`. The volume mounted at `/home/autopkg` keeps the preferences (`.config/Autopkg/config.json`), recipe repos, overrides and cache from one run to the next. It can also be a folder. The container runs as user 1000, which needs to be able to write to the Munki repo. To run it as yourself, add `--user "$(id -u):$(id -g)"` to every `docker run`.

The image has AutoPkg's own requirements, and the programs from macOS that processors in the [autopkg organization](https://github.com/autopkg)'s repos use, if they exist for Linux. Processors that need anything else, such as the `requests` module, need an image with that added:

```dockerfile
FROM autopkg
USER root
RUN pip install --no-cache-dir requests
USER autopkg
```

Processors that run a Mac program themselves, such as `hdiutil`, `sips` or one that they download, only work on macOS.

## Without Docker

On Debian or Ubuntu, install the build tools and headers first (the pinned requirements are built from source, except `cryptography`, `moof` and `pytokens`, which use prebuilt wheels), and have Python 3.11 with the `venv` module available as `python3.11` (from your distribution, the deadsnakes PPA, `uv`, or python.org):

```
sudo apt-get update
sudo apt-get install -y git 7zip build-essential libffi-dev libxml2-dev libxslt1-dev zlib1g-dev
```

Some recipes and processors also use programs that every Mac has. The first line below installs them. The second is for processors that only look for 7-Zip where Homebrew puts it on an Intel Mac.

```
sudo apt-get install -y bzip2 curl jq libxml2-utils openssh-client patch rsync unzip xz-utils
sudo ln -s /usr/bin/7z /usr/local/bin/7z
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

Disk images need a few more programs, which have to be compiled. The script checks out the versions that AutoPkg was tested with, and patches `hfstar`, which otherwise misses some files' attributes and stops at names that are not ASCII. On Debian 13, first add `non-free` to the `Components` in `/etc/apt/sources.list.d/debian.sources`, for `hfsprogs`. Ubuntu 26.04 needs no such change.

```
sudo apt-get update
sudo apt-get install -y cmake g++ git hfsprogs libarchive-dev libbz2-dev libjson-c-dev liblzma-dev libssl-dev make pkg-config zlib1g-dev
Scripts/linux/build_tools.sh /tmp/autopkg-tools
sudo install /tmp/autopkg-tools/* /usr/local/bin/
```

On Linux AutoPkg reads its preferences from `~/.config/Autopkg/config.json` (honoring `XDG_CONFIG_HOME`). AutoPkg runs without the file, but you can create it as an empty JSON object to start from (this is also how the upstream CI is set up):

```
mkdir -p ~/.config/Autopkg
echo '{}' > ~/.config/Autopkg/config.json
```

## Upper and lower case in paths

Upper and lower case matter in paths on Linux, unlike on most Macs. About one in a hundred recipes has a path that only differs in case from the real one, such as `SourceTree.app` for `Sourcetree.app`. If a path in a step's input does not exist in the recipe's cache folder, its own folder or a disk image, AutoPkg uses the one that is the same except for case, and says so with `-v`. It does not do this for names after a wildcard, for several files with names that differ only in case, or for paths that a processor puts together itself. A cache folder that ignores case covers those too: an empty folder with `chattr +F`, on an ext4 volume made with `mkfs.ext4 -O casefold`.

## Servers with an incomplete certificate chain

Some web servers leave out part of their certificate chain. macOS and browsers download the missing certificates themselves, but `curl` on Linux refuses the server with error 60. AutoPkg then downloads them from the address in the server's certificate, and uses them for that request only if they lead to a root certificate that your system trusts. It says so in the output. This needs `curl` 7.88 or later, and is skipped if the recipe's `curl_opts` say what to trust, for example with `--cacert`. Certificates that have expired, are for another name, or lead to a root that your distribution does not trust still fail.

## Signatures

Package signatures are checked against Apple's root certificates, which are pinned in AutoPkg. AutoPkg on Linux does not check revocation. As with `pkgutil`, a certificate has to be valid at the time of the package's trusted timestamp, or without one, at the signing time that the signer wrote in the signature. A package with neither fails once its certificate has expired. Nobody but the signer confirms a signing time, so set `allow_unconfirmed_signing_time` to `False` to accept only trusted timestamps for expired certificates.

Apps, other bundles and command line tools are checked the way `codesign --verify --deep --strict` does it: the recipe's `requirement`, every architecture, every sealed file and all nested code. `requirement` is needed, as it is on macOS, and `codesign_additional_arguments` is not supported. Certificates that have expired are accepted when the signature has no timestamp, as `codesign` does. A self-signed certificate is accepted only if the `requirement` names it by its hash, such as `certificate leaf = H"..."`. A few things that `codesign` accepts are refused:

- Code with no certificate (ad hoc signatures), unless it is nested in an app that has one, or `requirement` names it by its `cdhash`.
- Apps with a custom icon, unless `strict_verification` is `False` or the app comes from a disk image that `hfstar` or `apfs-tool` (below) read. `codesign` refuses such an app only if its folder has Finder information, as most of them do, and other ways to unpack an app on Linux leave that out. `Copier` keeps what is known about it, if the disk supports extended attributes.
- Resource seals from before OS X 10.9.5, and data in the main executable outside its architectures, even when `strict_verification` is `False`.

Setting `DISABLE_CODE_SIGNATURE_VERIFICATION` turns code signature verification off entirely wherever it is set, not only for what cannot be verified on Linux.

## Munki

`MunkiImporter` on Linux builds the pkginfo itself instead of running Munki's `makepkginfo`, for the `FileRepo` plugin only. It imports flat packages, and disk images with an app, a folder of apps, a flat package, or anything else that `munkiimport_appname` names. The result is the same as with Munki 7's `makepkginfo`, except that an item that is not on the disk image is an error. All of `makepkginfo`'s options work in `additional_makepkginfo_options`, other than `--installer-choices-xml`, `--installer-type` and `--nopkg`. Bundle-style packages and macOS installers need macOS. `extract_icon` takes the same icon as Munki does, but only if the app has it as a PNG image in an `.icns` file, as most current apps do. Otherwise there is a warning and no icon. Its check for an item that is already in the repo reads `catalogs/all`, which Munki's `makecatalogs` writes (Munki ships a Linux build of `makecatalogs`). Without running `makecatalogs` after an import, repeated runs import the same package again.

## Reading disk images

Disk images are unpacked with [7-Zip](https://www.7-zip.org) 25.01 or later, into a temporary folder in AutoPkg's cache. The last one is kept until the recipe ends, so steps that use the same image share it, unless one of them changed a file in it or disk space is short. Debian 13 and Ubuntu 26.04 have a recent enough version. This works in every processor that reads from a disk image, such as `Copier`, `AppDmgVersioner`, `AppPkgCreator`, `CodeSignatureVerifier`, `FlatPkgUnpacker` and `Versioner`. It covers HFS+, APFS and FAT volumes, discs that were made on a Mac, other ISO 9660 discs with Rock Ridge names, every compression that macOS uses, and images with a license agreement. These images raise an error:

- Encrypted images, and images with several volumes.
- APFS volumes with cloned files or a line break in a file name, if `apfs-tool` (below) is not installed or does not support the volume, for example because it has snapshots.

HFS+ volumes are read with `hfstar`, from the [hfsfuse](https://github.com/0x09/hfsfuse) project, if it is installed. Without it, 7-Zip reads those too, with a few differences from macOS:

- Files with hard links raise an error, since 7-Zip unpacks them as empty files. So do files with LZFSE compression, and line breaks in file names.
- A colon in a file name turns into an underscore, so an app that has one does not verify.
- There is no Finder information. `codesign` refuses apps that have any, and AutoPkg can only do the same if it sees it.

APFS volumes are read with [`apfs-tool`](https://github.com/NSSpiral/libdmg-apfs), if it is installed. 7-Zip reads the ones that `apfs-tool` does not support, and all of them without it, with these differences:

- Cloned files, such as ones made with `cp -c`, raise an error, since 7-Zip up to 26.06 cannot read them. So do line breaks in file names.
- 7-Zip does not show what folders have in extended attributes, which includes their Finder information. AutoPkg cannot notice that, and accepts a few apps that `codesign` refuses for it.

Signatures in extended attributes, Finder information and resource forks are kept in `._` files, as macOS does in zips and packages. Other extended attributes are left out.

## Making disk images

`DmgCreator` on Linux needs 7-Zip and another program that makes the disk image. `dmg_filesystem` picks APFS or HFS+, and for HFS+ `dmg_tool` picks the program. As on macOS, the default is an APFS image in the `ULFO` format.

| `dmg_filesystem` | `dmg_tool` | `dmg_format` | Limits |
| --- | --- | --- | --- |
| `APFS` (default) | `apfs-tool` (default) | `ULFO` (default), `UDZO` | `dmg_zlib_level` has no effect |
| `HFS+` | `libdmg-hfsplus` (default) | `UDZO` | No signatures in extended attributes, no resource forks, only ASCII names, and files get the current time as their date |
| `HFS+` | `fstool` | `UDZO` (default), `UDBZ`, `ULMO`, `UDRO` | The volume is always named "Untitled", with a warning |

These can be set in a recipe or an override, with `--key`, or in the environment, for example `AUTOPKG_dmg_filesystem=HFS+` and `AUTOPKG_dmg_tool=fstool`. `dmg_tool` has no effect on macOS.

`hfstar`, `apfs-tool` and Mozilla's [`libdmg-hfsplus`](https://github.com/mozilla/libdmg-hfsplus) are in the Docker image. [`fstool`](https://github.com/KarpelesLab/fstool) is not, but has compiled programs for Linux on its releases page. AutoPkg was tested with 0.6.2.

The finished image is unpacked with 7-Zip, or with `hfstar` for HFS+, and compared with its source, and is deleted if anything differs. These raise an error: file names with a line break, file names with a colon on HFS+, and names in the same folder that differ only in case or in how accents are stored. Quarantine information in `._` files is always left out.

## Building packages

`PkgCreator` and `AppPkgCreator` build packages in pure Python on Linux, without `autopkgserver` or root. The packages have the same file list, installed size and bundle information as the ones `pkgbuild` makes on macOS. A few things differ from macOS:

- Files that `chown` does not name are owned by `root:wheel`. On macOS they keep the owner they have on the Mac that builds the package.
- User and group names in `chown` are looked up in a short list of macOS's own accounts. Use numbers for any others.
- `pkgbuild_args` can only have `--install-location` and `--min-os-version`. Anything else, such as signing, raises an error.

Custom processors that run `productbuild --distribution` can use `build_product_archive` from `autopkglib.applefmt.product` on Linux instead. It puts component packages and a Distribution file together in one package, which is how Apple's software updates are made, for example. No core processor needs it.

## Unpacking archives

`Unarchiver` on Linux uses Python's own zip and tar extraction. Tar extraction relies on the `tarfile` data filter and refuses to run without it. The filter had bypasses (CVE-2025-4517 and related) that were fixed in Python 3.10.18, 3.11.13, 3.12.11 and 3.13.4, so those are the recommended minimum patch levels for native extraction.

## Predicates

`StopProcessingIf` evaluates its predicate with [`moof`](https://github.com/keeleysam/moof) instead of Apple's Foundation. It behaves like `NSPredicate` on the current macOS. A predicate that does not parse, or that compares things that can't be compared, is an error, as on macOS.

## Known gaps

- No certificate revocation checking.
- No check of a package's leaf certificate for its extended key usage, so safety relies on the recipe's `expected_authority_names`.
- The signatures of disk images themselves and of `.xip` files are not verified.
- `MunkiImporter` and `MunkiInfoCreator` do not accept bundle-style packages, and `MunkiImporter` imports only into a `FileRepo` repo.
- Unpacking a package does not restore extended attributes. Those that signatures need are kept in `._` files. Apple Archive payloads cannot be unpacked.
- Built packages are not signed, and hold no extended attributes. Files that `chown` does not name are owned by `root:wheel`.

## Windows

Some of this works on Windows too:

- `FlatPkgUnpacker`, `PkgPayloadUnpacker`, `PkgExtractor` and `FlatPkgPacker`
- `MunkiImporter` and `MunkiInfoCreator` for flat packages, and `MunkiInstallsItemsCreator`
- `CodeSignatureVerifier` for flat packages, after `pip install cryptography asn1crypto`
- `StopProcessingIf`

Building packages, checking the signatures of apps, and disk images don't work there.
