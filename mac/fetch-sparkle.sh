#!/bin/bash
# Fetch and verify the pinned Sparkle 2 binary release for macOS builds.
#
#   mac/fetch-sparkle.sh [--dest DIR]
#
# Idempotent: if DIR already holds the pinned Sparkle version (Sparkle.framework and bin/sign_update),
# prints DIR and exits without touching the network.
set -euo pipefail

SPARKLE_VERSION="2.10.1"
SPARKLE_SHA256="1a856d2a9edb8e628de88121d7be04cf0e2167f8641650b78fca00b14244cf27"
URL="https://github.com/sparkle-project/Sparkle/releases/download/${SPARKLE_VERSION}/Sparkle-${SPARKLE_VERSION}.tar.xz"

die() { echo "fetch-sparkle.sh: $*" >&2; exit 1; }
usage() { echo "usage: mac/fetch-sparkle.sh [--dest DIR]" >&2; exit 2; }

DEST="${SPARKLE_FROM:-$HOME/.local/share/lawnotes-build/sparkle-${SPARKLE_VERSION}}"
while [ $# -gt 0 ]; do
    case "$1" in
        --dest) [ $# -ge 2 ] || usage; DEST=$2; shift 2 ;;
        -h|--help) usage ;;
        *) usage ;;
    esac
done
[ -n "$DEST" ] || usage

if [ -f "$DEST/.version" ] && [ "$(cat "$DEST/.version")" = "$SPARKLE_VERSION" ] \
        && [ -d "$DEST/Sparkle.framework" ] && [ -x "$DEST/bin/sign_update" ]; then
    echo "$DEST"
    exit 0
fi

[ "$(uname -s)" = Darwin ] || die "Sparkle is for macOS"

PARENT=$(dirname "$DEST")
mkdir -p "$PARENT"
WORK=$(mktemp -d "$PARENT/.sparkle.XXXXXX")
trap 'rm -rf "$WORK"' EXIT

ARCHIVE="$WORK/Sparkle-${SPARKLE_VERSION}.tar.xz"
/usr/bin/curl -fsSL -o "$ARCHIVE" "$URL" || die "could not download $URL"

ACTUAL=$(/usr/bin/shasum -a 256 "$ARCHIVE" | /usr/bin/cut -d' ' -f1)
[ "$ACTUAL" = "$SPARKLE_SHA256" ] \
    || die "SHA-256 mismatch for Sparkle-${SPARKLE_VERSION}.tar.xz: expected $SPARKLE_SHA256, got $ACTUAL"

EXTRACT="$WORK/extract"
mkdir -p "$EXTRACT"
/usr/bin/tar -xJf "$ARCHIVE" -C "$EXTRACT" || die "could not extract $ARCHIVE"
[ -d "$EXTRACT/Sparkle.framework" ] || die "archive is missing Sparkle.framework"
[ -x "$EXTRACT/bin/sign_update" ] || die "archive is missing bin/sign_update"
printf '%s\n' "$SPARKLE_VERSION" > "$EXTRACT/.version"

STAGE="${DEST}.new.$$"
rm -rf "$STAGE"
mv "$EXTRACT" "$STAGE"
rm -rf "$DEST"
mv "$STAGE" "$DEST"
echo "$DEST"
