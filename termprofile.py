"""Keep Terminal.app's Law Notes profile synced without importing duplicate copies.

When macOS opens a `.terminal` file (`open "Law Notes.terminal"`), Terminal checks for an
existing profile whose settings match AND whose name equals the file's stem ("Law Notes").
If a release changes the profile (e.g. its command or key bindings) while an older "Law Notes"
profile is still saved in `com.apple.Terminal.plist`, Terminal imports "Law Notes 1", then
"Law Notes 2", "Law Notes 3", ... on every subsequent open because "Law Notes 1" has the right
settings under the wrong name.

When Terminal.app is not running, this module updates our saved "Law Notes" profile in place
and removes owned numbered duplicates ("Law Notes 1", "Law Notes 2", ...). When Terminal.app
is running (so it holds its profiles in memory), it never edits the plist; instead, if an
owned duplicate already matches the current `.terminal` file, it opens a cached copy named
after that profile so Terminal reuses it instead of importing another copy.

Standard library only. Never touches a profile that isn't Law Notes' own, and never talks to
the live `com.apple.Terminal` defaults domain when running under a test HOME or with
LAWNOTES_TERMINAL_PLIST / LAWNOTES_NO_REGISTER set.
"""
import os
import plistlib
import pwd
import re
import subprocess
import sys
import tempfile

IGNORE_KEYS = frozenset({"name", "type", "ProfileCurrentVersion"})
_INVALID_XML_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_XML_TEXT_TAG = re.compile(r"(<(?:string|key)>)(.*?)(</(?:string|key)>)", re.DOTALL)


def load_plist_bytes(data):
    """Parse a binary or XML plist, preserving raw control chars (Escape, CR) in XML strings."""
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise ValueError("empty plist data")
    if data.startswith(b"bplist00"):
        obj = plistlib.loads(data)
    else:
        text = data.decode("utf-8")
        if _INVALID_XML_CTRL.search(text) or "\r" in text:
            prefix = "__LAWNOTES_CTRL_"
            while prefix in text:
                prefix += "_"
            cleaned = _XML_TEXT_TAG.sub(
                lambda m: m.group(1) + m.group(2).replace("\r", f"{prefix}0D__") + m.group(3),
                text,
            )
            cleaned = _INVALID_XML_CTRL.sub(lambda m: f"{prefix}{ord(m.group(0)):02X}__", cleaned)
            obj = plistlib.loads(cleaned.encode("utf-8"))
            token = re.compile(re.escape(prefix) + r"([0-9A-F]{2})__")

            def restore(val):
                if isinstance(val, str):
                    return token.sub(lambda m: chr(int(m.group(1), 16)), val)
                if isinstance(val, dict):
                    return {restore(k): restore(v) for k, v in val.items()}
                if isinstance(val, list):
                    return [restore(x) for x in val]
                return val

            obj = restore(obj)
        else:
            obj = plistlib.loads(data)
    if not isinstance(obj, dict):
        raise ValueError("plist root is not a dictionary")
    return obj


def load_plist_file(path):
    with open(path, "rb") as f:
        return load_plist_bytes(f.read())


def prefs_path():
    override = os.environ.get("LAWNOTES_TERMINAL_PLIST")
    if override:
        return os.path.expanduser(override)
    return os.path.join(os.path.expanduser("~"), "Library", "Preferences", "com.apple.Terminal.plist")


def _real_user_home():
    try:
        return os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir)
    except (KeyError, OSError):
        return None


def is_live_user_plist(path=None):
    """True if `path` resolves to the real user's ~/Library/Preferences/com.apple.Terminal.plist."""
    real_home = _real_user_home()
    if not real_home:
        return False
    target = prefs_path() if path is None else path
    live = os.path.join(real_home, "Library", "Preferences", "com.apple.Terminal.plist")
    return os.path.realpath(target) == os.path.realpath(live)


def use_defaults_domain():
    """True only when targeting the real user's live macOS Terminal preferences."""
    if sys.platform != "darwin":
        return False
    if os.environ.get("LAWNOTES_TERMINAL_PLIST") or os.environ.get("LAWNOTES_NO_REGISTER"):
        return False
    real_home = _real_user_home()
    return bool(real_home) and os.path.realpath(os.path.expanduser("~")) == real_home


def terminal_is_running():
    """Whether Terminal.app is currently running (never uses AppleScript/GUI automation)."""
    override = os.environ.get("LAWNOTES_TERMINAL_RUNNING")
    if override is not None:
        return override.strip().lower() in ("1", "true", "yes")
    if not use_defaults_domain():
        return False
    try:
        r = subprocess.run(["ps", "-axo", "comm="], capture_output=True, text=True, timeout=5)
        if r.returncode != 0:
            return True  # fail safe: assume running so we don't clobber live preferences
        return any(line.strip().endswith("/Terminal.app/Contents/MacOS/Terminal") for line in r.stdout.splitlines())
    except (OSError, subprocess.SubprocessError):
        return True


