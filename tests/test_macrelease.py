"""Tests for packaging the Mac app (mac/package.sh) and for its "a newer version exists" notice.

Nothing here signs with a real identity, notarises, touches the network or opens a window. package.sh runs for
real only with SIGN_ID=- (ad hoc) in a temporary folder; for a made-up real identity it is only dry-run or refused,
in a throwaway copy of the repository. Recording fakes of xcrun and gh sit first on PATH to prove they are never called.
Every call to the app's executable carries a headless flag. Disk images are mounted -nobrowse at a temporary
mountpoint and detached in a finally block.

The one real package run builds the app (about as long as tests/test_macapp.py's build, 1 to 2 minutes).
Run: python3 -m unittest discover -s tests -v
"""
import base64
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_lawnotes as base  # noqa: E402  (first: it points every Law Notes folder at a temporary one)
import test_macapp as mac  # noqa: E402

lawnotes = base.lawnotes
ROOT = base.ROOT
PACKAGE = os.path.join(ROOT, "mac", "package.sh")
APPCAST_SCRIPT = os.path.join(ROOT, "mac", "appcast.py")
FAKE_IDENTITY = "Developer ID Application: Test Only (XTE5VXDJFC)"
PACKAGED = {}   # out: the folder package.sh wrote, calls: what the fake xcrun/gh recorded, seconds


