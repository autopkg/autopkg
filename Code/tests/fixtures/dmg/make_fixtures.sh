#!/bin/bash
# Rebuilds the disk image fixtures. macOS only (needs hdiutil).
set -eu

HERE=$(cd "$(dirname "$0")" && pwd)
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
VOLUME="Test Volume"
cd "$WORK"

make() { # folder, file system, format, name
    hdiutil create -quiet -ov -srcfolder "$1" -fs "$2" -format "$3" \
        -volname "$VOLUME" "$HERE/$4.dmg"
}

mkdir -p all/Folder/Empty all/Lib all/Odd
printf 'hello\n' > all/Folder/a.txt
printf '#!/bin/sh\n' > all/Folder/run
chmod 755 all/Folder/run
: > all/Folder/nothing
printf 'x\n' > 'all/Folder/Ünï ファイル.txt'
yes hello | head -20000 > big
ditto --hfsCompression big all/Folder/compressed.txt

ln -s a.txt all/Folder/link
ln -s ../Folder all/Lib/folder-link
ln -s /Applications all/Applications
ln -s ../../../../../etc/hosts all/Folder/outside

printf 'signed\n' > all/Folder/script
xattr -wx com.apple.cs.CodeDirectory 'FA DE 0C 02 00 FF' all/Folder/script
xattr -wx com.apple.cs.CodeSignature '30 80 00' all/Folder/script
xattr -w com.example.other z all/Folder/script
printf 'x\n' > all/Folder/fork
printf 'RES' > all/Folder/fork/..namedfork/rsrc

n=0
for name in '*' '?x' '-dash' '@at' '!bang' ' lead' 'trail ' 'q"uote' 'back\slash' $'Icon\r' 'a[1]'; do
    n=$((n + 1))
    printf '%s\n' "$n" > "all/Odd/$name"
    xattr -w com.apple.cs.CodeDirectory "attribute $n" "all/Odd/$name"
    ln -s "target $n" "all/Odd/L$name"
done
make all HFS+ UDZO hfs-zlib
make all HFS+ UDBZ hfs-bzip2
make all APFS ULFO apfs-lzfse
make all APFS ULMO apfs-lzma

mkdir hardlink colon newline clones fat
printf 'one\n' > hardlink/a
ln hardlink/a hardlink/b
make hardlink HFS+ UDZO hfs-hardlink
make hardlink APFS UDZO apfs-hardlink
printf 'x\n' > colon/a:b
make colon HFS+ UDZO hfs-colon
make colon APFS UDZO apfs-colon
printf 'x\n' > newline/$'a\nb'
make newline APFS UDZO apfs-newline

# Files are only cloned on the volume itself. One changes afterwards, and only shares the rest.
hdiutil create -quiet -size 4m -fs APFS -volname "$VOLUME" clones.dmg
hdiutil attach -quiet -nobrowse -mountpoint clones clones.dmg
mkdir clones/Folder
head -c 100000 big > clones/Folder/first
cp -c clones/Folder/first clones/Folder/second
cp -c clones/Folder/first clones/Folder/third
printf 'changed' | dd of=clones/Folder/third bs=1 seek=50000 conv=notrunc 2> /dev/null
ln clones/Folder/second clones/Folder/linked
xattr -wx com.apple.FinderInfo "00 00 00 00 00 00 00 00 20 00$(printf ' 00%.0s' {1..22})" clones/Folder
hdiutil detach -quiet clones
hdiutil convert -quiet -ov clones.dmg -format ULFO -o "$HERE/apfs-clones.dmg"

printf 'x\n' > fat/a.txt
VOLUME=TEST
make fat "MS-DOS FAT12" UDZO fat

# A volume that goes on after its partition, as some developers' tools leave it.
mkdir -p split/Tool.app
printf 'hello\n' > split/Tool.app/file
ln -s Tool.app split/link
hdiutil create -quiet -fs HFS+ -size 4m -format UDRW -volname Tool -srcfolder split split.dmg
python3 "$HERE/split_partition.py" split.dmg 6000
hdiutil convert -quiet -ov split.dmg -format UDBZ -o "$HERE/hfs-split.dmg"

# ISO 9660 discs, with Rock Ridge names, with Joliet names too, without either, and with folders that are too deep.
# This needs genisoimage, from cdrkit.
mkdir -p disc/Tool.app/Contents/MacOS deep/1/2/3/4/5/6/7/8/9
printf 'code\n' > disc/Tool.app/Contents/MacOS/Tool
chmod 755 disc/Tool.app/Contents/MacOS/Tool
printf 'text\n' > 'disc/Read Me é.txt'
chmod 640 'disc/Read Me é.txt'
printf 'x\n' > disc/a:b
chmod 444 disc/a:b
ln -s Tool.app/Contents disc/link
printf 'deep\n' > deep/1/2/3/4/5/6/7/8/9/file
disc() { # name, folder, options
    genisoimage -quiet -input-charset utf-8 -no-pad -V Tool "${@:3}" -o "$1.iso" "$2"
    hdiutil convert -quiet -ov "$1.iso" -format UDBZ -o "$HERE/$1.dmg"
}
disc iso-rockridge disc -R
disc iso-joliet disc -R -J
disc iso-plain disc
disc iso-deep deep -R
