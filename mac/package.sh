#!/bin/bash
# Package the Mac app for download: OUTDIR/Law-Notes-X.Y.Z.dmg (and the app it holds, next to it).
#
#   SIGN_ID=IDENTITY [NOTARY_PROFILE=lawnotes-notary] mac/package.sh OUTDIR [--dry-run] [--python-from DIR]
#
# SIGN_ID is required. "-" makes a local test package: ad-hoc signed, not notarised, no release checks.
# A real identity is checked, signed, notarised and stapled; nothing is ever pushed, tagged, released or committed.
# --dry-run prints every command it would run and runs none (the release checks still apply).
set -euo pipefail

SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
REPO=$(dirname "$SELF")
CODESIGN=/usr/bin/codesign
GIT=/usr/bin/git
PYTHON=/usr/bin/python3
SIGN_ID=${SIGN_ID:-}
NOTARY_PROFILE=${NOTARY_PROFILE:-lawnotes-notary}
TEAM_ID=XTE5VXDJFC
MIN_MACOS=12.0
APP_NAME="Law Notes"

die() { echo "package.sh: $*" >&2; exit 1; }
usage() { echo "usage: SIGN_ID=IDENTITY mac/package.sh OUTDIR [--dry-run] [--python-from DIR]   (SIGN_ID=- for a local test package)" >&2; exit 2; }

OUTDIR=""
DRY=0
BUILD_ARGS=()
while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run) DRY=1; shift ;;
        --python-from) [ $# -ge 2 ] || usage; BUILD_ARGS=(--python-from "$2"); shift 2 ;;
        -h|--help|-*) usage ;;
        *) [ -z "$OUTDIR" ] || usage; OUTDIR=$1; shift ;;
    esac
done
[ -n "$OUTDIR" ] || usage
[ -n "$SIGN_ID" ] || die "SIGN_ID is required (a Developer ID Application identity, or - for a local test package)"
REAL=1
[ "$SIGN_ID" = "-" ] && REAL=0