def load_appcast():
    spec = importlib.util.spec_from_file_location("mac_appcast", APPCAST_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def can_package():
    why = mac.can_build()
    if why:
        return why
    for tool in ("/usr/bin/hdiutil", "/usr/bin/ditto", "/usr/bin/sandbox-exec"):
        if not os.access(tool, os.X_OK):
            return tool + " is missing"
    return None


def clean_env(path, **extra):
    env = {"PATH": path, "HOME": os.environ["HOME"], "TMPDIR": base.TMP}
    env.update(extra)
    return env


def recording_fakes(folder):
    """xcrun and gh that write down that they were called and fail."""
    os.makedirs(folder, exist_ok=True)
    log = os.path.join(folder, "calls")
    for name in ("xcrun", "gh", "notarytool", "stapler", "security"):
        mac.script(os.path.join(folder, name), 'echo "%s $@" >> "%s"\nexit 1\n' % (name, log))
    return log


def read(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return ""


def package_once():
    """Run mac/package.sh with SIGN_ID=- once, with the recording fakes first on PATH."""
    if not PACKAGED:
        why = can_package()
        if why:
            raise unittest.SkipTest(why)
        tmp = tempfile.mkdtemp(prefix="macrelease-pkg-", dir=base.TMP)
        fakes = os.path.join(tmp, "fakes")
        log = recording_fakes(fakes)
        out = os.path.join(tmp, "out")
        import time
        started = time.time()
        r = subprocess.run([PACKAGE, out, "--python-from", mac.UV_PYTHON, "--sparkle-from", mac.SPARKLE_DIR],
                           capture_output=True, text=True, timeout=900,
                           env=clean_env(fakes + ":/usr/bin:/bin", SIGN_ID="-"))
        PACKAGED.update(tmp=tmp, out=out, log=log, seconds=time.time() - started, result=r)
        if r.returncode != 0:
            raise AssertionError("mac/package.sh failed:\n" + r.stdout + r.stderr)
    return PACKAGED


def tearDownModule():
    if PACKAGED:
        subprocess.run(["chmod", "-R", "u+w", PACKAGED["tmp"]])
        shutil.rmtree(PACKAGED["tmp"], ignore_errors=True)


def attach(dmg, mountpoint):
    r = subprocess.run(["/usr/bin/hdiutil", "attach", "-nobrowse", "-readonly", "-mountpoint", mountpoint, dmg],
                       capture_output=True, text=True)
    if r.returncode != 0:
        subprocess.run(["/usr/bin/hdiutil", "detach", "-force", mountpoint], capture_output=True)
    return r


def detach(mountpoint):
    r = subprocess.run(["/usr/bin/hdiutil", "detach", mountpoint], capture_output=True, text=True)
    if r.returncode != 0:
        subprocess.run(["/usr/bin/hdiutil", "detach", "-force", mountpoint], capture_output=True)


# --- Sparkle appcast & update config -------------------------------------------------------------------------

VALID_PUB_KEY = base64.b64encode(b"\x11" * 32).decode("ascii")
VALID_SIG = base64.b64encode(b"\x22" * 64).decode("ascii")


def make_appcast_xml(version=None, *, url=None, sig=None, min_os="12.0", length=123456):
    if version is None:
        items = ""
    else:
        url = url or f"https://github.com/muratkali/lawnotes/releases/download/mac-v{version}/Law-Notes-{version}.dmg"
        sig = sig or VALID_SIG
        items = f"""    <item>
      <title>Version {version}</title>
      <pubDate>Sat, 05 Dec 2026 12:00:00 +0000</pubDate>
      <sparkle:version>{version}</sparkle:version>
      <sparkle:shortVersionString>{version}</sparkle:shortVersionString>
      <sparkle:minimumSystemVersion>{min_os}</sparkle:minimumSystemVersion>
      <enclosure url="{url}" length="{length}" type="application/octet-stream" sparkle:edSignature="{sig}" />
    </item>
"""
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<rss version="2.0" xmlns:sparkle="http://www.andymatuschak.org/xml-namespaces/sparkle" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
        "  <channel>\n"
        "    <title>Law Notes for Mac</title>\n"
        "    <link>https://tryversal.com/lawnotes</link>\n"
        "    <description>Updates for Law Notes on macOS.</description>\n"
        "    <language>en</language>\n"
        f"{items}"
        "  </channel>\n"
        "</rss>\n"
    )


class AppcastTests(unittest.TestCase):
    def setUp(self):
        self.appcast = load_appcast()
        self.tmp = tempfile.mkdtemp(prefix="macrelease-appcast-", dir=base.TMP)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_repo_appcast_is_valid_and_has_no_version_newer_than_current(self):
        repo_feed = os.path.join(ROOT, "mac", "appcast.xml")
        versions = self.appcast.validate_appcast(repo_feed)
        current = self.appcast.parse_semver(lawnotes.VERSION)
        for ver in versions:
            self.assertLessEqual(ver, current)
        if not versions or versions[-1] < current:
            self.assertEqual(self.appcast.check_next_version(repo_feed, lawnotes.VERSION), current)

    def test_valid_ed_public_key_and_signature_validation(self):
        self.assertTrue(self.appcast.valid_ed_public_key(VALID_PUB_KEY))
        self.assertTrue(self.appcast.valid_ed_public_key("  " + VALID_PUB_KEY + "\n"))
        for bad_key in ("", "not-base64!", base64.b64encode(b"short").decode(), VALID_SIG):
            self.assertFalse(self.appcast.valid_ed_public_key(bad_key), bad_key)
        self.assertTrue(self.appcast.valid_ed_signature(VALID_SIG))
        for bad_sig in ("", "not-base64!", VALID_PUB_KEY):
            self.assertFalse(self.appcast.valid_ed_signature(bad_sig), bad_sig)

    def test_add_item_with_dmg_and_notes_and_prepend_ordering(self):
        feed = os.path.join(self.tmp, "appcast.xml")
        with open(feed, "w", encoding="utf-8") as f:
            f.write(make_appcast_xml())
        dmg = os.path.join(self.tmp, "Law-Notes-1.7.0.dmg")
        with open(dmg, "wb") as f:
            f.write(b"dmgbytes" * 100)
        changelog = os.path.join(self.tmp, "CHANGELOG.md")
        with open(changelog, "w", encoding="utf-8") as f:
            f.write("# Changelog\n\n## 1.7.0 - 2026-12-01\n\n- Auto-update via <Sparkle>\n- Faster tabs\n")
        self.appcast.add_item(feed, version="1.7.0", ed_signature=VALID_SIG, dmg_path=dmg, notes_file=changelog)
        dmg2 = os.path.join(self.tmp, "Law-Notes-1.8.0.dmg")
        with open(dmg2, "wb") as f:
            f.write(b"dmg2" * 50)
        self.appcast.add_item(feed, version="1.8.0", ed_signature=VALID_SIG, dmg_path=dmg2)
        self.assertEqual(self.appcast.validate_appcast(feed), [(1, 7, 0), (1, 8, 0)])
        tree = ET.parse(feed)
        items = tree.getroot().find("channel").findall("item")
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].find("title").text, "Version 1.8.0")
        self.assertIn("<ul><li>Auto-update via &lt;Sparkle&gt;</li><li>Faster tabs</li></ul>",
                      items[1].find("description").text)

    def test_appcast_rejects_invalid_xml_urls_versions_and_signatures(self):
        feed = os.path.join(self.tmp, "bad.xml")
        for bad_xml in ("not xml", "<rss version='1.0'><channel/></rss>", "<rss version='2.0'></rss>"):
            with open(feed, "w", encoding="utf-8") as f:
                f.write(bad_xml)
            with self.assertRaises(ValueError):
                self.appcast.validate_appcast(feed)

        for kw in (
            {"version": "1.7", },
            {"version": "1.8.0", "url": "http://example.com/Law-Notes-1.8.0.dmg"},
            {"version": "1.8.0", "sig": "invalid-sig"},
            {"version": "1.8.0", "min_os": "sequoia"},
            {"version": "1.8.0", "length": 0},
        ):
            with open(feed, "w", encoding="utf-8") as f:
                f.write(make_appcast_xml(**kw))
            with self.assertRaises(ValueError, msg=str(kw)):
                self.appcast.validate_appcast(feed)

        with open(feed, "w", encoding="utf-8") as f:
            f.write(make_appcast_xml("1.8.0"))
        for older in ("1.8.0", "1.7.9", "1.7"):
            with self.assertRaises(ValueError):
                self.appcast.check_next_version(feed, older)
        with self.assertRaises(ValueError):
            self.appcast.add_item(feed, version="1.8.0", ed_signature=VALID_SIG, length=1234)
        with self.assertRaises(ValueError):
            self.appcast.add_item(feed, version="1.9.0", ed_signature="bad", length=1234)
        with self.assertRaises(ValueError):
            self.appcast.add_item(feed, version="1.9.0", ed_signature=VALID_SIG, length=1234,
                                  url="http://example.com/Law-Notes-1.9.0.dmg")


