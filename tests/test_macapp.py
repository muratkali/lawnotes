"""Tests for the self-contained Mac app (mac/build.sh) and the three hooks it needs in the editor.

The hooks (LAWNOTES_HELPERS, LAWNOTES_GIT, LAWNOTES_NO_UPDATE_MESSAGE) are tested without a build. The bundle
tests build the app once into a temporary folder, ad-hoc signed, and are skipped without swiftc, codesign or the
uv Python they copy from. Nothing here opens a window: every call to the app's executable carries a headless flag.

Run: python3 -m unittest discover -s tests -v
Uses only temporary folders; never touches your notes, history, install or ~/Applications.
"""
import base64
import hashlib
import json
import os
import plistlib
import pty
import pwd
import re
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
# the test world has a temporary HOME; the Python to copy from is in the real one (it is only read)
UV_PYTHON = os.path.join(pwd.getpwuid(os.getuid()).pw_dir, ".local/share/uv/python/cpython-3.12.13-macos-aarch64-none")
SPARKLE_DIR = os.environ.get("SPARKLE_FROM") or os.path.join(
    pwd.getpwuid(os.getuid()).pw_dir, ".local/share/lawnotes-build/sparkle-2.10.1"
)
SWIFTC = "/usr/bin/swiftc"
BUILD_SCRIPT = os.path.join(ROOT, "mac", "build.sh")
BUILT = {}   # app: path of the built "Law Notes.app", seconds: how long the build took, outdir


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


# --- the bundle ---------------------------------------------------------------------------------------------

def can_build():
    """Why the app can't be built here, or None."""
    for tool in (SWIFTC, "/usr/bin/codesign", "/usr/bin/lipo", "/usr/bin/otool"):
        if not os.access(tool, os.X_OK):
            return tool + " is missing"
    if not os.path.exists(os.path.join(UV_PYTHON, "bin", "python3.12")):
        return "the uv Python is missing"
    if not os.path.isdir(os.path.join(SPARKLE_DIR, "Sparkle.framework")):
        return "Sparkle.framework is missing (run mac/fetch-sparkle.sh)"
    return None


def have_pty():
    try:
        for fd in pty.openpty():
            os.close(fd)
        return True
    except OSError:
        return False


def build_once():
    """Build the app the first time a bundle test needs it (the hook tests above need no build)."""
    if not BUILT:
        why = can_build()
        if why:
            raise unittest.SkipTest(why)
        outdir = tempfile.mkdtemp(prefix="macapp-build-", dir=base.TMP)
        started = time.time()
        r = subprocess.run([BUILD_SCRIPT, outdir, "--python-from", UV_PYTHON, "--sparkle-from", SPARKLE_DIR],
                           capture_output=True, text=True, timeout=900,
                           env={"PATH": "/usr/bin:/bin", "HOME": os.environ["HOME"], "TMPDIR": base.TMP})
        if r.returncode != 0:
            raise AssertionError("mac/build.sh failed:\n" + r.stdout + r.stderr)
        BUILT.update(app=os.path.join(outdir, "Law Notes.app"), seconds=time.time() - started, outdir=outdir)
        size = subprocess.run(["du", "-sk", BUILT["app"]], capture_output=True, text=True).stdout.split()[0]
        print("\nmacapp: built in %.0f s, %.1f MB" % (BUILT["seconds"], int(size) / 1024), file=sys.stderr)
    return BUILT


def tearDownModule():
    if BUILT:
        subprocess.run(["chmod", "-R", "u+w", BUILT["outdir"]])
        shutil.rmtree(BUILT["outdir"], ignore_errors=True)


def tree_hash(root):
    """Every file's mode and content hash, every symlink's target, every folder: the bundle's whole state."""
    items = []
    for folder, dirs, files in os.walk(root):
        dirs.sort()
        items.append(("dir", os.path.relpath(folder, root), stat.S_IMODE(os.lstat(folder).st_mode)))
        for name in sorted(files + [d for d in dirs if os.path.islink(os.path.join(folder, d))]):
            path = os.path.join(folder, name)
            mode = stat.S_IMODE(os.lstat(path).st_mode)
            if os.path.islink(path):
                items.append(("link", os.path.relpath(path, root), os.readlink(path)))
            else:
                with open(path, "rb") as f:
                    items.append(("file", os.path.relpath(path, root), mode, hashlib.sha256(f.read()).hexdigest()))
    return items


