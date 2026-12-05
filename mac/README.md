Law Notes for Mac: building and releasing

The Mac app is its own product (bundle ID li.muratka.lawnotes.mac, Apple silicon, macOS 12 or newer). In-app updates
use Sparkle 2 (EdDSA-signed enclosures from mac/appcast.xml). The command-line product keeps its own signed-tag
updater; the two share this repository and the one VERSION in lawnotes.py.

One-time setup (fetch Sparkle, generate Keychain EdDSA key, store notary credentials):

    mac/fetch-sparkle.sh
    ~/.local/share/lawnotes-build/sparkle-2.10.1/bin/generate_keys --account lawnotes
    ~/.local/share/lawnotes-build/sparkle-2.10.1/bin/generate_keys --account lawnotes -p > mac/sparkle_ed25519.pub
    xcrun notarytool store-credentials lawnotes-notary --apple-id YOUR-APPLE-ID --team-id XTE5VXDJFC

Two scripts, both run from the repository, both writing only into the folder you name (never inside the repository):

    mac/build.sh OUTDIR
    SIGN_ID=- mac/package.sh OUTDIR

build.sh makes OUTDIR/Law Notes.app: the window compiled from app/window linked against Sparkle.framework, the
editor, a trimmed copy of CPython, and the prebuilt helpers, ad-hoc signed unless SIGN_ID names an identity.
package.sh calls it, checks the result, puts it in Law-Notes-X.Y.Z.dmg with an Applications link, and for a real
identity signs, notarises, staples, and signs the image with Sparkle sign_update. With SIGN_ID=- it makes a local test
package: nothing is notarised and no release rules apply. Add --dry-run to print every command without running any.

The release, in this order:

1. Merge to main, push, make sure the working tree is clean, mac/sparkle_ed25519.pub is committed, and HEAD equals
   origin/main (fetch first; the script compares with the local origin/main and never fetches).
2. SIGN_ID="Developer ID Application: Warthog Group Limited (XTE5VXDJFC)" mac/package.sh OUTDIR
   It refuses unless the tree is clean, HEAD is main at origin/main, VERSION is X.Y.Z, mac/sparkle_ed25519.pub is
   valid, and mac/appcast.xml does not already name that version or a newer one. It prints the SHA-256 and next steps.
3. Create the GitHub Release mac-vX.Y.Z with the image attached (the gh release create line it printed).
4. Once the release asset resolves, update and validate mac/appcast.xml with mac/appcast.py add and
   mac/appcast.py validate, then commit it and push main. Running apps check mac/appcast.xml via Sparkle once a day.

Releases of the command-line product (tags vX.Y.Z) never touch mac/appcast.xml, so the app says nothing about them.
Mac releases use tags that start with mac-v. The command-line updater only accepts tags of exactly the form vX.Y.Z,
so it ignores mac-v tags.
