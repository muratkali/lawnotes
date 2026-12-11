"""Cross-process note save lock tests (VER-201).

Verifies wire-format and concurrency interoperability between Law Notes'
`.{basename}.lock` protocol and Versal's local notes server (`server/src/atomic.js`
and `server/src/notes.js`).

Run:
    /usr/bin/python3 -m unittest tests/test_note_save_lock.py -v
    python3 -m unittest discover -s tests -v
"""
import errno
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_lawnotes import ROOT, TMP, lawnotes  # noqa: E402  (isolated HOME and notes dir)

DEAD_PID = 999_999_999
LOCK_OPTS = {"timeout_ms": 200, "stale_ms": 30_000}


def _find_versal_server_src():
    """Locate Versal server/src from VERSAL_SERVER_SRC env var or relative sibling checkouts."""
    env_src = os.environ.get("VERSAL_SERVER_SRC")
    if env_src is not None:
        env_src = env_src.strip()
        if (env_src
                and os.path.isfile(os.path.join(env_src, "atomic.js"))
                and os.path.isfile(os.path.join(env_src, "notes.js"))):
            return env_src
        return None
    candidates = [
        os.path.normpath(os.path.join(ROOT, "..", "..", "versal", "versal-app", "server", "src")),
        os.path.normpath(os.path.join(ROOT, "..", "versal-app", "server", "src")),
    ]
    for path in candidates:
        if (os.path.isfile(os.path.join(path, "atomic.js"))
                and os.path.isfile(os.path.join(path, "notes.js"))):
            return path
    return None


def _probe_versal_server_compat(node, server_src):
    """Verify the Versal server checkout exports withFileLock and supports saveNote's beforeRename hook."""
    atomic_js = os.path.join(server_src, "atomic.js")
    notes_js = os.path.join(server_src, "notes.js")
    try:
        notes_source = _read_text(notes_js)
    except OSError as e:
        return False, f"cannot read Versal notes.js: {e}"
    if "beforeRename" not in notes_source or "withFileLock" not in notes_source:
        return False, "Versal server/src checkout does not yet support withFileLock/beforeRename"
    probe_script = (
        f"import * as atomic from {json.dumps(atomic_js)};\n"
        f"import * as notes from {json.dumps(notes_js)};\n"
        "if (typeof atomic.withFileLock !== 'function' || typeof notes.saveNote !== 'function') {\n"
        "  process.exit(2);\n"
        "}\n"
    )
    r = subprocess.run([node, "--input-type=module", "-e", probe_script],
                       capture_output=True, text=True, timeout=10)
    if r.returncode != 0:
        detail = (r.stderr or r.stdout).strip().splitlines()[:1]
        return False, f"Versal server/src probe failed: {' '.join(detail) or r.returncode}"
    return True, ""


def _age_file(path, seconds=60):
    then = time.time() - seconds
    os.utime(path, (then, then))


