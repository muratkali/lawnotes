"""The Terminal product's rename to Law Notes CLI: the app in Applications moves from Law Notes.app to
Law Notes CLI.app, and only an app that is ours (by bundle ID) is ever removed.

Run: python3 -m unittest discover -s tests -v
Everything happens in temporary folders (HOME, LAWNOTES_HOME, LAWNOTES_APP, LAWNOTES_NO_REGISTER); the
real Applications folder, install and notes are never touched, and no app is opened.
"""
import os
import plistlib
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OURS, MAC = "li.muratka.lawnotes", "li.muratka.lawnotes.mac"
LAST_RELEASE = "0bb5638"  # v1.7.0 (pinned below so tests never require full git history)

# Exact bytes of 0bb5638:app/Info.plist (pre-rename v1.7.0).
OLD_INFO_PLIST = (
    b'<?xml version="1.0" encoding="UTF-8"?>\n'
    b'<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
    b'<plist version="1.0">\n'
    b'<dict>\n'
    b'\t<key>CFBundleName</key>\n'
    b'\t<string>Law Notes</string>\n'
    b'\t<key>CFBundleDisplayName</key>\n'
    b'\t<string>Law Notes</string>\n'
    b'\t<key>CFBundleIdentifier</key>\n'
    b'\t<string>li.muratka.lawnotes</string>\n'
    b'\t<key>CFBundleExecutable</key>\n'
    b'\t<string>law-notes</string>\n'
    b'\t<key>CFBundleIconFile</key>\n'
    b'\t<string>AppIcon</string>\n'
    b'\t<key>CFBundlePackageType</key>\n'
    b'\t<string>APPL</string>\n'
    b'\t<key>CFBundleShortVersionString</key>\n'
    b'\t<string>1.0</string>\n'
    b'\t<key>CFBundleVersion</key>\n'
    b'\t<string>1</string>\n'
    b'\t<key>LSMinimumSystemVersion</key>\n'
    b'\t<string>12.0</string>\n'
    b'\t<key>LSApplicationCategoryType</key>\n'
    b'\t<string>public.app-category.education</string>\n'
    b'</dict>\n'
    b'</plist>\n'
)

