#!/bin/bash
# Build the self-contained Mac app: OUTDIR/"Law Notes.app". Ad-hoc signed unless SIGN_ID names an identity.
#
#   mac/build.sh OUTDIR [--python-from DIR] [--sparkle-from DIR]
#
# DIR is a relocatable arm64 CPython 3.12 (python-build-standalone); the default is the one uv keeps in
# ~/.local/share/uv/python. It is only read: everything is copied. Needs no network and writes nothing outside
# OUTDIR (and $TMPDIR for scratch files). OUTDIR may not be inside the repository.
set -euo pipefail

SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
REPO=$(dirname "$SELF")
SWIFTC=/usr/bin/swiftc
CODESIGN=/usr/bin/codesign
DITTO=/usr/bin/ditto
LIPO=/usr/bin/lipo
TARGET=arm64-apple-macos12.0
SIGN_ID=${SIGN_ID:--}
# 1 (the default) gives the bundled python3.12 the disable-library-validation entitlement; 0 leaves it out.
# mac/package.sh tries 0 first with a real identity, where the Team IDs match and it may not be needed.
PYTHON_ENTITLEMENT=${PYTHON_ENTITLEMENT:-1}
APP_NAME="Law Notes"
BUNDLE_ID=li.muratka.lawnotes.mac
APPCAST_URL=https://raw.githubusercontent.com/muratkali/lawnotes/main/mac/appcast.xml
SPARKLE_FROM=${SPARKLE_FROM:-$HOME/.local/share/lawnotes-build/sparkle-2.10.1}
SPARKLE_PUBLIC_KEY=${SPARKLE_PUBLIC_KEY:-}

die() { echo "build.sh: $*" >&2; exit 1; }

usage() { echo "usage: mac/build.sh OUTDIR [--python-from DIR] [--sparkle-from DIR]" >&2; exit 2; }

OUTDIR=""
PYTHON_FROM="$HOME/.local/share/uv/python/cpython-3.12.13-macos-aarch64-none"
while [ $# -gt 0 ]; do
    case "$1" in
        --python-from) [ $# -ge 2 ] || usage; PYTHON_FROM=$2; shift 2 ;;
        --sparkle-from) [ $# -ge 2 ] || usage; SPARKLE_FROM=$2; shift 2 ;;
        -h|--help) usage ;;
        -*) usage ;;
        *) [ -z "$OUTDIR" ] || usage; OUTDIR=$1; shift ;;
    esac
done
[ -n "$OUTDIR" ] || usage