def mach_o_files(root):
    found = []
    for folder, _dirs, files in os.walk(root):
        for name in files:
            path = os.path.join(folder, name)
            if os.path.islink(path):
                continue
            with open(path, "rb") as f:
                if f.read(4) in (b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xcf", b"\xca\xfe\xba\xbe"):
                    found.append(path)
    return sorted(found)


def codesign_info(path):
    return subprocess.run(["/usr/bin/codesign", "-dvv", "--entitlements", ":-", path], capture_output=True,
                          text=True)


class AppCase(unittest.TestCase):
    """A built app and a temporary world to run it in: HOME and the notes folder are new for every test."""

    @classmethod
    def setUpClass(cls):
        build_once()

    def setUp(self):
        self.app = BUILT["app"]
        self.exe = os.path.join(self.app, "Contents", "MacOS", "Law Notes")
        res = os.path.join(self.app, "Contents", "Resources")
        self.python = os.path.join(res, "python", "bin", "python3.12")
        self.editor = os.path.join(res, "editor")
        self.tmp = tempfile.mkdtemp(prefix="macapp-run-", dir=base.TMP)
        self.home = os.path.join(self.tmp, "home")
        self.notes = os.path.join(self.tmp, "notes")
        self.cwd = os.path.join(self.tmp, "cwd")
        for d in (self.home, self.notes, self.cwd):
            os.makedirs(d)
        with open(os.path.join(self.notes, "Duty.md"), "w") as f:
            f.write("# Duty of care\n\nDonoghue v Stevenson [1932] AC 562\n")
        self.addCleanup(self.cleanup)

    def cleanup(self):
        subprocess.run(["chmod", "-R", "u+w", self.tmp])
        shutil.rmtree(self.tmp, ignore_errors=True)

    def env(self, **extra):
        """env -i, with only what a Finder launch would have."""
        env = {"HOME": self.home, "LAWNOTES_DIR": self.notes, "PATH": "/usr/bin:/bin"}
        env.update(extra)
        return env

    def run_exe(self, *args, stdin=b"", env=None, cwd=None, timeout=120):
        return subprocess.run([self.exe, *args], input=stdin, capture_output=True, env=env or self.env(),
                              cwd=cwd or self.cwd, timeout=timeout)

    def editor_screen(self, script="waitfor 20000 Donoghue\nend\n", env=None, args=("--editor", "Duty")):
        r = self.run_exe("--run", "100", "30", *args, stdin=script.encode(), env=env)
        return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")

    def write_record(self, pid, started=None, terminal="Apple_Terminal"):
        folder = os.path.join(self.home, ".cache", "lawnotes")
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "running.json"), "w") as f:
            json.dump({"pid": pid, "pane": "", "tty": "", "terminal": terminal,
                       "started": time.time() if started is None else started}, f)
        return os.path.join(folder, "running.json")