# Self-contained pre-rename (v1.7.0) updater: matches 0bb5638:update.py's `--switch TAG` path
# (builds Law Notes.app only, knows nothing about Law Notes CLI.app, preserves state.json keys,
# and prunes versions outside {current, previous}).
OLD_UPDATE_PY = """#!/usr/bin/env python3
import json
import os
import plistlib
import shutil
import subprocess
import sys

ROOT = os.path.expanduser(os.environ.get("LAWNOTES_HOME", "~/.local/share/lawnotes"))
VERSIONS = os.path.join(ROOT, "versions")
CURRENT = os.path.join(ROOT, "current")
STATE = os.path.join(ROOT, "state.json")
PROFILE = os.path.join(ROOT, "Law Notes.terminal")
WINDOW = os.path.join(ROOT, "lawnotes-window")
CACHE = os.path.expanduser("~/.cache/lawnotes")
APP = os.path.expanduser(os.environ.get("LAWNOTES_APP", "~/Applications/Law Notes.app"))
BIN = os.path.expanduser("~/.local/bin/lawnotes")
BUNDLE_ID = "li.muratka.lawnotes"
LSREGISTER = ("/System/Library/Frameworks/CoreServices.framework/Frameworks/"
              "LaunchServices.framework/Support/lsregister")


def load_state():
    try:
        with open(STATE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"current": None, "previous": None, "skip": []}


def save_state(state):
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, STATE)


def point_current(tag):
    tmp = CURRENT + ".new"
    if os.path.lexists(tmp):
        os.remove(tmp)
    os.symlink(os.path.join("versions", tag), tmp)
    os.replace(tmp, CURRENT)


def link_command():
    os.makedirs(os.path.dirname(BIN), exist_ok=True)
    tmp = BIN + ".new"
    if os.path.lexists(tmp):
        os.remove(tmp)
    os.symlink(os.path.join(CURRENT, "lawnotes"), tmp)
    os.replace(tmp, BIN)


def build_profile(path):
    with open(os.path.join(path, "app", "Law Notes.terminal"), "rb") as f:
        template = f.read()
    with open(WINDOW + ".tmp", "w") as f:
        f.write('#!/bin/bash\\n# Run by the Law Notes window (its Terminal profile\\'s command)\\n'
                'echo "$(date \\'+%F %T\\') window started" >> "$HOME/.cache/lawnotes/window.log"\\n'
                f'exec "{os.path.join(CURRENT, "lawnotes")}" --here\\n')
    os.chmod(WINDOW + ".tmp", 0o755)
    os.replace(WINDOW + ".tmp", WINDOW)
    command = WINDOW.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    assert template.count(b"__LAWNOTES_COMMAND__") == 1, "profile template has no command placeholder"
    with open(PROFILE + ".tmp", "wb") as f:
        f.write(template.replace(b"__LAWNOTES_COMMAND__", command.encode()))
    os.replace(PROFILE + ".tmp", PROFILE)


def build_app(path, tag):
    info_path = os.path.join(APP, "Contents", "Info.plist")
    if os.path.exists(APP):
        try:
            with open(info_path, "rb") as f:
                if plistlib.load(f).get("CFBundleIdentifier") != BUNDLE_ID:
                    return False
        except (OSError, plistlib.InvalidFileException):
            return False
    new = APP + ".new"
    shutil.rmtree(new, ignore_errors=True)
    os.makedirs(os.path.join(new, "Contents", "MacOS"))
    os.makedirs(os.path.join(new, "Contents", "Resources"))
    with open(os.path.join(path, "app", "Info.plist"), "rb") as f:
        info = plistlib.load(f)
    info["CFBundleShortVersionString"] = tag.lstrip("v")
    with open(os.path.join(new, "Contents", "Info.plist"), "wb") as f:
        plistlib.dump(info, f)
    shutil.copy(os.path.join(path, "app", "AppIcon.icns"), os.path.join(new, "Contents", "Resources"))
    exe = os.path.join(new, "Contents", "MacOS", "law-notes")
    with open(exe, "w") as f:
        f.write('#!/bin/bash\\nexport PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"\\n'
                f'exec "{os.path.join(CURRENT, "lawnotes")}" --app\\n')
    os.chmod(exe, 0o755)
    subprocess.run(["codesign", "--force", "--deep", "--sign", "-", new], capture_output=True)
    old = APP + ".old"
    shutil.rmtree(old, ignore_errors=True)
    if os.path.exists(APP):
        os.rename(APP, old)
    os.rename(new, APP)
    shutil.rmtree(old, ignore_errors=True)
    if not os.environ.get("LAWNOTES_NO_REGISTER"):
        subprocess.run([LSREGISTER, "-f", APP], capture_output=True)
    return True


def refresh(tag):
    path = os.path.join(VERSIONS, tag)
    build_profile(path)
    link_command()
    return build_app(path, tag)


def switch(tag):
    state = load_state()
    before = os.readlink(CURRENT) if os.path.islink(CURRENT) else None
    try:
        point_current(tag)
        refresh(tag)
    except Exception:
        if before:
            os.symlink(before, CURRENT + ".back")
            os.replace(CURRENT + ".back", CURRENT)
            try:
                refresh(os.path.basename(before))
            except Exception:
                pass
        raise
    if state.get("current") != tag:
        state["previous"] = state.get("current")
        state["current"] = tag
    save_state(state)
    keep = {state.get("current"), state.get("previous")}
    for name in os.listdir(VERSIONS) if os.path.isdir(VERSIONS) else []:
        if name not in keep:
            shutil.rmtree(os.path.join(VERSIONS, name), ignore_errors=True)


if __name__ == "__main__":
    os.makedirs(CACHE, exist_ok=True)
    if len(sys.argv) != 3 or sys.argv[1] != "--switch":
        sys.exit(2)
    switch(sys.argv[2])
"""


def make_app(path, bundle_id=OURS, plist=None):
    os.makedirs(os.path.join(path, "Contents", "MacOS"))
    with open(os.path.join(path, "Contents", "Info.plist"), "wb") as f:
        f.write(plist if plist is not None else plistlib.dumps({"CFBundleIdentifier": bundle_id, "CFBundleName": "Old"}))
    with open(os.path.join(path, "Contents", "MacOS", "binary"), "wb") as f:
        f.write(b"\x00\x01 not to be changed \xff")


def snapshot(root):
    seen = {}
    for base, dirs, files in os.walk(root):
        for name in dirs + files:
            p = os.path.join(base, name)
            if os.path.islink(p):
                seen[p] = ("link", os.readlink(p))
            elif os.path.isdir(p):
                seen[p] = ("dir",)
            else:
                with open(p, "rb") as f:
                    seen[p] = ("file", f.read())
    return seen