physical() {
    local p=$1 rest=""
    case "$p" in /*) ;; *) p="$PWD/$p" ;; esac
    while [ ! -d "$p" ]; do rest="/$(basename "$p")$rest"; p=$(dirname "$p"); done
    echo "$(cd "$p" && pwd -P)$rest"
}
OUT=$(physical "$OUTDIR")
case "$OUT/" in "$REPO"/*) die "OUTDIR is inside the repository ($REPO): package somewhere else" ;; esac

VERSION=$(sed -n 's/^VERSION = "\([0-9][0-9]*\.[0-9][0-9]*\.[0-9][0-9]*\)"$/\1/p' "$REPO/lawnotes.py")
[ -n "$VERSION" ] || die "VERSION in lawnotes.py is not X.Y.Z"
DMG="$OUT/Law-Notes-$VERSION.dmg"
APP="$OUT/$APP_NAME.app"

# --- 1. the release rules (real identity only) ---------------------------------------------------------------
if [ "$REAL" = 1 ]; then
    [ -z "$("$GIT" -C "$REPO" status --porcelain)" ] || die "refusing: the working tree is not clean"
    branch=$("$GIT" -C "$REPO" symbolic-ref --short -q HEAD || true)
    [ "$branch" = main ] || die "refusing: HEAD is on '${branch:-no branch}', not main"
    head=$("$GIT" -C "$REPO" rev-parse HEAD)
    remote=$("$GIT" -C "$REPO" rev-parse --verify -q refs/remotes/origin/main || true)
    [ -n "$remote" ] || die "refusing: there is no origin/main to compare with (nothing is fetched here)"
    [ "$head" = "$remote" ] || die "refusing: HEAD is not the local origin/main (compared without fetching; fetch and check by hand)"
    if [ -f "$REPO/mac/latest.json" ]; then
        "$PYTHON" -B -I - "$REPO/mac/latest.json" "$VERSION" <<'PY' || die "refusing: mac/latest.json already names $VERSION or newer, or cannot be read"
import json, re, sys
try:
    with open(sys.argv[1], encoding="utf-8") as f:
        published = json.load(f)["version"]
    if not re.fullmatch(r"\d+\.\d+\.\d+", published):
        raise ValueError
except (OSError, ValueError, KeyError, TypeError):
    sys.exit(1)
key = lambda v: tuple(map(int, v.split(".")))
sys.exit(0 if key(published) < key(sys.argv[2]) else 1)
PY
    fi
fi

# --- helpers -------------------------------------------------------------------------------------------------
say() { echo "== $*"; }
run() {   # run COMMAND...: print it; run it unless this is a dry run
    if [ "$DRY" = 1 ]; then printf 'would run:'; printf ' %q' "$@"; echo; else "$@"; fi
}

WORK=""
MNT=""
cleanup() {
    if [ -n "$MNT" ] && [ -d "$MNT" ] && /sbin/mount | grep -q " on $MNT "; then
        /usr/bin/hdiutil detach "$MNT" -force >/dev/null 2>&1 || true
    fi
    [ -z "$WORK" ] || rm -rf "$WORK"
}
trap cleanup EXIT

if [ "$DRY" = 0 ]; then
    mkdir -p "$OUT"
    WORK=$(mktemp -d "$OUT/.package.XXXXXX")
fi
W=${WORK:-"$OUT/.package.XXXXXX"}

selftest() {   # the bundled Python must start and run the editor's own self-test from the signed bundle
    local home="$W/home" notes="$W/notes"
    mkdir -p "$home" "$notes"
    env -i HOME="$home" LAWNOTES_DIR="$notes" PATH=/usr/bin:/bin \
        "$APP/Contents/Resources/python/bin/python3.12" -B -I "$APP/Contents/Resources/editor/lawnotes.py" --self-test 2>&1 \
        | grep -q "self-test: passed"
}

# --- 2. build, entitlement-less first for a real identity --------------------------------------------------
ENTITLEMENT_USED=yes
if [ "$REAL" = 1 ]; then
    say "building signed with $SIGN_ID, first without the disable-library-validation entitlement"
    if [ "$DRY" = 1 ]; then
        printf 'would run: SIGN_ID=%q PYTHON_ENTITLEMENT=0 %q %q%s\n' "$SIGN_ID" "$SELF/build.sh" "$OUT" "${BUILD_ARGS[*]:+ ${BUILD_ARGS[*]}}"
        echo "would check: the bundled python3.12 starts and prints 'self-test: passed' from the signed bundle"
        echo "would run again with PYTHON_ENTITLEMENT=1 only if that check fails, and say which was used"
    else
        SIGN_ID=$SIGN_ID PYTHON_ENTITLEMENT=0 "$SELF/build.sh" "$OUT" ${BUILD_ARGS[@]+"${BUILD_ARGS[@]}"}
        if selftest; then
            ENTITLEMENT_USED=no
        else
            say "the bundled Python does not start without the entitlement; rebuilding with it"
            SIGN_ID=$SIGN_ID PYTHON_ENTITLEMENT=1 "$SELF/build.sh" "$OUT" ${BUILD_ARGS[@]+"${BUILD_ARGS[@]}"}
            selftest || die "the bundled Python fails its self-test even with the entitlement"
        fi
        say "entitlement disable-library-validation used: $ENTITLEMENT_USED"
    fi
else
    say "building ad hoc (local test package)"
    if [ "$DRY" = 1 ]; then
        printf 'would run: SIGN_ID=- %q %q\n' "$SELF/build.sh" "$OUT"
    else
        SIGN_ID=- PYTHON_ENTITLEMENT=1 "$SELF/build.sh" "$OUT" ${BUILD_ARGS[@]+"${BUILD_ARGS[@]}"}
        selftest || die "the bundled Python fails its self-test"
    fi
fi

# --- 3. verify -----------------------------------------------------------------------------------------------
say "verifying the bundle"
run "$CODESIGN" --verify --strict --deep "$APP"
if [ "$DRY" = 0 ]; then
    plist_min=$(/usr/bin/plutil -extract LSMinimumSystemVersion raw -o - "$APP/Contents/Info.plist")
    [ "$plist_min" = "$MIN_MACOS" ] || die "the app's LSMinimumSystemVersion is $plist_min, not $MIN_MACOS"
fi
if [ "$REAL" = 1 ]; then
    if [ "$DRY" = 1 ]; then
        echo "would check: \"$CODESIGN -dvv $APP\" shows TeamIdentifier=$TEAM_ID"
    else
        "$CODESIGN" -dvv "$APP" 2>&1 | grep -q "^TeamIdentifier=$TEAM_ID$" || die "the app is not signed by team $TEAM_ID"
    fi
fi

# --- 4. the disk image ---------------------------------------------------------------------------------------
say "making $DMG"
if [ "$DRY" = 1 ]; then
    echo "would copy the app and an /Applications link into a staging folder"
    run /usr/bin/hdiutil create -quiet -volname "$APP_NAME" -srcfolder "$OUT/.package.XXXXXX/stage" -fs HFS+ -format UDZO -ov "$DMG"
else
    mkdir -p "$W/stage"
    /usr/bin/ditto "$APP" "$W/stage/$APP_NAME.app"
    ln -s /Applications "$W/stage/Applications"
    rm -f "$DMG"
    /usr/bin/hdiutil create -quiet -volname "$APP_NAME" -srcfolder "$W/stage" -fs HFS+ -format UDZO -ov "$DMG"
fi

if [ "$REAL" = 1 ]; then
    run "$CODESIGN" --force --sign "$SIGN_ID" --timestamp "$DMG"
    say "notarising (this waits for Apple)"
    if [ "$DRY" = 1 ]; then
        run xcrun notarytool submit "$DMG" --wait --keychain-profile "$NOTARY_PROFILE"
        echo "would check: the result says 'status: Accepted'; otherwise print the submission id and its log command, and stop"
    else
        if ! xcrun notarytool submit "$DMG" --wait --keychain-profile "$NOTARY_PROFILE" >"$W/notary.log" 2>&1 \
                || ! grep -q "status: Accepted" "$W/notary.log"; then
            cat "$W/notary.log" >&2
            id=$(sed -n 's/^ *id: *//p' "$W/notary.log" | head -1)
            echo "package.sh: notarisation did not succeed; submission id: ${id:-unknown}" >&2
            echo "package.sh: read the log with: xcrun notarytool log ${id:-ID} --keychain-profile $NOTARY_PROFILE" >&2
            exit 1
        fi
        cat "$W/notary.log"
    fi
    run xcrun stapler staple "$DMG"
    run xcrun stapler validate "$DMG"
    say "Gatekeeper check on the app inside the image"
    if [ "$DRY" = 1 ]; then
        echo "would run: hdiutil attach -nobrowse -readonly -mountpoint TEMPORARY-MOUNTPOINT $DMG (and detach it afterwards)"
        echo "would run: spctl -a -t exec -vv TEMPORARY-MOUNTPOINT/$APP_NAME.app"
        run /usr/sbin/spctl -a -t open --context context:primary-signature -vv "$DMG"
    else
        MNT=$(mktemp -d "$W/mount.XXXXXX")
        /usr/bin/hdiutil attach -quiet -nobrowse -readonly -mountpoint "$MNT" "$DMG"
        /usr/sbin/spctl -a -t exec -vv "$MNT/$APP_NAME.app"
        /usr/bin/hdiutil detach -quiet "$MNT"
        MNT=""
        /usr/sbin/spctl -a -t open --context context:primary-signature -vv "$DMG"
    fi
else
    say "ad hoc package: not signed with a Developer ID, not notarised, not stapled; for local testing only"
fi

# --- 5. the result -------------------------------------------------------------------------------------------
if [ "$DRY" = 1 ]; then
    echo "would run: shasum -a 256 $DMG"
else
    echo "sha256 $(/usr/bin/shasum -a 256 "$DMG" | cut -d' ' -f1)  $DMG ($(du -h "$DMG" | cut -f1))"
fi
if [ "$REAL" = 1 ]; then
    cat <<EOF

Nothing has been tagged, pushed, released or committed. Next, by hand, in this order:

1. Create the GitHub Release. Its tag is mac-v$VERSION, never v$VERSION, so installed command-line copies ignore it:
gh release create mac-v$VERSION "$DMG" --target main --title "Law Notes $VERSION for Mac" --notes "Law Notes $VERSION for Mac. Apple silicon, macOS $MIN_MACOS or newer."

2. Once the download page serves this file, change the manifest and commit it (the app tells people about a new version only after this):
printf '{"version": "$VERSION", "minimum_macos": "$MIN_MACOS"}\n' > mac/latest.json
git add mac/latest.json
git commit -m "mac/latest.json: $VERSION"
EOF
else
    echo
    echo "Local test package only. It is not signed for release and the release steps were not run."
fi