class BundleLayoutTests(AppCase):
    def test_layout_and_property_list(self):
        with open(os.path.join(self.app, "Contents", "Info.plist"), "rb") as f:
            info = plistlib.load(f)
        import update
        self.assertEqual(info["CFBundleIdentifier"], "li.muratka.lawnotes.mac")
        self.assertNotEqual(info["CFBundleIdentifier"], update.BUNDLE_ID, "the Terminal product's updater would replace it")
        self.assertEqual(info["CFBundleShortVersionString"], lawnotes.VERSION)
        self.assertEqual(info["CFBundleVersion"], lawnotes.VERSION)
        self.assertEqual(info["CFBundleName"], "Law Notes")
        self.assertEqual(info["LSMinimumSystemVersion"], "12.0")
        self.assertEqual(info["LSArchitecturePriority"], ["arm64"])
        self.assertTrue(info["NSHighResolutionCapable"])
        self.assertEqual(info["LSApplicationCategoryType"], "public.app-category.education")
        self.assertEqual(info["CFBundleExecutable"], "Law Notes")
        self.assertEqual(info["SUFeedURL"], "https://raw.githubusercontent.com/muratkali/lawnotes/main/mac/appcast.xml")
        self.assertEqual(info["SUScheduledCheckInterval"], 86400)
        self.assertIs(info["SUEnableAutomaticChecks"], True)
        self.assertIs(info["SUAllowsAutomaticUpdates"], False)
        self.assertTrue(os.path.isdir(os.path.join(self.app, "Contents", "Frameworks", "Sparkle.framework")))
        self.assertTrue(os.access(self.exe, os.X_OK))
        self.assertTrue(os.path.isfile(os.path.join(self.app, "Contents", "Resources", info["CFBundleIconFile"] + ".icns")))
        # a real Mach-O, not a launcher script
        with open(self.exe, "rb") as f:
            self.assertEqual(f.read(4), b"\xcf\xfa\xed\xfe")

    def test_editor_files_are_exactly_what_it_reads(self):
        found = sorted(os.path.relpath(os.path.join(d, n), self.editor)
                       for d, _dirs, files in os.walk(self.editor) for n in files)
        self.assertEqual(found, ["app/spaces_helper.py", "lawnotes.py", "notesdir.py"])
        for name in ("lawnotes.py", "notesdir.py"):
            with open(os.path.join(ROOT, name), "rb") as a, open(os.path.join(self.editor, name), "rb") as b:
                self.assertEqual(a.read(), b.read(), name)
        everything = [n for _d, _ds, files in os.walk(self.app) for n in files]
        for banned in ("update.py", "install.sh", "release.sh", "lawnotes", "test_lawnotes.py"):
            self.assertNotIn(banned, everything)

    def test_python_is_trimmed(self):
        lib = os.path.join(self.app, "Contents", "Resources", "python", "lib")
        for gone in ("python3.12/site-packages", "python3.12/ensurepip", "python3.12/idlelib", "python3.12/tkinter",
                     "python3.12/turtledemo", "python3.12/lib2to3", "python3.12/config-3.12-darwin",
                     "tcl9.0", "tk9.0", "libtcl9.0.dylib", "libtcl9tk9.0.dylib", "itcl4.3.5", "thread3.0.4",
                     "pkgconfig"):
            self.assertFalse(os.path.exists(os.path.join(lib, gone)), gone)
        python = os.path.join(self.app, "Contents", "Resources", "python")
        self.assertEqual(sorted(os.listdir(os.path.join(python, "bin"))), ["python3", "python3.12"])
        for gone in ("include", "share"):
            self.assertFalse(os.path.exists(os.path.join(python, gone)))
        names = {n for _d, ds, files in os.walk(self.app) for n in ds + files}
        for banned in ("__pycache__", "pip", "tkinter", "_tkinter.cpython-312-darwin.so", "test", "tests", "idlelib"):
            self.assertNotIn(banned, names)

    def test_licences_are_shipped(self):
        licences = os.path.join(self.app, "Contents", "Resources", "licences")
        with open(os.path.join(licences, "Python-LICENSE.txt")) as f:
            self.assertIn("PYTHON SOFTWARE FOUNDATION LICENSE", f.read())
        if os.path.isfile(os.path.join(SPARKLE_DIR, "LICENSE")):
            self.assertTrue(os.path.isfile(os.path.join(licences, "Sparkle-LICENSE.txt")))
        self.assertTrue(os.path.exists(os.path.join(licences, "README.txt")))

    def test_every_mach_o_is_arm64_signed_with_the_runtime_flag_and_only_python_has_an_entitlement(self):
        files = mach_o_files(self.app)
        names = {os.path.basename(f) for f in files}
        for expected in ("Law Notes", "python3.12", "libpython3.12.dylib", "spell-helper", "html2pdf",
                         "Sparkle", "Autoupdate", "Updater", "Downloader", "Installer"):
            self.assertIn(expected, names)
        for path in files:
            rel = os.path.relpath(path, self.app)
            self.assertEqual(subprocess.run(["/usr/bin/lipo", "-archs", path], capture_output=True, text=True).stdout.strip(),
                             "arm64", rel)
            info = codesign_info(path)
            self.assertIn("runtime", info.stderr, rel)
            self.assertIn("Signature=adhoc", info.stderr, rel)
            has = "disable-library-validation" in info.stdout
            self.assertEqual(has, os.path.basename(path) in ("python3.12", "Law Notes"),
                             rel + " entitlements: " + info.stdout)
            self.assertNotIn("allow-", info.stdout, rel)
            # nothing may point back into the folder it was built from, or into anyone's home
            deps = subprocess.run(["/usr/bin/otool", "-L", path], capture_output=True, text=True).stdout.splitlines()[1:]
            dep_paths = [line.split()[0] for line in deps]
            for dep in dep_paths:
                self.assertTrue(dep.startswith(("/usr/lib/", "/System/", "@rpath/", "@executable_path/")), rel + ": " + dep)
            if os.path.basename(path) == "Law Notes":
                self.assertIn("@rpath/Sparkle.framework/Versions/B/Sparkle", dep_paths)

    def test_the_bundle_verifies(self):
        r = subprocess.run(["/usr/bin/codesign", "--verify", "--strict", "--deep", "--verbose=2", self.app],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        info = codesign_info(self.app).stderr
        self.assertIn("Identifier=li.muratka.lawnotes.mac", info)
        self.assertIn("runtime", info)

    def test_the_build_refuses_a_folder_inside_the_repository_and_makes_nothing(self):
        inside = os.path.join(ROOT, "mac-build-test-should-not-exist")
        alias = os.path.join(self.tmp, "alias")
        os.symlink(ROOT, alias)
        for out in (inside, os.path.join(alias, "deeper", "still"), os.path.join(ROOT, "tests")):
            r = subprocess.run([BUILD_SCRIPT, out, "--python-from", UV_PYTHON, "--sparkle-from", SPARKLE_DIR],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 1, out)
            self.assertIn("inside the repository", r.stderr)
        self.assertFalse(os.path.exists(inside))
        self.assertFalse(os.path.exists(os.path.join(ROOT, "deeper")))

    def test_the_build_refuses_a_missing_python(self):
        r = subprocess.run([BUILD_SCRIPT, os.path.join(self.tmp, "o"), "--python-from", self.tmp,
                            "--sparkle-from", SPARKLE_DIR], capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn("no CPython 3.12", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "o", "Law Notes.app")))

    def test_the_build_refuses_a_missing_sparkle(self):
        r = subprocess.run([BUILD_SCRIPT, os.path.join(self.tmp, "o"), "--python-from", UV_PYTHON,
                            "--sparkle-from", self.tmp], capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn("no Sparkle.framework", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "o", "Law Notes.app")))

    def test_building_over_an_older_build_replaces_it_and_leaves_only_the_app(self):
        out = os.path.join(self.tmp, "again")
        os.makedirs(os.path.join(out, "Law Notes.app", "Contents"))
        with open(os.path.join(out, "Law Notes.app", "Contents", "stale"), "w") as f:
            f.write("an older build")
        r = subprocess.run([BUILD_SCRIPT, out, "--python-from", UV_PYTHON, "--sparkle-from", SPARKLE_DIR],
                           capture_output=True, text=True,
                           env={"PATH": "/usr/bin:/bin", "HOME": self.home, "TMPDIR": base.TMP})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(os.listdir(out), ["Law Notes.app"])
        self.assertFalse(os.path.exists(os.path.join(out, "Law Notes.app", "Contents", "stale")))
        self.assertEqual(subprocess.run(["/usr/bin/codesign", "--verify", "--strict", "--deep",
                                         os.path.join(out, "Law Notes.app")]).returncode, 0)

    def test_update_config_reports_sparkle_state_and_honours_public_key_and_env(self):
        has_repo_key = os.path.isfile(os.path.join(ROOT, "mac", "sparkle_ed25519.pub"))
        r = self.run_exe("--update-config")
        self.assertEqual(r.returncode, 0, r.stderr)
        cfg = json.loads(r.stdout)
        self.assertEqual(cfg, {
            "sparkleLinked": True,
            "bundled": True,
            "feedURL": "https://raw.githubusercontent.com/muratkali/lawnotes/main/mac/appcast.xml",
            "hasPublicKey": has_repo_key,
            "environmentOff": False,
            "canStart": has_repo_key,
        })
        off = self.run_exe("--update-config", env=self.env(LAWNOTES_NO_UPDATE="1"))
        self.assertEqual(off.returncode, 0, off.stderr)
        self.assertEqual(json.loads(off.stdout)["environmentOff"], True)
        self.assertEqual(json.loads(off.stdout)["canStart"], False)

        key = base64.b64encode(b"\x11" * 32).decode("ascii")
        keyed_out = os.path.join(self.tmp, "keyed")
        build = subprocess.run(
            [BUILD_SCRIPT, keyed_out, "--python-from", UV_PYTHON, "--sparkle-from", SPARKLE_DIR],
            capture_output=True, text=True, timeout=900,
            env={"PATH": "/usr/bin:/bin", "HOME": self.home, "TMPDIR": base.TMP, "SPARKLE_PUBLIC_KEY": key},
        )
        self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
        keyed_app = os.path.join(keyed_out, "Law Notes.app")
        with open(os.path.join(keyed_app, "Contents", "Info.plist"), "rb") as f:
            self.assertEqual(plistlib.load(f)["SUPublicEDKey"], key)
        keyed_exe = os.path.join(keyed_app, "Contents", "MacOS", "Law Notes")
        res = subprocess.run([keyed_exe, "--update-config"], capture_output=True, text=True, env=self.env())
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(res.stdout), {
            "sparkleLinked": True,
            "bundled": True,
            "feedURL": "https://raw.githubusercontent.com/muratkali/lawnotes/main/mac/appcast.xml",
            "hasPublicKey": True,
            "environmentOff": False,
            "canStart": True,
        })
        res_off = subprocess.run([keyed_exe, "--update-config"], capture_output=True, text=True,
                                 env=self.env(LAWNOTES_NO_UPDATE="1"))
        self.assertEqual(res_off.returncode, 0, res_off.stderr)
        self.assertFalse(json.loads(res_off.stdout)["canStart"])

    def test_the_source_python_was_not_modified(self):
        # build.sh only reads it: its library still names its own path, and nothing in it was re-signed
        out = subprocess.run(["/usr/bin/otool", "-D", os.path.join(UV_PYTHON, "lib", "libpython3.12.dylib")],
                             capture_output=True, text=True).stdout
        self.assertIn(UV_PYTHON, out)
        info = subprocess.run(["/usr/bin/codesign", "-dv", os.path.join(UV_PYTHON, "bin", "python3.12")],
                              capture_output=True, text=True).stderr
        self.assertIn("linker-signed", info)
        self.assertNotIn("runtime", info)