def _read_text(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


class NoteSaveLockUnitTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=TMP)
        self.note = os.path.join(self.dir, "Tort", "Duty.md")
        os.makedirs(os.path.dirname(self.note), exist_ok=True)

    def test_note_lock_path_matches_canonical_target_and_symlinks(self):
        real_dir = os.path.realpath(os.path.dirname(self.note))
        expected = os.path.join(real_dir, ".Duty.md.lock")
        self.assertEqual(lawnotes.note_lock_path(self.note), expected)

        # Symlinked note resolves lock next to the real target file.
        with open(self.note, "w", encoding="utf-8") as f:
            f.write("original\n")
        link_dir = os.path.join(self.dir, "Links")
        os.makedirs(link_dir, exist_ok=True)
        link = os.path.join(link_dir, "Alias.md")
        os.symlink(self.note, link)
        self.assertEqual(lawnotes.note_lock_path(link), expected)

    def test_wire_format_acquire_and_release(self):
        lock = lawnotes.note_lock_path(self.note)
        before_ms = int(time.time() * 1000) - 5
        with lawnotes.with_file_lock(lock, **LOCK_OPTS) as assert_owned:
            assert_owned()
            st = os.lstat(lock)
            self.assertTrue(stat.S_ISREG(st.st_mode))
            self.assertEqual(stat.S_IMODE(st.st_mode), 0o600)
            self.assertLessEqual(st.st_size, 512)
            with open(lock, "rb") as f:
                raw = f.read()
            payload = json.loads(raw.decode("utf-8"))
            self.assertEqual(set(payload.keys()), {"pid", "token", "createdAt", "hostname"})
            self.assertEqual(payload["pid"], os.getpid())
            self.assertIsNot(type(payload["pid"]), bool)
            self.assertRegex(payload["token"], re.compile(r"^[0-9a-f]{24}$"))
            self.assertIs(type(payload["createdAt"]), int)
            after_ms = int(time.time() * 1000) + 5
            self.assertGreaterEqual(payload["createdAt"], before_ms)
            self.assertLessEqual(payload["createdAt"], after_ms)
            self.assertEqual(payload["hostname"], socket.gethostname())
        self.assertFalse(os.path.lexists(lock))

    def test_lock_still_owned_and_removed_after_mtime_change(self):
        lock = lawnotes.note_lock_path(self.note)
        with lawnotes.with_file_lock(lock, **LOCK_OPTS) as assert_owned:
            before = os.lstat(lock).st_mtime_ns
            future = time.time() + 60
            os.utime(lock, (future, future))
            self.assertNotEqual(os.lstat(lock).st_mtime_ns, before)
            assert_owned()
        self.assertFalse(os.path.lexists(lock))

    def test_reclaims_stale_locks_by_mtime(self):
        cases = {
            "empty": "",
            "corrupt": "{bad json",
            "oversized": "x" * 513,
            "unreadable": "{}",
            "expired_mtime": json.dumps({
                "pid": os.getpid(),
                "token": "expired-mtime-owner",
                "createdAt": int(time.time() * 1000),
                "hostname": socket.gethostname(),
            }),
        }
        for kind, contents in cases.items():
            with self.subTest(kind=kind):
                lock = os.path.join(self.dir, f".{kind}.lock")
                with open(lock, "w", encoding="utf-8") as f:
                    f.write(contents)
                _age_file(lock, 60)
                if kind == "unreadable":
                    os.chmod(lock, 0o000)
                with lawnotes.with_file_lock(lock, **LOCK_OPTS) as assert_owned:
                    assert_owned()
                    owner = json.loads(_read_text(lock))
                    self.assertEqual(owner["pid"], os.getpid())
                    self.assertEqual(owner["hostname"], socket.gethostname())
                    self.assertRegex(owner["token"], r"^[0-9a-f]{24}$")
                self.assertFalse(os.path.lexists(lock))

    def test_reclaims_expired_created_at_and_dead_local_pid(self):
        for kind in ("expired_createdAt", "dead_local_pid"):
            with self.subTest(kind=kind):
                lock = os.path.join(self.dir, f".{kind}.lock")
                payload = {
                    "pid": DEAD_PID if kind == "dead_local_pid" else os.getpid(),
                    "token": "previous-owner",
                    "createdAt": int(time.time() * 1000) - (60_000 if kind == "expired_createdAt" else 0),
                    "hostname": socket.gethostname(),
                }
                with open(lock, "w", encoding="utf-8") as f:
                    json.dump(payload, f)
                with lawnotes.with_file_lock(lock, **LOCK_OPTS) as assert_owned:
                    assert_owned()
                    owner = json.loads(_read_text(lock))
                    self.assertEqual(owner["pid"], os.getpid())
                    self.assertNotEqual(owner["token"], payload["token"])
                self.assertFalse(os.path.lexists(lock))

    def test_leaves_fresh_empty_and_remote_locks_alone(self):
        cases = {
            "empty": "",
            "remote_dead_pid": json.dumps({
                "pid": DEAD_PID,
                "token": "remote-owner",
                "createdAt": int(time.time() * 1000),
                "hostname": f"{socket.gethostname()}-remote",
            }),
        }
        for kind, contents in cases.items():
            with self.subTest(kind=kind):
                lock = os.path.join(self.dir, f".{kind}.lock")
                with open(lock, "w", encoding="utf-8") as f:
                    f.write(contents)
                with self.assertRaises(OSError) as ctx:
                    with lawnotes.with_file_lock(lock, timeout_ms=120, stale_ms=30_000):
                        self.fail(f"acquired a fresh {kind} lock")
                self.assertEqual(ctx.exception.errno, errno.ETIMEDOUT)
                self.assertEqual(_read_text(lock), contents)

    def test_refuses_symlink_directory_and_fifo_at_lock_path(self):
        target = os.path.join(self.dir, "untouched.md")
        with open(target, "w", encoding="utf-8") as f:
            f.write("untouched")
        _age_file(target, 60)

        # Valid symlink
        sym = os.path.join(self.dir, ".sym.lock")
        os.symlink(target, sym)
        with self.assertRaises(OSError) as ctx:
            with lawnotes.with_file_lock(sym, **LOCK_OPTS):
                self.fail("acquired symlink lock")
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertTrue(os.path.islink(sym))
        self.assertEqual(_read_text(target), "untouched")

        # Dangling symlink
        dangling = os.path.join(self.dir, ".dangling.lock")
        os.symlink(os.path.join(self.dir, "does-not-exist"), dangling)
        with self.assertRaises(OSError) as ctx:
            with lawnotes.with_file_lock(dangling, **LOCK_OPTS):
                self.fail("acquired dangling symlink lock")
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertTrue(os.path.islink(dangling))

        # Directory at lock path
        lock_dir = os.path.join(self.dir, ".dir.lock")
        os.mkdir(lock_dir)
        with self.assertRaises(OSError) as ctx:
            with lawnotes.with_file_lock(lock_dir, **LOCK_OPTS):
                self.fail("acquired directory lock")
        self.assertEqual(ctx.exception.errno, errno.EPERM)
        self.assertNotIn("symlink", str(ctx.exception))
        self.assertTrue(os.path.isdir(lock_dir))

        # FIFO at lock path (must never block or unlink)
        fifo = os.path.join(self.dir, ".fifo.lock")
        os.mkfifo(fifo)
        with self.assertRaises(OSError) as ctx:
            with lawnotes.with_file_lock(fifo, **LOCK_OPTS):
                self.fail("acquired fifo lock")
        self.assertEqual(ctx.exception.errno, errno.EPERM)
        self.assertNotIn("symlink", str(ctx.exception))
        self.assertTrue(stat.S_ISFIFO(os.lstat(fifo).st_mode))

    def test_failed_lock_payload_write_or_fsync_cleans_up_orphan_lock(self):
        for fail_fn in ("write", "fsync"):
            with self.subTest(fail_fn=fail_fn):
                lock = os.path.join(self.dir, f".fail-{fail_fn}.lock")
                with mock.patch.object(os, fail_fn, side_effect=OSError(errno.ENOSPC, "No space left")):
                    with self.assertRaises(OSError) as ctx:
                        with lawnotes.with_file_lock(lock, **LOCK_OPTS):
                            self.fail("entered lock body after payload failure")
                self.assertEqual(ctx.exception.errno, errno.ENOSPC)
                self.assertFalse(os.path.lexists(lock))
                # Immediate re-acquire succeeds without waiting for stale timeout.
                with lawnotes.with_file_lock(lock, **LOCK_OPTS) as assert_owned:
                    assert_owned()
                self.assertFalse(os.path.lexists(lock))

    def test_missing_posix_lock_flags_fails_fast_with_enotsup(self):
        lock = lawnotes.note_lock_path(self.note)
        for flag in ("O_NOFOLLOW", "O_NONBLOCK"):
            with self.subTest(flag=flag):
                with mock.patch.object(os, flag, 0):
                    with self.assertRaises(OSError) as ctx:
                        with lawnotes.with_file_lock(lock, **LOCK_OPTS):
                            self.fail("acquired lock without required POSIX flag")
                self.assertEqual(ctx.exception.errno, errno.ENOTSUP)
                self.assertFalse(os.path.lexists(lock))

    def test_new_note_respects_umask_and_existing_note_preserves_mode(self):
        fresh = os.path.join(self.dir, "Tort", "Fresh.md")
        probe = os.path.join(self.dir, "Tort", "UmaskProbe.md")
        with open(probe, "w", encoding="utf-8") as f:
            f.write("probe\n")
        expected_umask_mode = stat.S_IMODE(os.stat(probe).st_mode)

        b = lawnotes.Buffer(fresh)
        b.insert("brand new")
        b.save()
        self.assertEqual(stat.S_IMODE(os.stat(fresh).st_mode), expected_umask_mode)

        # Tighten permissions on existing note and confirm save preserves them via fchmod.
        os.chmod(fresh, 0o600)
        b.insert(" updated")
        b.save()
        self.assertEqual(stat.S_IMODE(os.stat(fresh).st_mode), 0o600)

    def test_ownership_loss_in_place_raises_estale_and_preserves_stolen_lock(self):
        lock = lawnotes.note_lock_path(self.note)
        replacement = None
        with self.assertRaises(OSError) as ctx:
            with lawnotes.with_file_lock(lock, **LOCK_OPTS) as assert_owned:
                owner = json.loads(_read_text(lock))
                owner["token"] = "replacement"
                replacement = json.dumps(owner, separators=(",", ":"))
                with open(lock, "w", encoding="utf-8") as f:
                    f.write(replacement)
                assert_owned()
        self.assertEqual(ctx.exception.errno, errno.ESTALE)
        self.assertEqual(_read_text(lock), replacement)

    def test_buffer_save_refuses_overwrite_when_lock_stolen_before_replace(self):
        with open(self.note, "w", encoding="utf-8") as f:
            f.write("original\n")
        b = lawnotes.Buffer(self.note)
        b.insert("unsaved ")
        stolen_payload = {}

        def steal_lock(_target, _tmp, lock_path):
            owner = json.loads(_read_text(lock_path))
            owner["token"] = "replacement-save"
            data = json.dumps(owner, separators=(",", ":"))
            stolen_payload["text"] = data
            with open(lock_path, "w", encoding="utf-8") as f:
                f.write(data)

        with self.assertRaises(OSError) as ctx:
            b.save(lock_timeout_ms=200, before_replace=steal_lock)
        self.assertEqual(ctx.exception.errno, errno.ESTALE)
        # Original file untouched, buffer stays dirty with user text, stolen lock intact, no temp left
        self.assertEqual(_read_text(self.note), "original\n")
        self.assertTrue(b.dirty)
        self.assertEqual(b.path, self.note)
        self.assertEqual(b.lines, ["unsaved original"])
        lock_path = lawnotes.note_lock_path(self.note)
        self.assertEqual(_read_text(lock_path), stolen_payload["text"])
        leftover_temps = [n for n in os.listdir(os.path.dirname(self.note)) if "saving~" in n]
        self.assertEqual(leftover_temps, [])

    def test_buffer_save_conflict_path_also_refuses_when_lock_stolen(self):
        with open(self.note, "w", encoding="utf-8") as f:
            f.write("v1\n")
        b = lawnotes.Buffer(self.note)
        time.sleep(0.02)
        with open(self.note, "w", encoding="utf-8") as f:
            f.write("v2 external\n")
        b.insert("my draft ")
        stolen_payload = {}

        def steal_lock(_target, _tmp, lock_path):
            owner = json.loads(_read_text(lock_path))
            owner["token"] = "replacement-conflict"
            data = json.dumps(owner, separators=(",", ":"))
            stolen_payload["text"] = data
            with open(lock_path, "w", encoding="utf-8") as f:
                f.write(data)

        with self.assertRaises(OSError) as ctx:
            b.save(lock_timeout_ms=200, before_replace=steal_lock)
        self.assertEqual(ctx.exception.errno, errno.ESTALE)
        self.assertTrue(b.dirty)
        self.assertEqual(b.path, self.note)
        self.assertEqual(_read_text(self.note), "v2 external\n")
        entries = os.listdir(os.path.dirname(self.note))
        self.assertFalse([n for n in entries if "conflict" in n])
        self.assertFalse([n for n in entries if "saving~" in n])
        self.assertEqual(_read_text(lawnotes.note_lock_path(self.note)), stolen_payload["text"])

    def test_multiple_conflicts_in_same_second_do_not_clobber_each_other(self):
        with open(self.note, "w", encoding="utf-8") as f:
            f.write("v1\n")
        b1 = lawnotes.Buffer(self.note)
        b2 = lawnotes.Buffer(self.note)
        time.sleep(0.02)
        with open(self.note, "w", encoding="utf-8") as f:
            f.write("v2 external\n")
        b1.insert("one ")
        b2.insert("two ")
        msg1 = b1.save()
        msg2 = b2.save()
        self.assertIsNotNone(msg1)
        self.assertIsNotNone(msg2)
        self.assertNotEqual(b1.path, b2.path)
        self.assertEqual(_read_text(self.note), "v2 external\n")
        self.assertEqual(_read_text(b1.path), "one v1\n")
        self.assertEqual(_read_text(b2.path), "two v1\n")

    def test_buffer_save_timeout_preserves_dirty_buffer_and_target(self):
        with open(self.note, "w", encoding="utf-8") as f:
            f.write("server version\n")
        b = lawnotes.Buffer(self.note)
        b.insert("my draft ")
        lock_path = lawnotes.note_lock_path(self.note)
        holder_payload = json.dumps({
            "pid": os.getpid(),
            "token": "other-holder",
            "createdAt": int(time.time() * 1000),
            "hostname": socket.gethostname(),
        }, separators=(",", ":"))
        with open(lock_path, "w", encoding="utf-8") as f:
            f.write(holder_payload)

        with self.assertRaises(OSError) as ctx:
            b.save(lock_timeout_ms=120)
        self.assertEqual(ctx.exception.errno, errno.ETIMEDOUT)
        self.assertTrue(b.dirty)
        self.assertEqual(b.path, self.note)
        self.assertEqual(b.lines, ["my draft server version"])
        self.assertEqual(_read_text(self.note), "server version\n")
        self.assertEqual(_read_text(lock_path), holder_payload)

    def test_safe_save_surfaces_clean_status_on_lock_timeout(self):
        with open(self.note, "w", encoding="utf-8") as f:
            f.write("initial\n")
        app = lawnotes.App.__new__(lawnotes.App)
        app.buf = lawnotes.Buffer(self.note)
        app.buf.insert("important edit ")
        app.save_failed = False
        app.recovery_path = None
        app.msg = ""
        app.msg_until = 0.0
        app.theme = "default"
        app._cases = (0.0, None, None)

        lock_path = lawnotes.note_lock_path(self.note)
        with open(lock_path, "w", encoding="utf-8") as f:
            json.dump({
                "pid": os.getpid(),
                "token": "busy-holder",
                "createdAt": int(time.time() * 1000),
                "hostname": socket.gethostname(),
            }, f)

        orig_save = lawnotes.Buffer.save
        try:
            lawnotes.Buffer.save = lambda self_buf: orig_save(self_buf, lock_timeout_ms=80)
            ok = app.safe_save()
        finally:
            lawnotes.Buffer.save = orig_save

        self.assertFalse(ok)
        self.assertTrue(app.save_failed)
        self.assertTrue(app.buf.dirty)
        self.assertEqual(app.buf.lines, ["important edit initial"])
        self.assertIn("SAVE FAILED", app.msg)
        self.assertIn("busy", app.msg.lower())
        self.assertTrue(app.recovery_path and os.path.isfile(app.recovery_path))
        self.assertEqual(_read_text(app.recovery_path), "important edit initial\n")

    def test_external_change_during_save_creates_conflict_copy(self):
        with open(self.note, "w", encoding="utf-8") as f:
            f.write("v1\n")
        b = lawnotes.Buffer(self.note)
        b.insert("lawnotes ")

        def mutate_target_mid_save(target, _tmp, _lock_path):
            time.sleep(0.02)
            with open(target, "w", encoding="utf-8") as f:
                f.write("external v2\n")

        msg = b.save(before_replace=mutate_target_mid_save)
        self.assertIsNotNone(msg)
        self.assertIn("changed elsewhere", msg)
        self.assertEqual(_read_text(self.note), "external v2\n")
        self.assertNotEqual(b.path, self.note)
        self.assertEqual(_read_text(b.path), "lawnotes v1\n")
        self.assertFalse(os.path.lexists(lawnotes.note_lock_path(self.note)))

    def test_lock_files_hidden_from_list_notes(self):
        notes_root = tempfile.mkdtemp(dir=TMP)
        sub = os.path.join(notes_root, "Tort")
        os.makedirs(sub, exist_ok=True)
        note = os.path.join(sub, "Duty.md")
        with open(note, "w", encoding="utf-8") as f:
            f.write("# Duty\n")
        for hidden in (
            os.path.join(sub, ".Duty.md.lock"),
            os.path.join(notes_root, ".Root.md.lock"),
            os.path.join(sub, ".Duty.txt.lock"),
        ):
            with open(hidden, "w", encoding="utf-8") as f:
                f.write("{}")

        app = lawnotes.App.__new__(lawnotes.App)
        orig_dir = lawnotes.NOTES_DIR
        try:
            lawnotes.NOTES_DIR = notes_root
            listed = app.list_notes()
        finally:
            lawnotes.NOTES_DIR = orig_dir

        rels = [rel for _, rel, _ in listed]
        self.assertEqual(rels, [os.path.join("Tort", "Duty.md")])


class CrossProcessInteropTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=TMP)
        self.note = os.path.join(self.dir, "Tort", "Duty.md")
        os.makedirs(os.path.dirname(self.note), exist_ok=True)
        with open(self.note, "w", encoding="utf-8") as f:
            f.write("base\n")

    def test_concurrent_save_with_python_peer_using_node_wire_protocol(self):
        """A second OS process holds `.Duty.md.lock` using Node's exact JSON format, writes
        its own edit, and releases; Law Notes waits for the lock and saves a conflict copy."""
        buf = lawnotes.Buffer(self.note)
        buf.insert("lawnotes ")

        lock_path = lawnotes.note_lock_path(self.note)
        ready_file = os.path.join(self.dir, "peer-ready")
        peer_code = (
            "import json, os, secrets, socket, sys, time\n"
            "note, lock, ready = sys.argv[1], sys.argv[2], sys.argv[3]\n"
            "fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0), 0o600)\n"
            "payload = json.dumps({'pid': os.getpid(), 'token': secrets.token_hex(12), "
            "'createdAt': int(time.time() * 1000), 'hostname': socket.gethostname()}, separators=(',', ':')).encode()\n"
            "os.write(fd, payload); os.fsync(fd); os.close(fd)\n"
            "open(ready, 'w').close()\n"
            "time.sleep(0.18)\n"
            "tmp = note + '.peer.tmp'\n"
            "with open(tmp, 'w', encoding='utf-8') as f:\n"
            "    f.write('peer edit\\n'); f.flush(); os.fsync(f.fileno())\n"
            "os.replace(tmp, note)\n"
            "os.unlink(lock)\n"
        )
        proc = subprocess.Popen([sys.executable, "-c", peer_code, self.note, lock_path, ready_file])
        try:
            deadline = time.monotonic() + 5.0
            while not os.path.exists(ready_file):
                self.assertLess(time.monotonic(), deadline, "peer never acquired lock")
                time.sleep(0.01)

            started = time.monotonic()
            msg = buf.save(lock_timeout_ms=5000)
            elapsed = time.monotonic() - started
        finally:
            proc.wait(timeout=5)

        self.assertEqual(proc.returncode, 0)
        self.assertGreaterEqual(elapsed, 0.10)  # actually waited on peer's lock
        self.assertIsNotNone(msg)
        self.assertIn("changed elsewhere", msg)
        self.assertEqual(_read_text(self.note), "peer edit\n")
        self.assertNotEqual(buf.path, self.note)
        self.assertEqual(_read_text(buf.path), "lawnotes base\n")
        self.assertFalse(os.path.lexists(lock_path))

    def test_versal_node_server_real_wire_interoperability(self):
        """Real Node <-> Python end-to-end test against Versal's `server/src/notes.js` + `atomic.js`."""
        node = shutil.which("node")
        server_src = _find_versal_server_src()
        if not node or not server_src:
            self.skipTest("node or Versal server/src checkout not present (set VERSAL_SERVER_SRC)")
        compat, reason = _probe_versal_server_compat(node, server_src)
        if not compat:
            self.skipTest(reason)

        notes_js = os.path.join(server_src, "notes.js")
        atomic_js = os.path.join(server_src, "atomic.js")

        # 1) Versal saveNote holds lock first -> writes -> releases; Law Notes waits and saves conflict copy.
        buf = lawnotes.Buffer(self.note)
        base_mtime_ns = str(buf.disk_mtime)
        buf.insert("lawnotes ")

        ready1 = os.path.join(self.dir, "node-ready-1")
        node_script_1 = (
            f"import {{ writeFileSync }} from 'node:fs';\n"
            f"import {{ saveNote }} from {json.dumps(notes_js)};\n"
            "const [root, rel, text, baseMtime, ready] = process.argv.slice(1);\n"
            "const res = await saveNote(root, rel, text, baseMtime, new Date(), {\n"
            "  beforeRename: async () => {\n"
            "    writeFileSync(ready, '1');\n"
            "    await new Promise(r => setTimeout(r, 180));\n"
            "  },\n"
            "});\n"
            "console.log(JSON.stringify(res));\n"
        )
        proc = subprocess.Popen(
            [node, "--input-type=module", "-e", node_script_1,
             self.dir, "Tort/Duty.md", "versal edit\n", base_mtime_ns, ready1],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            deadline = time.monotonic() + 5.0
            while not os.path.exists(ready1):
                if proc.poll() is not None:
                    self.fail(f"node saveNote exited early: {proc.stderr.read()}")
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.01)

            msg = buf.save(lock_timeout_ms=5000)
            out, err = proc.communicate(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()

        self.assertEqual(proc.returncode, 0, err)
        node_res = json.loads(out.strip())
        self.assertNotIn("conflict", node_res)
        self.assertIsNotNone(msg)
        self.assertIn("changed elsewhere", msg)
        self.assertEqual(_read_text(self.note), "versal edit\n")
        self.assertEqual(_read_text(buf.path), "lawnotes base\n")
        self.assertFalse(os.path.lexists(lawnotes.note_lock_path(self.note)))

        # 2) Law Notes holds lock first -> writes -> releases; Versal saveNote waits and writes conflict copy.
        note2 = os.path.join(self.dir, "Tort", "Breach.md")
        with open(note2, "w", encoding="utf-8") as f:
            f.write("initial breach\n")
        buf2 = lawnotes.Buffer(note2)
        base2_mtime_ns = str(buf2.disk_mtime)
        buf2.insert("lawnotes ")

        py_holding = threading.Event()
        py_result = {}

        def py_save():
            def hold(_target, _tmp, _lock):
                py_holding.set()
                time.sleep(0.20)
            py_result["msg"] = buf2.save(lock_timeout_ms=5000, before_replace=hold)

        t = threading.Thread(target=py_save)
        t.start()
        self.assertTrue(py_holding.wait(timeout=5.0))

        node_script_2 = (
            f"import {{ saveNote }} from {json.dumps(notes_js)};\n"
            "const [root, rel, text, baseMtime] = process.argv.slice(1);\n"
            "const res = await saveNote(root, rel, text, baseMtime);\n"
            "console.log(JSON.stringify(res));\n"
        )
        r = subprocess.run(
            [node, "--input-type=module", "-e", node_script_2,
             self.dir, "Tort/Breach.md", "versal breach\n", base2_mtime_ns],
            capture_output=True, text=True, timeout=10,
        )
        t.join(timeout=5)
        self.assertFalse(t.is_alive(), "Law Notes save thread did not finish")
        self.assertEqual(r.returncode, 0, r.stderr)
        res2 = json.loads(r.stdout.strip())
        self.assertIsNone(py_result["msg"])
        self.assertIn("conflict", res2)
        self.assertEqual(_read_text(note2), "lawnotes initial breach\n")
        conflict_file = os.path.join(os.path.dirname(note2), res2["conflict"])
        self.assertEqual(_read_text(conflict_file), "versal breach\n")
        self.assertFalse(os.path.lexists(lawnotes.note_lock_path(note2)))

        # 3) Node withFileLock respects Python's active lock and times out cleanly without touching it.
        lock3 = os.path.join(os.path.realpath(self.dir), ".Mutual.md.lock")
        with lawnotes.with_file_lock(lock3, **LOCK_OPTS) as assert_owned:
            before_lock = _read_text(lock3)
            node_script_3 = (
                f"import {{ withFileLock }} from {json.dumps(atomic_js)};\n"
                "const [lockPath] = process.argv.slice(1);\n"
                "try {\n"
                "  await withFileLock(lockPath, async () => {}, { timeoutMs: 120, staleMs: 30000 });\n"
                "  console.log('ACQUIRED');\n"
                "} catch (e) {\n"
                "  console.log(e.code || e.message);\n"
                "}\n"
            )
            r3 = subprocess.run(
                [node, "--input-type=module", "-e", node_script_3, lock3],
                capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(r3.returncode, 0, r3.stderr)
            self.assertEqual(r3.stdout.strip(), "ETIMEDOUT")
            assert_owned()
            self.assertEqual(_read_text(lock3), before_lock)
        self.assertFalse(os.path.lexists(lock3))


if __name__ == "__main__":
    unittest.main()
