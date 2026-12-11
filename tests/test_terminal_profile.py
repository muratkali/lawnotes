"""Terminal profile sync & deduplication (VER-92): opening the Law Notes window reuses the
existing Terminal profile instead of importing "Law Notes 1", "Law Notes 2", ... on every launch.

Run: python3 -m unittest discover -s tests -v
Everything runs in temporary folders with a temporary com.apple.Terminal.plist and a fake `open`
executable; the real user's Terminal preferences and Terminal.app are never touched.
"""
import os
import plistlib
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
import termprofile  # noqa: E402

TEMPLATE_PATH = os.path.join(ROOT, "app", "Law Notes.terminal")


def read_bytes(path):
    with open(path, "rb") as f:
        return f.read()


def read_text(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def render_profile(dest, command, extra_replace=None):
    data = read_bytes(TEMPLATE_PATH)
    escaped = command.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    data = data.replace(b"__LAWNOTES_COMMAND__", escaped.encode("utf-8"))
    if extra_replace:
        for old, new in extra_replace.items():
            assert old in data, f"expected {old!r} in template"
            data = data.replace(old, new)
    with open(dest, "wb") as f:
        f.write(data)
    return dest


def simulate_terminal_open(plist_path, terminal_file):
    """Exact model of Terminal.app's importSettingsFiles:overwritingExisting:NO for Window Settings.

    At startup Terminal migrates loaded profiles via updateProfileIfNecessary (bumping
    ProfileCurrentVersion to 2.09). On open, it computes baseName from the filename stem, migrates
    the incoming profile to 2.09, and checks `effectiveValues == desired && name == baseName`.
    If matched, it reuses the existing profile; otherwise it creates `<baseName> 1`, `<baseName> 2`, ...
    """
    desired = termprofile.load_plist_file(terminal_file)
    desired["ProfileCurrentVersion"] = 2.09
    desired["type"] = "Window Settings"
    base_name = os.path.splitext(os.path.basename(terminal_file))[0]

    if os.path.exists(plist_path):
        prefs = termprofile.load_plist_file(plist_path)
    else:
        prefs = {"Window Settings": {"Basic": {"name": "Basic", "type": "Window Settings", "ProfileCurrentVersion": 2.09}}}
    ws = prefs.setdefault("Window Settings", {})
    for entry in ws.values():
        if isinstance(entry, dict) and entry.get("ProfileCurrentVersion", 0) < 2.09:
            entry["ProfileCurrentVersion"] = 2.09

    existing = ws.get(base_name)
    if existing is not None and termprofile.profiles_match(existing, desired):
        return base_name, False

    chosen = base_name
    if chosen in ws:
        n = 1
        while f"{base_name} {n}" in ws:
            n += 1
        chosen = f"{base_name} {n}"

    entry = dict(desired)
    entry["name"] = chosen
    ws[chosen] = entry
    with open(plist_path, "wb") as f:
        f.write(plistlib.dumps(prefs, fmt=plistlib.FMT_BINARY))
    return chosen, True


class TerminalProfileUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lawnotes-termprofile-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.share = os.path.join(self.tmp, "share")
        self.cache = os.path.join(self.tmp, "cache")
        os.makedirs(self.share)
        os.makedirs(self.cache)
        self.command = os.path.join(self.share, "lawnotes-window")
        self.profile_path = render_profile(os.path.join(self.share, "Law Notes.terminal"), self.command)
        self.desired = termprofile.load_plist_file(self.profile_path)
        self.plist_path = os.path.join(self.tmp, "com.apple.Terminal.plist")

        self._env_patch = mock.patch.dict(os.environ, {
            "LAWNOTES_TERMINAL_PLIST": self.plist_path,
            "LAWNOTES_NO_REGISTER": "1",
        })
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

    def write_prefs(self, prefs):
        with open(self.plist_path, "wb") as f:
            f.write(plistlib.dumps(prefs, fmt=plistlib.FMT_BINARY))

    def read_prefs(self):
        with open(self.plist_path, "rb") as f:
            return plistlib.load(f)

    def make_profile(self, name, command=None, version=2.09, key_map=None):
        entry = dict(self.desired)
        entry["name"] = name
        entry["type"] = "Window Settings"
        entry["ProfileCurrentVersion"] = version
        if command is not None:
            entry["CommandString"] = command
        if key_map is not None:
            entry["keyMapBoundKeys"] = key_map
        return entry

    def test_parses_real_template_with_escape_keys_and_roundtrips_binary_plist(self):
        parsed = termprofile.load_plist_file(self.profile_path)
        self.assertEqual(parsed["CommandString"], self.command)
        self.assertEqual(parsed["name"], "Law Notes CLI")
        self.assertEqual(parsed["keyMapBoundKeys"]["$000D"], "\x1b[13;2u")
        self.assertEqual(parsed["keyMapBoundKeys"]["$~F702"], "\x1b[1;4D")
        self.assertEqual(parsed["keyMapBoundKeys"]["$~F703"], "\x1b[1;4C")
        self.assertEqual(parsed["keyMapBoundKeys"]["~F700"], "\x1b[1;3A")
        self.assertEqual(parsed["keyMapBoundKeys"]["~F701"], "\x1b[1;3B")

        self.assertTrue(termprofile.write_terminal_prefs({"Window Settings": {"Law Notes": parsed}}))
        r = subprocess.run(["plutil", "-lint", self.plist_path], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        reloaded = self.read_prefs()["Window Settings"]["Law Notes"]
        self.assertEqual(reloaded, parsed)

    def test_placeholder_collision_in_xml_control_char_escaping(self):
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<plist version="1.0"><dict>'
            '<key>literal</key><string>__LAWNOTES_CTRL_1B__</string>'
            '<key>esc</key><string>\x1b[13;2u</string>'
            '</dict></plist>'
        ).encode("utf-8")
        parsed = termprofile.load_plist_bytes(xml)
        self.assertEqual(parsed["literal"], "__LAWNOTES_CTRL_1B__")
        self.assertEqual(parsed["esc"], "\x1b[13;2u")

    def test_first_time_install_without_plist_is_noop(self):
        res = termprofile.sync_profile(self.profile_path, cache_dir=self.cache, terminal_running=False)
        self.assertEqual(res["target"], self.profile_path)
        self.assertFalse(res["changed"])
        self.assertFalse(os.path.exists(self.plist_path))

    def test_first_time_install_with_existing_terminal_prefs_without_lawnotes_is_noop(self):
        original = {
            "Default Window Settings": "Basic",
            "Window Settings": {"Basic": {"name": "Basic", "type": "Window Settings", "ProfileCurrentVersion": 2.09}},
        }
        self.write_prefs(original)
        before = read_bytes(self.plist_path)

        res = termprofile.sync_profile(self.profile_path, cache_dir=self.cache, terminal_running=False)
        self.assertEqual(res["target"], self.profile_path)
        self.assertFalse(res["changed"])
        self.assertEqual(read_bytes(self.plist_path), before)

    def test_matching_existing_profile_does_not_rewrite_plist(self):
        self.write_prefs({
            "Window Settings": {
                "Basic": {"name": "Basic", "type": "Window Settings"},
                "Law Notes": self.make_profile("Law Notes", version=2.09),
            }
        })
        before = read_bytes(self.plist_path)

        for running in (False, True):
            res = termprofile.sync_profile(self.profile_path, cache_dir=self.cache, terminal_running=running)
            self.assertEqual(res["target"], self.profile_path)
            self.assertFalse(res["changed"])
            self.assertEqual(read_bytes(self.plist_path), before)

    def test_stale_canonical_and_duplicates_are_consolidated_when_terminal_not_running(self):
        basic = {"name": "Basic", "type": "Window Settings", "ProfileCurrentVersion": 2.09, "columnCount": 80}
        pro = {"name": "Pro", "type": "Window Settings", "ProfileCurrentVersion": 2.09, "columnCount": 100}
        old_keys = {"$000D": "\x1b[13;2u"}
        legacy_cmd = f"'{os.path.join(self.share, 'current', 'lawnotes')}' --here"
        self.write_prefs({
            "Default Window Settings": "Basic",
            "Startup Window Settings": "Basic",
            "SecureKeyboardEntry": True,
            "Window Settings": {
                "Basic": basic,
                "Pro": pro,
                "Law Notes": self.make_profile("Law Notes", command=legacy_cmd, key_map=old_keys),
                "Law Notes 1": self.make_profile("Law Notes 1", command=self.command, key_map=old_keys),
                "Law Notes 2": self.make_profile("Law Notes 2", command=self.command, key_map=old_keys),
                "Law Notes CLI 1": self.make_profile("Law Notes CLI 1", command=self.command, key_map=old_keys),
            },
        })
        # Also drop a stale cached alias to verify cleanup.
        stale_alias = os.path.join(self.cache, "Law Notes 1.terminal")
        with open(stale_alias, "wb") as f:
            f.write(b"stale")

        res = termprofile.sync_profile(self.profile_path, cache_dir=self.cache, terminal_running=False)
        self.assertTrue(res["changed"])
        self.assertEqual(res["target"], self.profile_path)
        self.assertEqual(res["updated"], "Law Notes")
        self.assertEqual(set(res["removed"]), {"Law Notes 1", "Law Notes 2", "Law Notes CLI 1"})
        self.assertFalse(os.path.exists(stale_alias))

        after = self.read_prefs()
        self.assertEqual(after["Default Window Settings"], "Basic")
        self.assertEqual(after["Startup Window Settings"], "Basic")
        self.assertTrue(after["SecureKeyboardEntry"])
        ws = after["Window Settings"]
        self.assertEqual(set(ws.keys()), {"Basic", "Pro", "Law Notes"})
        self.assertEqual(ws["Basic"], basic)
        self.assertEqual(ws["Pro"], pro)
        self.assertEqual(ws["Law Notes"]["name"], "Law Notes")
        self.assertTrue(termprofile.profiles_match(ws["Law Notes"], self.desired))

        # Second call is a no-op.
        res2 = termprofile.sync_profile(self.profile_path, cache_dir=self.cache, terminal_running=False)
        self.assertFalse(res2["changed"])
        self.assertEqual(res2["target"], self.profile_path)

    def test_running_terminal_reuses_matching_duplicate_via_cached_alias_without_writing_plist(self):
        old_keys = {"$000D": "\x1b[13;2u"}
        self.write_prefs({
            "Window Settings": {
                "Law Notes": self.make_profile("Law Notes", key_map=old_keys),
                "Law Notes 1": self.make_profile("Law Notes 1", key_map=old_keys),
                "Law Notes 2": self.make_profile("Law Notes 2"),  # matches desired!
                "Law Notes 3": self.make_profile("Law Notes 3"),  # also matches; lowest number wins
            }
        })
        before = read_bytes(self.plist_path)

        res = termprofile.sync_profile(self.profile_path, cache_dir=self.cache, terminal_running=True)
        self.assertFalse(res["changed"])
        self.assertEqual(read_bytes(self.plist_path), before)
        expected_alias = os.path.join(self.cache, "Law Notes 2.terminal")
        self.assertEqual(res["target"], expected_alias)
        self.assertEqual(read_bytes(expected_alias), read_bytes(self.profile_path))

        # Opening that alias in Terminal reuses "Law Notes 2" without creating "Law Notes 4".
        chosen, created = simulate_terminal_open(self.plist_path, res["target"])
        self.assertEqual(chosen, "Law Notes 2")
        self.assertFalse(created)

    def test_running_terminal_without_any_matching_profile_falls_back_cleanly(self):
        old_keys = {"$000D": "\x1b[13;2u"}
        self.write_prefs({
            "Window Settings": {
                "Law Notes": self.make_profile("Law Notes", key_map=old_keys),
            }
        })
        before = read_bytes(self.plist_path)

        res = termprofile.sync_profile(self.profile_path, cache_dir=self.cache, terminal_running=True)
        self.assertFalse(res["changed"])
        self.assertEqual(res["target"], self.profile_path)
        self.assertEqual(read_bytes(self.plist_path), before)

    def test_foreign_user_profiles_are_never_overwritten_or_deleted(self):
        foreign_base = {"name": "Law Notes", "type": "Window Settings", "CommandString": "ssh workbox"}
        foreign_dup = {"name": "Law Notes 1", "type": "Window Settings", "CommandString": "/bin/zsh"}
        foreign_no_cmd = {"name": "Law Notes 2", "type": "Window Settings", "columnCount": 120}
        self.write_prefs({
            "Window Settings": {
                "Law Notes": foreign_base,
                "Law Notes 1": foreign_dup,
                "Law Notes 2": foreign_no_cmd,
            }
        })
        before = read_bytes(self.plist_path)

        res = termprofile.sync_profile(self.profile_path, cache_dir=self.cache, terminal_running=False)
        self.assertFalse(res["changed"])
        self.assertEqual(res["target"], self.profile_path)
        self.assertEqual(read_bytes(self.plist_path), before)

    def test_foreign_base_with_owned_duplicates_keeps_foreign_and_dedups_ours(self):
        foreign_base = {"name": "Law Notes", "type": "Window Settings", "CommandString": "ssh my-notes"}
        old_keys = {"$000D": "\x1b[13;2u"}
        self.write_prefs({
            "Window Settings": {
                "Law Notes": foreign_base,
                "Law Notes 1": self.make_profile("Law Notes 1", key_map=old_keys),
                "Law Notes 2": self.make_profile("Law Notes 2", key_map=old_keys),
            }
        })
        res = termprofile.sync_profile(self.profile_path, cache_dir=self.cache, terminal_running=False)
        self.assertTrue(res["changed"])
        self.assertEqual(res["updated"], "Law Notes 1")
        self.assertEqual(res["removed"], ["Law Notes 2"])
        self.assertEqual(res["target"], os.path.join(self.cache, "Law Notes 1.terminal"))

        ws = self.read_prefs()["Window Settings"]
        self.assertEqual(set(ws.keys()), {"Law Notes", "Law Notes 1"})
        self.assertEqual(ws["Law Notes"], foreign_base)
        self.assertTrue(termprofile.profiles_match(ws["Law Notes 1"], self.desired))

    def test_duplicate_referenced_as_default_or_startup_is_not_deleted(self):
        old_keys = {"$000D": "\x1b[13;2u"}
        self.write_prefs({
            "Default Window Settings": "Law Notes 1",
            "Startup Window Settings": "Law Notes 2",
            "Window Settings": {
                "Law Notes": self.make_profile("Law Notes", key_map=old_keys),
                "Law Notes 1": self.make_profile("Law Notes 1", key_map=old_keys),
                "Law Notes 2": self.make_profile("Law Notes 2", key_map=old_keys),
                "Law Notes 3": self.make_profile("Law Notes 3", key_map=old_keys),
            },
        })
        res = termprofile.sync_profile(self.profile_path, cache_dir=self.cache, terminal_running=False)
        self.assertTrue(res["changed"])
        self.assertEqual(res["removed"], ["Law Notes 3"])
        ws = self.read_prefs()["Window Settings"]
        self.assertEqual(set(ws.keys()), {"Law Notes", "Law Notes 1", "Law Notes 2"})

    def test_corrupt_or_symlinked_plist_never_crashes_or_overwrites(self):
        with open(self.plist_path, "wb") as f:
            f.write(b"\x00not a valid plist<<<")
        self.assertEqual(termprofile.prepare_open(self.profile_path, cache_dir=self.cache, terminal_running=False),
                         self.profile_path)
        self.assertEqual(read_bytes(self.plist_path), b"\x00not a valid plist<<<")

        os.remove(self.plist_path)
        real_target = os.path.join(self.tmp, "elsewhere.plist")
        with open(real_target, "wb") as f:
            f.write(plistlib.dumps({"Window Settings": {"Law Notes": self.make_profile("Law Notes", key_map={})}},
                                   fmt=plistlib.FMT_BINARY))
        before = read_bytes(real_target)
        os.symlink(real_target, self.plist_path)
        self.assertEqual(termprofile.prepare_open(self.profile_path, cache_dir=self.cache, terminal_running=False),
                         self.profile_path)
        self.assertEqual(read_bytes(real_target), before)

    def test_use_defaults_domain_is_disabled_in_isolated_environments(self):
        self.assertFalse(termprofile.use_defaults_domain())
        with mock.patch.dict(os.environ, {"HOME": self.tmp}, clear=True):
            self.assertFalse(termprofile.use_defaults_domain())

    def test_terminal_is_running_parses_ps_and_fails_safe(self):
        with mock.patch.object(termprofile, "use_defaults_domain", return_value=True):
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("LAWNOTES_TERMINAL_RUNNING", None)
                with mock.patch("subprocess.run", return_value=subprocess.CompletedProcess(
                        ["ps"], 0, stdout="/sbin/launchd\n/System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal\n")):
                    self.assertTrue(termprofile.terminal_is_running())
                with mock.patch("subprocess.run", return_value=subprocess.CompletedProcess(
                        ["ps"], 0, stdout="/sbin/launchd\n/usr/bin/python3\n")):
                    self.assertFalse(termprofile.terminal_is_running())
                with mock.patch("subprocess.run", return_value=subprocess.CompletedProcess(
                        ["ps"], 1, stdout="")):
                    self.assertTrue(termprofile.terminal_is_running())  # fail safe on ps error

    def test_live_user_plist_is_never_written_in_file_mode_when_no_register_is_set(self):
        fake_real_home = os.path.join(self.tmp, "real-home")
        live_plist = os.path.join(fake_real_home, "Library", "Preferences", "com.apple.Terminal.plist")
        os.makedirs(os.path.dirname(live_plist))
        old_keys = {"$000D": "\x1b[13;2u"}
        with open(live_plist, "wb") as f:
            f.write(plistlib.dumps({
                "Window Settings": {
                    "Law Notes": self.make_profile("Law Notes", key_map=old_keys),
                    "Law Notes 1": self.make_profile("Law Notes 1", key_map=old_keys),
                }
            }, fmt=plistlib.FMT_BINARY))
        before = read_bytes(live_plist)

        env = {"HOME": fake_real_home, "LAWNOTES_NO_REGISTER": "1"}
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch.object(termprofile, "_real_user_home", return_value=os.path.realpath(fake_real_home)):
                self.assertFalse(termprofile.use_defaults_domain())
                self.assertTrue(termprofile.is_live_user_plist())
                res = termprofile.sync_profile(self.profile_path, cache_dir=self.cache, terminal_running=False)
                self.assertFalse(res["changed"])
                self.assertEqual(res["target"], self.profile_path)
                self.assertFalse(termprofile.write_terminal_prefs({"Window Settings": {}}))
        self.assertEqual(read_bytes(live_plist), before)

    def test_carriage_return_and_escape_in_other_profiles_roundtrip_identically(self):
        basic_keys = {
            "000D": "\r",
            "esc": "\x1b[13;2u",
            "crlf": "a\r\nb",
            "both": "\x1b\r",
        }
        prefs = {
            "Window Settings": {
                "Basic": {
                    "name": "Basic",
                    "type": "Window Settings",
                    "ProfileCurrentVersion": 2.09,
                    "keyMapBoundKeys": basic_keys,
                },
                "Law Notes": self.make_profile("Law Notes", key_map={"$000D": "\x1b[13;2u"}),
                "Law Notes 1": self.make_profile("Law Notes 1", key_map={"$000D": "\x1b[13;2u"}),
            }
        }
        xml_bytes = subprocess.run(
            ["plutil", "-convert", "xml1", "-o", "-", "-"],
            input=plistlib.dumps(prefs, fmt=plistlib.FMT_BINARY),
            capture_output=True, check=True,
        ).stdout
        self.assertIn(b"<string>\r</string>", xml_bytes)

        # 1. Direct XML plist parsing & write-back via sync_profile preserves \r and \x1b exactly.
        with open(self.plist_path, "wb") as f:
            f.write(xml_bytes)
        res = termprofile.sync_profile(self.profile_path, cache_dir=self.cache, terminal_running=False)
        self.assertTrue(res["changed"])
        reloaded = self.read_prefs()
        self.assertEqual(reloaded["Window Settings"]["Basic"]["keyMapBoundKeys"], basic_keys)

        # 2. defaults export (Apple XML) converted via plutil -convert binary1 also preserves \r exactly.
        real_run = subprocess.run

        def fake_run(cmd, **kwargs):
            if cmd[:3] == ["defaults", "export", "com.apple.Terminal"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=xml_bytes, stderr=b"")
            return real_run(cmd, **kwargs)

        with mock.patch.object(termprofile, "use_defaults_domain", return_value=True):
            with mock.patch("subprocess.run", side_effect=fake_run):
                loaded = termprofile.read_terminal_prefs()
        self.assertEqual(loaded["Window Settings"]["Basic"]["keyMapBoundKeys"], basic_keys)

    def test_defaults_domain_read_and_write_roundtrip_and_cleans_temp_file(self):
        sample = {"Window Settings": {"Law Notes": self.make_profile("Law Notes")}}
        sample_blob = plistlib.dumps(sample, fmt=plistlib.FMT_BINARY)
        imported = {}

        def fake_run(cmd, **kwargs):
            if cmd[:3] == ["defaults", "export", "com.apple.Terminal"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=sample_blob, stderr=b"")
            if cmd[:3] == ["defaults", "import", "com.apple.Terminal"]:
                imported["path"] = cmd[3]
                imported["data"] = read_bytes(cmd[3])
                return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")
            raise AssertionError(f"unexpected command: {cmd}")

        with mock.patch.object(termprofile, "use_defaults_domain", return_value=True):
            with mock.patch.object(termprofile, "terminal_is_running", return_value=False):
                with mock.patch("subprocess.run", side_effect=fake_run):
                    loaded = termprofile.read_terminal_prefs()
                    self.assertEqual(loaded, sample)
                    self.assertTrue(termprofile.write_terminal_prefs(sample))
        self.assertEqual(plistlib.loads(imported["data"]), sample)
        self.assertFalse(os.path.exists(imported["path"]))  # temp plist cleaned up

    def test_write_terminal_prefs_aborts_if_terminal_starts_before_defaults_import(self):
        sample = {"Window Settings": {"Law Notes": self.make_profile("Law Notes")}}
        created_tmps = []
        orig_mkstemp = termprofile.tempfile.mkstemp

        def track_mkstemp(*args, **kwargs):
            fd, path = orig_mkstemp(*args, **kwargs)
            created_tmps.append(path)
            return fd, path

        with mock.patch.object(termprofile, "use_defaults_domain", return_value=True):
            with mock.patch.object(termprofile, "terminal_is_running", return_value=True):
                with mock.patch.object(termprofile.tempfile, "mkstemp", side_effect=track_mkstemp):
                    with mock.patch("subprocess.run") as run_mock:
                        self.assertFalse(termprofile.write_terminal_prefs(sample))
                        run_mock.assert_not_called()
        self.assertEqual(len(created_tmps), 1)
        self.assertFalse(os.path.exists(created_tmps[0]))

    def test_end_to_end_repeated_opens_and_upgrade_never_accumulate_duplicates(self):
        # 1. Fresh install: first open imports "Law Notes", subsequent opens reuse it.
        for i in range(5):
            target = termprofile.prepare_open(self.profile_path, cache_dir=self.cache, terminal_running=(i > 0))
            chosen, created = simulate_terminal_open(self.plist_path, target)
            self.assertEqual(chosen, "Law Notes")
            self.assertEqual(created, i == 0)

        # 2. A release changes a profile key (e.g. columnCount 100 -> 90) while Terminal stays running.
        upgraded = render_profile(
            self.profile_path, self.command,
            extra_replace={b"<key>columnCount</key>\n\t<integer>100</integer>":
                           b"<key>columnCount</key>\n\t<integer>90</integer>"},
        )
        # First open while Terminal is still running imports once as "Law Notes 1".
        target = termprofile.prepare_open(upgraded, cache_dir=self.cache, terminal_running=True)
        chosen, created = simulate_terminal_open(self.plist_path, target)
        self.assertEqual((chosen, created), ("Law Notes 1", True))
        # Opens 2..5 while Terminal is STILL running reuse "Law Notes 1" (never creating "Law Notes 2"!).
        for _ in range(4):
            target = termprofile.prepare_open(upgraded, cache_dir=self.cache, terminal_running=True)
            chosen, created = simulate_terminal_open(self.plist_path, target)
            self.assertEqual((chosen, created), ("Law Notes 1", False))

        # 3. Once Terminal is closed, the next open consolidates "Law Notes" and deletes "Law Notes 1".
        target = termprofile.prepare_open(upgraded, cache_dir=self.cache, terminal_running=False)
        self.assertEqual(target, upgraded)
        chosen, created = simulate_terminal_open(self.plist_path, target)
        self.assertEqual((chosen, created), ("Law Notes", False))
        ws = self.read_prefs()["Window Settings"]
        self.assertEqual(set(ws.keys()), {"Basic", "Law Notes"})
        self.assertEqual(ws["Law Notes"]["columnCount"], 90)


class TerminalProfileIntegrationTests(unittest.TestCase):
    """End-to-end tests of update.py --switch and the installed `lawnotes --window` / `--app` launcher."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lawnotes-termprofile-int-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "home")
        self.share = os.path.join(self.tmp, "share")
        self.apps = os.path.join(self.tmp, "Applications")
        self.bin = os.path.join(self.tmp, "bin")
        self.open_log = os.path.join(self.tmp, "open.log")
        for d in (self.home, os.path.join(self.home, "Library", "Preferences"),
                  os.path.join(self.share, "versions"), self.apps, self.bin):
            os.makedirs(d, exist_ok=True)

        fake_open = os.path.join(self.bin, "open")
        with open(fake_open, "w", encoding="utf-8") as f:
            f.write('#!/bin/bash\nprintf "%s\\n" "$*" >> "$FAKE_OPEN_LOG"\n')
        os.chmod(fake_open, os.stat(fake_open).st_mode | stat.S_IXUSR)

        self.version_dir = os.path.join(self.share, "versions", "v9.9.9")
        shutil.copytree(ROOT, self.version_dir, ignore=shutil.ignore_patterns(".git", "tests", "__pycache__"))
        self.plist_path = os.path.join(self.home, "Library", "Preferences", "com.apple.Terminal.plist")

        base_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env = {
            **base_env,
            "HOME": self.home,
            "PATH": self.bin + os.pathsep + base_env.get("PATH", ""),
            "FAKE_OPEN_LOG": self.open_log,
            "LAWNOTES_HOME": self.share,
            "LAWNOTES_APP": os.path.join(self.apps, "Law Notes CLI.app"),
            "LAWNOTES_DIR": os.path.join(self.tmp, "notes"),
            "LAWNOTES_SIGNERS": os.path.join(self.tmp, "signers"),
            "LAWNOTES_NO_REGISTER": "1",
            "LAWNOTES_NO_UPDATE": "1",
        }
        self.env.pop("LAWNOTES_TERMINAL_PLIST", None)
        self.env.pop("LAWNOTES_TERMINAL_RUNNING", None)
        self.env.pop("HERDR_PANE_ID", None)

    def run_switch(self, extra_env=None):
        script = os.path.join(self.version_dir, "update.py")
        return subprocess.run(
            [sys.executable, "-B", script, "--switch", "v9.9.9"],
            env={**self.env, **(extra_env or {})},
            capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL,
        )

    def run_launcher(self, *args, extra_env=None):
        script = os.path.join(self.share, "current", "lawnotes")
        return subprocess.run(
            [sys.executable, "-B", script, *args],
            env={**self.env, **(extra_env or {})},
            capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL,
        )

    def test_update_switch_consolidates_duplicates_and_launcher_opens_clean_profile(self):
        # Seed pre-existing Terminal plist with stale v1.0 "Law Notes" and two duplicates.
        window_cmd = os.path.join(self.share, "lawnotes-window")
        legacy_cmd = f"'{os.path.join(self.share, 'current', 'lawnotes')}' --here"
        template = termprofile.load_plist_file(TEMPLATE_PATH)
        stale_base = {**template, "name": "Law Notes", "CommandString": legacy_cmd,
                      "ProfileCurrentVersion": 2.09, "keyMapBoundKeys": {"$000D": "\x1b[13;2u"}}
        dup1 = {**template, "name": "Law Notes 1", "CommandString": window_cmd,
                "ProfileCurrentVersion": 2.09, "keyMapBoundKeys": {"$000D": "\x1b[13;2u"}}
        dup2 = {**template, "name": "Law Notes 2", "CommandString": window_cmd,
                "ProfileCurrentVersion": 2.09, "keyMapBoundKeys": {"$000D": "\x1b[13;2u"}}
        with open(self.plist_path, "wb") as f:
            f.write(plistlib.dumps({
                "Default Window Settings": "Basic",
                "Window Settings": {
                    "Basic": {"name": "Basic", "type": "Window Settings"},
                    "Law Notes": stale_base,
                    "Law Notes 1": dup1,
                    "Law Notes 2": dup2,
                },
            }, fmt=plistlib.FMT_BINARY))

        r = self.run_switch()
        self.assertEqual(r.returncode, 0, r.stderr)

        with open(self.plist_path, "rb") as f:
            ws = plistlib.load(f)["Window Settings"]
        self.assertEqual(set(ws.keys()), {"Basic", "Law Notes"})
        self.assertEqual(ws["Law Notes"]["CommandString"], window_cmd)
        self.assertIn("$~F702", ws["Law Notes"]["keyMapBoundKeys"])

        for flag in ("--window", "--app"):
            r = self.run_launcher(flag)
            self.assertEqual(r.returncode, 0, r.stderr)
        calls = read_text(self.open_log).splitlines()
        expected_profile = os.path.join(os.path.realpath(self.share), "Law Notes.terminal")
        self.assertEqual(calls, [expected_profile, expected_profile])

    def test_launcher_uses_matching_duplicate_alias_when_terminal_is_running(self):
        r = self.run_switch()
        self.assertEqual(r.returncode, 0, r.stderr)

        profile = os.path.join(self.share, "Law Notes.terminal")
        desired = termprofile.load_plist_file(profile)
        stale_base = {**desired, "name": "Law Notes", "keyMapBoundKeys": {"$000D": "\x1b[13;2u"}}
        matching_dup = {**desired, "name": "Law Notes 1", "ProfileCurrentVersion": 2.09}
        with open(self.plist_path, "wb") as f:
            f.write(plistlib.dumps({
                "Window Settings": {
                    "Law Notes": stale_base,
                    "Law Notes 1": matching_dup,
                },
            }, fmt=plistlib.FMT_BINARY))
        before = read_bytes(self.plist_path)

        r = self.run_launcher("--window", extra_env={"LAWNOTES_TERMINAL_RUNNING": "1"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(read_bytes(self.plist_path), before)
        expected_alias = os.path.join(self.home, ".cache", "lawnotes", "Law Notes 1.terminal")
        self.assertEqual(read_text(self.open_log).splitlines(), [expected_alias])
        self.assertTrue(os.path.exists(expected_alias))

    def test_missing_termprofile_module_never_breaks_updater_or_launcher(self):
        os.remove(os.path.join(self.version_dir, "termprofile.py"))
        r = self.run_switch()
        self.assertEqual(r.returncode, 0, r.stderr)
        expected_profile = os.path.join(os.path.realpath(self.share), "Law Notes.terminal")
        self.assertTrue(os.path.exists(expected_profile))

        r = self.run_launcher("--window")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(read_text(self.open_log).splitlines(), [expected_profile])


if __name__ == "__main__":
    unittest.main()