class FakeInstall:
    """A fake installed copy in temp folders: HOME, the updater's home and an Applications folder.
    Versions are copies of this working tree; "old" ones mimic the pre-rename v1.7.0 updater."""

    def __init__(self, case):
        self.tmp = tempfile.mkdtemp(prefix="lawnotes-rename-")
        case.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "home")
        self.share = os.path.join(self.tmp, "share")
        self.apps = os.path.join(self.tmp, "Applications")
        os.makedirs(self.home)
        os.makedirs(self.apps)
        os.makedirs(os.path.join(self.share, "versions"))
        self.new_app = os.path.join(self.apps, "Law Notes CLI.app")
        self.old_app = os.path.join(self.apps, "Law Notes.app")
        base_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env = {**base_env, "HOME": self.home, "LAWNOTES_HOME": self.share, "LAWNOTES_APP": self.new_app,
                    "LAWNOTES_NO_REGISTER": "1", "LAWNOTES_DIR": os.path.join(self.tmp, "notes"),
                    "LAWNOTES_SIGNERS": os.path.join(self.tmp, "signers"), "LAWNOTES_NO_UPDATE": "1"}

    def add_version(self, tag, old_updater=False):
        dest = os.path.join(self.share, "versions", tag)
        shutil.copytree(ROOT, dest, ignore=shutil.ignore_patterns(".git", "tests", "__pycache__"))
        if old_updater:
            update_path = os.path.join(dest, "update.py")
            with open(update_path, "w", encoding="utf-8") as f:
                f.write(OLD_UPDATE_PY)
            os.chmod(update_path, 0o755)
            with open(os.path.join(dest, "app", "Info.plist"), "wb") as f:
                f.write(OLD_INFO_PLIST)
        return dest

    def update_py(self, tag, *args, env=None):
        script = os.path.join(self.share, "versions", tag, "update.py")
        return subprocess.run([sys.executable, "-B", script, *args], env=env or self.env, capture_output=True,
                              text=True, timeout=120, stdin=subprocess.DEVNULL)

    def switch(self, tag, env=None):
        return self.update_py(tag, "--switch", tag, env=env)

    def plist(self, app):
        with open(os.path.join(app, "Contents", "Info.plist"), "rb") as f:
            return plistlib.load(f)

    def leftovers(self):
        return [n for n in os.listdir(self.apps) if n not in ("Law Notes CLI.app", "Law Notes.app")]


