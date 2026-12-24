#!/bin/sh
# Rebuilds the xar fixtures. macOS only (needs pkgbuild and productbuild).
set -eu

HERE=$(cd "$(dirname "$0")" && pwd)
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

ROOT="$WORK/applefmt-fixture/root"
SCRIPTS="$WORK/applefmt-fixture/scripts"
PKGS="$WORK/applefmt-fixture/pkgs"
mkdir -p "$ROOT" "$SCRIPTS" "$PKGS"

printf 'hi' > "$ROOT/a.txt"
printf '#!/bin/sh\nexit 0\n' > "$SCRIPTS/postinstall"
chmod 755 "$SCRIPTS/postinstall"

pkgbuild --root "$ROOT" --identifier com.example.comp --version 1.0 \
    --scripts "$SCRIPTS" "$PKGS/component.pkg"

cat > "$HERE/component.dist" <<'DIST'
<?xml version="1.0" encoding="utf-8"?>
<installer-gui-script minSpecVersion="1">
    <options hostArchitectures="arm64,x86_64"/>
    <choices-outline>
        <line choice="default">
            <line choice="com.example.comp"/>
        </line>
    </choices-outline>
    <choice id="default"/>
    <choice id="com.example.comp" visible="false">
        <pkg-ref id="com.example.comp"/>
    </choice>
    <pkg-ref id="com.example.comp" version="1.0" installKBytes="4" auth="Root">component.pkg</pkg-ref>
</installer-gui-script>
DIST

productbuild --distribution "$HERE/component.dist" --package-path "$PKGS" \
    "$WORK/product.pkg"

cp "$PKGS/component.pkg" "$HERE/component.pkg"
cp "$WORK/product.pkg" "$HERE/product.pkg"