class UpdateConfigTests(unittest.TestCase):
    """The packaged executable's headless commands work cleanly without UI or network."""

    @classmethod
    def setUpClass(cls):
        cls.app = os.path.join(package_once()["out"], "Law Notes.app")
        cls.exe = os.path.join(cls.app, "Contents", "MacOS", "Law Notes")

    def env(self, **extra):
        env = {"PATH": "/usr/bin:/bin", "HOME": os.environ["HOME"]}
        env.update(extra)
        return env

    def test_update_config_reports_expected_fields(self):
        has_repo_key = os.path.isfile(os.path.join(ROOT, "mac", "sparkle_ed25519.pub"))
        r = subprocess.run([self.exe, "--update-config"], capture_output=True, text=True, env=self.env(), timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), {
            "sparkleLinked": True,
            "bundled": True,
            "feedURL": "https://raw.githubusercontent.com/muratkali/lawnotes/main/mac/appcast.xml",
            "hasPublicKey": has_repo_key,
            "environmentOff": False,
            "canStart": has_repo_key,
        })
        off = subprocess.run([self.exe, "--update-config"], capture_output=True, text=True,
                             env=self.env(LAWNOTES_NO_UPDATE="1"), timeout=60)
        self.assertEqual(off.returncode, 0, off.stderr)
        off_json = json.loads(off.stdout)
        self.assertTrue(off_json["environmentOff"])
        self.assertFalse(off_json["canStart"])

    def test_headless_commands_work_with_the_network_unavailable(self):
        """Under a sandbox profile that denies all network, the headless commands still answer, and the sandbox
        really does refuse a connection (to a listener on this machine's loopback; nothing leaves it)."""
        deny = "(version 1)(allow default)(deny network*)"
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        self.addCleanup(listener.close)
        port = listener.getsockname()[1]
        probe = "import socket,sys\ntry:\n socket.create_connection(('127.0.0.1', %d), 3)\nexcept OSError:\n sys.exit(7)" % port
        open_ = subprocess.run([sys.executable, "-B", "-c", probe], capture_output=True)
        self.assertEqual(open_.returncode, 0, "the probe should connect without the sandbox")
        blocked = subprocess.run(["/usr/bin/sandbox-exec", "-p", deny, sys.executable, "-B", "-c", probe], capture_output=True)
        if blocked.returncode != 7:
            self.skipTest("sandbox-exec does not deny the network here (%r)" % blocked.stderr)
        def sandboxed(*args, stdin=b""):
            return subprocess.run(["/usr/bin/sandbox-exec", "-p", deny, self.exe, *args], input=stdin, capture_output=True,
                                  env=self.env(), timeout=60)
        r = sandboxed("--update-config")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIs(json.loads(r.stdout)["sparkleLinked"], True)
        self.assertEqual(sandboxed("--keys", stdin=b"cmd+s\n").stdout.decode().strip(), "cmd+s -> \\x13")
        r = sandboxed("--render", "10", "2", stdin=b"hello")
        self.assertEqual(r.stdout.decode().split("\n")[0], "hello")
        r = sandboxed("--tabs", stdin=b"show\n")
        self.assertEqual(r.returncode, 0, r.stderr)