class RenameUpdateTests(unittest.TestCase):
    def setUp(self):
        self.fi = FakeInstall(self)
        self.fi.add_version("v9.9.9")

    def check_built(self):
        info = self.fi.plist(self.fi.new_app)
        self.assertEqual((info["CFBundleName"], info["CFBundleDisplayName"]), ("Law Notes CLI", "Law Notes CLI"))
        self.assertEqual(info["CFBundleIdentifier"], OURS)
        self.assertEqual(info["CFBundleShortVersionString"], "9.9.9")
        self.assertTrue(os.access(os.path.join(self.fi.new_app, "Contents", "MacOS", "law-notes"), os.X_OK))

    def test_our_old_app_is_replaced_by_the_renamed_one(self):
        make_app(self.fi.old_app)
        r = self.fi.switch("v9.9.9")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.check_built()
        self.assertFalse(os.path.lexists(self.fi.old_app))
        self.assertEqual(self.fi.leftovers(), [])

    def test_refresh_twice_is_idempotent(self):
        make_app(self.fi.old_app)
        for _ in range(2):
            r = self.fi.switch("v9.9.9")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.check_built()
            self.assertFalse(os.path.lexists(self.fi.old_app))
            self.assertEqual(self.fi.leftovers(), [])

    def test_a_fresh_mac_gets_only_the_renamed_app(self):
        self.assertEqual(self.fi.switch("v9.9.9").returncode, 0)
        self.check_built()
        self.assertEqual(os.listdir(self.fi.apps), ["Law Notes CLI.app"])

    def untouched(self, make_old):
        make_old(self.fi.old_app)
        before = snapshot(self.fi.apps)
        r = self.fi.switch("v9.9.9")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.check_built()
        after = snapshot(self.fi.apps)
        for p, v in before.items():
            self.assertEqual(after.get(p), v, p)  # byte for byte
        self.assertTrue(os.path.lexists(self.fi.old_app))
        shutil.rmtree(self.fi.new_app)  # so the next case in the same test starts clean
        shutil.rmtree(self.fi.old_app)

    def test_the_mac_app_at_the_old_path_is_untouched(self):
        self.untouched(lambda p: make_app(p, MAC))

    def test_any_other_app_at_the_old_path_is_untouched(self):
        self.untouched(lambda p: make_app(p, "com.example.other"))

    def test_a_damaged_plist_is_untouched(self):
        self.untouched(lambda p: make_app(p, plist=b"\x00not a plist <<<"))

    def test_an_empty_plist_is_untouched(self):
        self.untouched(lambda p: make_app(p, plist=b""))

    def test_a_missing_plist_is_untouched(self):
        self.untouched(lambda p: os.makedirs(os.path.join(p, "Contents")))

    def test_no_identifier_or_a_near_miss_is_untouched(self):
        self.untouched(lambda p: make_app(p, plist=plistlib.dumps({"CFBundleName": "x"})))
        self.untouched(lambda p: make_app(p, OURS + ".mac2"))
        self.untouched(lambda p: make_app(p, OURS.upper()))

    def test_a_symlink_at_the_old_path_is_untouched(self):
        target = os.path.join(self.fi.tmp, "elsewhere", "Law Notes.app")
        make_app(target)  # the target even looks like ours: a symlink is still never followed
        os.symlink(target, self.fi.old_app)
        before = snapshot(os.path.dirname(target))
        r = self.fi.switch("v9.9.9")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.check_built()
        self.assertTrue(os.path.islink(self.fi.old_app))
        self.assertEqual(os.readlink(self.fi.old_app), target)
        self.assertEqual(snapshot(os.path.dirname(target)), before)

    def test_failing_to_remove_the_old_app_does_not_fail_the_switch(self):
        make_app(self.fi.old_app)
        before = snapshot(self.fi.old_app)
        probe = ("import os, sys; sys.path.insert(0, %r); import update; real = os.rename\n"
                 "def rename(a, b, *x):\n"
                 "    if a == update.OLD_APP: raise PermissionError(13, 'read-only parent')\n"
                 "    return real(a, b, *x)\n"
                 "os.rename = rename\n"
                 "update.switch('v9.9.9')\n"
                 "print('switched', update.load_state()['current'])\n") % os.path.join(self.fi.share, "versions", "v9.9.9")
        r = subprocess.run([sys.executable, "-B", "-c", probe], env=self.fi.env, capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("switched v9.9.9", r.stdout)
        self.check_built()
        self.assertEqual(snapshot(self.fi.old_app), before)  # not half-deleted either

    def test_a_locked_old_app_does_not_fail_the_switch(self):
        make_app(self.fi.old_app)
        before = snapshot(self.fi.old_app)
        subprocess.run(["chflags", "uchg", self.fi.old_app], check=True)  # the folder cannot be renamed or removed
        try:
            r = self.fi.switch("v9.9.9")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.check_built()
            self.assertEqual(snapshot(self.fi.old_app), before)
        finally:
            subprocess.run(["chflags", "nouchg", self.fi.old_app])

    def test_a_read_only_applications_folder_does_not_fail_the_removal_step(self):
        make_app(self.fi.old_app)
        probe = ("import os, sys; sys.path.insert(0, %r); import update\n"
                 "os.chmod(%r, 0o555)\n"
                 "update.remove_old_app()\nprint('survived')\n") % (
            os.path.join(self.fi.share, "versions", "v9.9.9"), self.fi.apps)
        before = snapshot(self.fi.old_app)
        try:
            r = subprocess.run([sys.executable, "-B", "-c", probe], env=self.fi.env, capture_output=True, text=True, timeout=60)
            self.assertIn("survived", r.stdout, r.stderr)
            self.assertEqual(snapshot(self.fi.old_app), before)
        finally:
            os.chmod(self.fi.apps, stat.S_IRWXU)

    def test_the_new_path_occupied_by_another_app_is_left_alone(self):
        make_app(self.fi.new_app, MAC)
        make_app(self.fi.old_app)  # ours, but the renamed app could not be built: keep it
        before = snapshot(self.fi.apps)
        self.assertEqual(self.fi.switch("v9.9.9").returncode, 0)
        self.assertEqual(snapshot(self.fi.apps), before)


class RenameUninstallTests(unittest.TestCase):
    def setUp(self):
        self.fi = FakeInstall(self)
        self.fi.add_version("v9.9.9")

    def uninstall(self):
        r = self.fi.update_py("v9.9.9", "--uninstall")
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def test_removes_both_names_when_ours(self):
        make_app(self.fi.old_app)
        make_app(self.fi.new_app)
        out = self.uninstall()
        self.assertIn("Law Notes CLI.app", out)
        self.assertEqual(os.listdir(self.fi.apps), [])
        self.assertFalse(os.path.exists(self.fi.share))

    def test_leaves_the_mac_app_and_anything_not_ours(self):
        make_app(self.fi.old_app, MAC)
        make_app(self.fi.new_app)
        self.uninstall()
        self.assertEqual(os.listdir(self.fi.apps), ["Law Notes.app"])
        self.assertEqual(self.fi.plist(self.fi.old_app)["CFBundleIdentifier"], MAC)

    def test_leaves_a_symlink_or_a_damaged_app(self):
        make_app(self.fi.new_app, plist=b"junk")
        target = os.path.join(self.fi.tmp, "t", "Law Notes.app")
        make_app(target)
        os.symlink(target, self.fi.old_app)
        before = snapshot(os.path.join(self.fi.tmp, "t"))
        self.uninstall()
        self.assertTrue(os.path.islink(self.fi.old_app))
        self.assertTrue(os.path.isdir(self.fi.new_app))
        self.assertEqual(snapshot(os.path.join(self.fi.tmp, "t")), before)

    def test_only_the_old_name_present(self):
        make_app(self.fi.old_app)
        self.uninstall()
        self.assertEqual(os.listdir(self.fi.apps), [])


class RenameRollbackTests(unittest.TestCase):
    """What actually happens on `lawnotes --rollback` to the pre-rename 1.7.0 updater and Info.plist."""

    def test_old_info_plist_matches_v1_7_0_commit_when_available(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        r = subprocess.run(["git", "-C", ROOT, "show", f"{LAST_RELEASE}:app/Info.plist"],
                           env=env, capture_output=True)
        if r.returncode != 0:
            self.skipTest(f"shallow checkout: {LAST_RELEASE} not present in git history")
        self.assertEqual(OLD_INFO_PLIST, r.stdout)

    def test_rollback_and_forward_again(self):
        fi = FakeInstall(self)
        fi.add_version("v9.9.8", old_updater=True)
        env_old = {**fi.env, "LAWNOTES_APP": fi.old_app}  # 1.7.0's own default path, as on a real Mac
        old_update = os.path.join(fi.share, "versions", "v9.9.8", "update.py")

        def old_updater_refreshes():
            r = subprocess.run([sys.executable, "-B", old_update, "--switch", "v9.9.8"], env=env_old,
                               capture_output=True, text=True, timeout=120)
            self.assertEqual(r.returncode, 0, r.stderr)

        old_updater_refreshes()  # Start: an install made by 1.7.0
        self.assertEqual(os.listdir(fi.apps), ["Law Notes.app"])
        self.assertEqual(fi.plist(fi.old_app)["CFBundleName"], "Law Notes")
        fi.add_version("v9.9.9")  # an update stages the release first (the old switch pruned any other)
        r = fi.switch("v9.9.9")  # update to the new code
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertEqual(os.listdir(fi.apps), ["Law Notes CLI.app"])
        with open(os.path.join(fi.share, "state.json"), "w") as f:
            f.write('{"current": "v9.9.9", "previous": "v9.9.8", "skip": []}')
        r = fi.update_py("v9.9.9", "--rollback")  # `lawnotes --rollback`, run by the new code
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(os.path.basename(os.readlink(os.path.join(fi.share, "current"))), "v9.9.8")
        self.assertEqual(os.listdir(fi.apps), ["Law Notes CLI.app"])  # rebuilt by the new code from 1.7.0's files
        old_updater_refreshes()  # later, 1.7.0's own updater refreshes: it adds its Law Notes.app back
        self.assertEqual(sorted(os.listdir(fi.apps)), ["Law Notes CLI.app", "Law Notes.app"])
        for app in (fi.old_app, fi.new_app):  # both launch the same `current`
            with open(os.path.join(app, "Contents", "MacOS", "law-notes")) as f:
                self.assertIn("current/lawnotes", f.read())
        shutil.rmtree(os.path.join(fi.share, "versions", "v9.9.9"), ignore_errors=True)
        fi.add_version("v9.9.9")  # staged again, as `lawnotes --update` would
        self.assertEqual(fi.switch("v9.9.9").returncode, 0)  # forward again tidies up
        self.assertEqual(os.listdir(fi.apps), ["Law Notes CLI.app"])


if __name__ == "__main__":
    unittest.main()
