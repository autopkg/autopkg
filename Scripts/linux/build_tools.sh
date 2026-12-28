#!/bin/sh
# Builds the programs that AutoPkg needs for disk images on Linux, besides 7-Zip and mkfs.hfsplus.
# usage: build_tools.sh FOLDER, which is where the finished programs go
# docs/Linux.md lists the packages that this needs.
set -eu
[ $# -eq 1 ] || { echo "usage: $0 FOLDER" >&2; exit 2; }
patches=$(cd "$(dirname "$0")" && pwd)
mkdir -p "$1"
folder=$(cd "$1" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
jobs=$(nproc)

# Get one commit of a repository, and go there.
fetch() {
    git init -q "$work/$1"
    cd "$work/$1"
    git fetch -q --depth 1 "$2" "$3"
    git -c advice.detachedHead=false checkout -q FETCH_HEAD
}

# hfstar reads HFS+ volumes. The patch has fixes that are not in the project yet.
fetch hfsfuse https://github.com/0x09/hfsfuse ae940a2a7ff4d50a8371eaabca80600ace2a4b9e
git apply "$patches/hfsfuse.patch"
make -j "$jobs" hfstar
install hfstar "$folder"

# apfs-tool reads APFS volumes and makes disk images with them. Its "make install" also installs another program named dmg.
fetch libdmg-apfs https://github.com/NSSpiral/libdmg-apfs 8c7ae9ddabaf992ea75c849b0c0cfd408cc1725d
make -j "$jobs" build/apfs-tool
install build/apfs-tool "$folder"

# dmg and hfsplus make disk images with HFS+.
fetch libdmg-hfsplus https://github.com/mozilla/libdmg-hfsplus fa1f1561cad074f5bd75811d3914a4d6191679e1
cmake -B build -DCMAKE_BUILD_TYPE=Release -DCMAKE_POLICY_VERSION_MINIMUM=3.5
cmake --build build -j "$jobs" --target dmg-bin hfsplus
install build/dmg/dmg build/hfs/hfsplus "$folder"