class WindowSourceTests(unittest.TestCase):
    def test_the_window_sources_compile_without_warnings_with_and_without_a_target(self):
        if not os.access(mac.SWIFTC, os.X_OK):
            self.skipTest("no swiftc")
        sources = sorted(os.path.join(ROOT, "app", "window", n) for n in os.listdir(os.path.join(ROOT, "app", "window"))
                         if n.endswith(".swift"))
        cache = tempfile.mkdtemp(prefix="macrelease-cache-", dir=base.TMP)
        self.addCleanup(shutil.rmtree, cache, True)
        configs = [[], ["-target", "arm64-apple-macos12.0"]]
        if os.path.isdir(os.path.join(mac.SPARKLE_DIR, "Sparkle.framework")):
            configs.append(["-target", "arm64-apple-macos12.0", "-F", mac.SPARKLE_DIR])
        for flags in configs:
            with self.subTest(flags=flags):
                r = subprocess.run([mac.SWIFTC, "-typecheck", "-swift-version", "6", *flags, "-module-name", "LawNotes",
                                    "-module-cache-path", cache, *sources], capture_output=True, text=True, timeout=600,
                                   env=clean_env("/usr/bin:/bin"))
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertNotIn("warning:", r.stderr)

    def test_the_update_code_does_nothing_without_a_bundle_and_never_runs_in_headless_commands(self):
        with open(os.path.join(ROOT, "app", "window", "main.swift")) as f:
            main = f.read()
        self.assertNotIn("UpdateController", main)
        with open(os.path.join(ROOT, "app", "window", "updates.swift")) as f:
            updates = f.read()
        self.assertIn("config.bundled", updates)
        self.assertIn("config.hasPublicKey", updates)
        self.assertIn("config.sparkleLinked", updates)
        for source in os.listdir(os.path.join(ROOT, "app", "window")):
            if source.endswith(".swift") and source != "updates.swift":
                with open(os.path.join(ROOT, "app", "window", source)) as f:
                    text = f.read()
                    self.assertNotIn("import Sparkle", text)
                    self.assertNotIn("NSWorkspace.shared.open(UpdateSite", text)


class TagTests(unittest.TestCase):
    """A Mac release must be invisible to installed command-line copies."""

    def test_a_mac_tag_is_not_a_release_to_the_cli_updater(self):
        import update
        for tag in ("mac-v1.8.0", "mac-v10.0.0", "mac-v1.8.0-rc1", "xmac-v1.8.0", "MAC-v1.8.0"):
            self.assertIsNone(update.tag_key(tag), tag)
        self.assertEqual(update.tag_key("v1.8.0"), (1, 8, 0))

    def test_releases_ignores_mac_tags_even_if_they_were_listed(self):
        import update
        listed = mock.Mock(stdout="v1.6.0\nmac-v1.8.0\nv1.7.0\nmac-v9.9.9\nv1.10.0\n")
        with mock.patch.object(update, "git", return_value=listed):
            self.assertEqual(update.releases(), ["v1.6.0", "v1.7.0", "v1.10.0"])

    def test_the_cli_only_lists_v_tags_to_begin_with(self):
        with open(os.path.join(ROOT, "update.py")) as f:
            self.assertIn('"tag", "-l", "v*"', f.read())


# --- package.sh ----------------------------------------------------------------------------------------------

class PackageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pkg = package_once()
        cls.out = cls.pkg["out"]
        cls.version = lawnotes.VERSION
        cls.dmg = os.path.join(cls.out, "Law-Notes-%s.dmg" % cls.version)

    def test_it_makes_the_image_and_says_what_it_is(self):
        self.assertTrue(os.path.isfile(self.dmg), os.listdir(self.out))
        text = self.pkg["result"].stdout
        self.assertRegex(text, r"sha256 [0-9a-f]{64}")
        self.assertIn("not notarised", text)
        self.assertNotIn("gh release", text, "an ad hoc package prints no release commands")
        print("\nmacrelease: package built in %.0f s, image %.1f MB" % (self.pkg["seconds"], os.path.getsize(self.dmg) / 1e6),
              file=sys.stderr)

    def test_only_the_image_and_the_app_are_left_and_nothing_else_is_made(self):
        self.assertEqual(sorted(os.listdir(self.out)), sorted(["Law Notes.app", os.path.basename(self.dmg)]))

    def test_the_image_mounts_read_only_and_holds_the_app_and_the_applications_link(self):
        mount = tempfile.mkdtemp(prefix="macrelease-mnt-", dir=base.TMP)
        try:
            r = attach(self.dmg, mount)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(sorted(os.listdir(mount)), ["Applications", "Law Notes.app"])
            link = os.path.join(mount, "Applications")
            self.assertTrue(os.path.islink(link))
            self.assertEqual(os.readlink(link), "/Applications")
            self.assertEqual(subprocess.run(["/usr/sbin/diskutil", "info", "-plist", mount], capture_output=True).returncode, 0)
            with self.assertRaises(OSError):
                open(os.path.join(mount, "x"), "w")
            app = os.path.join(mount, "Law Notes.app")
            v = subprocess.run(["/usr/bin/codesign", "--verify", "--strict", "--deep", app], capture_output=True, text=True)
            self.assertEqual(v.returncode, 0, v.stderr)
            info = subprocess.run(["/usr/bin/plutil", "-extract", "CFBundleShortVersionString", "raw", "-o", "-",
                                   os.path.join(app, "Contents", "Info.plist")], capture_output=True, text=True)
            self.assertEqual(info.stdout.strip(), self.version)
            minimum = subprocess.run(["/usr/bin/plutil", "-extract", "LSMinimumSystemVersion", "raw", "-o", "-",
                                      os.path.join(app, "Contents", "Info.plist")], capture_output=True, text=True)
            self.assertEqual(minimum.stdout.strip(), "12.0")
            # the image's app is the app package.sh built
            self.assertEqual(mac.tree_hash(app), mac.tree_hash(os.path.join(self.out, "Law Notes.app")))
        finally:
            detach(mount)
            shutil.rmtree(mount, ignore_errors=True)
        self.assertFalse(os.path.ismount(mount))

    def test_the_app_next_to_the_image_verifies_and_is_ad_hoc(self):
        app = os.path.join(self.out, "Law Notes.app")
        self.assertEqual(subprocess.run(["/usr/bin/codesign", "--verify", "--strict", "--deep", app]).returncode, 0)
        info = subprocess.run(["/usr/bin/codesign", "-dvv", app], capture_output=True, text=True).stderr
        self.assertIn("Signature=adhoc", info)
        self.assertIn("flags=0x10002(adhoc,runtime)", info)

    def test_no_notarisation_and_no_release_tools_were_called(self):
        self.assertEqual(read(self.pkg["log"]), "", "xcrun, gh, notarytool, stapler or security was called")

    def test_the_script_never_pushes_tags_commits_or_releases(self):
        text = read(PACKAGE)
        executed = text[:text.index("cat <<EOF")]   # after that comes only text printed for a person to run
        for bad in ("git push", "git tag", "git commit", "git add", "git fetch", "git remote", "gh release", "gh api", "curl", "security find",
                    "$GIT\" push", "$GIT\" tag", "$GIT\" commit", "$GIT\" fetch", "$GIT\" add"):
            self.assertNotIn(bad, executed, bad)
        self.assertIn("gh release create", text[text.index("cat <<EOF"):])