# The physical path of a folder that may not exist yet: its nearest existing parent, resolved, plus the rest.
physical() {
    local p=$1 rest=""
    case "$p" in /*) ;; *) p="$PWD/$p" ;; esac
    while [ ! -d "$p" ]; do rest="/$(basename "$p")$rest"; p=$(dirname "$p"); done
    echo "$(cd "$p" && pwd -P)$rest"
}
OUT=$(physical "$OUTDIR")
case "$OUT/" in "$REPO"/*) die "OUTDIR is inside the repository ($REPO): build somewhere else" ;; esac

[ "$(uname -s)" = Darwin ] || die "this builds a Mac app"
[ -x "$SWIFTC" ] || die "$SWIFTC not found"
PY_BIN="$PYTHON_FROM/bin/python3.12"
[ -x "$PY_BIN" ] && [ -f "$PYTHON_FROM/lib/libpython3.12.dylib" ] && [ -f "$PYTHON_FROM/lib/python3.12/os.py" ] \
    || die "no CPython 3.12 at $PYTHON_FROM (use --python-from DIR)"
[ "$(/usr/bin/lipo -archs "$PY_BIN")" = arm64 ] || die "the Python must be arm64 only"
[ -d "$SPARKLE_FROM/Sparkle.framework" ] \
    || die "no Sparkle.framework at $SPARKLE_FROM (run mac/fetch-sparkle.sh or use --sparkle-from DIR)"
for f in lawnotes.py notesdir.py app/spaces_helper.py app/html2pdf.swift app/AppIcon.icns mac/appcast.py; do
    [ -f "$REPO/$f" ] || die "missing $REPO/$f"
done

mkdir -p "$OUT"
WORK=$(mktemp -d "$OUT/.build.XXXXXX")
trap 'rm -rf "$WORK"' EXIT

PUBLIC_ED_KEY=""
if [ -n "$SPARKLE_PUBLIC_KEY" ]; then
    PUBLIC_ED_KEY=$(printf '%s' "$SPARKLE_PUBLIC_KEY" | tr -d '[:space:]')
elif [ -f "$REPO/mac/sparkle_ed25519.pub" ]; then
    PUBLIC_ED_KEY=$(tr -d '[:space:]' < "$REPO/mac/sparkle_ed25519.pub")
fi
if [ -n "$PUBLIC_ED_KEY" ]; then
    printf '%s\n' "$PUBLIC_ED_KEY" > "$WORK/sparkle_pub.txt"
    "$PY_BIN" -B -I "$REPO/mac/appcast.py" check-key "$WORK/sparkle_pub.txt" >/dev/null \
        || die "invalid Sparkle Ed25519 public key"
elif [ "$SIGN_ID" != "-" ]; then
    die "signing a release requires mac/sparkle_ed25519.pub or SPARKLE_PUBLIC_KEY"
fi

APP="$WORK/$APP_NAME.app"
C="$APP/Contents"
mkdir -p "$C/MacOS" "$C/Frameworks" "$C/Helpers" "$C/Resources/editor/app" "$C/Resources/python/bin" \
         "$C/Resources/python/lib" "$C/Resources/licences"

# Read the version and the spelling helper's source out of lawnotes.py without importing it
# (importing reads the user's settings and notes folder).
VERSION=$("$PY_BIN" -B -I - "$REPO/lawnotes.py" <<'PY'
import ast, sys
tree = ast.parse(open(sys.argv[1], encoding="utf-8").read())
for node in tree.body:
    if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "VERSION":
        print(ast.literal_eval(node.value))
PY
)
[ -n "$VERSION" ] || die "could not read VERSION from lawnotes.py"
"$PY_BIN" -B -I - "$REPO/lawnotes.py" "$WORK/spell-helper.swift" <<'PY'
import ast, sys
tree = ast.parse(open(sys.argv[1], encoding="utf-8").read())
for node in tree.body:
    if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "SPELL_SWIFT":
        open(sys.argv[2], "w", encoding="utf-8").write(ast.literal_eval(node.value))
PY
[ -s "$WORK/spell-helper.swift" ] || die "could not read SPELL_SWIFT from lawnotes.py"

# 1. The window (the bundle's own executable, so the Dock, the app menu and About use the bundle's name and icon)
#    and the two helpers the editor would otherwise compile on first use. Same minimum macOS as Info.plist.
compile() {   # compile LABEL OUTPUT SOURCE...
    local label=$1 output=$2; shift 2
    if ! "$SWIFTC" -O -swift-version 6 -target "$TARGET" "$@" -o "$output" 2>"$WORK/$label.log"; then
        cat "$WORK/$label.log" >&2; die "$label did not compile"
    fi
    if grep -q "warning:" "$WORK/$label.log"; then cat "$WORK/$label.log" >&2; die "$label compiled with warnings"; fi
}
# Embed Sparkle.framework with ditto (preserving symlinks) and thin universal Mach-Os to arm64.
"$DITTO" "$SPARKLE_FROM/Sparkle.framework" "$C/Frameworks/Sparkle.framework"
chmod -R u+w "$C/Frameworks/Sparkle.framework"
while IFS= read -r -d '' f; do
    [ -L "$f" ] && continue
    if [ "$(od -An -tx1 -N4 "$f" | tr -d ' \n')" = cafebabe ]; then
        "$LIPO" "$f" -thin arm64 -output "$f.arm64"
        mv "$f.arm64" "$f"
    fi
done < <(find "$C/Frameworks/Sparkle.framework" -type f -print0)

compile window "$C/MacOS/$APP_NAME" -module-name LawNotes \
    -F "$SPARKLE_FROM" -framework Sparkle -Xlinker -rpath -Xlinker @executable_path/../Frameworks \
    "$REPO"/app/window/*.swift &
P1=$!
compile spell "$C/Helpers/spell-helper" "$WORK/spell-helper.swift" &
P2=$!
compile html2pdf "$C/Helpers/html2pdf" "$REPO/app/html2pdf.swift" &
P3=$!
if ! wait "$P1" || ! wait "$P2" || ! wait "$P3"; then
    die "a compile failed"
fi

# 2. The editor: what it reads at run time and nothing else (no updater, installer, launcher or tests).
install -m 644 "$REPO/lawnotes.py" "$REPO/notesdir.py" "$C/Resources/editor/"
install -m 644 "$REPO/app/spaces_helper.py" "$C/Resources/editor/app/"

# 3. A trimmed Python. Only what the editor and the helper import is kept.
PY_DEST="$C/Resources/python"
cp -p "$PY_BIN" "$PY_DEST/bin/python3.12"
ln -s python3.12 "$PY_DEST/bin/python3"
cp -p "$PYTHON_FROM/lib/libpython3.12.dylib" "$PY_DEST/lib/"
cp -pR "$PYTHON_FROM/lib/python3.12" "$PY_DEST/lib/python3.12"
LIB="$PY_DEST/lib/python3.12"
chmod -R u+w "$PY_DEST"
rm -rf "$LIB/site-packages" "$LIB/ensurepip" "$LIB/idlelib" "$LIB/tkinter" "$LIB/turtledemo" "$LIB/turtle.py" \
       "$LIB/lib2to3" "$LIB/config-3.12-darwin" "$LIB/pydoc_data" "$LIB/EXTERNALLY-MANAGED" "$LIB/test"
find "$LIB" -type d \( -name test -o -name tests -o -name __pycache__ \) -prune -exec rm -rf {} +
rm -f "$LIB"/lib-dynload/_tkinter* "$LIB"/lib-dynload/_ctypes_test*
# the copy must not name the folder it came from
/usr/bin/install_name_tool -id @rpath/libpython3.12.dylib "$PY_DEST/lib/libpython3.12.dylib"
cp "$LIB/LICENSE.txt" "$C/Resources/licences/Python-LICENSE.txt"
[ -f "$SPARKLE_FROM/LICENSE" ] && cp "$SPARKLE_FROM/LICENSE" "$C/Resources/licences/Sparkle-LICENSE.txt"
for f in "$REPO"/LICENSE*; do [ -f "$f" ] && cp "$f" "$C/Resources/licences/Law-Notes-$(basename "$f")"; done
cat > "$C/Resources/licences/README.txt" <<'TXT'
Law Notes bundles CPython 3.12 (python-build-standalone, arm64), unmodified apart from files left out
(pip, tkinter, IDLE, tests and similar) and the library's install name. Its licence is Python-LICENSE.txt.
It links Apple's ncurses, libedit and zlib from macOS itself.
It also bundles Sparkle 2 (MIT license; see Sparkle-LICENSE.txt when present) for software updates.
TXT

# 4. Info.plist, icon
cp "$REPO/app/AppIcon.icns" "$C/Resources/AppIcon.icns"
{
cat <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>CFBundleName</key>
	<string>$APP_NAME</string>
	<key>CFBundleDisplayName</key>
	<string>$APP_NAME</string>
	<key>CFBundleIdentifier</key>
	<string>$BUNDLE_ID</string>
	<key>CFBundleExecutable</key>
	<string>$APP_NAME</string>
	<key>CFBundleIconFile</key>
	<string>AppIcon</string>
	<key>CFBundlePackageType</key>
	<string>APPL</string>
	<key>CFBundleShortVersionString</key>
	<string>$VERSION</string>
	<key>CFBundleVersion</key>
	<string>$VERSION</string>
	<key>LSMinimumSystemVersion</key>
	<string>12.0</string>
	<key>LSArchitecturePriority</key>
	<array>
		<string>arm64</string>
	</array>
	<key>LSApplicationCategoryType</key>
	<string>public.app-category.education</string>
	<key>NSHighResolutionCapable</key>
	<true/>
	<key>NSPrincipalClass</key>
	<string>NSApplication</string>
	<key>SUFeedURL</key>
	<string>$APPCAST_URL</string>
	<key>SUScheduledCheckInterval</key>
	<integer>86400</integer>
	<key>SUEnableAutomaticChecks</key>
	<true/>
	<key>SUAllowsAutomaticUpdates</key>
	<false/>
PLIST
if [ -n "$PUBLIC_ED_KEY" ]; then
cat <<PLIST
	<key>SUPublicEDKey</key>
	<string>$PUBLIC_ED_KEY</string>
PLIST
fi
cat <<PLIST
</dict>
</plist>
PLIST
} > "$C/Info.plist"
/usr/bin/plutil -lint "$C/Info.plist" >/dev/null

# 5. Sign inside-out, no --deep: every Mach-O (found by its header, since python3.12 has no extension), then
#    the bundle. Hardened runtime on all of them; the entitlements file only on the Python binary.
TIMESTAMP=--timestamp
[ "$SIGN_ID" = "-" ] && TIMESTAMP=--timestamp=none
sign() {   # sign FILE [extra codesign arguments]
    local file=$1; shift
    "$CODESIGN" --force --sign "$SIGN_ID" --options runtime $TIMESTAMP "$@" "$file" 2>"$WORK/sign.log" \
        || { cat "$WORK/sign.log" >&2; die "could not sign $file"; }
}
while IFS= read -r -d '' f; do
    [ -L "$f" ] && continue
    case "$f" in
        */Frameworks/Sparkle.framework/*) continue ;;
    esac
    [ "$(od -An -tx1 -N4 "$f" | tr -d ' \n')" = cffaedfe ] || continue
    [ "$f" = "$C/MacOS/$APP_NAME" ] && continue
    case "$f" in
        */python/bin/python3.12)
            if [ "$PYTHON_ENTITLEMENT" = 1 ]; then sign "$f" --entitlements "$SELF/entitlements.plist"; else sign "$f"; fi ;;
        *) sign "$f" ;;
    esac
done < <(find "$C" -type f -print0)

SPK_VER="$C/Frameworks/Sparkle.framework/Versions/B"
for xpc in "$SPK_VER"/XPCServices/*.xpc; do
    [ -e "$xpc" ] && sign "$xpc"
done
[ -f "$SPK_VER/Autoupdate" ] && sign "$SPK_VER/Autoupdate"
[ -d "$SPK_VER/Updater.app" ] && sign "$SPK_VER/Updater.app"
sign "$C/Frameworks/Sparkle.framework"

if [ "$PYTHON_ENTITLEMENT" = 1 ]; then
    sign "$APP" --entitlements "$SELF/entitlements.plist"
else
    sign "$APP"
fi
"$CODESIGN" --verify --strict --deep "$APP" 2>"$WORK/verify.log" || { cat "$WORK/verify.log" >&2; die "the bundle does not verify"; }

# 6. Put it in place (replacing a previous build of the same name) and clean up.
rm -rf "$OUT/$APP_NAME.app"
mv "$APP" "$OUT/$APP_NAME.app"
echo "built $OUT/$APP_NAME.app ($VERSION, $(du -sh "$OUT/$APP_NAME.app" | cut -f1), signed: ${SIGN_ID/#-/ad hoc})"