class BundleRunTests(AppCase):
    """The bundled executable and Python run on their own: no --repo, no --python, nothing from the outside."""

    def test_bundled_python_runs_the_editor_self_test_and_version(self):
        r = subprocess.run([self.python, "-B", "-I", os.path.join(self.editor, "lawnotes.py"), "--self-test"],
                           capture_output=True, text=True, env=self.env(), cwd=self.cwd)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("self-test: passed", r.stdout)
        r = subprocess.run([self.python, "-B", "-I", os.path.join(self.editor, "lawnotes.py"), "--version"],
                           capture_output=True, text=True, env=self.env(), cwd=self.cwd)
        self.assertEqual(r.stdout.strip(), "Law Notes CLI %s (beta)" % lawnotes.VERSION)

    def test_bundled_python_imports_everything_the_editor_imports(self):
        import ast
        wanted = set()
        for name in ("lawnotes.py", "notesdir.py", os.path.join("app", "spaces_helper.py")):
            with open(os.path.join(ROOT, name), encoding="utf-8") as f:
                for node in ast.walk(ast.parse(f.read())):
                    if isinstance(node, ast.Import):
                        wanted.update(a.name.split(".")[0] for a in node.names)
                    elif isinstance(node, ast.ImportFrom) and node.level == 0:
                        wanted.add(node.module.split(".")[0])
        wanted -= {"AppKit", "lawnotes", "notesdir"}   # AppKit is inside a Swift string; the others are the editor
        self.assertIn("curses", wanted)
        self.assertGreater(len(wanted), 20)
        code = "import sys, importlib\nfor m in sys.argv[1:]: importlib.import_module(m)\nprint('imported', len(sys.argv) - 1)"
        r = subprocess.run([self.python, "-B", "-I", "-c", code, *sorted(wanted)], capture_output=True, text=True,
                           env=self.env(), cwd=self.cwd)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_headless_commands_run_from_the_bundle_without_repo_or_python(self):
        r = self.run_exe("--spaces", "list")
        self.assertEqual(r.returncode, 0, r.stderr)
        listed = json.loads(r.stdout)
        self.assertEqual([s["name"] for s in listed], ["notes"])
        self.assertEqual(os.path.realpath(listed[0]["folder"]), os.path.realpath(self.notes))
        r = self.run_exe("--spaces", "tree", "notes")
        self.assertEqual([c["rel"] for c in json.loads(r.stdout)["children"]], ["Duty.md"])
        self.assertIn(b"Law Notes", self.run_exe("--spaces", "version").stdout)
        r = self.run_exe("--render", "20", "3", stdin=b"\x1b[1;1Hhello\x1b[2;3Hcaf\xc3\xa9")
        self.assertEqual(r.stdout.decode().split("\n")[:3], ["hello", "  caf\u00e9", ""])
        r = self.run_exe("--keys", stdin=b"opt+x\ncmd+s\n")
        self.assertEqual(r.stdout.decode().split("\n")[:2], ["opt+x -> \\x1bx", "cmd+s -> \\x13"])

    def test_the_editor_runs_in_a_pty_from_the_bundle_and_shows_the_note(self):
        if not have_pty():
            self.skipTest("no pseudo-terminal")
        code, screen, err = self.editor_screen()
        self.assertEqual(code, 0, err)
        self.assertIn("Donoghue v Stevenson [1932] AC 562", screen)
        self.assertIn("running", screen.splitlines()[-1])
        self.assertNotIn("lawnotes --update", screen)

    def test_a_hostile_environment_changes_nothing(self):
        if not have_pty():
            self.skipTest("no pseudo-terminal")
        marker = os.path.join(self.tmp, "marker")
        junk = os.path.join(self.tmp, "junk")
        os.makedirs(junk)
        plant = 'open(%r, "a").write("imported\\n")\nraise SystemExit("planted json.py ran")\n' % marker
        for folder in (junk, self.cwd, self.notes):
            with open(os.path.join(folder, "json.py"), "w") as f:
                f.write(plant)
        with open(os.path.join(junk, "startup.py"), "w") as f:
            f.write(plant)
        hostile = self.env(PYTHONPATH=junk, PYTHONHOME=os.path.join(junk, "nowhere"),
                           PYTHONSTARTUP=os.path.join(junk, "startup.py"), PYTHONUSERBASE=junk, PYTHONSAFEPATH="",
                           PYTHONDONTWRITEBYTECODE="", PYTHONUTF8="0", PYTHONIOENCODING="ascii")
        plain = self.env()
        for args in (("--spaces", "list"), ("--spaces", "tree", "notes"), ("--spaces", "version")):
            a = self.run_exe(*args, env=plain)
            b = self.run_exe(*args, env=hostile)
            self.assertEqual(b.returncode, a.returncode, args)
            if args[1] == "version":
                self.assertEqual(b.stdout, a.stdout, args)
            else:
                self.assertEqual(json.loads(b.stdout), json.loads(a.stdout), args)
        a = self.editor_screen(env=plain)
        b = self.editor_screen(env=hostile)
        self.assertEqual(a[0], 0)
        self.assertEqual(a[1].splitlines()[:6], b[1].splitlines()[:6], "the editor looked different")
        r = subprocess.run([self.python, "-B", "-I", os.path.join(self.editor, "lawnotes.py"), "--version"],
                           capture_output=True, text=True, env=hostile, cwd=self.cwd)
        self.assertEqual(r.stdout.strip(), "Law Notes CLI %s (beta)" % lawnotes.VERSION)
        self.assertFalse(os.path.exists(marker), "a planted module was imported")

    def test_the_bundle_is_never_written_to_even_when_it_is_read_only(self):
        if not have_pty():
            self.skipTest("no pseudo-terminal")

        def everything():
            self.run_exe("--spaces", "list")
            self.run_exe("--spaces", "tree", "notes")
            self.run_exe("--render", "10", "2", stdin=b"x")
            self.assertIn("Donoghue", self.editor_screen()[1])
            subprocess.run([self.python, "-B", "-I", os.path.join(self.editor, "lawnotes.py"), "--self-test"],
                           capture_output=True, env=self.env(), cwd=self.cwd)

        before = tree_hash(self.app)
        everything()
        self.assertEqual(tree_hash(self.app), before, "a run changed the bundle")
        subprocess.run(["chmod", "-R", "a-w", self.app], check=True)
        try:
            everything()
            after = [i for i in tree_hash(self.app) if i[0] == "file"]
            self.assertEqual([(i[1], i[3]) for i in after], [(i[1], i[3]) for i in before if i[0] == "file"],
                             "a run changed the bundle while it was read-only")
            self.assertEqual([i[:2] for i in tree_hash(self.app) if i[0] == "dir"], [i[:2] for i in before if i[0] == "dir"])
        finally:
            subprocess.run(["chmod", "-R", "u+w", self.app], check=True)
        # putting the write bits back restores the state that was signed
        self.assertEqual(subprocess.run(["/usr/bin/codesign", "--verify", "--strict", "--deep", self.app]).returncode, 0)