class ReleaseRulesTests(unittest.TestCase):
    """A throwaway copy of the repository, so the real one is never needed to be clean, on main or at origin/main."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="macrelease-repo-", dir=base.TMP)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(self.repo, "mac"))
        for name in ("lawnotes.py",):
            shutil.copy(os.path.join(ROOT, name), self.repo)
        for name in os.listdir(os.path.join(ROOT, "mac")):
            if os.path.isfile(os.path.join(ROOT, "mac", name)):
                shutil.copy(os.path.join(ROOT, "mac", name), os.path.join(self.repo, "mac"))
        self.write_pub_key(VALID_PUB_KEY)
        self.write_appcast("1.0.0")
        self.git("init", "-q", "-b", "main")
        self.commit("first")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.out = os.path.join(self.tmp, "out")
        self.fakes = os.path.join(self.tmp, "fakes")
        self.log = recording_fakes(self.fakes)

    def git(self, *args):
        env = clean_env("/usr/bin:/bin", GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid", GIT_CONFIG_GLOBAL="/dev/null",
                        GIT_CONFIG_SYSTEM="/dev/null")
        r = subprocess.run(["/usr/bin/git", "-C", self.repo, "-c", "commit.gpgsign=false", *args], capture_output=True,
                           text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def write_pub_key(self, text):
        with open(os.path.join(self.repo, "mac", "sparkle_ed25519.pub"), "w", encoding="utf-8") as f:
            f.write(text)

    def write_appcast(self, version):
        with open(os.path.join(self.repo, "mac", "appcast.xml"), "w", encoding="utf-8") as f:
            f.write(make_appcast_xml(version))

    def package(self, *args, identity=FAKE_IDENTITY, out=None):
        env = clean_env(self.fakes + ":/usr/bin:/bin")
        if identity is not None:
            env["SIGN_ID"] = identity
        return subprocess.run([os.path.join(self.repo, "mac", "package.sh"), out or self.out, *args], capture_output=True,
                              text=True, env=env, timeout=120)

    def refuses(self, why, *args, **kw):
        r = self.package(*args, **kw)
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertIn(why, r.stderr)
        self.assertFalse(os.path.exists(self.out), "it made something before refusing")
        self.assertEqual(read(self.log), "")
        return r

    # -- the rules

    def test_a_clean_main_at_origin_with_a_newer_version_passes_in_a_dry_run(self):
        r = self.package("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_a_dirty_tree_is_refused(self):
        with open(os.path.join(self.repo, "lawnotes.py"), "a") as f:
            f.write("\n")
        self.refuses("working tree is not clean")
        self.refuses("working tree is not clean", "--dry-run")

    def test_an_untracked_file_counts_as_dirty(self):
        open(os.path.join(self.repo, "stray.txt"), "w").close()
        self.refuses("working tree is not clean")

    def test_a_branch_other_than_main_is_refused(self):
        self.git("checkout", "-q", "-b", "topic")
        self.refuses("not main")
        self.git("checkout", "-q", "--detach")
        self.refuses("not main")

    def test_a_head_that_is_not_origin_main_is_refused_and_it_says_nothing_was_fetched(self):
        with open(os.path.join(self.repo, "lawnotes.py"), "a") as f:
            f.write("\n")
        self.commit("ahead of origin")
        r = self.refuses("not the local origin/main")
        self.assertIn("without fetching", r.stderr)

    def test_a_missing_origin_main_is_refused(self):
        self.git("update-ref", "-d", "refs/remotes/origin/main")
        self.refuses("no origin/main")

    def test_a_missing_or_invalid_public_key_is_refused(self):
        os.remove(os.path.join(self.repo, "mac", "sparkle_ed25519.pub"))
        self.commit("remove pubkey")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.refuses("missing mac/sparkle_ed25519.pub")
        for bad in ("", "not-base64!", base64.b64encode(b"short").decode()):
            self.write_pub_key(bad)
            self.commit("bad pubkey")
            self.git("update-ref", "refs/remotes/origin/main", "HEAD")
            self.refuses("invalid mac/sparkle_ed25519.pub")

    def test_a_version_already_in_the_appcast_is_refused(self):
        version = lawnotes.VERSION
        for published in (version, "99.0.0"):
            self.write_appcast(published)
            self.commit("appcast " + published)
            self.git("update-ref", "refs/remotes/origin/main", "HEAD")
            self.refuses("mac/appcast.xml already names")

    def test_an_appcast_that_cannot_be_read_or_is_missing_is_refused(self):
        for content in ("not xml", "<rss version='1.0'><channel/></rss>", make_appcast_xml("1.2"), ""):
            with open(os.path.join(self.repo, "mac", "appcast.xml"), "w", encoding="utf-8") as f:
                f.write(content)
            self.commit("broken appcast")
            self.git("update-ref", "refs/remotes/origin/main", "HEAD")
            self.refuses("mac/appcast.xml")
        os.remove(os.path.join(self.repo, "mac", "appcast.xml"))
        self.commit("remove appcast")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.refuses("missing mac/appcast.xml")

    def test_a_version_that_is_not_x_y_z_is_refused(self):
        path = os.path.join(self.repo, "lawnotes.py")
        text = read(path).replace('VERSION = "%s"' % lawnotes.VERSION, 'VERSION = "1.7"')
        with open(path, "w") as f:
            f.write(text)
        self.commit("odd version")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.refuses("not X.Y.Z")

    def test_a_missing_identity_and_a_folder_inside_the_repository_are_refused(self):
        r = self.package(identity=None)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("SIGN_ID is required", r.stderr)
        self.refuses("inside the repository", out=os.path.join(self.repo, "build"))

    def test_the_ad_hoc_package_does_not_apply_the_release_rules(self):
        """With - the tree may be dirty and on any branch; a dry run shows it would go ahead."""
        self.git("checkout", "-q", "-b", "topic")
        with open(os.path.join(self.repo, "lawnotes.py"), "a") as f:
            f.write("\n")
        os.remove(os.path.join(self.repo, "mac", "sparkle_ed25519.pub"))
        self.write_appcast("99.0.0")
        r = self.package("--dry-run", identity="-")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("notarytool", r.stdout)
        self.assertIn("not notarised", r.stdout)

    # -- the dry run

    def test_a_dry_run_with_a_real_identity_prints_the_release_steps_and_runs_none(self):
        r = self.package("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        text = r.stdout
        for line in ("xcrun notarytool submit", "--wait --keychain-profile lawnotes-notary", "xcrun stapler staple",
                     "xcrun stapler validate", "spctl -a -t exec -vv", "TeamIdentifier=XTE5VXDJFC",
                     "/usr/bin/codesign --verify --strict --deep", "PYTHON_ENTITLEMENT=0", "PYTHON_ENTITLEMENT=1",
                     "self-test: passed", "--timestamp", "hdiutil create", "sign_update --account lawnotes -p"):
            self.assertIn(line, text)
        self.assertEqual(read(self.log), "", "a fake notarisation tool was run")
        self.assertFalse(os.path.exists(self.out), "a dry run made the output folder")

    def test_the_notary_profile_name_can_be_changed(self):
        env = clean_env(self.fakes + ":/usr/bin:/bin", SIGN_ID=FAKE_IDENTITY, NOTARY_PROFILE="other-profile")
        r = subprocess.run([os.path.join(self.repo, "mac", "package.sh"), self.out, "--dry-run"], capture_output=True, text=True, env=env)
        self.assertIn("--keychain-profile other-profile", r.stdout)

    def test_the_next_commands_name_the_mac_tag_and_have_no_hash_characters(self):
        r = self.package("--dry-run")
        text = r.stdout
        self.assertNotIn("#", text, "a # in a pasted zsh line becomes an argument")
        version = lawnotes.VERSION
        tail = text[text.index("Next, by hand"):]
        self.assertIn("gh release create mac-v%s " % version, tail)
        self.assertNotIn("create v%s" % version, tail)
        self.assertIn("Law-Notes-%s.dmg" % version, tail)
        self.assertIn("--target main", tail)
        self.assertIn("mac/appcast.py add mac/appcast.xml --version %s" % version, tail)
        self.assertIn("mac/appcast.py validate mac/appcast.xml", tail)
        self.assertNotIn("push", tail.replace("pushed", ""), "the script prints no push command")
        order = [tail.index("gh release create"), tail.index("mac/appcast.py add")]
        self.assertEqual(order, sorted(order), "the release comes before the appcast update")
        self.assertNotIn("#", read(os.path.join(ROOT, "mac", "README.md")))


class BuildSwitchTests(unittest.TestCase):
    def test_the_build_keeps_the_entitlement_by_default_and_has_one_switch(self):
        text = read(os.path.join(ROOT, "mac", "build.sh"))
        self.assertIn("PYTHON_ENTITLEMENT=${PYTHON_ENTITLEMENT:-1}", text)
        self.assertIn('if [ "$PYTHON_ENTITLEMENT" = 1 ]', text)

    def test_the_download_page_and_appcast_address_are_each_one_constant(self):
        text = read(os.path.join(ROOT, "app", "window", "updates.swift"))
        self.assertEqual(text.count("https://tryversal.com/lawnotes"), 1)
        self.assertEqual(text.count("https://raw.githubusercontent.com/muratkali/lawnotes/main/mac/appcast.xml"), 1)
        other = [n for n in os.listdir(os.path.join(ROOT, "app", "window")) if n.endswith(".swift") and n != "updates.swift"]
        for n in other:
            self.assertNotIn("tryversal", read(os.path.join(ROOT, "app", "window", n)))


if __name__ == "__main__":
    unittest.main()