def read_terminal_prefs():
    """Read Terminal preferences: dict (empty {} if absent), or None if unreadable/corrupt."""
    if use_defaults_domain():
        try:
            r = subprocess.run(["defaults", "export", "com.apple.Terminal", "-"],
                               capture_output=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            return None
        if r.returncode != 0:
            return {} if not os.path.exists(prefs_path()) else None
        if not r.stdout:
            return {}
        data = r.stdout
        if not data.startswith(b"bplist00"):
            try:
                conv = subprocess.run(["plutil", "-convert", "binary1", "-o", "-", "-"],
                                      input=data, capture_output=True, timeout=5)
                if conv.returncode == 0 and conv.stdout:
                    data = conv.stdout
            except (OSError, subprocess.SubprocessError):
                pass
        try:
            return load_plist_bytes(data)
        except Exception:
            return None

    path = prefs_path()
    if not os.path.lexists(path):
        return {}
    if os.path.islink(path) or not os.path.isfile(path):
        return None
    try:
        return load_plist_file(path)
    except Exception:
        return None


def write_terminal_prefs(prefs, check_running=True):
    """Write Terminal preferences as a binary plist (preserving Escape and CR in keyMapBoundKeys)."""
    try:
        blob = plistlib.dumps(prefs, fmt=plistlib.FMT_BINARY)
    except Exception:
        return False

    if use_defaults_domain():
        tmp = None
        try:
            fd, tmp = tempfile.mkstemp(prefix="lawnotes-terminal-", suffix=".plist")
            with os.fdopen(fd, "wb") as f:
                f.write(blob)
            if check_running and terminal_is_running():
                return False
            r = subprocess.run(["defaults", "import", "com.apple.Terminal", tmp],
                               capture_output=True, timeout=5)
            return r.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
        finally:
            if tmp and os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    path = prefs_path()
    if not os.environ.get("LAWNOTES_TERMINAL_PLIST") and is_live_user_plist(path):
        return False  # never bypass cfprefsd or write to the real user's live plist in file mode
    parent = os.path.dirname(path) or "."
    tmp = None
    try:
        os.makedirs(parent, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=parent, prefix=".com.apple.Terminal.", suffix=".tmp")
        with os.fdopen(fd, "wb") as f:
            f.write(blob)
        os.replace(tmp, path)
        tmp = None
        return True
    except OSError:
        return False
    finally:
        if tmp and os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def is_our_command(cmd, expected_command=None):
    """True only if CommandString belongs to Law Notes (current wrapper or legacy v1.0 command)."""
    if not isinstance(cmd, str) or not cmd:
        return False
    if expected_command and cmd == expected_command:
        return True
    stripped = cmd.strip().strip("'\"")
    if stripped.endswith("/lawnotes/lawnotes-window"):
        return True
    if expected_command:
        root = os.path.dirname(expected_command)
        if root:
            legacy = os.path.join(root, "current", "lawnotes")
            if legacy in cmd and "--here" in cmd:
                return True
    if "/lawnotes/current/lawnotes" in cmd and "--here" in cmd:
        return True
    return False


def is_our_profile(entry, expected_command=None):
    return isinstance(entry, dict) and is_our_command(entry.get("CommandString"), expected_command)


def duplicate_number(name, base_name):
    """Return N for '<base_name> N' (or '<base_name> CLI N'), else None."""
    if not isinstance(name, str) or not base_name:
        return None
    m = re.fullmatch(re.escape(base_name) + r"(?: CLI)? (\d+)", name)
    return int(m.group(1)) if m else None


def profiles_match(stored, desired):
    """Whether a stored Terminal profile matches the `.terminal` file's effective settings."""
    if not isinstance(stored, dict) or not isinstance(desired, dict):
        return False
    stored_ver = stored.get("ProfileCurrentVersion")
    desired_ver = desired.get("ProfileCurrentVersion")
    if isinstance(stored_ver, (int, float)) and isinstance(desired_ver, (int, float)):
        if stored_ver < desired_ver:
            return False
    stored_eff = {k: v for k, v in stored.items() if k not in IGNORE_KEYS}
    desired_eff = {k: v for k, v in desired.items() if k not in IGNORE_KEYS}
    return stored_eff == desired_eff


def cleanup_cached_aliases(cache_dir, base_name, keep=None):
    if not cache_dir or not os.path.isdir(cache_dir):
        return
    try:
        names = os.listdir(cache_dir)
    except OSError:
        return
    for filename in names:
        if not filename.endswith(".terminal"):
            continue
        stem = filename[:-len(".terminal")]
        if stem == keep:
            continue
        if duplicate_number(stem, base_name) is not None:
            try:
                os.remove(os.path.join(cache_dir, filename))
            except OSError:
                pass


def write_cached_alias(profile_path, cache_dir, alias_name):
    """Write/reuse `<cache_dir>/<alias_name>.terminal` with the exact bytes of `profile_path`."""
    with open(profile_path, "rb") as f:
        data = f.read()
    os.makedirs(cache_dir, exist_ok=True)
    target = os.path.join(cache_dir, f"{alias_name}.terminal")
    try:
        if os.path.isfile(target) and not os.path.islink(target):
            with open(target, "rb") as f:
                if f.read() == data:
                    return target
    except OSError:
        pass
    fd, tmp = tempfile.mkstemp(dir=cache_dir, prefix=f".{alias_name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, target)
        tmp = None
    finally:
        if tmp and os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return target


def sync_profile(profile_path, cache_dir=None, terminal_running=None):
    """Sync Terminal's saved Law Notes profile and return the `.terminal` path to open.

    Returns dict: {"target": str, "changed": bool, "removed": list[str], "updated": str | None}.
    Never raises on corrupt or unwritable preferences; falls back to `profile_path`.
    """
    result = {"target": profile_path, "changed": False, "removed": [], "updated": None}
    try:
        desired = load_plist_file(profile_path)
    except Exception:
        return result

    if not use_defaults_domain() and not os.environ.get("LAWNOTES_TERMINAL_PLIST") and is_live_user_plist():
        return result

    base_name = os.path.splitext(os.path.basename(profile_path))[0]
    expected_command = desired.get("CommandString")
    prefs = read_terminal_prefs()
    if prefs is None:
        return result

    ws = prefs.get("Window Settings")
    if not isinstance(ws, dict):
        cleanup_cached_aliases(cache_dir, base_name)
        return result

    base_exists = base_name in ws
    base_entry = ws.get(base_name)
    base_is_ours = base_exists and is_our_profile(base_entry, expected_command)
    base_is_foreign = base_exists and not base_is_ours

    our_dups = []
    for name, entry in ws.items():
        num = duplicate_number(name, base_name)
        if num is not None and is_our_profile(entry, expected_command):
            our_dups.append((num, name))
    our_dups.sort()

    protected = {
        v for v in (prefs.get("Default Window Settings"), prefs.get("Startup Window Settings"))
        if isinstance(v, str)
    }
    running = terminal_is_running() if terminal_running is None else bool(terminal_running)

    if running:
        if base_is_ours and profiles_match(base_entry, desired):
            cleanup_cached_aliases(cache_dir, base_name)
            return result
        for _, dup_name in our_dups:
            if profiles_match(ws[dup_name], desired):
                if cache_dir:
                    try:
                        result["target"] = write_cached_alias(profile_path, cache_dir, dup_name)
                        cleanup_cached_aliases(cache_dir, base_name, keep=dup_name)
                    except OSError:
                        pass
                return result
        return result

    # Terminal is not running: safe to update our saved profile in place and remove duplicates.
    canonical_name = base_name if not base_is_foreign else (our_dups[0][1] if our_dups else None)
    if canonical_name is None:
        return result

    dups_to_remove = [name for _, name in our_dups if name != canonical_name and name not in protected]
    has_canonical = canonical_name in ws
    if not has_canonical and not dups_to_remove:
        cleanup_cached_aliases(cache_dir, base_name)
        return result

    needs_update = (not has_canonical) or (not profiles_match(ws[canonical_name], desired))
    if needs_update or dups_to_remove:
        new_prefs = dict(prefs)
        new_ws = dict(ws)
        for name in dups_to_remove:
            del new_ws[name]
        if needs_update:
            entry = dict(desired)
            entry["name"] = canonical_name
            entry["type"] = "Window Settings"
            new_ws[canonical_name] = entry
        new_prefs["Window Settings"] = new_ws
        if not write_terminal_prefs(new_prefs):
            return result
        result["changed"] = True
        result["removed"] = dups_to_remove
        if needs_update:
            result["updated"] = canonical_name

    if canonical_name == base_name:
        cleanup_cached_aliases(cache_dir, base_name)
        return result

    if cache_dir:
        try:
            result["target"] = write_cached_alias(profile_path, cache_dir, canonical_name)
            cleanup_cached_aliases(cache_dir, base_name, keep=canonical_name)
        except OSError:
            pass
    return result


def prepare_open(profile_path, cache_dir=None, terminal_running=None):
    """Return the `.terminal` path to pass to `open`, syncing preferences when safe."""
    try:
        return sync_profile(profile_path, cache_dir=cache_dir, terminal_running=terminal_running)["target"]
    except Exception:
        return profile_path
