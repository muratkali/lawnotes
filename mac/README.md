Law Notes for Mac: building and releasing

The Mac app is its own product (bundle ID li.muratka.lawnotes.mac, Apple silicon, macOS 12 or newer). The
command-line product keeps its own signed-tag updater; the two share this repository and the one VERSION in
lawnotes.py.

Two scripts, both run from the repository, both writing only into the folder you name (never inside the repository):

    mac/build.sh OUTDIR
    SIGN_ID=- mac/package.sh OUTDIR

build.sh makes OUTDIR/Law Notes.app: the window compiled from app/window, the editor, a trimmed copy of CPython,
the prebuilt helpers, ad-hoc signed unless SIGN_ID names an identity. package.sh calls it, checks the result, puts
it in Law-Notes-X.Y.Z.dmg with an Applications link, and for a real identity signs and notarises the image. With
SIGN_ID=- it makes a local test package: nothing is notarised and no release rules apply. Add --dry-run to print
every command without running any.

One-time setup for a release, after which the notary password lives in your keychain, not in any script:

    xcrun notarytool store-credentials lawnotes-notary --apple-id YOUR-APPLE-ID --team-id XTE5VXDJFC

The release, in this order:

1. Merge to main, push, make sure the working tree is clean and HEAD equals origin/main (fetch first; the script
   compares with the local origin/main and never fetches).
2. SIGN_ID="Developer ID Application: Warthog Group Limited (XTE5VXDJFC)" mac/package.sh OUTDIR
   It refuses unless the tree is clean, HEAD is main at origin/main, VERSION is X.Y.Z and mac/latest.json does
   not already name that version or a newer one. It prints the SHA-256 and the next commands.
3. Create the GitHub Release mac-vX.Y.Z with the image attached (the gh release create line it printed).
4. Put the same file on the download page, https://tryversal.com/lawnotes.
5. Only then change mac/latest.json to the new version and commit it (the printf line it printed). Running apps
   look at that file once a day on GitHub and show "X.Y.Z available" when it names a newer version.

Releases of the command-line product (tags vX.Y.Z) never touch mac/latest.json, so the app says nothing about
them. Mac releases use tags that start with mac-v. The command-line updater only accepts tags of exactly the form
vX.Y.Z, so it ignores mac-v tags.