class NoDeveloperToolsTests(AppCase):
    """On a Mac without developer tools /usr/bin/swiftc and /usr/bin/git open an install dialog when run."""

    def fakes(self):
        fakebin = os.path.join(self.tmp, "fakebin")
        os.makedirs(fakebin)
        self.calls = os.path.join(self.tmp, "calls")
        for name in ("swiftc", "git", "xcrun", "xcode-select"):
            script(os.path.join(fakebin, name), 'echo "%s $@" >> "%s"\nexit 1\n' % (name, self.calls))
        return fakebin

    def called(self):
        try:
            with open(self.calls) as f:
                return f.read()
        except OSError:
            return ""

    def test_devtools_decision_never_returns_the_stand_in_and_can_be_forced_off(self):
        out = json.loads(self.run_exe("--devtools").stdout)
        if out["git"] is not None:
            self.assertNotEqual(out["git"], "/usr/bin/git")
            self.assertTrue(os.access(out["git"], os.X_OK))
            self.assertIsNone(out["notice"])
        off = json.loads(self.run_exe("--devtools", env=self.env(LAWNOTES_APP_DEVTOOLS="none")).stdout)
        self.assertIsNone(off["git"])
        self.assertIn("version history is off", off["notice"])
        self.assertIn("xcode-select --install", off["notice"])
        self.assertNotIn("lawnotes --update", off["notice"])

    def test_the_editor_never_calls_swiftc_or_git_and_history_is_off(self):
        if not have_pty():
            self.skipTest("no pseudo-terminal")
        fakebin = self.fakes()
        env = self.env(PATH=fakebin + ":/usr/bin:/bin", LAWNOTES_APP_DEVTOOLS="none")
        self.assertNotIn("LAWNOTES_SPELL", env)     # spelling is on
        script = "waitfor 20000 Donoghue\nsend teh wrold \\x12\nwaitfor 8000 Version history needs git\nend\n"
        code, screen, err = self.editor_screen(script, env=env)
        self.assertEqual(code, 0, err)
        self.assertIn("Donoghue v Stevenson", screen)
        self.assertIn("Version history needs git", screen)
        self.assertEqual(self.called(), "", "a developer tool was run: " + self.called())
        # quitting snapshots the history: that must not run git either
        self.assertFalse(os.path.exists(os.path.join(self.home, "Library", "Application Support", "lawnotes", "history.git")))

    def test_with_real_tools_the_editor_gets_their_git_not_the_one_on_path(self):
        if not have_pty():
            self.skipTest("no pseudo-terminal")
        if json.loads(self.run_exe("--devtools").stdout)["git"] is None:
            self.skipTest("this Mac has no developer tools")
        fakebin = self.fakes()
        env = self.env(PATH=fakebin + ":/usr/bin:/bin")
        script = "waitfor 20000 Donoghue\nsend x\nkey ctrl+r\nwait 3000\nend\n"
        code, screen, err = self.editor_screen(script, env=env)
        self.assertEqual(code, 0, err)
        self.assertNotIn("Version history needs git", screen)
        self.assertTrue(os.path.exists(os.path.join(self.home, "Library", "Application Support", "lawnotes",
                                                    "history.git", "HEAD")), "the real git was not used")
        self.assertNotIn("git ", self.called().replace("xcode-select", ""), "the git on PATH was run")
        self.assertNotIn("swiftc", self.called())

    def test_the_prebuilt_spelling_helper_works_and_html2pdf_is_there(self):
        helper = os.path.join(self.app, "Contents", "Helpers", "spell-helper")
        r = subprocess.run([helper, "en_GB"], input=b'{"id":1,"op":"check","text":"This is a wrold"}\n',
                           capture_output=True, env=self.env(), timeout=60)
        reply = json.loads(r.stdout.decode().splitlines()[0])
        self.assertEqual(reply["id"], 1)
        self.assertEqual(reply["bad"], [[10, 5]], r.stderr)
        self.assertTrue(os.access(os.path.join(self.app, "Contents", "Helpers", "html2pdf"), os.X_OK))

    def test_the_editor_ignores_the_terminal_products_update_message(self):
        if not have_pty():
            self.skipTest("no pseudo-terminal")
        folder = os.path.join(self.home, ".cache", "lawnotes")
        os.makedirs(folder)
        message = os.path.join(folder, "update-message")
        with open(message, "w") as f:
            f.write("Law Notes 9.9 is ready: run  lawnotes --update")
        code, screen, err = self.editor_screen("waitfor 20000 Donoghue\nwait 1500\nend\n")
        self.assertEqual(code, 0, err)
        self.assertNotIn("9.9", screen)
        self.assertNotIn("lawnotes --update", screen)
        self.assertTrue(os.path.exists(message), "the Terminal product's message was removed")


