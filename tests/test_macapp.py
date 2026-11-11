"""Tests for the self-contained Mac app (mac/build.sh) and the three hooks it needs in the editor.

The hooks (LAWNOTES_HELPERS, LAWNOTES_GIT, LAWNOTES_NO_UPDATE_MESSAGE) are tested without a build. The bundle
tests build the app once into a temporary folder, ad-hoc signed, and are skipped without swiftc, codesign or the
uv Python they copy from. Nothing here opens a window: every call to the app's executable carries a headless flag.

Run: python3 -m unittest discover -s tests -v
Uses only temporary folders; never touches your notes, history, install or ~/Applications.
"""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_lawnotes as base  # noqa: E402  (first: it points every Law Notes folder at a temporary one)

lawnotes = base.lawnotes
ROOT = base.ROOT


def script(path, body):
    """An executable shell script (a fake tool)."""
    with open(path, "w") as f:
        f.write("#!/bin/sh\n" + body)
    os.chmod(path, 0o755)
    return path


class EditorHookTests(unittest.TestCase):
    """What the app asks of the editor, and that the Terminal product is unchanged without it."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="macapp-hooks-", dir=base.TMP)
        self.calls = os.path.join(self.tmp, "calls")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def fake(self, name, folder=None):
        folder = folder or os.path.join(self.tmp, "bin")
        os.makedirs(folder, exist_ok=True)
        return script(os.path.join(folder, name), 'echo "%s $@" >> "%s"\nexit 1\n' % (name, self.calls))

    def called(self):
        try:
            with open(self.calls) as f:
                return f.read()
        except OSError:
            return ""

    # -- prebuilt helpers: the compiler is never started

    def test_compiled_helper_uses_the_helpers_folder_and_never_compiles(self):
        bindir = os.path.dirname(self.fake("swiftc"))
        helpers = os.path.join(self.tmp, "helpers")
        os.makedirs(helpers)
        exe = script(os.path.join(helpers, "html2pdf"), "exit 0\n")
        env = {"PATH": bindir + os.pathsep + os.environ["PATH"]}
        with mock.patch.object(lawnotes, "HELPERS_DIR", helpers), mock.patch.dict(os.environ, env):
            self.assertEqual(lawnotes.compiled_helper("html2pdf"), exe)
            with self.assertRaises(lawnotes.ExportError):
                lawnotes.compiled_helper("not-shipped")
        self.assertEqual(self.called(), "", "swiftc was started")

    def test_speller_uses_the_prebuilt_helper_or_is_off_and_never_compiles(self):
        bindir = os.path.dirname(self.fake("swiftc"))
        env = {"PATH": bindir + os.pathsep + os.environ["PATH"]}
        helpers = os.path.join(self.tmp, "helpers")
        os.makedirs(helpers)
        for present in (False, True):
            if present:
                script(os.path.join(helpers, "spell-helper"), "cat >/dev/null\n")
            with mock.patch.object(lawnotes, "HELPERS_DIR", helpers), mock.patch.dict(os.environ, env):
                speller = lawnotes.Speller("en_GB")
                for _ in range(100):
                    if speller.state not in ("starting", "compiling"):
                        break
                    time.sleep(0.05)
                self.assertEqual(speller.state, "ready" if present else "off")
                if speller.proc:
                    speller.close()
                    speller.proc.wait()
                    speller.proc.stdout.close()
        self.assertEqual(self.called(), "", "swiftc was started")

    # -- git: an absolute path, or none at all (the /usr/bin shim is never looked for)

    def test_git_path_is_used_and_empty_means_no_history(self):
        git = self.fake("fakegit")
        with mock.patch.object(lawnotes, "GIT_PATH", git):
            history = lawnotes.History()
            self.assertTrue(history.ok)
            history.git("status")
        self.assertIn("fakegit --git-dir=", self.called())
        shimdir = os.path.dirname(self.fake("git"))
        before = self.called()
        with mock.patch.object(lawnotes, "GIT_PATH", ""), \
                mock.patch.dict(os.environ, {"PATH": shimdir + os.pathsep + os.environ["PATH"]}):
            history = lawnotes.History()
            self.assertFalse(history.ok)
            self.assertFalse(history.snapshot(wait=True))
        self.assertEqual(self.called(), before, "the git on PATH was run")

    def test_without_the_hook_git_is_found_on_path_as_before(self):
        shimdir = os.path.dirname(self.fake("git"))
        with mock.patch.object(lawnotes, "GIT_PATH", None), \
                mock.patch.dict(os.environ, {"PATH": shimdir + os.pathsep + os.environ["PATH"]}):
            history = lawnotes.History()
            self.assertTrue(history.ok)
            history.git("status")
        self.assertIn("git --git-dir=", self.called())

    # -- the Terminal product's update message

    def check_inbox(self, ignore):
        message = os.path.join(self.tmp, "update-message")
        with open(message, "w") as f:
            f.write("Law Notes 9.9 is ready: run  lawnotes --update")
        app = object.__new__(lawnotes.App)
        said = []
        app.say = lambda text, secs=3: said.append(text)
        with mock.patch.object(lawnotes, "MESSAGE_FILE", message), \
                mock.patch.object(lawnotes, "REQUEST_FILE", os.path.join(self.tmp, "none")), \
                mock.patch.object(lawnotes, "IGNORE_UPDATE_MESSAGE", ignore):
            app.check_inbox()
        return said, os.path.exists(message)

    def test_update_message_is_shown_and_consumed_as_before(self):
        said, left = self.check_inbox(False)
        self.assertEqual(len(said), 1)
        self.assertFalse(left)

    def test_update_message_is_left_alone_for_the_terminal_product_when_ignored(self):
        said, left = self.check_inbox(True)
        self.assertEqual(said, [])
        self.assertTrue(left, "the Terminal product's message was deleted")

    # -- the environment variables really feed those constants (a fresh interpreter reads them at import)

    def test_environment_variables_set_the_constants(self):
        code = "import lawnotes; print(lawnotes.HELPERS_DIR, repr(lawnotes.GIT_PATH), lawnotes.IGNORE_UPDATE_MESSAGE)"
        home = os.path.join(self.tmp, "home")
        os.makedirs(home)
        env = {"PATH": "/usr/bin:/bin", "HOME": home, "LAWNOTES_DIR": os.path.join(self.tmp, "notes"),
               "LAWNOTES_HELPERS": "/h", "LAWNOTES_GIT": "", "LAWNOTES_NO_UPDATE_MESSAGE": "1"}
        out = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT, env=env, capture_output=True, text=True)
        self.assertEqual(out.stdout.strip(), "/h '' True", out.stderr)
        env = {k: v for k, v in env.items() if not k.startswith("LAWNOTES_") or k == "LAWNOTES_DIR"}
        out = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT, env=env, capture_output=True, text=True)
        self.assertEqual(out.stdout.strip(), "None None False", out.stderr)


if __name__ == "__main__":
    unittest.main()