class TwoProductsTests(AppCase):
    """The Terminal editor and the app share ~/.cache/lawnotes/running.json; the app never starts a second
    editor on notes that one already has open."""

    def sleeper(self, *argv):
        proc = subprocess.Popen(list(argv), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        return proc

    def python_sleeper(self):
        return self.sleeper(sys.executable, "-c", "import time; time.sleep(120)", "lawnotes.py")

    def running(self):
        r = self.run_exe("--spaces", "running")
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_nothing_open(self):
        self.assertEqual(self.running(), {"running": False, "refusal": None})

    def test_a_live_editor_in_terminal_is_detected_and_the_message_is_plain(self):
        proc = self.python_sleeper()
        time.sleep(1.2)                     # the record is written after the process started
        self.write_record(proc.pid)
        out = self.running()
        self.assertTrue(out["running"])
        self.assertIn("already open in Terminal", out["refusal"])
        self.assertIn("Quit the other copy first", out["refusal"])
        self.assertNotIn("lawnotes --update", out["refusal"])

    def test_another_app_window_is_named_as_such(self):
        proc = self.python_sleeper()
        time.sleep(1.2)
        self.write_record(proc.pid, terminal="LawNotesWindow")
        self.assertIn("in another Law Notes window", self.running()["refusal"])

    def test_stale_records_do_not_count(self):
        dead = self.sleeper("/bin/sleep", "0")
        dead.wait()
        path = self.write_record(dead.pid)
        self.assertFalse(self.running()["running"], "a dead pid")
        live_other = self.sleeper("/bin/sleep", "120")
        self.write_record(live_other.pid)
        self.assertFalse(self.running()["running"], "a live process that is not the editor")
        python = self.python_sleeper()
        time.sleep(1.2)
        self.write_record(python.pid, started=time.time() - 3600)
        self.assertFalse(self.running()["running"], "a pid the system gave to something newer than the record")
        for junk in ("", "{", "[]", '{"pid": "x"}', '{"pid": 1}', '{"pid": 1, "started": "soon"}'):
            with open(path, "w") as f:
                f.write(junk)
            self.assertFalse(self.running()["running"], junk)

    def test_a_second_editor_is_not_started_and_the_record_is_not_overwritten(self):
        if not have_pty():
            self.skipTest("no pseudo-terminal")
        proc = self.python_sleeper()
        time.sleep(1.2)
        path = self.write_record(proc.pid)
        with open(path) as f:
            before = f.read()
        for args in (("--spaces-run", "100", "30"), ("--run", "100", "30", "--editor", "Duty")):
            r = self.run_exe(*args, stdin=b"wait 1500\n")
            self.assertEqual(r.returncode, 3, args)
            self.assertTrue(r.stdout.decode().startswith("refused: Law Notes is already open"), r.stdout)
        with open(path) as f:
            self.assertEqual(f.read(), before)
        self.assertFalse(os.path.exists(os.path.join(self.home, ".cache", "lawnotes", "lawnotes.log")),
                         "an editor started")

    def test_the_app_leaves_a_record_a_terminal_editor_can_use_and_clears_it_on_exit(self):
        if not have_pty():
            self.skipTest("no pseudo-terminal")
        folder = os.path.join(self.home, ".cache", "lawnotes")
        code, screen, err = self.editor_screen("waitfor 20000 Donoghue\nhup\n")
        self.assertEqual(code, 0, err)
        with open(os.path.join(folder, "lawnotes.log")) as f:
            log = f.read()
        self.assertIn("started Law Notes %s in LawNotesWindow" % lawnotes.VERSION, log)
        self.assertFalse(os.path.exists(os.path.join(folder, "running.json")), "the record outlived the editor")


if __name__ == "__main__":
    unittest.main()
