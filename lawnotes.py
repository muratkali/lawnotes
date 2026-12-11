#!/usr/bin/env python3
"""
lawnotes — a small terminal editor for law notes (Law Notes CLI).

    lawnotes                 open Law Notes CLI (inside herdr: in a "Notes" tab)
    lawnotes Tort/Duty       open or create Tort/Duty.md in your notes folder
    lawnotes --help          all launcher options (update, rollback, uninstall…)

Installed copies update themselves once a day to the newest signed release that
passes its self-test (set LAWNOTES_NO_UPDATE=1 to stop that). See update.py.

Notes are plain Markdown kept in ~/Law Notes, or the folder chosen when installing (set
LAWNOTES_DIR to use another for one run; see notesdir.py), linked to iCloud Drive when that
is on. Version history is kept on this Mac only, in
~/Library/Application Support/lawnotes/history.git.
Changes autosave a few seconds after you stop typing, and on quit.

Use Folder/Name when creating a note (e.g. Contract/Offer) to file it in a folder.
Misspelt words are highlighted using the macOS spell checker (British English;
set LAWNOTES_LANG=en_US to change, LAWNOTES_SPELL=0 to turn it off).

Keys (press ^G inside the editor for this list)
  ^G help        ^S save          ^O open note     ^N new note     ^Q save & quit
  ^F find (Enter again or F3 for the next match; Esc clears the highlight)
  Option+R find and replace, in this note or all notes (F4 also works)
  ^T insert template (case brief, IRAC, statute, essay plan, lecture)
  ^L outline — jump to a heading or a case mentioned in this note
  ^W spelling — fix the misspelt word with the correction the status bar shows
  Option+T themes — pick a colour theme, or make your own
  Shift+Enter   new line without a new bullet (Option+Enter also works)
  ^P search all notes   ^B case index (every case across all notes)
  ^R version history — restore an earlier version of this note
  Option+C revision cards — revise the cases in your notes (F7 also works)
  Option+X exam mode — timed essay, or a word limit kept in the note (F8 also works)
  Shift+arrows select   ^C copy   ^X cut   ^V paste (Mac clipboard); click to place the cursor
  ^K cut line    ^U paste lines   ^Z undo          ^Y redo
  ^A / ^E line start / end        Option/Ctrl+arrows move by word
  Tab completes a case name from your notes, or indents a bullet / adds spaces
  Shift-Tab outdents a bullet
"""
import bisect
import contextlib
import curses
import datetime
import difflib
import errno
import hashlib
import io
import json
import locale
import os
import re
import select
import shutil
import signal
if hasattr(signal, "SIGUSR1"):
    signal.signal(signal.SIGUSR1, signal.SIG_IGN)
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import traceback
import unicodedata
from collections import namedtuple
from functools import lru_cache

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))  # notesdir.py sits beside this file
import notesdir  # noqa: E402

VERSION = "1.7.0"
HELP_TITLE = "Help — Law Notes (beta)"
APP_DIR = os.path.dirname(os.path.realpath(__file__))
NOTES_DIR = notesdir.resolve()[0]  # LAWNOTES_DIR, else the folder chosen at install, else ~/UCL/notes if it exists, else ~/Law Notes
NOTE_EXTS = (".md", ".txt")


def is_note_name(name):
    return bool(name) and not name.startswith(".") and name.lower().endswith(NOTE_EXTS)
MAX_TEXT_WIDTH = 90
LEFT_PAD = 1  # columns of space before the text in each pane
AUTOSAVE_AFTER = 3  # seconds idle after a change
AUTOSAVE_MAX = 15   # ...or this long after the first unsaved change, even while typing
CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
CACHE_DIR = os.path.expanduser("~/.cache/lawnotes")
SPELL_LANG = os.environ.get("LAWNOTES_LANG", "en_GB")
SPELL_ON = os.environ.get("LAWNOTES_SPELL", "1") != "0"
SPELL_CYCLE = 3  # ^W tries this many suggestions in place before showing the full list
MOUSE_ON = os.environ.get("LAWNOTES_MOUSE", "1") != "0"
# Snapshots live in a private git store on this Mac, outside the notes folder, because the notes
# folder may be synced (iCloud Drive) and cloud sync corrupts git stores.
HISTORY_DIR = os.path.expanduser(os.environ.get("LAWNOTES_HISTORY", "~/Library/Application Support/lawnotes/history.git"))
ICLOUD_DIR = os.path.expanduser("~/Library/Mobile Documents/com~apple~CloudDocs")
HISTORY_BUNDLES = os.path.join(ICLOUD_DIR, "Law Notes History")  # weekly copy of each Mac's history
BUNDLE_EVERY = 7 * 24 * 3600
RUNNING_FILE = os.path.join(CACHE_DIR, "running.json")      # single instance: who has Law Notes open
REQUEST_FILE = os.path.join(CACHE_DIR, "open-request.json")  # the launcher asks the open editor to open a note
MESSAGE_FILE = os.path.join(CACHE_DIR, "update-message")     # written by update.py
# The self-contained Mac app (not the Terminal product) sets these three; unset, nothing below changes.
HELPERS_DIR = os.environ.get("LAWNOTES_HELPERS")             # folder of prebuilt helpers: never compile, never run swiftc
GIT_PATH = os.environ.get("LAWNOTES_GIT")                    # the git to use ("" = none), instead of searching PATH
IGNORE_UPDATE_MESSAGE = bool(os.environ.get("LAWNOTES_NO_UPDATE_MESSAGE"))  # that file belongs to the Terminal product
REPORT_NOTE = bool(os.environ.get("LAWNOTES_REPORT_NOTE"))   # tell the host window which note the active pane shows (OSC 7)
REPORT_TABS = bool(os.environ.get("LAWNOTES_REPORT_TABS"))   # tell the host window rich workspace tab state (OSC 7770)
SESSION_FILE = os.environ.get("LAWNOTES_SESSION", "")        # per-window command inbox for instant tab/study actions
POSITIONS_FILE = os.path.join(CACHE_DIR, "positions.json")   # where each note was left
ABBREV_FILE = os.path.join(NOTES_DIR, ".abbreviations.txt")  # in the notes folder, so it syncs
LOG_FILE = os.path.join(CACHE_DIR, "lawnotes.log")           # starts, exits and why, crashes
ICLOUD_LOGS = os.path.join(ICLOUD_DIR, "Law Notes Logs")     # the same log, one file per Mac
ESCAPE_WAIT = 250  # ms to wait for the rest of an escape sequence: through herdr or a busy Mac,
                   # a scroll event's ESC can arrive well before the rest (it closed the note list)
SNAPSHOT_EVERY = 600  # seconds between automatic snapshots while you work
# Only notes go into history: no PDFs or other files kept in the notes folder.
HISTORY_EXCLUDE = "*\n!*/\n!*.[mM][dD]\n!*.[tT][xX][tT]\n.*\n*~\n"
TUTORIAL_MODE = False


def tutorial_dir():
    return os.path.join(os.path.expanduser("~"), "Library", "Application Support", "lawnotes", "tutorial")


def tutorial_history_dir():
    return os.path.join(os.path.expanduser("~"), "Library", "Application Support", "lawnotes", "history-tutorial.git")


def tutorial_exports_dir():
    return os.path.join(os.path.expanduser("~"), "Library", "Application Support", "lawnotes", "tutorial-exports")


TUTORIAL_NOTES = {
    "Start Here — Tutorial.md": "\n".join([
        "# Duty of Care — Interactive Tutorial",
        "",
        "Welcome to **Law Notes**. Follow the live 7-step banner above to practise each study workflow safely in this isolated sandbox (your main notes are untouched).",
        "",
        "## 1. Edit & Autocomplete Cases",
        "Type a line below (for example: `Lord Atkin stated the neighbour principle in Donoghue`).",
        "Press `Tab` right after `Donoghue` to autocomplete the full case name and citation.",
        "",
        "## 2. Wikilinks & Backlinks",
        "Place your cursor on [[Tort/Donoghue v Stevenson]] and press `Option+L` to open it, or type `[[` anywhere to link a note.",
        "",
        "## 3. Outline, Case Index & OSCOLA",
        "- Press `^L` for the Outline or `^B` for the Case Index.",
        "- Spot the intentional OSCOLA slip below, press `Option+K`, and press `f` to fix it:",
        "  Donoghue v. Stevenson [1932] AC 562",
        "",
        "## 4. Split Panes, Command Palette & To-dos",
        "- Press `Option+D` to split side by side (`Option+W` closes a pane).",
        "- Press `Option+P` (or `Cmd+K` / `Cmd+Shift+P` in Mac app) for the Command Palette.",
        "- Press `Option+J` to review open tasks and press `x` on the item below:",
        "",
        "- [ ] Fix OSCOLA slip in Donoghue v. Stevenson [1932] AC 562",
        "- [x] Open the interactive Law Notes tutorial",
        "",
    ]),
    "Tort/Donoghue v Stevenson.md": "\n".join([
        "# Donoghue v Stevenson",
        "",
        "- **Citation:** [1932] AC 562 (HL)",
        "- **Facts:** Mrs Donoghue drank ginger beer from an opaque bottle containing a decomposed snail bought by a friend.",
        "- **Issue:** Does a manufacturer owe a duty of care to the ultimate consumer absent contract?",
        "- **Held:** Yes — Lord Atkin's neighbour principle established negligence liability in tort.",
        "- **Related:** Caparo Industries plc v Dickman [1990] 2 AC 605; [[Start Here — Tutorial]]",
        "",
    ]),
}


def _atomic_write_text(target, text, prefix=".saving-", suffix=".tmp", mode=None, fsync=True,
                       tutorial=False, root=None):
    root = NOTES_DIR if root is None else root
    if tutorial and (os.path.islink(target) or not _tutorial_path_safe(target, root)):
        raise PermissionError("Tutorial mode cannot save outside the tutorial folder")
    folder = os.path.dirname(target)
    os.makedirs(folder, exist_ok=True)
    if tutorial and (os.path.islink(folder) or not _tutorial_path_safe(folder, root)):
        raise PermissionError("Tutorial mode cannot save outside the tutorial folder")
    explicit_mode = None
    if mode is None:
        try:
            st = os.lstat(target)
            if not stat.S_ISLNK(st.st_mode):
                explicit_mode = stat.S_IMODE(st.st_mode)
        except OSError:
            pass
    else:
        explicit_mode = mode & 0o7777
    create_mode = 0o600 if explicit_mode is not None else 0o666
    open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    tmp = None
    fd = None
    for _ in range(64):
        cand = os.path.join(folder, f"{prefix}{os.urandom(8).hex()}{suffix}")
        try:
            fd = os.open(cand, open_flags, create_mode)
            tmp = cand
            break
        except FileExistsError:
            continue
    if fd is None or tmp is None:
        raise FileExistsError(errno.EEXIST, "Could not create unique temp file", folder)
    try:
        try:
            f = os.fdopen(fd, "w", encoding="utf-8")
        except BaseException:
            with contextlib.suppress(OSError):
                os.close(fd)
            raise
        with f:
            f.write(text)
            f.flush()
            if fsync:
                os.fsync(f.fileno())
        if tutorial and (os.path.islink(target) or not _tutorial_path_safe(tmp, root) or not _tutorial_path_safe(target, root)):
            raise PermissionError("Tutorial mode cannot save outside the tutorial folder")
        if explicit_mode is not None:
            os.chmod(tmp, explicit_mode)
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise


def _check_tutorial_target(root_real, rel):
    cur = root_real
    parts = [p for p in rel.replace("\\", "/").split("/") if p]
    for part in parts[:-1]:
        if part in (".", ".."):
            raise ValueError("tutorial path escapes sandbox")
        cur = os.path.join(cur, part)
        if os.path.islink(cur):
            raise ValueError("tutorial path escapes sandbox via symlink")
    target = os.path.join(cur, parts[-1])
    if os.path.islink(target):
        raise ValueError("tutorial path escapes sandbox via symlink")
    if os.path.realpath(target) != target or not os.path.realpath(target).startswith(root_real + os.sep):
        raise ValueError("tutorial path escapes sandbox")
    return target


def _tutorial_path_safe(path, root=None):
    root = NOTES_DIR if root is None else root
    if not path or not root or os.path.islink(root):
        return False
    root_abs = os.path.abspath(root)
    root_real = os.path.realpath(root)
    target_abs = os.path.abspath(path)
    target_real = os.path.realpath(path)
    if not (target_real == root_real or target_real.startswith(root_real + os.sep)):
        return False
    if target_abs == root_abs or target_abs.startswith(root_abs + os.sep):
        base, rel = root_abs, os.path.relpath(target_abs, root_abs)
    elif target_abs == root_real or target_abs.startswith(root_real + os.sep):
        base, rel = root_real, os.path.relpath(target_abs, root_real)
    else:
        return False
    if rel == ".":
        return not os.path.islink(base)
    cur = base
    for part in rel.split(os.sep):
        if part in ("", ".", ".."):
            return False
        cur = os.path.join(cur, part)
        if os.path.islink(cur):
            return False
    return True


def _canonical_rel_casing(root_dir, rel_slash):
    """Resolve rel_slash components against on-disk entries under root_dir for APFS case matching."""
    cur = root_dir
    parts = rel_slash.split("/")
    out = []
    for idx, part in enumerate(parts):
        if not part or part in (".", ".."):
            out.append(part)
            continue
        cand = os.path.join(cur, part)
        exact = None
        folded = None
        try:
            with os.scandir(cur) as it:
                entries = list(it)
            for entry in entries:
                if entry.name == part:
                    exact = entry.name
                    break
            if exact is None:
                part_cf = unicodedata.normalize("NFC", part).casefold()
                cand_lstat = None
                if os.path.lexists(cand):
                    try:
                        cand_lstat = os.lstat(cand)
                    except OSError:
                        cand_lstat = None
                for entry in entries:
                    if unicodedata.normalize("NFC", entry.name).casefold() != part_cf:
                        continue
                    if cand_lstat is not None:
                        try:
                            if os.path.samestat(os.lstat(entry.path), cand_lstat):
                                folded = entry.name
                                break
                        except OSError:
                            pass
                    if folded is None:
                        folded = entry.name
        except OSError:
            out.extend(parts[idx:])
            return "/".join(out)
        chosen = exact if exact is not None else (folded if folded is not None else part)
        out.append(chosen)
        cur = os.path.join(cur, chosen)
    return "/".join(out)


def _notes_target_rel(path, real_notes=None):
    """Return path's canonical on-disk location relative to NOTES_DIR, or None if outside."""
    real_notes = os.path.realpath(NOTES_DIR) if real_notes is None else real_notes
    real_path = os.path.realpath(path)
    if not os.path.exists(real_notes):
        rel = os.path.relpath(real_path, real_notes)
        return None if rel.startswith("..") or rel == "." else rel.replace(os.sep, "/")
    folder = os.path.dirname(real_path)
    while True:
        try:
            if os.path.samefile(folder, real_notes):
                rel = os.path.relpath(real_path, folder)
                if rel.startswith("..") or rel == ".":
                    return None
                return _canonical_rel_casing(real_notes, rel.replace(os.sep, "/"))
        except OSError:
            pass
        parent = os.path.dirname(folder)
        if parent == folder:
            return None
        folder = parent


def _safe_read_bytes(path, tutorial=False, root=None, max_bytes=None):
    root = NOTES_DIR if root is None else root
    if tutorial and (os.path.islink(path) or not _tutorial_path_safe(path, root)):
        raise PermissionError("Tutorial mode cannot read outside the tutorial folder")
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    if tutorial:
        flags |= getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "Not a regular file", path)
        chunks = []
        total = 0
        while True:
            want = 65536 if max_bytes is None else min(65536, max_bytes + 1 - total)
            try:
                chunk = os.read(fd, want)
            except OSError as e:
                if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    continue
                raise
            if not chunk:
                break
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise OSError(errno.EFBIG, "File too large", path)
            chunks.append(chunk)
        return b"".join(chunks), st
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def _safe_read_text(path, tutorial=False, root=None, max_bytes=2 * 1024 * 1024):
    data, _ = _safe_read_bytes(path, tutorial=tutorial, root=root, max_bytes=max_bytes)
    return data.decode("utf-8")


def _validate_tutorial_roots(check_history=False):
    root = tutorial_dir()
    app_dir = os.path.dirname(root)
    if os.path.islink(app_dir) or os.path.islink(root):
        raise ValueError("tutorial root cannot be a symlink")
    if os.path.exists(app_dir) and not os.path.isdir(app_dir):
        raise ValueError("tutorial root escapes sandbox")
    if not _tutorial_path_safe(root, app_dir):
        raise ValueError("tutorial root escapes sandbox")
    hist = None
    if check_history:
        hist = tutorial_history_dir()
        hist_parent = os.path.dirname(hist)
        default_real_hist = os.path.realpath(os.path.expanduser("~/Library/Application Support/lawnotes/history.git"))
        if (os.path.islink(hist_parent) or os.path.islink(hist)
                or not _tutorial_path_safe(hist, hist_parent)
                or os.path.realpath(hist) == default_real_hist):
            raise ValueError("tutorial history path escapes sandbox")
        exp = tutorial_exports_dir()
        exp_parent = os.path.dirname(exp)
        default_real_exports = os.path.realpath(os.path.expanduser("~/Downloads"))
        if (os.path.islink(exp_parent) or os.path.islink(exp)
                or not _tutorial_path_safe(exp, exp_parent)
                or os.path.realpath(exp) == default_real_exports):
            raise ValueError("tutorial exports path escapes sandbox")
    return root, hist


def seed_tutorial(reset=False):
    root, _ = _validate_tutorial_roots(check_history=True)
    os.makedirs(root, exist_ok=True)
    if os.path.islink(root) or os.path.islink(os.path.dirname(root)):
        raise ValueError("tutorial root cannot be a symlink")
    root_real = os.path.realpath(root)
    for rel, content in TUTORIAL_NOTES.items():
        path = _check_tutorial_target(root_real, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        path = _check_tutorial_target(root_real, rel)
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            st = None
        if st is not None and stat.S_ISLNK(st.st_mode):
            raise ValueError("tutorial path escapes sandbox via symlink")
        if reset or st is None:
            _atomic_write_text(
                path,
                content,
                prefix=".seed-",
                suffix=".tmp",
                mode=0o600,
                fsync=True,
                tutorial=True,
                root=root_real,
            )
    return root


def activate_tutorial_env(reset=False):
    global NOTES_DIR, HISTORY_DIR, EXPORT_DIR, ABBREV_FILE, THEMES_DIR, SETTINGS_FILE, REVISION_FILE, POSITIONS_FILE, TUTORIAL_MODE
    _validate_tutorial_roots(check_history=True)
    root = seed_tutorial(reset=reset)
    _, hist = _validate_tutorial_roots(check_history=True)
    NOTES_DIR = root
    HISTORY_DIR = hist
    EXPORT_DIR = tutorial_exports_dir()
    ABBREV_FILE = os.path.join(root, ".abbreviations.txt")
    THEMES_DIR = os.path.join(root, ".themes")
    SETTINGS_FILE = os.path.join(root, ".settings.json")
    REVISION_FILE = os.path.join(root, ".revision.json")
    POSITIONS_FILE = os.path.join(root, ".positions.json")
    TUTORIAL_MODE = True
    return os.path.join(root, "Start Here — Tutorial.md")


class TutorialTracker:
    STEPS = [
        ("edit", "Type in the note to start editing"),
        ("link", "Follow or type a [[wikilink]] (Option+L or [[)"),
        ("nav", "Open Outline (^L) or Case Index (^B)"),
        ("oscola", "Check OSCOLA (Option+K)"),
        ("split", "Split pane side by side (Option+D)"),
        ("palette", "Open Command Palette (Option+P / Cmd+K) or Search (^P)"),
        ("todos", "Open To-dos (Option+J)"),
    ]

    def __init__(self):
        self.completed = set()
        self.dismissed = False

    def mark(self, step_id):
        if any(s == step_id for s, _ in self.STEPS):
            self.completed.add(step_id)

    def progress(self):
        return len(self.completed), len(self.STEPS)

    def observe(self, key, lines=None, cy=0, cx=0, edited=False):
        if edited:
            self.mark("edit")
            if lines and 0 <= cy < len(lines) and "[[" in lines[cy][:cx]:
                self.mark("link")
        if key == "links":
            self.mark("link")
        elif key in ("\x0c", "\x02"):
            self.mark("nav")
        elif key in ("oscola", curses.KEY_F9):
            self.mark("oscola")
        elif key in ("split-right", "split-down"):
            self.mark("split")
        elif key in ("palette", "\x10"):
            self.mark("palette")
        elif key in ("todos", curses.KEY_F10):
            self.mark("todos")

    def banner(self):
        done, total = self.progress()
        if done >= total:
            return f" Tutorial complete ({done}/{total}) — your main notes stay untouched"
        for step_id, prompt in self.STEPS:
            if step_id not in self.completed:
                return f" Tutorial [{done}/{total}] · Next: {prompt}"
        return f" Tutorial [{done}/{total}]"

# Legal Latin and terms of art the system dictionary doesn't know.
LAW_WORDS = set("""
mens rea actus reus ratio decidendi obiter dicta dictum stare decisis per incuriam res ipsa loquitur
volenti non fit injuria novus interveniens ex turpi causa quantum meruit valebant certiorari mandamus
ultra vires intra prima facie de minimis bona fide fides mala inter alia sub judice habeas corpus amicus
curiae caveat emptor consensus ad idem damnum sine injuria nemo judex sua audi alteram partem nolle
prosequi ratione materiae personae lex loci forum conveniens judicata autrefois acquit convict sui
generis vivos mortis donatio cestui que nec vi clam precario prendre contra proferentem eiusdem
ejusdem noscitur sociis expressio unius exclusio alterius pari materia mutatis mutandis partes erga
omnes jus cogens locus standi personam rem fortiori curiam se silentio functus officio facto jure
initio estoppel tortfeasor tortfeasors tortious tortiously misfeasance nonfeasance malfeasance
justiciable justiciability defeasible indefeasible bailee bailor bailment mortgagor mortgagee lessor
lessee assignor assignee obligor obligee promisor promisee offeror offeree testator testatrix
intestacy settlor laches subrogation novation rescission rescissory restitutionary unconscionability
voidable vitiate vitiated vitiating vitiates proportionality legitimacy sovereignty parliamentary
""".split())

TEMPLATES = [
    ("Case brief", [
        "## ",
        "- **Citation:** ",
        "- **Court:** ",
        "- **Facts:** ",
        "- **Issue:** ",
        "- **Held:** ",
        "- **Ratio:** ",
        "- **Obiter:** ",
        "- **Significance:** ",
        "",
    ]),
    ("Problem question (IRAC)", [
        "## Problem: ",
        "",
        "### Issue",
        "- ",
        "",
        "### Rule",
        "- ",
        "",
        "### Application",
        "- ",
        "",
        "### Conclusion",
        "- ",
        "",
    ]),
    ("Statutory provision", [
        "## ",
        "> ",
        "- **Purpose:** ",
        "- **Key terms:** ",
        "- **Key cases:** ",
        "- **Critique:** ",
        "",
    ]),
    ("Essay plan", [
        "## Essay: ",
        "- **Thesis:** ",
        "- **Point 1:** ",
        "- **Point 2:** ",
        "- **Point 3:** ",
        "- **Counter-argument:** ",
        "- **Conclusion:** ",
        "",
    ]),
    ("Lecture notes", [
        "# Lecture: ",
        "*{date}* · *Module:* ",
        "",
        "## Key points",
        "- ",
        "",
        "## Cases",
        "- ",
        "",
        "## Questions to follow up",
        "- [ ] ",
        "",
    ]),
]

# --- Themes ------------------------------------------------------------------

THEMES_DIR = os.path.join(NOTES_DIR, ".themes")            # your themes: in the notes folder, so they sync
SETTINGS_FILE = os.path.join(NOTES_DIR, ".settings.json")  # which theme is in use (synced too)
DEFAULT_THEME = "NERV"
# Each role's (text colour, background) as xterm 256-colour numbers
THEMES = {
    "NERV": {  # blood-red background, warning-orange headings, Unit-01 green and purple
        "text": (224, 52), "h1": (208, 52), "h": (214, 52), "case": (220, 52), "cite": (217, 52),
        "statute": (119, 52), "bullet": (141, 52), "quote": (181, 52), "match": (16, 208),
        "bar": (230, 88), "key": (16, 208), "dim": (174, 52), "sel": (16, 208), "spell": (231, 160),
        "party_D": (16, 214), "party_V": (16, 218), "party_C": (16, 117), "copied": (16, 120),
        "bar_off": (181, 88), "comment": (16, 229), "mark": (16, 226), "link": (81, 52),
        "bold": (231, 52), "italic": (159, 52),
    },
    "Unit-01": {  # Evangelion Unit-01: deep purple with acid green
        "text": (194, 54), "h1": (118, 54), "h": (154, 54), "case": (191, 54), "cite": (183, 54),
        "statute": (214, 54), "bullet": (118, 54), "quote": (189, 54), "match": (16, 214),
        "bar": (16, 112), "key": (16, 118), "dim": (140, 54), "sel": (16, 118), "spell": (231, 160),
        "party_D": (16, 214), "party_V": (16, 218), "party_C": (16, 117), "copied": (16, 120),
        "bar_off": (189, 91), "comment": (16, 229), "mark": (16, 226), "link": (81, 54),
        "bold": (231, 54), "italic": (217, 54),
    },
    "Paper": {  # light: dark ink on cream, for daylight
        "text": (235, 230), "h1": (124, 230), "h": (130, 230), "case": (94, 230), "cite": (125, 230),
        "statute": (28, 230), "bullet": (91, 230), "quote": (242, 230), "match": (16, 220),
        "bar": (230, 124), "key": (231, 124), "dim": (244, 230), "sel": (231, 25), "spell": (231, 160),
        "party_D": (16, 214), "party_V": (16, 218), "party_C": (16, 117), "copied": (16, 120),
        "bar_off": (238, 252), "comment": (16, 229), "mark": (16, 226), "link": (25, 230),
        "bold": (18, 230), "italic": (30, 230),
    },
}
# The names theme files use, in the order New theme writes them
THEME_ROLES = [
    ("text", "text"), ("title", "h1"), ("headings", "h"), ("case-names", "case"), ("citations", "cite"),
    ("statutes", "statute"), ("bullets", "bullet"), ("quotes", "quote"), ("links", "link"), ("bold", "bold"), ("italic", "italic"), ("hints", "dim"),
    ("comments", "comment"), ("highlights", "mark"), ("misspelt", "spell"), ("selection", "sel"),
    ("search", "match"), ("copied", "copied"), ("keys", "key"), ("status-bar", "bar"),
    ("status-bar-other-panes", "bar_off"), ("party-d", "party_D"), ("party-v", "party_V"),
    ("party-c", "party_C"),
]
# Roles added after theme files were already in use, and which of the file's own colours to use
# instead when its background isn't NERV's (NERV's colour could be unreadable on it)
LATER_ROLES = {"link": "h", "bold": "text", "italic": "text"}
_CUBE = (0, 95, 135, 175, 215, 255)
_ANSI = [(0, 0, 0), (205, 0, 0), (0, 205, 0), (205, 205, 0), (0, 0, 238), (205, 0, 205), (0, 205, 205),
         (229, 229, 229), (127, 127, 127), (255, 0, 0), (0, 255, 0), (255, 255, 0), (92, 92, 255),
         (255, 0, 255), (0, 255, 255), (255, 255, 255)]


def xterm_rgb(n):
    """The (r, g, b) of an xterm 256-colour number."""
    if n < 16:
        return _ANSI[n]
    if n >= 232:
        return (8 + 10 * (n - 232),) * 3
    n -= 16
    return (_CUBE[n // 36], _CUBE[n // 6 % 6], _CUBE[n % 6])


def parse_colour(text):
    """#rrggbb, #rgb or 0–255 as an xterm 256-colour number (the nearest one for #rrggbb)."""
    t = text.strip().lower()
    if re.fullmatch(r"#[0-9a-f]{6}|#[0-9a-f]{3}", t):
        step = 2 if len(t) == 7 else 1
        rgb = tuple(int(t[i:i + step] * (3 - step), 16) for i in range(1, len(t), step))
        return min(range(16, 256), key=lambda n: sum((a - b) ** 2 for a, b in zip(xterm_rgb(n), rgb)))
    if t.isdigit() and int(t) < 256:
        return int(t)
    raise ValueError(f"“{text.strip()}” isn't a colour: use #rrggbb or a number 0–255")


def theme_text(name, palette):
    """A theme file for a palette: what New theme writes, for you to change."""
    hexa = lambda n: "#%02x%02x%02x" % xterm_rgb(n)
    bg = palette["text"][1]
    out = [f"# Law Notes theme “{name}”. Change a colour and save (^S): Law Notes updates straight away.",
           "# Colours are #rrggbb (or an xterm number 0–255). “#000000 on #ff8700” sets the background too.",
           "# Terminals show 256 colours, so Law Notes uses the nearest one.", "",
           f"background = {hexa(bg)}"]
    for key, role in THEME_ROLES:
        fg, b = palette[role]
        out.append(f"{key} = {hexa(fg)}" + ("" if b == bg else f" on {hexa(b)}"))
    return "\n".join(out) + "\n"


def parse_theme(text):
    """A theme file's palette (NERV's colours where it says nothing) and the problems in it."""
    base = THEMES[DEFAULT_THEME]
    roles = dict(THEME_ROLES)
    entries, problems, background = {}, [], None
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith(("#", "//")):
            continue
        key, sep, value = line.partition("=")
        key = key.strip().lower()
        try:
            if not sep:
                raise ValueError("expected  name = colour")
            if key == "background":
                background = parse_colour(value)
                continue
            if key not in roles:
                raise ValueError(f"unknown name “{key}”")
            colours = re.split(r"\s+on\s+", value.strip(), maxsplit=1)  # "text on background"
            entries[roles[key]] = (parse_colour(colours[0]), parse_colour(colours[1]) if len(colours) > 1 else None)
        except ValueError as e:
            problems.append(f"line {n}: {e}")
    palette = {}
    for role, (fg, bg) in base.items():
        if background is not None and bg == base["text"][1]:
            bg = background
        if role in entries:
            fg, bg = entries[role][0], entries[role][1] if entries[role][1] is not None else bg
        palette[role] = (fg, bg)
    for role, like in LATER_ROLES.items():
        if role not in entries and background not in (None, base["text"][1]):
            palette[role] = (palette[like][0], palette[role][1])
    return palette, problems


def theme_path(name):
    return os.path.join(THEMES_DIR, name + ".txt")


def theme_names():
    """The built-in themes, then yours (the .txt files in THEMES_DIR)."""
    try:
        mine = sorted(f[:-4] for f in os.listdir(THEMES_DIR) if f.endswith(".txt") and not f.startswith("."))
    except OSError:
        mine = []
    return list(THEMES) + [m for m in mine if m not in THEMES]


def load_theme(name):
    """(palette, problems) for a theme; NERV if it can't be read."""
    if name in THEMES:
        return THEMES[name], []
    path = theme_path(name)
    if TUTORIAL_MODE and not _tutorial_path_safe(path, NOTES_DIR):
        return THEMES[DEFAULT_THEME], [f"theme “{name}” unavailable in tutorial mode, using {DEFAULT_THEME}"]
    try:
        return parse_theme(_safe_read_text(path, tutorial=TUTORIAL_MODE, root=NOTES_DIR))
    except (OSError, UnicodeError):
        return THEMES[DEFAULT_THEME], [f"theme “{name}” not found, using {DEFAULT_THEME}"]


def load_settings():
    if TUTORIAL_MODE and not _tutorial_path_safe(SETTINGS_FILE, NOTES_DIR):
        return {}
    try:
        settings = json.loads(_safe_read_text(SETTINGS_FILE, tutorial=TUTORIAL_MODE, root=NOTES_DIR))
        return settings if isinstance(settings, dict) else {}
    except (OSError, ValueError, UnicodeError):
        return {}


def save_setting(key, value):
    settings = load_settings()
    settings[key] = value
    _atomic_write_text(
        SETTINGS_FILE,
        json.dumps(settings, indent=2),
        prefix=".settings-",
        suffix=".saving~",
        fsync=False,
        tutorial=TUTORIAL_MODE,
    )


# --- Legal highlighting ------------------------------------------------------

# Capitalised words that start sentences rather than case names.
_STOP = r"(?!(?:In|The|See|As|Per|Following|Applying|Cf|But|And|Also|This|That|Under|After|Before|From|Since|Note|Compare|Contrast|Unlike|Like|Whereas|However|Thus|Here|Then)\b)"
# A party: words, with of/the/for/and/&/de between them, an optional corporate suffix
# ("Motors, Inc."), and one comma-joined limb that itself has a connector ("Lloyds of London").
# "No. 1" is a tail, not part of the name. "and Re …" starts the next case, not this party.
_WORD = r"[A-Z][\w'’\-]*"
_W = rf"(?!No\.?\s+\d){_WORD}"
_CONNECTOR = r"(?:of|the|for|&|and(?!\s+Re\b)|de)"
_CHUNK = rf"{_W}(?:\s+(?:{_CONNECTOR}\s+){{0,3}}{_W}){{0,12}}"
_SUFFIX = r"(?:,?\s+(?:plc|Ltd|LLP|Co|Inc)\.?)"
_COMMA_MORE = rf",\s+{_W}(?:\s+{_CONNECTOR}\s+{_W}){{1,4}}"
_NAME = rf"{_CHUNK}(?:{_SUFFIX}|{_COMMA_MORE})?"
_CASE_TAIL = (
    r"(?:"
    rf",\s+[Ee]x parte\s+{_CHUNK}"          # R v …, ex parte …
    r"|\s+No\.?\s*\d+"                       # Re Baden No. 1
    r"|\s+\((?:No\.?\s*\d+|The\s+[A-Z][\w'’\-]*(?:\s+[A-Z][\w'’\-]*){0,6})\)"  # (No. 2), (The Aliakmon)
    r")?"
)
CASE_RE = re.compile(rf"\b{_STOP}(?:{_NAME}(?:\s+v\.?\s+{_NAME}){{1,3}}|Re\s+{_NAME}){_CASE_TAIL}")
# A report series: EWCA Civ, A.C., Q.B., W.L.R., Ch App, De G F & J, K&J, A2d, N.W.
# At least one token is a word, a dotted abbreviation or an ampersand (not a bare "A").
_TOK = r"[A-Z][A-Za-z0-9.]{0,14}(?:&[A-Za-z0-9.]{0,8})?"
_SERIES = rf"(?=[A-Za-z0-9 .&]{{0,40}}(?:[A-Z]{{2}}|[A-Z][a-z]|[A-Z]\d|[.]|&)){_TOK}(?:\s+&\s+{_TOK}|\s+{_TOK}){{0,5}}"
# Without a year only a report abbreviation will do (ER, NY, A2d, N.W.), not a word: "Week 3 Term 4".
_REPORT = r"(?:[A-Z]{2,5}|[A-Z]\d[a-z]{1,2}|(?:[A-Z][a-z]?\.){1,4})(?![\w.])"
_YEAR = r"[\[(]\d{4}(?:\s*[-–]\s*\d{2,4})?[\])]"  # [2019], (1932), (1870-71)
_CITE_TAIL = r"(?:\s+\((?:[A-Za-z.]+\s+)?\d{4}\)|\s+\([A-Za-z.]+\))?"  # (HL), (1889), (Minn. 1910)
CITE_RE = re.compile(
    rf"{_YEAR}\s+(?:\d{{1,4}}\s+)?{_SERIES}(?:\s+\d{{1,4}}\s+{_SERIES}){{0,2}}\s+\d{{1,5}}{_CITE_TAIL}"
    rf"|{_YEAR}\s+\d{{1,5}}\s+\([A-Za-z.]+\)"  # [1986] 785 (HL), no series
    rf"|{_YEAR}\s+ECR\s+I{{1,2}}-\d{{1,5}}"  # [1991] ECR I-5357
    rf"|\b(?!\d{{1,4}}\s+(?:AM|PM)\b)\d{{1,4}}\s+{_REPORT}\s+\d{{1,5}}{_CITE_TAIL}"  # 45 ER 1184, 161 A2d 69
)
# A provision: 2, 2A, 1.1, 2(1)(a), 1 (1), S1 (2); then more joined by and / or / to / , / –,
# e.g. "Articles 49 and 50", "Art. 21 (1) and (2)"; then the treaty, e.g. "Art. 3 (5) TEU".
_TREATY = r"(?:TFEU|TEU)"
_NUM = r"\d+[A-Z]*(?:\.\d+){0,4}(?:\(\w+\)|\s\([0-9A-Za-z]{1,4}\)){0,6}"
_MORE = rf"(?:(?:\s*[,\u2013-]\s*|\s+(?:and|or|to)\s+)(?:{_NUM}|\([0-9A-Za-z]{{1,4}}\))){{0,8}}"
# A short title: "Sale of Goods (Amendment) Act 1995", "Trusts (Jersey) Law 1984",
# "Occupiers Liability Act of 1957", "The Law Reform … Act of 1945".
_TITLE = rf"[A-Z][A-Za-z'’\-]+(?:\s+(?:(?:of|the|and|for|from)\s+)?[A-Z][A-Za-z'’\-]+){{0,14}}"
_ACT = (
    rf"\b(?:The\s+)?{_STOP}{_TITLE}(?:\s+\([A-Za-z][A-Za-z ]{{0,40}}\))?\s+(?:Act|Law)\s+(?:of\s+)?\d{{4}}"
)
_CONVENTION = (
    r"\b(?:European|EU)\s+Convention"
    r"(?:\s+(?:of|for)\s+(?:(?:the|of|for|and)\s+){0,2}(?:[A-Z][A-Za-z]+|[A-Z]{2,})"
    r"(?:\s+(?:(?:the|of|for|and)\s+){0,2}(?:[A-Z][A-Za-z]+|[A-Z]{2,})){0,8})?"
)
STATUTE_RE = re.compile(
    rf"\b(?:[Ss]s?|[Aa]rts?|regs?|[Ss]ch(?:edules?)?|para|[Ss]ub-?sections?|[Ss]ections?|[Aa]rticles?)"
    rf"\.?\s?{_NUM}{_MORE}(?:\s+{_TREATY}\b)?"
    rf"|\b{_TREATY}\b"
    rf"|{_ACT}|{_CONVENTION}"
    rf"|\b[A-Z]{{2,8}}(?:\([A-Z]{{1,4}}\))?A\s+(?:1[89]\d{{2}}|20\d{{2}})\b"  # LPA 1925
)
# Party labels in problem answers: D (defendant), V (victim), C (claimant), also D1, D's.
# Not after Part/Schedule/Chapter, where V is a Roman numeral.
PARTY_RE = re.compile(r"(?<!Part )(?<!Schedule )(?<!Chapter )(?<!Book )\b([DVC])\d?(?:['\u2019]s)?\b(?!-)")
HEADING_RE = re.compile(r"^(#{1,6})\s")
# A comment to yourself: // and everything after it (not the // in https://). Highlighted, and
# left out of exports.
COMMENT_RE = re.compile(r"(?:^|(?<=\s))//.*$")


def _mask_code_and_comments(line):
    """Replace // comments and inline code spans with spaces, keeping column offsets."""
    clean = list(line)
    comment = COMMENT_RE.search(line)
    n = comment.start() if comment else len(line)
    if comment:
        for k in range(n, len(line)):
            clean[k] = " "
    pos = 0
    while pos < n:
        if line[pos] == "\\" and pos + 1 < n and line[pos + 1] in ("\\", "`"):
            pos += 2
            continue
        if line[pos] != "`":
            pos += 1
            continue
        end = pos + 1
        while end < n and line[end] == "`":
            end += 1
        run = end - pos
        scan = end
        close = -1
        while scan < n:
            if line[scan] == "`":
                cend = scan + 1
                while cend < n and line[cend] == "`":
                    cend += 1
                if cend - scan == run:
                    close = scan
                    break
                scan = cend
            else:
                scan += 1
        if close < 0:
            pos = end
            continue
        stop = close + run
        clean[pos:stop] = " " * (stop - pos)
        pos = stop
    return "".join(clean)


def oscola_issues(lines):
    """Likely OSCOLA slips in one note: (line, start, end, problem, replacement)."""
    issues = []
    case_slip = re.compile(rf"\b{_STOP}{_NAME}\s+(v\.|vs\.?)\s+{_NAME}\b")
    year_series = re.compile(r"\(\d{4}\)(?=\s+(?:\d{1,4}\s+)?(?:AC|QB|KB|Ch|Fam|WLR|All ER|UKSC|UKHL|UKPC|EWCA(?:\s+(?:Civ|Crim))?|EWHC)\s+\d+\b)")
    dotted_series = re.compile(r"\b(?:A\.C\.|Q\.B\.|W\.L\.R\.)(?!\w)")
    provision_stop = re.compile(r"\b(?:ss?|para)\.(?=\s*\d)")
    footnote = re.compile(r"^\s*\[\^[^\]]+\]:\s*\S")
    fn_def = re.compile(r"^([ \t]*\[\^(\d+)\]:[ \t]*)(.*)$")
    fn_ref = re.compile(r"\[\^(\d+)\]")
    ibid_re = re.compile(r"\bibid\.?\b", re.I)
    cross_ref_re = re.compile(r"\(\s*n\s+(\d+)\s*\)", re.I)

    refs = {}
    defs = {}
    code_mask = _code_line_mask(lines)
    fn_masked = _mask_footnote_lines(lines, code_mask)

    for i, line in enumerate(lines):
        if code_mask[i]:
            continue
        if _fn_def_opens_fence(line):
            dm = fn_def.match(line)
            clean = fn_masked[i]
            if dm and clean[:dm.end(1)] == line[:dm.end(1)]:
                defs.setdefault(int(dm.group(2)), (i, dm.end(1), ""))
            continue
        clean = fn_masked[i]

        for m in case_slip.finditer(clean):
            start, end = m.span(1)
            issues.append((i, start, end, "Use v, not " + m.group(1), "v"))
        for cite in CITE_RE.finditer(clean):
            m = year_series.match(clean, cite.start())
            if m:
                issues.append((i, m.start(), m.end(), "Use square brackets", "[" + m.group()[1:-1] + "]"))
            for m in dotted_series.finditer(clean, cite.start(), cite.end()):
                issues.append((i, m.start(), m.end(), "Remove full stops", m.group().replace(".", "")))
            m = re.match(r"\s*,?\s+(p\.\s+)(?=\d+\b)", clean[cite.end():])
            if m:
                issues.append((i, cite.end() + m.start(1), cite.end() + m.end(1),
                               "Drop p. for page", ""))
        for statute in STATUTE_RE.finditer(clean):
            m = provision_stop.match(clean, statute.start())
            if m:
                issues.append((i, m.start(), m.end(), "Remove provision stop", m.group()[:-1]))
        fm = footnote.match(line)
        if (fm and clean[:fm.end()] == line[:fm.end()] and footnote.match(clean)
                and not re.search(r"\.[\"'’”\])_*]*\s*$", clean)):
            no_comment = COMMENT_RE.sub("", line)
            end = len(no_comment.rstrip())
            issues.append((i, end, end, "Add final full stop", "."))

        dm = fn_def.match(line)
        if dm and clean[:dm.end(1)] == line[:dm.end(1)]:
            defs.setdefault(int(dm.group(2)), (i, dm.end(1), clean[dm.end(1):]))
        else:
            for rm in fn_ref.finditer(clean):
                refs.setdefault(int(rm.group(1)), []).append((i, rm.start(), rm.end()))

    if 1 in defs:
        li, col, body = defs[1]
        m = ibid_re.search(body)
        if m:
            issues.append((li, col + m.start(), col + m.end(), "Cannot use ibid in footnote 1", None))

    for num, (li, col, body) in defs.items():
        if num > 1:
            m = ibid_re.search(body)
            if m:
                if (num - 1) in defs:
                    prev_body = defs[num - 1][2]
                    auth_count = len(list(CASE_RE.finditer(prev_body))) + len(list(STATUTE_RE.finditer(prev_body)))
                    if auth_count >= 2:
                        issues.append((li, col + m.start(), col + m.end(),
                                       f"Ambiguous ibid: footnote {num - 1} cites multiple authorities", None))
                elif refs:
                    issues.append((li, col + m.start(), col + m.end(),
                                   f"ibid has no preceding footnote {num - 1}", None))
        for cm in cross_ref_re.finditer(body):
            target = int(cm.group(1))
            if target not in defs:
                issues.append((li, col + cm.start(), col + cm.end(),
                               f"Broken footnote cross-reference (n {target})", None))
            elif target >= num:
                issues.append((li, col + cm.start(), col + cm.end(),
                               f"Cross-reference (n {target}) should point to an earlier footnote", None))

    for num, occs in refs.items():
        if num not in defs:
            for li, s, e in occs:
                issues.append((li, s, e, f"Missing definition for footnote [^{num}]", None))

    if refs:
        for num, (li, _, _) in defs.items():
            if num not in refs:
                marker_end = lines[li].find(":", 0) + 1
                issues.append((li, 0, max(len(f"[^{num}]:"), marker_end), f"Unused footnote definition [^{num}]", None))

    return sorted(issues, key=lambda issue: (issue[0], issue[1]))


_FENCE_OPEN_RE = re.compile(r"^[ ]*(`{3,}|~{3,})(.*)$")
_FENCE_CLOSE_RE = re.compile(r"^[ ]*(`{3,}|~{3,})[ \t]*$")
_FN_DEF_LINE_RE = re.compile(r"^[ ]{0,3}\[\^\d+\]:")
_LIST_ITEM_RE = re.compile(r"^([ ]*(?:[-+*]|\d{1,9}[.)]))([ ]+|$)")
_THEMATIC_RE = re.compile(r"^[ ]*(?:(\*[ ]*){3,}|(-[ ]*){3,}|(_[ ]*){3,})$")
_BQ_PREFIX_RE = re.compile(r"^[ ]{0,3}>[ ]?")
_ATX_HEADING_RE = re.compile(r"^[ ]{0,3}#{1,6}(?:[ \t]|$)")
_THEMATIC_BREAK_RE = re.compile(r"^[ ]{0,3}(?:(\*[ ]*){3,}|(-[ ]*){3,}|(_[ ]*){3,})$")
_SETEXT_UNDERLINE_RE = re.compile(r"^[ ]{0,3}(?:=+|-+)[ ]*$")


def _list_marker_info(expanded_line, allow_non1_ordered=True, allow_empty=True):
    if _THEMATIC_RE.match(expanded_line):
        return None
    lm = _LIST_ITEM_RE.match(expanded_line)
    if not lm:
        return None
    marker = lm.group(1).lstrip(" ")
    if len(lm.group(1)) - len(marker) >= 4:
        return None
    if marker[0].isdigit():
        if not allow_non1_ordered and int(marker[:-1]) != 1:
            return None
        kind = "ol" + marker[-1]
    else:
        kind = "ul"
    if not allow_empty and not expanded_line[lm.end():].strip():
        return None
    col = lm.end(1) + 1 if (not lm.group(2) or len(lm.group(2)) >= 5) else lm.end()
    return col, kind


def _list_content_col(expanded_line):
    info = _list_marker_info(expanded_line)
    return None if info is None else info[0]


def _parse_fence_line(text, base_containers=(), allow_list=True, allow_non1_ordered=True, allow_empty_list=True):
    """Peel container markers (> / list items) from text; return (fence_tuple_or_None, added_containers, cur_tail)."""
    cur = text
    added = []
    non1_ok = allow_non1_ordered
    empty_ok = allow_empty_list
    while True:
        cur_indent = len(cur) - len(cur.lstrip(" "))
        if cur_indent >= 4:
            return None, added, cur
        fm = _FENCE_OPEN_RE.match(cur)
        if fm and not (fm.group(1)[0] == "`" and "`" in fm.group(2)):
            return (fm.group(1)[0], len(fm.group(1)), tuple(base_containers) + tuple(added)), added, cur
        bm = _BQ_PREFIX_RE.match(cur)
        if bm:
            added.append(("bq",))
            cur = cur[bm.end():]
            non1_ok = True
            empty_ok = True
            continue
        if allow_list:
            sub = _list_marker_info(cur, allow_non1_ordered=non1_ok, allow_empty=empty_ok)
            if sub is not None:
                sub_col, sub_kind = sub
                added.append((sub_kind, sub_col))
                cur = cur[sub_col:]
                non1_ok = True
                empty_ok = True
                continue
        return None, added, cur


def _fn_def_opens_fence(line):
    """Return (fence_char, fence_len, containers) when a footnote definition header opens a code fence."""
    dm = _FN_DEF_LINE_RE.match(line)
    if not dm:
        return None
    expanded = line.expandtabs(4)
    rest = expanded[dm.end():]
    if rest.startswith(" "):
        rest = rest[1:]
    opened, _, _ = _parse_fence_line(rest, base_containers=(("indent", 4),), allow_list=False)
    return opened


def _code_and_structure_masks(lines, include_content_cols=False):
    """Return (code_mask, fn_fence_mask, fence_only_mask, block_break_mask, container_start_mask[, content_cols])."""

    def _match_containers(expanded_line, containers):
        cur = expanded_line
        for idx, step in enumerate(containers):
            if step[0] == "bq":
                bm = _BQ_PREFIX_RE.match(cur)
                if not bm:
                    return None
                cur = cur[bm.end():]
            else:
                min_col = step[1]
                if not cur.strip():
                    if any(s[0] == "bq" for s in containers[idx + 1:]):
                        return None
                    return ""
                lead = len(cur) - len(cur.lstrip(" "))
                if lead < min_col:
                    return None
                cur = cur[min_col:]
        return cur

    n = len(lines)
    mask = [False] * n
    fn_fence_mask = [False] * n
    fence_only_mask = [False] * n
    block_break_mask = [False] * n
    container_start_mask = [False] * n
    content_cols = [0] * n
    fence = None  # (char, length, inside_fn_cont, containers)
    in_fn_def = False
    containers = []  # inside active scope (after outer 4-space fn indent when in_fn_def is True)
    empty_list_depth = None  # index in containers of an empty list item (cannot continue past a blank line)
    in_indented_code = False
    prev_blank = True
    in_para = False

    for i, line in enumerate(lines):
        expanded = line.expandtabs(4)
        indent = len(expanded) - len(expanded.lstrip(" "))

        if fence is not None:
            in_para = False
            f_char, f_len, in_fn_cont, fence_containers = fence
            rest = _match_containers(expanded, fence_containers)
            if rest is not None:
                mask[i] = True
                fence_only_mask[i] = True
                if in_fn_cont:
                    fn_fence_mask[i] = True
                rest_indent = len(rest) - len(rest.lstrip(" "))
                cm = _FENCE_CLOSE_RE.match(rest) if rest_indent <= 3 else None
                if cm and cm.group(1)[0] == f_char and len(cm.group(1)) >= f_len:
                    fence = None
                    prev_blank = True
                else:
                    prev_blank = False
                continue
            fence = None
            prev_blank = True
            target = containers[:]
            containers.clear()
            empty_list_depth = None
            # Keep only containers that were not invalidated before normal line dispatch
            if in_fn_def and indent >= 4:
                cur_chk = expanded[4:]
                for step in target:
                    if step[0] == "bq":
                        bm = _BQ_PREFIX_RE.match(cur_chk)
                        if not bm:
                            break
                        cur_chk = cur_chk[bm.end():]
                        containers.append(step)
                    elif len(cur_chk) - len(cur_chk.lstrip(" ")) >= step[1]:
                        cur_chk = cur_chk[step[1]:]
                        containers.append(step)
                    else:
                        break
            elif not in_fn_def:
                cur_chk = expanded
                for step in target:
                    if step[0] == "bq":
                        bm = _BQ_PREFIX_RE.match(cur_chk)
                        if not bm:
                            break
                        cur_chk = cur_chk[bm.end():]
                        containers.append(step)
                    elif len(cur_chk) - len(cur_chk.lstrip(" ")) >= step[1]:
                        cur_chk = cur_chk[step[1]:]
                        containers.append(step)
                    else:
                        break

        if not line.strip():
            if empty_list_depth is not None:
                containers = containers[:empty_list_depth]
                empty_list_depth = None
                in_indented_code = False
            bq_idx = next((idx for idx, s in enumerate(containers) if s[0] == "bq"), None)
            if bq_idx is not None:
                containers = containers[:bq_idx]
                in_indented_code = False
            mask[i] = in_indented_code
            content_cols[i] = len(expanded)
            prev_blank = True
            in_para = False
            continue

        if in_fn_def and indent < 4:
            in_fn_def = False
            containers.clear()
            empty_list_depth = None
            in_indented_code = False
            in_para = False

        if not in_fn_def and _FN_DEF_LINE_RE.match(line):
            in_indented_code = False
            in_fn_def = True
            containers.clear()
            empty_list_depth = None
            in_para = False
            opened = _fn_def_opens_fence(line)
            if opened is not None:
                fence_only_mask[i] = True
                fence = (opened[0], opened[1], True, opened[2])
            prev_blank = False
            continue

        cur = expanded[4:] if in_fn_def else expanded
        matched_len = 0
        for step in containers:
            if step[0] == "bq":
                bm = _BQ_PREFIX_RE.match(cur)
                if not bm:
                    break
                cur = cur[bm.end():]
                matched_len += 1
            else:
                lead = len(cur) - len(cur.lstrip(" "))
                if not cur.strip() or lead < step[1]:
                    break
                cur = cur[step[1]:]
                matched_len += 1

        if not cur.strip():
            if empty_list_depth is not None:
                containers = containers[:min(len(containers), empty_list_depth)]
                empty_list_depth = None
                in_indented_code = False
            if matched_len < len(containers) and any(s[0] == "bq" for s in containers[matched_len:]):
                containers = containers[:matched_len]
                in_indented_code = False
            mask[i] = in_indented_code
            content_cols[i] = len(expanded)
            prev_blank = True
            in_para = False
            continue

        # Any non-blank line either enters the empty list item (giving it content) or closes it.
        empty_list_depth = None

        closing_ol_kind = None
        if matched_len < len(containers):
            has_unmatched_bq = any(s[0] == "bq" for s in containers[matched_len:])
            if has_unmatched_bq or prev_blank:
                containers = containers[:matched_len]
                in_indented_code = False
                in_para = False
            else:
                cur_indent = len(cur) - len(cur.lstrip(" "))
                if cur_indent < 4:
                    fm_chk = _FENCE_OPEN_RE.match(cur)
                    bm_chk = _BQ_PREFIX_RE.match(cur)
                    outer_kind = containers[matched_len][0]
                    lm_chk = _list_marker_info(cur, allow_non1_ordered=False, allow_empty=False)
                    if lm_chk is None and outer_kind in ("ol.", "ol)"):
                        cand = _list_marker_info(cur, allow_non1_ordered=True, allow_empty=True)
                        if cand is not None and cand[1] in ("ol.", "ol)"):
                            lm_chk = cand
                            closing_ol_kind = outer_kind
                    if (fm_chk and not (fm_chk.group(1)[0] == "`" and "`" in fm_chk.group(2))) or bm_chk or lm_chk is not None or _ATX_HEADING_RE.match(cur) or _THEMATIC_BREAK_RE.match(cur):
                        containers = containers[:matched_len]
                        in_indented_code = False
                        in_para = False

        cur_indent = len(cur) - len(cur.lstrip(" "))
        if in_indented_code:
            in_para = False
            if cur_indent >= 4:
                mask[i] = True
                prev_blank = False
                continue
            in_indented_code = False

        if (
            not prev_blank
            and in_para
            and matched_len == len(containers)
            and cur_indent <= 3
            and _SETEXT_UNDERLINE_RE.match(cur)
        ):
            block_break_mask[i] = True
            content_cols[i] = len(expanded)
            prev_blank = True
            in_para = False
            continue

        base = ((("indent", 4),) if in_fn_def else ()) + tuple(containers)
        allow_list_edge = prev_blank or closing_ol_kind is not None
        opened, added, tail = _parse_fence_line(
            cur,
            base_containers=base,
            allow_non1_ordered=allow_list_edge,
            allow_empty_list=allow_list_edge,
        )
        content_cols[i] = len(expanded) - len(tail)
        if opened is not None:
            containers.extend(added)
            mask[i] = True
            fence_only_mask[i] = True
            if in_fn_def:
                fn_fence_mask[i] = True
            fence = (opened[0], opened[1], in_fn_def, opened[2])
            prev_blank = False
            in_para = False
            continue
        if added:
            container_start_mask[i] = True
            start_idx = len(containers)
            containers.extend(added)
            if not tail.strip():
                first_list_offset = next((idx for idx, s in enumerate(added) if s[0] != "bq"), None)
                if first_list_offset is not None:
                    empty_list_depth = start_idx + first_list_offset
                prev_blank = True
                in_para = False
            elif _ATX_HEADING_RE.match(tail) or _THEMATIC_BREAK_RE.match(tail):
                block_break_mask[i] = True
                prev_blank = True
                in_para = False
            elif len(tail) - len(tail.lstrip(" ")) >= 4:
                in_indented_code = True
                mask[i] = True
                prev_blank = False
                in_para = False
            else:
                prev_blank = False
                in_para = True
            continue

        if prev_blank and cur_indent >= 4:
            in_indented_code = True
            mask[i] = True
            prev_blank = False
            in_para = False
        elif _ATX_HEADING_RE.match(cur) or _THEMATIC_BREAK_RE.match(cur):
            block_break_mask[i] = True
            prev_blank = True
            in_para = False
        else:
            prev_blank = False
            in_para = True

    if include_content_cols:
        return mask, fn_fence_mask, fence_only_mask, block_break_mask, container_start_mask, content_cols
    return mask, fn_fence_mask, fence_only_mask, block_break_mask, container_start_mask


def _code_and_break_masks(lines):
    """Return (code_mask, fn_fence_mask, fence_only_mask, block_break_mask) with unified container-aware scoping."""
    return _code_and_structure_masks(lines)[:4]


def _code_masks(lines):
    """Return (code_mask, fn_fence_mask, fence_only_mask) with unified container-aware fence/list scoping."""
    return _code_and_structure_masks(lines)[:3]


def _code_and_fn_fence_masks(lines):
    """Return (code_mask, fn_fence_mask) marking code blocks and fences indented inside footnote defs."""
    mask, fn_fence_mask, _ = _code_masks(lines)
    return mask, fn_fence_mask


def _code_line_mask(lines):
    """Return a list[bool] marking lines inside fenced (``` or ~~~) or indented code blocks."""
    return _code_masks(lines)[0]


def _fenced_code_mask(lines):
    """Return list[bool] marking fenced code blocks (``` or ~~~, including container/list fences)."""
    return _code_masks(lines)[2]


def _mask_footnote_escapes_and_comments(line):
    """Mask // comments and backslash-escaped brackets/parens on a line already stripped of inline code."""
    comment = COMMENT_RE.search(line)
    if comment:
        line = line[:comment.start()] + " " * (len(line) - comment.start())
    clean = list(line)
    i = 0
    n = len(clean)
    while i < n - 1:
        if clean[i] == "\\":
            if clean[i + 1] == "\\":
                i += 2
                continue
            if clean[i + 1] in "[]()":
                clean[i] = " "
                clean[i + 1] = " "
                i += 2
                continue
        i += 1
    return "".join(clean)


def _mask_footnote_text(line):
    """Mask inline code, // comments, and backslash-escaped brackets/parens, keeping offsets."""
    return _mask_footnote_escapes_and_comments(_mask_code_and_comments(line))


def _mask_multiline_code_and_comments(lines, code_mask, block_break_mask=None, container_start_mask=None):
    """Mask multiline paragraph inline code spans and // comments per line, preserving offsets."""
    if block_break_mask is None or container_start_mask is None:
        _, _, _, calc_break, calc_container = _code_and_structure_masks(lines)
        if block_break_mask is None:
            block_break_mask = calc_break
        if container_start_mask is None:
            container_start_mask = calc_container
    n = len(lines)
    out = [""] * n
    fn_start_re = re.compile(r"^[ \t]{0,3}\[\^\d+\]:")

    def _flush(run):
        if not run:
            return
        joined = "\n".join(lines[idx] for idx in run)
        chars = list(joined)
        m_len = len(joined)
        # Pass 1: mask // comments first (matching export_markdown and syntax highlighting).
        pos = 0
        while pos < m_len:
            if joined[pos:pos + 2] == "//" and (pos == 0 or joined[pos - 1].isspace()):
                nl = joined.find("\n", pos)
                stop = m_len if nl < 0 else nl
                for k in range(pos, stop):
                    chars[k] = " "
                pos = stop
            else:
                pos += 1
        # Pass 2: mask inline code spans in the comment-masked paragraph.
        work = "".join(chars)
        pos = 0
        while pos < m_len:
            if work[pos] == "\\" and pos + 1 < m_len and work[pos + 1] in ("\\", "`"):
                pos += 2
                continue
            if work[pos] != "`":
                pos += 1
                continue
            end = pos + 1
            while end < m_len and work[end] == "`":
                end += 1
            run_len = end - pos
            scan = end
            close = -1
            while scan < m_len:
                if work[scan] == "`":
                    cend = scan + 1
                    while cend < m_len and work[cend] == "`":
                        cend += 1
                    if cend - scan == run_len:
                        close = scan
                        break
                    scan = cend
                else:
                    scan += 1
            if close < 0:
                pos = end
                continue
            stop = close + run_len
            for k in range(pos, stop):
                if chars[k] != "\n":
                    chars[k] = " "
            pos = stop
        for idx, masked_line in zip(run, "".join(chars).split("\n")):
            out[idx] = masked_line

    bq_line_re = re.compile(r"[ \t]*>[ \t]?")
    run = []
    run_depth = 0
    for i, line in enumerate(lines):
        pos = 0
        depth = 0
        while True:
            bm = bq_line_re.match(line, pos)
            if not bm:
                break
            depth += 1
            pos = bm.end()
        rest = line[pos:]
        is_break = (
            block_break_mask[i]
            if block_break_mask is not None
            else bool(_ATX_HEADING_RE.match(rest) or _THEMATIC_BREAK_RE.match(rest.expandtabs(4)))
        )
        if code_mask[i]:
            _flush(run)
            run = []
            run_depth = 0
            out[i] = " " * len(line)
        elif not rest.strip():
            _flush(run)
            run = []
            run_depth = depth
            out[i] = line
        elif is_break:
            _flush(run)
            run = []
            run_depth = depth
            _flush([i])
        elif (depth == 0 and fn_start_re.match(line)) or container_start_mask[i] or depth > run_depth:
            _flush(run)
            run = [i]
            run_depth = depth
        else:
            run_depth = depth
            run.append(i)
    _flush(run)
    return out


def _mask_footnote_lines(lines, code_mask, block_break_mask=None, container_start_mask=None):
    """Mask multiline paragraph inline code spans, // comments, and escaped brackets/parens per line."""
    masked = _mask_multiline_code_and_comments(
        lines,
        code_mask,
        block_break_mask=block_break_mask,
        container_start_mask=container_start_mask,
    )
    return [
        " " * len(lines[i]) if code_mask[i] else _mask_footnote_escapes_and_comments(masked[i])
        for i in range(len(lines))
    ]


_FN_REF_RE = re.compile(r"\[\^(\d+)\]")
_PAREN_CROSS_RE = re.compile(
    r"\(\s*(?:see\s+)?n\.?\s+(\d+)(?=\s*(?:[,;.)]|above|below|ante|post|at\b|p\.|pp\.|para))",
    re.I,
)
_FN_PROSE_RE = re.compile(r"\b(?:footnote|fn\.?)\s+(\d+)\b", re.I)
_FN_CUE_WORDS = r"(?:see(?:\s+also)?|cf\.?|compare|contrast|above|below|supra|infra|in|at|per)"
_CUE_NOTE_RE = re.compile(
    rf"(?:\(\s*|\b{_FN_CUE_WORDS}\s+)note\s+(\d+)\b(?!\s*:)",
    re.I,
)
_CUE_CHAIN_HEAD_RE = re.compile(
    rf"(?:\(\s*|\b{_FN_CUE_WORDS}\s+)(?:footnote|fn\.?|note)\s+(\d+)\b(?!\s*:)",
    re.I,
)
_CUE_CHAIN_CONT_RE = re.compile(
    r"\s*(?:,\s*)?(?:and|or|&)\s+note\s+(\d+)\b(?!\s*:)"
    r"(?=\s*(?:$|[,.;:)\]]|\b(?:above|below|supra|infra|ante|post|at|p\.|pp\.|para|and|or)\b))",
    re.I,
)
_LOC_NOTE_RE = re.compile(r"\bnote\s+(\d+)\s+(?:above|below|supra|infra|ante|post)\b", re.I)
_CAP_PREFIX_RE = re.compile(r"\b[A-Z][A-Za-z'-]*\s+$")
_CHAIN_TAIL = r"(?:\s*(?:[-–—]|&)\s*\d+\b|\s*,\s*(?:(?:and|or|&)\s+)?\d+\b|\s+(?:and|or|&|to|through)\s+\d+\b)+"
_TRUE_RANGE_RE = re.compile(r"[-–—]|\b(?:to|through)\b", re.I)
_AMBIGUOUS_ANY_DEF_RE = re.compile(
    rf"(?:\(\s*(?:see\s+)?nn\.?\s+\d+{_CHAIN_TAIL}"
    rf"|\b(?:footnotes|fns\.?|nn\.?)\s+\d+{_CHAIN_TAIL}"
    rf"|(?:\(\s*|\b{_FN_CUE_WORDS}\s+)notes\s+\d+{_CHAIN_TAIL}"
    rf"|\bnotes\s+\d+{_CHAIN_TAIL}\s+(?:above|below|supra|infra|ante|post)\b)",
    re.I,
)
_AMBIGUOUS_UNCUED_NOTES_RE = re.compile(
    rf"\bnotes\s+\d+{_CHAIN_TAIL}",
    re.I,
)
_AMBIGUOUS_SINGULAR_RE = re.compile(
    rf"(?:\(\s*(?:see\s+)?n\.?\s+\d+{_CHAIN_TAIL}"
    rf"|\b(?:footnote|fn\.?)\s+\d+{_CHAIN_TAIL}"
    rf"|(?:\(\s*|\b{_FN_CUE_WORDS}\s+)note\s+\d+{_CHAIN_TAIL}"
    rf"|\bnote\s+\d+{_CHAIN_TAIL}\s+(?:above|below|supra|infra|ante|post)\b)",
    re.I,
)


def _iter_footnote_refs(clean, offset=0, with_text=False):
    """Yield non-overlapping (start, end, num, kind[, text]) spans in clean[offset:] relative to offset."""
    sub = clean[offset:]
    raw = []
    for m in _FN_REF_RE.finditer(sub):
        raw.append((m.start(1), m.end(1), int(m.group(1)), "defref", m.group(0)))
    for m in _PAREN_CROSS_RE.finditer(sub):
        raw.append((m.start(1), m.end(1), int(m.group(1)), "cross", m.group(0).lstrip("( ").strip()))
    for m in _FN_PROSE_RE.finditer(sub):
        raw.append((m.start(1), m.end(1), int(m.group(1)), "cross", m.group(0).strip()))
    for m in _CUE_NOTE_RE.finditer(sub):
        raw.append((m.start(1), m.end(1), int(m.group(1)), "cross", m.group(0).lstrip("( ").strip()))
    for m in _CUE_CHAIN_HEAD_RE.finditer(sub):
        pos = m.end()
        while True:
            cm = _CUE_CHAIN_CONT_RE.match(sub, pos)
            if not cm:
                break
            raw.append((cm.start(1), cm.end(1), int(cm.group(1)), "cross", cm.group(0).strip()))
            pos = cm.end()
    for m in _LOC_NOTE_RE.finditer(sub):
        if sub[m.start():m.start() + 1].isupper() and _CAP_PREFIX_RE.search(sub[:m.start()]):
            continue
        raw.append((m.start(1), m.end(1), int(m.group(1)), "cross", m.group(0).strip()))
    raw.sort(key=lambda item: (item[0], item[1]))
    out = []
    last_end = -1
    for item in raw:
        if item[0] < last_end:
            continue
        out.append(item if with_text else item[:4])
        last_end = item[1]
    return out


def _rewrite_footnote_spans(line, clean, mapping, offset=0):
    """Rewrite all recognized footnote refs outside masked regions using mapping."""
    sub = line[offset:]
    spans = []
    for s, e, num, _ in _iter_footnote_refs(clean, offset=offset):
        if num in mapping:
            spans.append((s, e, str(mapping[num])))
    out = sub
    for s, e, rep in reversed(spans):
        out = out[:s] + rep + out[e:]
    return line[:offset] + out


def renumber_footnotes_checked(lines):
    """Safely renumber [^N] refs, complete [^N]: blocks, and cross-refs; return (lines, mapping, error)."""
    fn_def = re.compile(r"^([ \t]{0,3}\[\^)(\d+)(\]:)")
    ibid_re = re.compile(r"\bibid\.?\b", re.I)

    code_mask, fn_fence_mask = _code_and_fn_fence_masks(lines)
    masked_lines = _mask_footnote_lines(lines, code_mask)
    # Segment lines into ("def", old_num, line_indices) and ("line", idx) entries.
    segments = []
    i = 0
    n_lines = len(lines)
    while i < n_lines:
        if not code_mask[i]:
            clean_i = masked_lines[i]
            dm = fn_def.match(lines[i])
            if dm and clean_i[:dm.end(3)] == lines[i][:dm.end(3)]:
                old_num = int(dm.group(2))
                blk = [i]
                j = i + 1
                while j < n_lines:
                    if code_mask[j]:
                        if lines[j].startswith(("    ", "\t")) or fn_fence_mask[j]:
                            blk.append(j)
                            j += 1
                            continue
                        break
                    if not lines[j].strip():
                        k = j
                        while k < n_lines and not lines[k].strip():
                            k += 1
                        if k < n_lines and (lines[k].startswith(("    ", "\t")) or fn_fence_mask[k]):
                            blk.extend(range(j, k + 1))
                            j = k + 1
                            continue
                        break
                    if lines[j].startswith(("    ", "\t")):
                        blk.append(j)
                        j += 1
                        continue
                    break
                segments.append(("def", old_num, blk))
                i = j
                continue
        segments.append(("line", i))
        i += 1

    def_order = []
    seen_def = set()
    ref_order = []
    seen_ref = set()
    def_bodies = {}
    body_refs = set()
    all_cross_refs = {}
    ambiguous_refs = []

    def _scan_para_ambiguity(para_text):
        if not para_text:
            return
        for mode, pattern in (
            ("any", _AMBIGUOUS_ANY_DEF_RE),
            ("two", _AMBIGUOUS_UNCUED_NOTES_RE),
            ("singular", _AMBIGUOUS_SINGULAR_RE),
        ):
            for amb in pattern.finditer(para_text):
                raw_txt = amb.group(0)
                txt = " ".join(raw_txt.split())
                nums = [int(d) for d in re.findall(r"\d+", txt)]
                eff_mode = "any" if (mode == "singular" and _TRUE_RANGE_RE.search(txt)) else ("two" if mode == "singular" else mode)
                ambiguous_refs.append((txt, nums, eff_mode))
        for pattern in (_PAREN_CROSS_RE, _FN_PROSE_RE, _CUE_NOTE_RE, _LOC_NOTE_RE):
            for m in pattern.finditer(para_text):
                if "\n" not in m.group(0):
                    continue
                if pattern is _LOC_NOTE_RE and para_text[m.start():m.start() + 1].isupper() and _CAP_PREFIX_RE.search(para_text[:m.start()]):
                    continue
                ambiguous_refs.append((" ".join(m.group(0).split()), [int(m.group(1))], "any"))
        for m in _CUE_CHAIN_HEAD_RE.finditer(para_text):
            pos = m.end()
            while True:
                cm = _CUE_CHAIN_CONT_RE.match(para_text, pos)
                if not cm:
                    break
                if "\n" in cm.group(0) or "\n" in m.group(0):
                    ambiguous_refs.append((" ".join(cm.group(0).split()), [int(cm.group(1))], "any"))
                pos = cm.end()

    def _scan_clean(clean, offset=0):
        for _, _, num, kind, ref_text in _iter_footnote_refs(clean, offset=offset, with_text=True):
            if kind == "defref":
                body_refs.add(num)
                if num not in seen_ref:
                    seen_ref.add(num)
                    ref_order.append(num)
            elif num not in all_cross_refs:
                all_cross_refs[num] = ref_text

    list_start_re = re.compile(r"^[ \t]*(?:[-+*]|\d{1,9}[.)])[ \t]+")
    bq_line_re = re.compile(r"[ \t]*>[ \t]?")

    def _split_bq_prefix(orig_s, clean_s):
        pos = 0
        depth = 0
        while True:
            bm = bq_line_re.match(orig_s, pos)
            if not bm:
                break
            depth += 1
            pos = bm.end()
        return depth, orig_s[pos:], clean_s[pos:]

    def _advance_para_run(para_run, para_depth, orig_s, clean_s):
        depth, o_rest, c_rest = _split_bq_prefix(orig_s, clean_s)
        if depth > para_depth:
            _scan_para_ambiguity("\n".join(para_run))
            para_run = []
        para_depth = depth
        if not o_rest.strip():
            _scan_para_ambiguity("\n".join(para_run))
            return [], para_depth
        if _ATX_HEADING_RE.match(o_rest):
            _scan_para_ambiguity("\n".join(para_run))
            _scan_para_ambiguity(c_rest)
            return [], para_depth
        if list_start_re.match(o_rest):
            _scan_para_ambiguity("\n".join(para_run))
            return [c_rest], para_depth
        para_run.append(c_rest)
        return para_run, para_depth

    para_run = []
    para_depth = 0
    for seg in segments:
        if seg[0] == "line":
            idx = seg[1]
            if code_mask[idx]:
                _scan_para_ambiguity("\n".join(para_run))
                para_run = []
                para_depth = 0
                continue
            orig_i = lines[idx]
            clean_i = masked_lines[idx]
            para_run, para_depth = _advance_para_run(para_run, para_depth, orig_i, clean_i)
            _scan_clean(clean_i)
        else:
            _scan_para_ambiguity("\n".join(para_run))
            para_run = []
            para_depth = 0
            _, old_num, blk = seg
            if old_num in seen_def:
                return list(lines), {}, f"Cannot renumber: duplicate footnote definition [^{old_num}]"
            seen_def.add(old_num)
            def_order.append(old_num)
            body_parts = []
            def_para_run = []
            def_para_depth = 0
            for bi, li in enumerate(blk):
                if code_mask[li]:
                    _scan_para_ambiguity("\n".join(def_para_run))
                    def_para_run = []
                    def_para_depth = 0
                    continue
                clean = masked_lines[li]
                if bi == 0:
                    if _fn_def_opens_fence(lines[li]):
                        _scan_para_ambiguity("\n".join(def_para_run))
                        def_para_run = []
                        def_para_depth = 0
                        body_parts.append("")
                        continue
                    dm = fn_def.match(lines[li])
                    offset = dm.end(3) if dm and clean[:dm.end(3)] == lines[li][:dm.end(3)] else 0
                    orig_part = lines[li][offset:]
                    clean_part = clean[offset:]
                else:
                    orig_part = lines[li]
                    clean_part = clean
                body_parts.append(clean_part)
                def_para_run, def_para_depth = _advance_para_run(def_para_run, def_para_depth, orig_part, clean_part)
                _scan_clean(clean_part)
            _scan_para_ambiguity("\n".join(def_para_run))
            def_bodies[old_num] = "\n".join(body_parts)
    _scan_para_ambiguity("\n".join(para_run))

    ordered = ref_order + [n for n in def_order if n not in seen_ref]
    mapping = {old: idx + 1 for idx, old in enumerate(ordered)}
    if not mapping:
        return list(lines), mapping, None

    changed = any(old != new for old, new in mapping.items())
    defs_in_order = (def_order == sorted(def_order))
    if changed or not defs_in_order:
        real_ambiguous = [
            txt for txt, nums, mode in ambiguous_refs
            if nums and (
                any(n in seen_def for n in nums)
                if mode == "any"
                else len({n for n in nums if n in seen_def}) >= 2
            )
        ]
        if real_ambiguous:
            return list(lines), {}, f"Cannot renumber: ambiguous multi-footnote reference “{real_ambiguous[0]}”"
        for num in sorted(body_refs):
            if num not in seen_def:
                return list(lines), {}, f"Cannot renumber: unresolved footnote reference [^{num}]"
        for num in sorted(all_cross_refs):
            if num not in seen_def:
                return list(lines), {}, f"Cannot renumber: unresolved cross-reference “{all_cross_refs[num]}”"
        for old_num, body_txt in def_bodies.items():
            if ibid_re.search(body_txt):
                new_num = mapping[old_num]
                if (old_num - 1) not in seen_def or mapping.get(old_num - 1) != new_num - 1:
                    return (
                        list(lines),
                        {},
                        f"Cannot renumber: footnote [^{old_num}] uses ibid and its preceding authority would change",
                    )

    # Rewrite segments cleanly (keeping code lines verbatim)
    rewritten_segments = []
    for seg in segments:
        if seg[0] == "line":
            idx = seg[1]
            if code_mask[idx]:
                rewritten_segments.append(("line", lines[idx]))
            else:
                rewritten_segments.append(("line", _rewrite_footnote_spans(lines[idx], masked_lines[idx], mapping)))
        else:
            _, old_num, blk = seg
            new_num = mapping.get(old_num, old_num)
            new_blk = []
            for bi, li in enumerate(blk):
                orig = lines[li]
                if code_mask[li]:
                    new_blk.append(orig)
                    continue
                clean = masked_lines[li]
                if bi == 0:
                    dm = fn_def.match(orig)
                    if dm and clean[:dm.end(3)] == orig[:dm.end(3)]:
                        if _fn_def_opens_fence(orig):
                            new_blk.append(orig[:dm.start(2)] + str(new_num) + orig[dm.end(2):])
                            continue
                        head = orig[:dm.start(2)] + str(new_num) + orig[dm.end(2):dm.end(3)]
                        tail = _rewrite_footnote_spans(orig, clean, mapping, offset=dm.end(3))
                        new_blk.append(head + tail[dm.end(3):])
                        continue
                new_blk.append(_rewrite_footnote_spans(orig, clean, mapping))
            rewritten_segments.append(("def", new_num, new_blk))

    # Sort runs of footnote definition blocks separated only by blank lines
    sorted_out = []
    si = 0
    n_seg = len(rewritten_segments)
    while si < n_seg:
        if rewritten_segments[si][0] == "def":
            run = [rewritten_segments[si]]
            gaps = []
            sj = si + 1
            while sj < n_seg:
                gk = sj
                gap_lines = []
                while gk < n_seg and rewritten_segments[gk][0] == "line" and not rewritten_segments[gk][1].strip():
                    gap_lines.append(rewritten_segments[gk][1])
                    gk += 1
                if gk < n_seg and rewritten_segments[gk][0] == "def":
                    gaps.append(gap_lines)
                    run.append(rewritten_segments[gk])
                    sj = gk + 1
                    continue
                break
            run.sort(key=lambda item: item[1])
            for idx_b, item in enumerate(run):
                if idx_b > 0:
                    sorted_out.extend(gaps[idx_b - 1])
                sorted_out.extend(item[2])
            si = sj
            continue
        sorted_out.append(rewritten_segments[si][1])
        si += 1

    return sorted_out, mapping, None


def renumber_footnotes(lines):
    """Renumber [^N] refs, [^N]: defs, and cross-references sequentially; return (lines, mapping)."""
    out, mapping, err = renumber_footnotes_checked(lines)
    if err:
        return list(lines), {}
    return out, mapping
# Highlighted text: ==like this== (exported as a yellow highlight in Word)
MARK_RE = re.compile(r"==(?=\S).+?(?<=\S)==")
# A link to another note: [[Folder/Name]], [[Folder/Name#Heading]], [[Folder/Name|shown text]];
# groups: the note, the heading, the shown text
LINK_RE = re.compile(r"\[\[\s*([^\s\[\]|#][^\[\]|#]*)(?:#([^\[\]|]*))?(?:\|([^\[\]]*))?\]\]")
# A footnote definition is a note, not part of the essay. [^1] in the text is only a reference.
FOOTNOTE_DEF_RE = re.compile(r"^[ \t]*\[\^[0-9]+\]:")
# A word limit kept in the note, written as "// Word limit 2,000". Read tolerantly: any case,
# an optional colon, commas in the number. Matched at the start of a line, so deleting that
# line removes the limit. Nothing else stores it.
WORD_LIMIT_RE = re.compile(r"^\s*//\s*word limit:?\s*([\d,]+)", re.I)
FOOTREF_RE = re.compile(r"\[\^[0-9]+\]")
IMAGE_RE = re.compile(r"!\[([^\]]*)\]\([^)\s]*\)")          # ![alt](url)
MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)\s]*\)")         # [text](url)
FENCE_RE = re.compile(r"^[ \t]*```")
RULE_RE = re.compile(r"^[ \t]*[|:=>-][ \t|:=>-]*$")         # ---, ===, | --- |, a bare >
# Abbreviations expand when a word is finished (space, punctuation, Enter); add your own with
# Option+A, or in ABBREV_FILE, one "SHORT = Long form" per line ("SHORT =" turns a built-in one off).
DEFAULT_ABBREVIATIONS = {"CL": "Common Law", "EL": "Equity Law", "LCh": "Lord Chancellor"}
ABBREV_HEADER = ("# Abbreviations: they expand when you finish the word (space, punctuation, Enter).\n"
                 "# One per line: SHORT = Long form. Exact case; whole words only. SHORT = (nothing) turns one off.\n")
# Offered in the Option+A list when your notes already use the short form
SUGGESTED_ABBREVIATIONS = {
    "EQ": "Equity", "RT": "resulting trust", "CT": "constructive trust", "ET": "express trust",
    "DoC": "duty of care", "BoD": "breach of duty", "PQ": "problem question", "EP": "European Parliament",
    "HR": "Human Rights", "esp": "especially", "bc": "because", "smth": "something", "govt": "government",
}
# Never abbreviations: they're part of citations, court names and judges' titles ([1932] AC 562,
# [2004] EWHC 786 (QB), Smith LJ), so expanding them as you type would change what you wrote
NEVER_EXPAND = {
    "AC", "QB", "KB", "Ch", "ChD", "Fam", "WLR", "ER", "All", "LR", "UKSC", "UKHL", "UKPC", "EWCA", "EWHC",
    "Civ", "Crim", "Admin", "HL", "CA", "SC", "PC", "CJ", "LJ", "LJJ", "MR", "VC", "JSC", "LC", "QC", "KC",
    "ECR", "CMLR", "EHRR", "ECHR", "ECJ", "TEU", "TFEU", "EU", "UK", "DPP", "BCLC", "WTLR", "LQR", "CLJ",
}
ABBREV_ENDS = " .,;:!?)]}\"'\u201d\u2019"
BULLET_RE = re.compile(r"^(\s*)([-*+]|\d+[.)]|>)(\s+)(\[[ xX]\]\s+)?")
TODO_RE = re.compile(r"^\s*-\s+\[( )\](?=\s|$)")


def shorten_note_name(rel, room):
    """A note's path cut to `room` characters: the folder goes first ("…/Name.md"), then the name's end."""
    if len(rel) <= room:
        return rel
    folder, _, name = rel.rpartition("/")
    if folder and len(name) + 2 <= room:
        return "…/" + name
    name = name or rel
    return name[:max(1, room - 1)] + "…"


def search_row(rel, number, line, j, n, room):
    """One ^P result in `room` columns: `name:line   text`, the text centred on the match at j (n long).
    A narrow row shortens the name before it cuts the match."""
    text = line.strip()
    j = max(0, j - (len(line) - len(line.lstrip())))
    wanted = min(n, 30) + 12  # the match and a little around it
    tail = f":{number}   "
    prefix = shorten_note_name(rel, max(8, room - len(tail) - min(wanted, len(text)))) + tail
    avail = max(1, room - len(prefix))
    if len(text) <= avail:
        return prefix + text
    a = max(0, min(j + n // 2 - avail // 2, len(text) - avail))
    if n >= avail - 2:
        a = j  # the match alone fills the row: start at it
    end = a + avail
    body = text[a:end]
    if 0 < a < j:
        body = "…" + body[1:]
    if end < len(text) and end - 1 >= j + n:
        body = body[:-1] + "…"
    return prefix + body


def todo_row(text, note, room):
    """A to-do in `room` columns: the to-do is kept; the note name is cut first (not below 10
    characters), then dropped, and only then is the to-do cut."""
    free = room - len(text) - 3
    if free >= len(note):
        return f"{text} · {note}"
    if free >= 10:
        return f"{text} · …{note[-(free - 1):]}"
    return text if len(text) <= room else text[:max(1, room - 1)] + "…"


def pick_footer(verb, width):
    """The list footer, dropping whole parts until it fits in `width`: never cut mid-word."""
    verb += "es" if verb.endswith(("s", "x", "sh", "ch")) else "s"
    for text in (f"type to filter · click or Enter {verb} · Esc cancels",
                 f"type to filter · Enter {verb} · Esc cancels",
                 f"Enter {verb} · Esc cancels", "Esc cancels", "Esc"):
        if len(text) <= width:
            return text
    return ""
BOLD_RE = re.compile(r"\*\*[^*]+\*\*")
ITALIC_RE = re.compile(r"(?<![*\w])[*_][^*_\s][^*_]*[*_](?![*\w])")


def link_name(rel):
    """A note's name as links write it: Folder/Name, without .md."""
    rel = rel.replace(os.sep, "/")
    return rel[:-3] if rel.lower().endswith(".md") else rel


def link_index(rels):
    """What links can point to, from the notes' paths relative to the notes folder: by full name
    (lower case, with extension), and by bare name (all the notes called that)."""
    exact, names = {}, {}
    for rel in rels:
        r = rel.replace(os.sep, "/")
        exact.setdefault(r.lower(), rel)
        names.setdefault(os.path.splitext(r.rpartition("/")[2])[0].lower(), []).append(rel)
    return exact, names


def link_matches(target, index):
    """The notes a link's target could mean: [[Folder/Name]] that note, and a bare [[Name]] every
    note of that name, in any folder. Exactly one: the link works."""
    exact, names = index
    t = "/".join(p for p in target.strip().lower().split("/") if p)
    for cand in ((t,) if t.lower().endswith(NOTE_EXTS) else (t + ".md", t + ".txt")):
        if cand in exact:
            return [exact[cand]]
    return list(names.get(t, ())) if t and "/" not in t else []


def link_text(m):
    """What a link reads as in an export: its shown text, or the note's name."""
    name = link_name(m.group(1).strip().rstrip("/")).rpartition("/")[2]
    return (m.group(3) or "").strip() or name


def body_words(lines):
    """Words in the note's body, for a timed essay.

    // comments are left out, and so is a whole [^n]: footnote line. Markdown markers
    are not words: headings, bullets and quotes, *italic*, **bold**, ==highlight==,
    `code`, rules and table rules. A link counts as the words it shows. [^1] in the
    text is a reference, not a word."""
    total = 0
    for raw in lines:
        line = COMMENT_RE.sub("", raw)
        if not line.strip() or FOOTNOTE_DEF_RE.match(line) or FENCE_RE.match(line) or RULE_RE.match(line):
            continue
        if "[[" in line:
            line = LINK_RE.sub(link_text, line)
        line = IMAGE_RE.sub(r"\1", line)
        line = MD_LINK_RE.sub(r"\1", line)
        line = FOOTREF_RE.sub(" ", line)
        m = BULLET_RE.match(line)
        if m:
            line = line[m.end():]
        else:
            m = HEADING_RE.match(line)
            if m:
                line = line[m.end():]
        line = re.sub(r"\s+#+\s*$", "", line)
        line = line.replace("|", " ").replace("**", "").replace("__", "").replace("==", "")
        line = re.sub(r"`+|(?<!\w)[*_]+|[*_]+(?!\w)|[\[\]]+", "", line)
        total += len(line.split())
    return total


def exam_clock(seconds):
    """Time left: h:mm:ss from an hour up, otherwise mm:ss."""
    h, rem = divmod(max(0, int(seconds)), 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def exam_over(seconds):
    """How long since the end: +3:12, or +h:mm:ss from an hour on."""
    h, rem = divmod(max(0, int(seconds)), 3600)
    m, s = divmod(rem, 60)
    return f"+{h}:{m:02d}:{s:02d}" if h else f"+{m}:{s:02d}"


def exam_words_text(words, limit, running, essay=False):
    """1,214/2,000 words while a limit applies: the exam clock is still running, or essay mode
    (no clock). Once the clock has stopped, 1,987 words, even if a limit was set."""
    if limit and (running or essay):
        return f"{words:,}/{limit:,} words"
    if words == 1:
        return "1 word"
    return f"{words:,} words"


def word_limit_line(n):
    """The comment written into the note. The reader also accepts looser forms."""
    return f"// Word limit {n:,}"


def word_limit_at(lines):
    """(line index, limit) of the first word-limit comment, or (None, None).

    The same range the prompt accepts: 1 to 1,000,000. A longer digit string is not a
    limit (and is not passed to int(), which rejects it on Python 3.11)."""
    for i, line in enumerate(lines):
        m = WORD_LIMIT_RE.match(line)
        if not m:
            continue
        digits = m.group(1).replace(",", "").lstrip("0")
        if not digits or len(digits) > 7:
            continue
        n = int(digits)
        if 1 <= n <= 1000000:
            return i, n
    return None, None


def essay_status(words, limit, footnotes):
    """(status text, the count inside it, whether the count is past the limit).

    1,214/2,000 words, and · 12 fn when the note has footnotes. On the limit is not past it.
    Footnote definitions are not part of the word count."""
    count = exam_words_text(words, limit, False, essay=True)
    text = f"{count} · {footnotes} fn" if footnotes else count
    return text, count, words > limit


def exam_status(remaining, words, limit):
    """(status text, the count inside it, whether the count is over the limit).
    remaining > 0 while the exam runs; at 0 and below, time is up."""
    over = limit is not None and words > limit
    if remaining > 0:
        count = exam_words_text(words, limit, True)
        return f"{exam_clock(remaining)}  {count}", count, over
    count = exam_words_text(words, limit, False)
    return f"Time's up · {count} · {exam_over(-remaining)}", count, over


def exam_warning(minutes, remaining, told10, told5):
    """The one-off note when the clock first shows 10 or 5 minutes, or None.
    An exam that started on that minute doesn't announce it straight away.
    Returns (message or None, told10, told5)."""
    if remaining <= 0:
        return None, True, True
    left, span = int(remaining), minutes * 60
    if left <= 300 and not told5 and span > 300:
        return "5 minutes left", True, True
    if left <= 600 and not told10 and span > 600:
        return "10 minutes left", True, told5
    return None, told10, told5


def exam_bar_text(name, message, essential, width, save=""):
    """One status line of `width` columns. The clock and the count stay whole, on the right.
    A note such as "10 minutes left" comes before the note's name, which is cut first.
    On the essay bar, `save` ("● unsaved" or "✓ saved") sits between the name and the count,
    and the name is cut before it. A message outranks that save state: the message stays
    whole, and the save state is dropped before the message is cut. One space stays before
    the count. A message that cannot show six characters is left off."""
    if width <= 0:
        return ""
    essential = essential[:width]
    room = width - len(essential)

    def plain():
        parts = [p for p in (message, name) if p]
        left = (" " + "  ".join(parts)) if parts else ""
        if len(left) > room:
            left = left[:room]
        return left.ljust(room) + essential

    if not save:
        return plain()
    # Essay bar. One space stays before the count. A message shows whole, or at least
    # six characters; a shorter fragment is dropped. The name is cut first, and the
    # save state is dropped before that message is cut.
    left = essay_bar_left(name, message or "", save, room)
    return left.ljust(room) + essential


def essay_bar_left(name, message, save, room):
    """The essay bar's left side, at most `room` columns, padded out to `room`.

    A non-empty side ends in a space (two, when the save state is there), so the count
    never sits against it. The name is cut first. A message is kept whole when it fits;
    otherwise a prefix of at least six characters, or nothing. The save state is dropped
    before the message is cut."""
    if room <= 0:
        return ""
    name, message, save = name or "", message or "", save or ""

    def pack(msg, nm, state):
        parts = [p for p in (msg, nm, state) if p]
        if not parts:
            return ""
        body = " " + "  ".join(parts)
        # The save state keeps the ordinary bar's two-space gap. Anything else keeps one
        # space, so a cut name or message never sits against the count.
        tail = "  " if state else " "
        if len(body) + len(tail) > room:
            return None
        return body + tail

    def place(msg, nm, state):
        """Fit this exact message: cut the name, then drop the save state."""
        dropped = False
        while True:
            got = pack(msg, nm, state)
            if got is not None:
                return got
            if nm:
                nm = nm[:-1]
                continue
            if state and not dropped:
                state, nm, dropped = "", name, True
                continue
            return None

    shown = place(message, name, save) if message else None
    if message and shown is None and len(message) > 6:
        for n in range(len(message) - 1, 5, -1):  # 6 characters is the shortest fragment kept
            shown = place(message[:n], name, save)
            if shown is not None:
                break
    if not shown:
        shown = place("", name, save) or ""
    return shown.ljust(room)


def essay_bar_text(name, message, status, dirty, width):
    """Essay status line. The count stays whole on the right.

    With no message, ● unsaved or ✓ saved comes next and the name is cut first.
    A message outranks the save state. At least one space stays before the count,
    and a message that cannot show six characters is left off."""
    state = "● unsaved" if dirty else "✓ saved"
    return exam_bar_text(name, message, status, width, state)


def pair_of(attr):
    """The colour pair inside a curses attribute. curses.pair_number() overflows on attributes
    that include A_ITALIC (bit 31) with macOS's ncurses: it crashed drawing italic typos."""
    return (attr & curses.A_COLOR) >> 8


def next_marker(marker):
    if marker[:-1].isdigit():
        return str(int(marker[:-1]) + 1) + marker[-1]
    return marker


@lru_cache(maxsize=8192)
def wrap_starts(s, w, hang=0):
    """Offsets where each soft-wrapped row of `s` begins (word wrap at width w).
    Rows after the first are `hang` cells narrower: they are drawn shifted right by it."""
    starts = [0]
    i = 0
    width = w
    while len(s) - i > width:
        j = s.rfind(" ", i, i + width)
        i = j + 1 if j > i else i + width
        starts.append(i)
        width = w - hang
    return tuple(starts)


@lru_cache(maxsize=8192)
def wrap_layout(s, w):
    """(row starts, hang) for a line in a w-wide pane. The one source of truth for hanging indents:
    continuation rows of a list item or quote start `hang` cells in, under the item's text. The
    hang is the width of the marker (`- `, `1. `, `- [ ] `, `> `, plus any nesting indent), none
    when it would take more than half the width or the pane is under 20 wide. Display only."""
    hang = 0
    if w >= 20 and len(s) > w:
        m = BULLET_RE.match(s)
        if m and m.end() <= w // 2:
            hang = m.end()
    return wrap_starts(s, w, hang), hang


# Find and replace matches the exact text, capitals included: citations and case names are
# case-sensitive ("[1932] AC 562", "Re Polemis").
def saves_as_is(path, buf):
    """Whether saving buf, as loaded from path, writes back exactly the bytes that are there."""
    with open(path, "rb") as f:
        data = f.read()
    text = "\n".join(buf.lines) + "\n"
    return data in (text.encode("utf-8"), text[:-1].encode("utf-8"))


def replace_lines(lines, find, repl):
    """(lines with every `find` replaced by `repl`, how many were replaced)."""
    n = sum(line.count(find) for line in lines)
    return ([line.replace(find, repl) for line in lines] if n else lines[:]), n


def moved_col(line, cx, find, repl):
    """Where a cursor at column cx of `line` belongs once every `find` in the line is replaced:
    the same place in the text around it, or the end of the replacement if it was inside a match."""
    shift, j = 0, line.find(find)
    while 0 <= j < cx:
        if j + len(find) > cx:
            return j + shift + len(repl)
        shift += len(repl) - len(find)
        j = line.find(find, j + len(find))
    return cx + shift


# --- Text buffer -------------------------------------------------------------

def read_note(path):
    """(lines, encoding message or None, mtime_ns) for a note, exactly as Buffer.load sees it.
    Raises OSError if the file can't be read."""
    data, st = _safe_read_bytes(path, tutorial=TUTORIAL_MODE, root=NOTES_DIR)
    mtime = st.st_mtime_ns
    label = None
    for enc, label in (("utf-8-sig", None), ("cp1252", "Windows-1252"), ("latin-1", "Latin-1")):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    note = f"Opened as {label} text — it will be saved as UTF-8" if label else None
    text = text.replace("\r\n", "\n").replace("\r", "\n").expandtabs(4)
    text = CONTROL_RE.sub("\N{REPLACEMENT CHARACTER}", text)  # stray control bytes can't be drawn
    lines = text.split("\n")
    if len(lines) > 1 and lines[-1] == "":
        lines.pop()
    return lines, note, mtime


def scan_cases(lines):
    """[(line, column, length, case name, citation or "")] for each case name in a note's lines."""
    hits = []
    for i, line in enumerate(lines):
        for m in CASE_RE.finditer(line):
            rest = line[m.end():]
            cm = CITE_RE.match(line, m.end() + len(rest) - len(rest.lstrip(" ,*_")))
            cite = " ".join(cm.group().split()) if cm else ""
            hits.append((i, m.start(), len(m.group()), " ".join(m.group().split()), cite))
    return hits


class Buffer:
    def __init__(self, path):
        self.path = path
        self.lines = [""]
        self.cy = self.cx = 0
        self.dirty = False
        self.changed_at = 0.0
        self.dirty_since = None   # when the first unsaved change was made
        self.disk_mtime = None    # file's mtime when we last read or wrote it
        self.note = None          # message to show after opening (e.g. encoding)
        self.recovery_path = None
        self.save_failed = False
        self.last_save_try = 0.0
        self.undo_stack, self.redo_stack = [], []  # (lines, cy, cx, selection anchor)
        self.sel_anchor = None  # the editing pane's selection anchor, kept with each undo step
        self._last_kind, self._last_time = None, 0.0
        self._after = None  # cursor position after the last edit: moving away starts a new undo step
        self.version = 0    # bumped on every change, so derived values (word count) can be cached
        self._words = (None, 0)
        self._body = (None, 0)
        self._limit = (None, None)  # (cache key, word limit or None)
        self._fn = (None, 0)
        if os.path.exists(path):
            self.load()

    def load(self):
        self.lines, note, self.disk_mtime = read_note(self.path)
        if note:
            self.note = note
        self.version = getattr(self, "version", 0) + 1

    def save(self):
        """Write the note so it is never half-written and never overwrites a newer copy
        saved elsewhere (another pane or app); in that case ours goes to a conflict copy.
        Returns a message when that happened. Raises OSError if the write fails."""
        note = None
        if TUTORIAL_MODE and (os.path.islink(self.path) or not _tutorial_path_safe(self.path, NOTES_DIR)):
            raise PermissionError("Tutorial mode cannot save outside the tutorial folder")
        target = self.path if TUTORIAL_MODE else os.path.realpath(self.path)  # write through symlinks outside tutorial
        try:
            st = os.stat(target)
        except FileNotFoundError:
            st = None
        if st and st.st_mtime_ns != self.disk_mtime:
            base, ext = os.path.splitext(self.path)
            conflict_path = f"{base} (conflict {datetime.datetime.now():%d %b %H.%M.%S}){ext}"
            if TUTORIAL_MODE and (os.path.islink(conflict_path) or not _tutorial_path_safe(conflict_path, NOTES_DIR)):
                raise PermissionError("Tutorial mode cannot save outside the tutorial folder")
            self.path = target = conflict_path
            note = f"This note was changed elsewhere — your version is saved as “{os.path.basename(target)}”"
            st = None
        _atomic_write_text(
            target,
            "\n".join(self.lines) + "\n",
            prefix=".note-",
            suffix=".saving~",
            mode=(st.st_mode if st else None),
            fsync=True,
            tutorial=TUTORIAL_MODE,
        )
        self.disk_mtime = os.stat(target).st_mtime_ns
        self.dirty, self.dirty_since = False, None
        self._last_kind = None  # typing after a save is a new undo step
        return note

    # Undo: snapshot the whole buffer before each edit, merging runs of typing.
    def checkpoint(self, kind, boundary=False):
        now = time.time()
        merge = (kind in ("type", "delete") and kind == self._last_kind and now - self._last_time < 2
                 and not boundary and (self.cy, self.cx) == self._after)
        if not merge:
            self.undo_stack.append((self.lines[:], self.cy, self.cx, self.sel_anchor))
            del self.undo_stack[:-300]
            self.redo_stack.clear()
        self._last_kind, self._last_time = kind, now
        if not self.dirty:
            self.dirty_since = now
        self.dirty, self.changed_at = True, now
        self.version += 1

    def remember_selection(self, cy, cx, anchor):
        """A selection was cleared without an edit: make that an undo step, so ^Z brings it back."""
        self.undo_stack.append((self.lines[:], cy, cx, anchor))
        del self.undo_stack[:-300]
        self._last_kind = None

    def touch(self):
        """The text changed without a new undo step (e.g. trying the next spelling suggestion)."""
        now = time.time()
        if not self.dirty:
            self.dirty_since = now
        self.dirty, self.changed_at = True, now
        self.version += 1

    def _swap(self, src, dst):
        if not src:
            return False
        dst.append((self.lines[:], self.cy, self.cx, self.sel_anchor))
        lines, self.cy, self.cx, self.sel_anchor = src.pop()
        changed, self.lines = lines != self.lines, lines
        self._last_kind = None
        if changed:  # not when only a selection comes back
            self.touch()
        return True

    def word_count(self):
        """Words in the note, recounted only after a change (it ran on every frame)."""
        key = (self.version, len(self.lines))
        if self._words[0] != key:
            self._words = (key, sum(len(l.split()) for l in self.lines))
        return self._words[1]

    def body_word_count(self):
        """Body words for an exam, recounted only after a change (the status reads it every frame)."""
        key = (self.version, len(self.lines))
        if self._body[0] != key:
            self._body = (key, body_words(self.lines))
        return self._body[1]

    def word_limit(self):
        """The note's word limit, or None. Reread only after the text changes."""
        key = (self.version, len(self.lines))
        if self._limit[0] != key:
            self._limit = (key, word_limit_at(self.lines)[1])
        return self._limit[1]

    def footnote_count(self):
        """Footnote definitions. Recounted only after the text changes."""
        key = (self.version, len(self.lines))
        if self._fn[0] != key:
            self._fn = (key, sum(1 for line in self.lines if FOOTNOTE_DEF_RE.match(line)))
        return self._fn[1]

    def undo(self):
        return self._swap(self.undo_stack, self.redo_stack)

    def redo(self):
        return self._swap(self.redo_stack, self.undo_stack)

    # Edits
    def insert(self, text, kind="type"):
        self.checkpoint(kind, boundary=(text == " "))
        parts = text.split("\n")
        line = self.lines[self.cy]
        before, after = line[:self.cx], line[self.cx:]
        if len(parts) == 1:
            self.lines[self.cy] = before + text + after
            self.cx += len(text)
        else:
            self.lines[self.cy:self.cy + 1] = [before + parts[0], *parts[1:-1], parts[-1] + after]
            self.cy += len(parts) - 1
            self.cx = len(parts[-1])
        self._after = (self.cy, self.cx)

    def newline(self, plain=False):
        """Split the line, continuing bullets/numbering; Enter on an empty bullet ends the list.
        plain (Shift+Enter): no new bullet, just indent to line up under the bullet's text."""
        self.checkpoint("enter")
        line = self.lines[self.cy]
        m = BULLET_RE.match(line)
        if plain and m and self.cx >= m.end() and m.group(2) != ">":
            prefix = " " * m.end()
        elif plain:
            prefix = re.match(r"\s*", line).group()[:self.cx]
        elif not m and (parent := self.parent_bullet()) and self.cx >= parent.end():
            # Enter on a Shift+Enter continuation line starts the next bullet
            prefix = parent.group(1) + next_marker(parent.group(2)) + " " + ("[ ] " if parent.group(4) else "")
        elif m and self.cx >= m.end():
            if not line[m.end():].strip():
                if m.group(1):  # an empty nested bullet moves out a level
                    outdented = m.group(1)[:-2] + m.group(2) + " " + (m.group(4) or "")
                    self.lines[self.cy] = outdented
                    self.cx = len(outdented)
                else:           # an empty top-level bullet ends the list
                    self.lines[self.cy] = ""
                    self.cx = 0
                return
            prefix = m.group(1) + next_marker(m.group(2)) + " " + ("[ ] " if m.group(4) else "")
        else:
            prefix = re.match(r"\s*", line).group()[:self.cx]
        self.lines[self.cy] = line[:self.cx]
        self.lines.insert(self.cy + 1, prefix + line[self.cx:])
        self.cy += 1
        self.cx = len(prefix)

    def parent_bullet(self):
        """If the current line is an indented continuation of a bullet, that bullet's match."""
        indent = len(self.lines[self.cy]) - len(self.lines[self.cy].lstrip(" "))
        if not indent or not self.lines[self.cy].strip():
            return None
        for i in range(self.cy - 1, -1, -1):
            line = self.lines[i]
            m = BULLET_RE.match(line)
            if m:
                return m if m.end() == indent and m.group(2) != ">" else None
            if not line.strip() or len(line) - len(line.lstrip(" ")) != indent:
                return None
        return None

    def backspace(self):
        if self.cx == 0 and self.cy == 0:
            return
        self.checkpoint("delete")
        if self.cx > 0:
            line = self.lines[self.cy]
            self.lines[self.cy] = line[:self.cx - 1] + line[self.cx:]
            self.cx -= 1
        else:
            prev = self.lines[self.cy - 1]
            self.lines[self.cy - 1] = prev + self.lines.pop(self.cy)
            self.cy -= 1
            self.cx = len(prev)
        self._after = (self.cy, self.cx)

    def delete(self):
        line = self.lines[self.cy]
        if self.cx == len(line) and self.cy == len(self.lines) - 1:
            return
        self.checkpoint("delete")
        if self.cx < len(line):
            self.lines[self.cy] = line[:self.cx] + line[self.cx + 1:]
        else:
            self.lines[self.cy] = line + self.lines.pop(self.cy + 1)
        self._after = (self.cy, self.cx)

    def delete_word_left(self):
        """Option+Backspace: the word before the cursor (and the spaces after it)."""
        if self.cx == 0:
            return self.backspace()
        line, i = self.lines[self.cy], self.cx
        while i > 0 and not line[i - 1].isalnum():
            i -= 1
        while i > 0 and line[i - 1].isalnum():
            i -= 1
        self.checkpoint("delete", boundary=True)
        self.lines[self.cy] = line[:i] + line[self.cx:]
        self.cx = i
        self._after = (self.cy, self.cx)

    def delete_word_right(self):
        """Option+Fn+Backspace: the word after the cursor."""
        line, i = self.lines[self.cy], self.cx
        if i >= len(line):
            return self.delete()
        while i < len(line) and not line[i].isalnum():
            i += 1
        while i < len(line) and line[i].isalnum():
            i += 1
        self.checkpoint("delete", boundary=True)
        self.lines[self.cy] = line[:self.cx] + line[i:]
        self._after = (self.cy, self.cx)

    def cut_line(self):
        self.checkpoint("cut")
        line = self.lines[self.cy]
        if len(self.lines) == 1:
            self.lines[0] = ""
        else:
            del self.lines[self.cy]
            self.cy = min(self.cy, len(self.lines) - 1)
        self.cx = 0
        return line

    def indent(self):
        self.checkpoint("indent")
        self.lines[self.cy] = "  " + self.lines[self.cy]
        self.cx += 2

    def outdent(self):
        line = self.lines[self.cy]
        n = min(2, len(line) - len(line.lstrip(" ")))
        if n:
            self.checkpoint("indent")
            self.lines[self.cy] = line[n:]
            self.cx = max(0, self.cx - n)

    # Movement
    def left(self):
        if self.cx > 0:
            self.cx -= 1
        elif self.cy > 0:
            self.cy -= 1
            self.cx = len(self.lines[self.cy])

    def right(self):
        if self.cx < len(self.lines[self.cy]):
            self.cx += 1
        elif self.cy < len(self.lines) - 1:
            self.cy += 1
            self.cx = 0

    def word_left(self):
        if self.cx == 0:
            return self.left()
        line, i = self.lines[self.cy], self.cx
        while i > 0 and not line[i - 1].isalnum():
            i -= 1
        while i > 0 and line[i - 1].isalnum():
            i -= 1
        self.cx = i

    def word_right(self):
        line, i = self.lines[self.cy], self.cx
        if i >= len(line):
            return self.right()
        while i < len(line) and not line[i].isalnum():
            i += 1
        while i < len(line) and line[i].isalnum():
            i += 1
        self.cx = i


# --- Spell checking ----------------------------------------------------------

SPELL_SWIFT = r'''// lawnotes spelling helper: one JSON request per line on stdin, one JSON reply per line on stdout.
// Uses the macOS system spell checker (same dictionary as Notes and Pages, including learned words).
import AppKit

let checker = NSSpellChecker.shared
let lang = CommandLine.arguments.count > 1 ? CommandLine.arguments[1] : "en_GB"
_ = checker.setLanguage(lang)
setvbuf(stdout, nil, _IOLBF, 0)

// Python indexes strings by code point; NSString by UTF-16 unit.
func scalars(_ s: String, _ utf16: Int) -> Int {
    let i = String.Index(utf16Offset: utf16, in: s)
    return s.unicodeScalars.distance(from: s.unicodeScalars.startIndex, to: i)
}

while let line = readLine() {
    guard let data = line.data(using: .utf8),
          let req = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else { continue }
    let text = req["text"] as? String ?? ""
    var reply: [String: Any] = ["id": req["id"] ?? 0]
    switch req["op"] as? String ?? "" {
    case "check":
        var bad: [[Int]] = []
        var start = 0
        let length = (text as NSString).length
        while start < length {
            let r = checker.checkSpelling(of: text, startingAt: start, language: lang, wrap: false,
                                          inSpellDocumentWithTag: 0, wordCount: nil)
            if r.location == NSNotFound || r.length == 0 || r.location < start { break }
            let a = scalars(text, r.location)
            bad.append([a, scalars(text, r.location + r.length) - a])
            start = r.location + r.length
        }
        reply["bad"] = bad
    case "suggest":
        let r = NSRange(location: 0, length: (text as NSString).length)
        reply["words"] = checker.guesses(forWordRange: r, in: text, language: lang, inSpellDocumentWithTag: 0) ?? []
    case "learn":
        checker.learnWord(text)
        reply["ok"] = true
    default:
        break
    }
    if let out = try? JSONSerialization.data(withJSONObject: reply), let s = String(data: out, encoding: .utf8) {
        print(s)
    }
}
'''


class Speller:
    """Spelling via a tiny compiled Swift helper around the macOS spell checker.

    Lines are checked in the background: lookup() returns None until the reply
    arrives, and poll() collects replies without ever blocking typing."""

    def __init__(self, lang):
        self.lang = lang
        self.proc = None
        self.cache, self.waiting, self.replies = {}, {}, {}
        self.guesses, self.guessing = {}, {}  # word -> suggestions; request id -> word
        self.in_flight = set()
        self.next_id, self.last_send = 0, 0.0
        self.partial = b""
        self.state = "starting"
        threading.Thread(target=self._start, daemon=True).start()

    def _start(self):
        try:
            if HELPERS_DIR:  # prebuilt; if it is missing, spelling is off rather than compiled
                exe = os.path.join(HELPERS_DIR, "spell-helper")
                if not os.access(exe, os.X_OK):
                    raise RuntimeError("no prebuilt spelling helper")
            else:
                exe = os.path.join(CACHE_DIR, "spell-helper")
            stamp = exe + ".sha256"
            digest = hashlib.sha256(SPELL_SWIFT.encode()).hexdigest()
            fresh = HELPERS_DIR or (os.path.exists(exe) and os.path.exists(stamp) and open(stamp).read() == digest)
            if not fresh:  # compile once (a few seconds), then reuse
                if not shutil.which("swiftc"):
                    raise RuntimeError("swiftc not found")
                self.state = "compiling"
                os.makedirs(CACHE_DIR, exist_ok=True)
                with open(exe + ".swift", "w") as f:
                    f.write(SPELL_SWIFT)
                subprocess.run(["swiftc", "-O", exe + ".swift", "-o", exe],
                               check=True, capture_output=True, timeout=600)
                with open(stamp, "w") as f:
                    f.write(digest)
            self.proc = subprocess.Popen([exe, self.lang], stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            os.set_blocking(self.proc.stdout.fileno(), False)
            self.state = "ready"
        except Exception:
            self.state = "off"

    @property
    def busy(self):
        """True while replies are due soon, so the editor should check back quickly."""
        return self.state in ("starting", "compiling") or (
            bool(self.waiting or self.guessing) and time.time() - self.last_send < 3)

    def _send(self, op, text):
        if self.state != "ready":
            return None
        self.next_id += 1
        try:
            self.proc.stdin.write((json.dumps({"id": self.next_id, "op": op, "text": text}) + "\n").encode())
            self.proc.stdin.flush()
        except OSError:
            self.state = "off"
            return None
        self.last_send = time.time()
        return self.next_id

    def lookup(self, line):
        """Misspelt (start, length) spans in a line, () if none, or None while being checked."""
        if line in self.cache:
            return self.cache[line]
        if self.state == "off" or not line.strip():
            return ()
        if line not in self.in_flight:
            rid = self._send("check", line)
            if rid:
                self.waiting[rid] = line
                self.in_flight.add(line)
        return None

    def poll(self, wait=0.0):
        """Collect replies from the helper; True if new spelling results arrived."""
        if self.state != "ready":
            return False
        fd = self.proc.stdout.fileno()
        if wait and not select.select([fd], [], [], wait)[0]:
            return False
        try:
            data = os.read(fd, 1 << 16)
        except BlockingIOError:
            return False
        except OSError:
            data = b""
        if not data:  # helper exited
            self.state = "off"
            return False
        self.partial += data
        *lines, self.partial = self.partial.split(b"\n")
        got = False
        for raw in lines:
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            rid = msg.get("id")
            if rid in self.waiting:
                line = self.waiting.pop(rid)
                self.in_flight.discard(line)
                self.cache[line] = tuple((a, n) for a, n in msg.get("bad", []))
                got = True
            elif rid in self.guessing:
                self.guesses[self.guessing.pop(rid)] = (msg.get("words") or [])[:10]
                got = True
            else:
                self.replies[rid] = msg
        if len(self.cache) > 20000:
            self.cache.clear()
        return got

    def suggestions(self, word):
        """Suggested spellings for a word, or None until the helper has replied (never blocks)."""
        if word in self.guesses:
            return self.guesses[word]
        if self.state == "ready" and word not in self.guessing.values():
            rid = self._send("suggest", word)
            if rid:
                self.guessing[rid] = word
        return None

    def wait_for(self, lines, timeout=2.0):
        """Check several lines and wait (briefly) until all have results."""
        for line in lines:
            self.lookup(line)
        end = time.time() + timeout
        while self.waiting and self.state == "ready" and time.time() < end:
            self.poll(0.05)

    def call(self, op, text, timeout=2.0):
        rid = self._send(op, text)
        end = time.time() + timeout
        while rid and rid not in self.replies and self.state == "ready" and time.time() < end:
            self.poll(0.05)
        return self.replies.pop(rid, None)

    def close(self):
        if self.proc:
            try:
                self.proc.stdin.close()
                self.proc.terminate()
            except OSError:
                pass


# --- Clipboard and version history -------------------------------------------

# --- Export to Word and PDF -----------------------------------------------------

EXPORT_DIR = os.path.expanduser(os.environ.get("LAWNOTES_EXPORT_DIR", "~/Downloads"))
EXPORT_CSS = """html { color-scheme: light; }
body { font-family: "Times New Roman", Times, serif; font-size: 12pt; line-height: 1.5;
       color: #000; background: #fff; }
h1 { font-size: 16pt; } h2 { font-size: 14pt; } h3 { font-size: 12pt; }
.footnotes, section.footnotes { font-size: 10pt; }
mark { background: #fff200; color: #000; }"""


class ExportError(Exception):
    pass


def find_tool(name):
    """Find a program even when Law Notes runs with the minimal PATH macOS gives apps."""
    extra = ["/opt/homebrew/bin", "/usr/local/bin", os.path.expanduser("~/.local/bin")]
    return shutil.which(name, path=os.pathsep.join([os.environ.get("PATH", "")] + extra))


def export_markdown(lines, tables=False):
    """A note as Markdown for pandoc: case names in italics (OSCOLA), and indented lines that
    aren't part of a list kept as text (Markdown would otherwise turn them into code blocks).
    With tables, a Table of Cases and a Table of Legislation follow the title (the first # heading)."""
    out, in_list = [], False  # in_list: the last non-blank line belongs to a list
    for line in lines:
        if COMMENT_RE.search(line):  # comments are notes to yourself: not exported
            line = COMMENT_RE.sub("", line).rstrip()
            if not line.strip():
                continue
        if "[[" in line:  # links to other notes read as plain text: their shown text or the note's name
            line = LINK_RE.sub(link_text, line)
        stripped = line.lstrip(" ")
        indent = len(line) - len(stripped)
        if re.fullmatch(r"[-*+]\s*", stripped):  # an empty bullet carries nothing, and a lone "-"
            continue                              # under text can make pandoc see a table or heading
        if stripped:
            if indent >= 4 and not in_list:  # indentation outside a list is layout, not code
                line, indent = stripped, 0
            if BULLET_RE.match(line) and not stripped.startswith(">"):
                in_list = True
            elif indent == 0:
                in_list = False
        if not HEADING_RE.match(line):
            def italic_case(m):
                before = line[:m.start()]
                name = line[m.start():m.end()]
                for marker, other in (("*", "_"), ("_", "*")):
                    if (before.endswith(marker * 2) and not before.endswith(marker * 3)
                            and before.count(marker * 2) % 2 and not before.count(other) % 2):
                        return f"{marker}{name}{marker}"  # bold, but not already italic
                if before.endswith(("*", "_")):
                    return name  # the student already italicised this case
                return f"*{name}*"

            # Underscores are Markdown markers here, though CASE_RE treats them as word letters.
            for m in reversed(list(CASE_RE.finditer(line.replace("_", " ")))):
                line = line[:m.start()] + italic_case(m) + line[m.end():]
        out.append(line)
    if tables:
        title = next((i + 1 for i, line in enumerate(out) if line.startswith("# ")), 0)
        found = authorities(lines)
        if any(found.values()):
            out[title:title] = ["", tables_markdown(found), PAGE_BREAK, ""]
    return "\n".join(out) + "\n"


# --- Tables of cases and legislation (OSCOLA) ----------------------------------

# OSCOLA (4th ed, 1.7) lists cases by the first significant word of the name, so "R v", "Re",
# "In re" and "The" at the start are skipped when sorting; the entry keeps them.
_SORT_SKIP = re.compile(r"(?:(?:R|Rex|Regina)\s+v\.?\s+|(?:In\s+)?[Rr]e\s+|The\s+)+")
# Where a case was decided, as its report shows; an uncited case can't be placed, so it is
# listed with the UK cases.
_EU_REPORT = re.compile(r"\bECR\b|\bCMLR\b|\bEU:[CT]:")
_ECHR_REPORT = re.compile(r"\bEHRR\b|\bECHR\b")
_US_REPORT = re.compile(r"\b(?:US|NY|NJ|S\.?\s?Ct\.?|F\.?\s?(?:[234]d|Supp\.?)|A\.?\s?[23]d|N\.?\s?[EW]\.?(?:\s?[23]d)?"
                        r"|So\.?\s?[23]d|P\.?\s?[23]d)\s+\d|\([A-Z][a-z]+\.\s+\d{4}\)")
TREATIES = {"TEU": "Treaty on European Union (TEU)",
            "TFEU": "Treaty on the Functioning of the European Union (TFEU)"}
ECHR_TITLE = "Convention for the Protection of Human Rights and Fundamental Freedoms (European Convention on Human Rights)"
# A Word page break between the tables and the note (other formats ignore it)
PAGE_BREAK = '\n```{=openxml}\n<w:p><w:r><w:br w:type="page"/></w:r></w:p>\n```\n'


def _sort_key(name):
    skip = _SORT_SKIP.match(name)
    name = name[skip.end():] if skip else name
    return re.sub(r"[^\w\s]", "", name).lower().split()


def _initials(title):
    """Law Reform (Contributory Negligence) Act → LR(CN)A, to recognise LR(CN)A 1945 in a note."""
    return re.sub(r"[^A-Z()]", "", re.sub(r"\b([A-Z])[\w'’-]*", r"\1", title))


def authorities(lines):
    """The cases and legislation a note cites (comments left out), sorted for its tables.
    A case cited several times is listed once, with the citation if the note gives one."""
    cases, acts, other, treaties, conventions, short = {}, {}, {}, {}, {}, []
    for line in lines:
        line = COMMENT_RE.sub("", line)
        for m in CASE_RE.finditer(line):
            name = re.sub(r"\bv\.(?=\s)", "v", " ".join(m.group().split()))  # OSCOLA: no full stops
            c = cases.setdefault(name.lower().replace("’", "'"), [name, ""])
            if not c[1]:  # the first cited form wins (as in the case index)
                rest = line[m.end():]
                cm = CITE_RE.match(line, m.end() + len(rest) - len(rest.lstrip(" ,*_")))
                if cm:
                    cite = " ".join(cm.group().split())
                    c[:] = [name, re.sub(r"\b(?:[A-Z]\.){2,}", lambda d: d.group().replace(".", ""), cite)]  # A.C. → AC
        for m in STATUTE_RE.finditer(line):
            text = " ".join(m.group().split())
            treaty = re.search(rf"\b{_TREATY}$", text)
            if treaty:
                refs = treaties.setdefault(treaty.group(), [])
                ref = re.sub(r"(?<=[\d)])\s\(", "(", re.sub(r"^[A-Za-z]+\.?\s?|\s*\b(?:TEU|TFEU)$", "", text))
                if ref and ref not in refs:
                    refs.append(ref)
            elif re.fullmatch(r"(?:European|EU)\s+Convention.*", text):
                if re.fullmatch(r"(?:European|EU) Convention(?: (?:of|for|on) (?:the )?(?:Protection of )?(?:Human Rights|PHR).*)?", text):
                    text = ECHR_TITLE
                conventions.setdefault(text.lower(), text)
            elif re.fullmatch(r"[A-Z]{2,8}(?:\([A-Z]{1,4}\))?A \d{4}", text):
                short.append(text)
            elif re.search(r"\b(?:Act|Law) (?:of )?\d{4}$", text):
                text = re.sub(r"^The ", "", re.sub(r" of (\d{4})$", r" \1", text))
                into = acts if " Act " in f" {text} " else other  # "Trusts (Jersey) Law 1984" isn't a UK Act
                into.setdefault(re.sub(r"['’]", "", text).lower(), text)
    for text in short:  # LPA 1925: listed under the Act's full title if the note gives it
        abbrev, year = text.split(" ")
        if not any(t.endswith(" " + year) and _initials(t[:-5]) == abbrev for t in acts.values()):
            acts.setdefault(text.lower(), text)

    groups = {"UK cases": [], "EU cases": [], "European Court of Human Rights": [], "Cases from other jurisdictions": []}
    for name, cite in cases.values():
        where = ("EU cases" if _EU_REPORT.search(cite) else
                 "European Court of Human Rights" if _ECHR_REPORT.search(cite)
                 or re.search(r" v (?:United Kingdom|UK)$", name) else
                 "Cases from other jurisdictions" if _US_REPORT.search(cite) else "UK cases")
        groups[where].append((name, cite))
    for g in groups.values():
        g.sort(key=lambda c: (_sort_key(c[0]), c[0]))

    def art(refs):
        refs = sorted(refs, key=lambda r: (int(re.match(r"\d*", r).group() or 0), r))
        many = len(refs) > 1 or re.search(r",|\s(?:and|or|to)\s|[–-]", refs[0])
        return ("arts " if many else "art ") + ", ".join(refs)

    return {
        "cases": [(g, items) for g, items in groups.items() if items],
        "legislation": [(g, items) for g, items in (
            ("UK statutes", sorted(acts.values(), key=_sort_key)),
            ("Other legislation", sorted(other.values(), key=_sort_key)),
            ("EU treaties", [TREATIES[t] + (" " + art(refs) if refs else "")
                             for t, refs in sorted(treaties.items(), key=lambda t: t[0] != "TEU")]),
            ("Treaties and conventions", sorted(conventions.values(), key=_sort_key))) if items],
    }


def tables_markdown(found):
    """The Table of Cases and Table of Legislation as Markdown. Case names are in roman: OSCOLA
    italicises them in the text and footnotes, but not in tables of cases."""
    esc = lambda s: re.sub(r"([\\`*_\[\]<>~^=#|])", r"\\\1", s)
    out = []
    for title, groups in (("Table of Cases", found["cases"]), ("Table of Legislation", found["legislation"])):
        if not groups:
            continue
        out += ["## " + title, ""]
        for heading, items in groups:
            if len(groups) > 1:
                out += ["### " + heading, ""]
            out += [esc(" ".join(x for x in item if x) if isinstance(item, tuple) else item) for item in items]
            out.append("")
    return "\n".join(out)


def authority_hub_entries(notes):
    """Collect every case and statutory/treaty authority across notes: {'cases': [...], 'statutes': [...]}."""
    cases = {}
    statutes = {}
    for path, rel, lines in notes:
        code_mask, _, _, block_break_mask, container_start_mask = _code_and_structure_masks(lines)
        masked_lines = _mask_multiline_code_and_comments(
            lines, code_mask, block_break_mask=block_break_mask, container_start_mask=container_start_mask
        )
        for i, line in enumerate(lines):
            if code_mask[i]:
                continue
            clean = masked_lines[i]
            for m in CASE_RE.finditer(clean):
                name = re.sub(r"\bv\.(?=\s)", "v", " ".join(m.group().split()))
                key = name.lower().replace("’", "'")
                entry = cases.setdefault(key, {"kind": "case", "name": name, "cite": "", "hits": []})
                if not entry["cite"]:
                    rest = clean[m.end():]
                    cm = CITE_RE.match(clean, m.end() + len(rest) - len(rest.lstrip(" ,*_")))
                    if cm:
                        cite = " ".join(cm.group().split())
                        entry["cite"] = re.sub(r"\b(?:[A-Z]\.){2,}", lambda d: d.group().replace(".", ""), cite)
                entry["hits"].append((path, rel, i, m.start(), len(m.group())))
            for m in STATUTE_RE.finditer(clean):
                text = " ".join(m.group().split())
                key = text.lower().replace("’", "'")
                entry = statutes.setdefault(key, {"kind": "statute", "name": text, "cite": "", "hits": []})
                entry["hits"].append((path, rel, i, m.start(), len(m.group())))
    sort_fn = lambda e: (_sort_key(e["name"]), e["name"].lower())
    return {
        "cases": sorted(cases.values(), key=sort_fn),
        "statutes": sorted(statutes.values(), key=sort_fn),
    }


def authority_matrix_markdown(notes, title="Case & Statute Matrix"):
    """Markdown matrix mapping every case and statute to the notes citing it."""
    hub = authority_hub_entries(notes)
    esc = lambda s: re.sub(r"\s+", " ", str(s)).strip().replace("|", "\\|")
    out = [f"# {title}", ""]
    if not hub["cases"] and not hub["statutes"]:
        out.append("_No cases or legislation found._")
        return "\n".join(out)
    if hub["cases"]:
        out += ["## Cases", "", "| Case | Citation | Notes | Mentions |", "| --- | --- | --- | --- |"]
        for c in hub["cases"]:
            seen = list(dict.fromkeys(h[1] for h in c["hits"]))
            out.append(f"| {esc(c['name'])} | {esc(c['cite'] or '—')} | {esc(', '.join(seen))} | {len(c['hits'])} |")
        out.append("")
    if hub["statutes"]:
        out += ["## Legislation", "", "| Statute / Provision | Notes | Mentions |", "| --- | --- | --- |"]
        for s in hub["statutes"]:
            seen = list(dict.fromkeys(h[1] for h in s["hits"]))
            out.append(f"| {esc(s['name'])} | {esc(', '.join(seen))} | {len(s['hits'])} |")
        out.append("")
    return "\n".join(out)


def _slice_from_expanded_col(raw_line, masked_line, target_col, tabsize=4):
    """Slice masked_line at the raw char index matching expanded column target_col of raw_line."""
    col = 0
    for idx, ch in enumerate(raw_line):
        if col >= target_col:
            return masked_line[idx:]
        col += tabsize - (col % tabsize) if ch == "\t" else 1
    return ""


def irac_issues(lines):
    """Inspect Problem Question / IRAC sections for missing, empty, or uncited elements."""
    stage_re = re.compile(r"^(?:#{1,6}\s+|[-*]\s+\*\*|\*\*)(Issue|Rule|Application|Conclusion)\b", re.I)
    heading_stage_re = re.compile(r"^#{1,6}\s+(?:Issue|Rule|Application|Conclusion)\b", re.I)
    prob_re = re.compile(r"^#{1,2}\s+(?:Problem|Question|Q\d+)\b", re.I)
    code_mask, _, _, block_break_mask, container_start_mask, content_cols = _code_and_structure_masks(
        lines, include_content_cols=True
    )
    masked_lines = _mask_multiline_code_and_comments(
        lines, code_mask, block_break_mask=block_break_mask, container_start_mask=container_start_mask
    )
    prob_starts = []
    heading_stage = False
    distinct_stages = set()

    for i, line in enumerate(lines):
        if code_mask[i]:
            continue
        if prob_re.match(line):
            prob_starts.append(i)
        sm = stage_re.match(line)
        if sm:
            distinct_stages.add(sm.group(1).capitalize())
        if heading_stage_re.match(line):
            heading_stage = True

    if not prob_starts and not heading_stage and len(distinct_stages) < 2:
        return []

    blocks = []
    if prob_starts:
        for idx, start in enumerate(prob_starts):
            end = prob_starts[idx + 1] if idx + 1 < len(prob_starts) else len(lines)
            blocks.append((start, end))
    else:
        blocks.append((0, len(lines)))

    issues = []
    stages = ("Issue", "Rule", "Application", "Conclusion")
    for start, end in blocks:
        found = {}
        stage_lines = []
        for i in range(start, end):
            if code_mask[i]:
                continue
            line = lines[i]
            sm = stage_re.match(line)
            if sm:
                sname = sm.group(1).capitalize()
                found.setdefault(sname, []).append(i)
                stage_lines.append((sname, i))

        for sname in stages:
            if sname not in found:
                issues.append((start, 0, len(lines[start]), f"Missing {sname} section"))

        for pos, (sname, si) in enumerate(stage_lines):
            seg_end = stage_lines[pos + 1][1] if pos + 1 < len(stage_lines) else end
            first = stage_re.sub("", COMMENT_RE.sub("", lines[si]), count=1).lstrip(":* ").strip()
            body_parts = [first] if first else []
            first_rule = stage_re.sub("", masked_lines[si], count=1).lstrip(":* ").strip()
            rule_parts = [first_rule] if first_rule else []
            app_parts = [first_rule] if first_rule else []
            for j in range(si + 1, seg_end):
                if code_mask[j]:
                    continue
                l = lines[j]
                c = COMMENT_RE.sub("", l).strip()
                c = re.sub(r"^[-*+]\s*$", "", c)
                if c:
                    body_parts.append(c)
                rc = masked_lines[j].strip()
                rc = re.sub(r"^[-*+]\s*$", "", rc)
                if rc:
                    rule_parts.append(rc)
                ac = _slice_from_expanded_col(lines[j], masked_lines[j], content_cols[j]).strip()
                if ac:
                    app_parts.append(ac)
            body = "\n".join(body_parts).strip()
            if not body:
                issues.append((si, 0, len(lines[si]), f"Empty {sname} section"))
                continue
            masked_body = "\n".join(rule_parts).strip()
            if sname == "Rule":
                if not (CASE_RE.search(masked_body) or STATUTE_RE.search(masked_body) or CITE_RE.search(masked_body)):
                    issues.append((si, 0, len(lines[si]), "Rule section cites no case or statute"))
            elif sname == "Application":
                prose = "\n".join(app_parts)
                if len(re.findall(r"\b[\w'’]+\b", prose)) < 5:
                    issues.append((si, 0, len(lines[si]), "Application section is too brief"))
    return sorted(issues, key=lambda item: (item[0], item[1]))


def condense_attack_sheet(notes, title=None, strip_ext=True):
    """Condense highlights, ratio/rule bullets, and authorities from notes into a compact exam sheet."""
    rule_re = re.compile(r"^\s*[-*]\s+\*\*(?:Ratio|Held|Principle|Rule|Test|Key terms|Purpose):?\*\*\s*(.+)$", re.I)
    bullet_re = re.compile(r"^\s*[-*]\s+(.+)$")
    out = [f"# {title or 'Exam Attack Sheet'}", ""]
    any_content = False

    for item in notes:
        rel, lines = item[-2], item[-1]
        if strip_ext:
            base, ext = os.path.splitext(rel)
            note_name = base if ext.lower() in NOTE_EXTS else rel
        else:
            note_name = rel
        highlights = []
        seen_hi = set()
        rules = []
        seen_ru = set()
        fence_mask = _fenced_code_mask(lines)
        non_fence_lines = []
        for idx, line in enumerate(lines):
            if fence_mask[idx]:
                continue
            non_fence_lines.append(line)
            if FOOTNOTE_DEF_RE.match(line):
                continue
            clean = COMMENT_RE.sub("", line)
            for hm in MARK_RE.finditer(clean):
                txt = " ".join(hm.group()[2:-2].split())
                if txt and txt not in seen_hi:
                    seen_hi.add(txt)
                    highlights.append(txt)
            rm = rule_re.match(clean)
            if rm and rm.group(1).strip():
                txt = " ".join(clean.strip().split())
                if txt not in seen_ru:
                    seen_ru.add(txt)
                    rules.append(re.sub(r"^\s*[-*]\s+", "", txt).strip())
            else:
                bm = bullet_re.match(clean)
                if bm and CASE_RE.search(bm.group(1)):
                    rest_words = re.findall(r"\b\w+\b", CITE_RE.sub(" ", CASE_RE.sub(" ", bm.group(1))))
                    if len(rest_words) >= 3:
                        txt = " ".join(bm.group(1).split())
                        if txt not in seen_ru:
                            seen_ru.add(txt)
                            rules.append(txt)
        found = authorities(non_fence_lines)
        auth_items = [f"{name} {cite}".strip() for _, items in found["cases"] for name, cite in items]
        auth_items += [it for _, items in found["legislation"] for it in items]
        auth_items = list(dict.fromkeys(auth_items))
        if not (highlights or rules or auth_items):
            continue
        any_content = True
        out += [f"## {note_name}", ""]
        if highlights:
            out += ["### Highlights", ""] + [f"- =={h}==" for h in highlights] + [""]
        if rules:
            out += ["### Rules & Ratios", ""] + [f"- {r}" for r in rules] + [""]
        if auth_items:
            out += ["### Key Authorities", ""] + [f"- {a}" for a in auth_items] + [""]

    if not any_content:
        out.append("_No highlights, ratios, or authorities found._")
    return "\n".join(out)


def compiled_helper(name):
    """A small Swift helper shipped as app/<name>.swift, compiled once into the cache."""
    if HELPERS_DIR:  # the Mac app ships them built, and must never start the compiler
        exe = os.path.join(HELPERS_DIR, name)
        if not os.access(exe, os.X_OK):
            raise ExportError("this export isn't available in this copy of Law Notes")
        return exe
    source = os.path.join(APP_DIR, "app", name + ".swift")
    exe = os.path.join(CACHE_DIR, name)
    with open(source, "rb") as f:
        digest = hashlib.sha256(f.read()).hexdigest()
    stamp = exe + ".sha256"
    if not (os.path.exists(exe) and os.path.exists(stamp) and open(stamp).read() == digest):
        if not find_tool("swiftc"):
            raise ExportError("PDF export needs Apple's Command Line Tools (xcode-select --install)")
        os.makedirs(CACHE_DIR, exist_ok=True)
        r = subprocess.run([find_tool("swiftc"), "-O", source, "-o", exe], capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            raise ExportError("couldn't build the PDF helper: " + r.stderr.strip()[-200:])
        with open(stamp, "w") as f:
            f.write(digest)
    return exe


def reference_docx(pandoc):
    """pandoc's Word template with Times New Roman and 1.5 line spacing, made once per pandoc."""
    version = subprocess.run([pandoc, "--version"], capture_output=True, text=True).stdout.split("\n")[0]
    path = os.path.join(CACHE_DIR, "reference-" + re.sub(r"[^\w.]", "_", version) + ".docx")
    if os.path.exists(path):
        return path
    import zipfile
    raw = subprocess.run([pandoc, "--print-default-data-file", "reference.docx"], capture_output=True).stdout
    os.makedirs(CACHE_DIR, exist_ok=True)
    src = path + ".src"
    with open(src, "wb") as f:
        f.write(raw)
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(path + ".tmp", "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "word/styles.xml":
                xml = data.decode("utf-8")
                xml = re.sub(r"<w:rFonts [^>]*/>", '<w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" '
                             'w:cs="Times New Roman" w:eastAsia="Times New Roman"/>', xml)
                xml = xml.replace("<w:pPrDefault>", '<w:pPrDefault><w:pPr><w:spacing w:line="360" w:lineRule="auto"/></w:pPr>', 1) \
                    if "<w:pPrDefault/>" not in xml and "<w:pPrDefault><w:pPr>" not in xml else xml
                data = xml.encode("utf-8")
            zout.writestr(item, data)
    os.remove(src)
    os.replace(path + ".tmp", path)
    return path


def export_records_file():
    if TUTORIAL_MODE:
        return os.path.join(EXPORT_DIR, ".exports.json")
    return os.path.join(CACHE_DIR, "exports.json")


def write_export(name, fmt, render):
    """Render away from the final name, then replace only an unchanged export of ours."""
    if TUTORIAL_MODE:
        exp_parent = os.path.dirname(os.path.abspath(EXPORT_DIR))
        if (os.path.islink(exp_parent) or os.path.islink(EXPORT_DIR)
                or not _tutorial_path_safe(EXPORT_DIR, exp_parent)
                or os.path.realpath(EXPORT_DIR) == os.path.realpath(os.path.expanduser("~/Downloads"))):
            raise ExportError("Tutorial mode cannot export outside the tutorial folder")
    os.makedirs(EXPORT_DIR, exist_ok=True)
    if TUTORIAL_MODE:
        exp_parent = os.path.dirname(os.path.abspath(EXPORT_DIR))
        if os.path.islink(EXPORT_DIR) or not _tutorial_path_safe(EXPORT_DIR, exp_parent):
            raise ExportError("Tutorial mode cannot export outside the tutorial folder")
    work = tempfile.mkdtemp(prefix=".lawnotes-", dir=EXPORT_DIR)
    tmp = os.path.join(work, "export." + fmt)
    try:
        render(tmp)
        made = os.stat(tmp)
        record_file = export_records_file()
        try:
            rec_text = _safe_read_text(
                record_file,
                tutorial=TUTORIAL_MODE,
                root=EXPORT_DIR if TUTORIAL_MODE else None,
            )
            records = json.loads(rec_text)
            if not isinstance(records, dict):
                records = {}
        except (OSError, ValueError, UnicodeError):
            records = {}
        safe_name = pack_folder_name(str(name)).replace("\x00", "")
        safe_name = safe_name.replace(os.sep, " ").replace("/", " ").strip()
        safe_name = os.path.basename(safe_name).strip()
        if not safe_name or safe_name in (".", "..") or safe_name.startswith("."):
            safe_name = "Export"
        export_root = os.path.abspath(EXPORT_DIR)
        export_real = os.path.realpath(EXPORT_DIR)
        number = 1
        reason = None
        while True:
            filename = safe_name + (f" ({number})" if number > 1 else "") + "." + fmt
            out = os.path.abspath(os.path.join(export_root, filename))
            if os.path.dirname(out) != export_root or os.path.realpath(os.path.dirname(out)) != export_real:
                raise ExportError("invalid export filename")
            if TUTORIAL_MODE and (os.path.islink(out) or not _tutorial_path_safe(out, EXPORT_DIR)):
                raise ExportError("Tutorial mode cannot export outside the tutorial folder")
            try:
                old = os.lstat(out)
            except FileNotFoundError:
                try:
                    os.link(tmp, out)  # EEXIST means another export claimed this name first
                    break
                except FileExistsError:
                    if number == 1:
                        reason = "name already used"
                    continue
            saved = records.get(out)
            valid = (isinstance(saved, dict) and type(saved.get("size")) is int
                     and type(saved.get("mtime_ns")) is int)
            if (stat.S_ISREG(old.st_mode) and valid
                    and saved.get("size") == old.st_size and saved.get("mtime_ns") == old.st_mtime_ns):
                try:
                    latest = os.lstat(out)
                except FileNotFoundError:
                    latest = None
                if (latest is not None and stat.S_ISREG(latest.st_mode)
                        and latest.st_size == old.st_size and latest.st_mtime_ns == old.st_mtime_ns
                        and latest.st_ino == old.st_ino):
                    os.replace(tmp, out)
                    break
            if number == 1 and reason is None:
                reason = (filename + " changed" if valid and stat.S_ISREG(old.st_mode)
                          else "no export record" if stat.S_ISREG(old.st_mode) else "existing file kept")
            number += 1
        records = {
            path: saved for path, saved in records.items()
            if (not TUTORIAL_MODE or _tutorial_path_safe(path, EXPORT_DIR)) and os.path.exists(path)
        }
        records[out] = {"size": made.st_size, "mtime_ns": made.st_mtime_ns}
        _atomic_write_text(
            record_file,
            json.dumps(records),
            prefix=".exports-",
            suffix=".json",
            mode=0o600 if TUTORIAL_MODE else None,
            fsync=False,
            tutorial=TUTORIAL_MODE,
            root=EXPORT_DIR if TUTORIAL_MODE else None,
        )
        return out, reason
    finally:
        shutil.rmtree(work, ignore_errors=True)


def export_document(name, text, fmt, pandoc, pack=False, details=False):
    """Make a Word or PDF export, then give it a safe Downloads name."""
    # each line of a note stays a line; no "simple tables", which plain notes trigger by accident
    source = "markdown+hard_line_breaks+mark-simple_tables-multiline_tables"  # ==text== highlights

    def render(out):
        if fmt == "docx":
            args = [pandoc, "-f", source, "-t", "docx", "--reference-doc", reference_docx(pandoc)]
            if pack:
                args.append("--toc")
            r = subprocess.run(args + ["-o", out], input=text, capture_output=True, text=True, timeout=120)
            if r.returncode != 0:
                raise ExportError(r.stderr.strip()[-200:] or "pandoc failed")
        elif fmt == "pdf":
            with tempfile.TemporaryDirectory() as d:
                html, css = os.path.join(d, "note.html"), os.path.join(d, "note.css")
                with open(css, "w") as f:
                    f.write(EXPORT_CSS)  # our stylesheet replaces pandoc's (which follows dark mode)
                args = [pandoc, "-f", source, "-t", "html5", "-s"]
                if pack:
                    args.append("--toc")
                args += ["--metadata", "pagetitle=" + name, "-c", css, "--embed-resources", "-o", html]
                r = subprocess.run(args, input=text, capture_output=True, text=True, timeout=120)
                if r.returncode != 0:
                    raise ExportError(r.stderr.strip()[-200:] or "pandoc failed")
                r = subprocess.run([compiled_helper("html2pdf"), html, os.path.abspath(out)],
                                   capture_output=True, text=True, timeout=120)
                if r.returncode != 0 or not os.path.exists(out):
                    raise ExportError("couldn't make the PDF")
        else:
            raise ExportError(f"unknown format {fmt}")

    out, reason = write_export(name, fmt, render)
    return (out, reason) if details else out


def export_note(path, lines, fmt, tables=False, details=False):
    """Write the note as .docx or .pdf into EXPORT_DIR; returns the new file's path.
    With tables, a Table of Cases and a Table of Legislation follow the title."""
    pandoc = find_tool("pandoc")
    if not pandoc:
        raise ExportError("export needs pandoc: run  brew install pandoc  (free)")
    name = os.path.splitext(os.path.basename(path))[0]
    return export_document(name, export_markdown(lines, tables), fmt, pandoc, details=details)


# Months written out, so the title page doesn't follow the Mac's language setting.
_MONTHS = ("January", "February", "March", "April", "May", "June", "July",
           "August", "September", "October", "November", "December")
# Pandoc footnote ids: [^1], [^note]. Two notes can both use [^1], so a pack gives each note its own.
FOOTNOTE_ID_RE = re.compile(r"\[\^([^\s\]]+)\]")


def british_date(when):
    """22 October 2026: the day, the month written out, then the year."""
    return f"{when.day} {_MONTHS[when.month - 1]} {when.year}"


def yaml_quote(text):
    """A YAML double-quoted string, so a folder named like Contract: Offer stays a title."""
    return '"' + str(text).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ") + '"'


def rename_footnotes(lines, number):
    """[^1] in two notes would become one footnote once they're joined, so this note's
    ids gain a prefix: the third note's [^1] becomes [^n3-1]."""
    prefix = "n%d-" % number

    def repl(m):
        return "[^" + prefix + m.group(1) + "]"

    return [FOOTNOTE_ID_RE.sub(repl, line) for line in lines]


def demote_headings(lines):
    """One level down, so a note's headings sit under the pack's section for that note.
    Markdown stops at six hashes, so a heading that deep stays there."""
    out = []
    for line in lines:
        m = HEADING_RE.match(line)
        if m and len(m.group(1)) < 6:
            line = "#" + line
        out.append(line)
    return out


def pack_note_name(rel, folder):
    """How a note is headed in the pack: its path inside the folder, without .md.
    Tort/Duty/Caparo.md in the Tort pack is Duty/Caparo."""
    rel = rel.replace(os.sep, "/")
    rest = rel[len(folder) + 1:] if folder else rel
    base, ext = os.path.splitext(rest)
    return base if ext.lower() in NOTE_EXTS else rest


def _natural_sort_key(name):
    """Natural sort key that keeps ASCII ints and non-ASCII digits/text in separate type buckets."""
    return [(0, int(t)) if (t.isascii() and t.isdigit()) else (1, t.lower())
            for t in re.split(r"([0-9]+)", name)]


def notes_in_folder(listed, folder):
    """[(name, path), ...] for the notes inside folder, by name, numbers in number order (Week 2
    before Week 10). listed is what list_notes() returns: [(mtime, relative path, path), ...].
    A note in Tort/Duty is part of the Tort pack; Tortoise/Note.md is not."""
    folder = folder.replace(os.sep, "/").strip("/")
    prefix = folder + "/"
    out = []
    for _mtime, rel, path in listed:
        rel = rel.replace(os.sep, "/")
        if rel.startswith(prefix) and not os.path.basename(rel).startswith("."):
            out.append((pack_note_name(rel, folder), path))
    return sorted(out, key=lambda it: _natural_sort_key(it[0]))


def note_folder(path):
    """The folder of a note in the notes folder, relative to it ('Tort' or 'Tort/Duty').
    None for a note at the top, or one that lives outside the notes folder."""
    if not inside_notes(path):
        return None
    rel = os.path.relpath(path, NOTES_DIR).replace(os.sep, "/")
    if rel.startswith("../"):
        return None
    return rel.rpartition("/")[0] or None


def pack_folder_name(folder):
    """A folder path for a pack title or file name: Tort/Duty becomes Tort › Duty."""
    name = folder.replace("/", " › ").replace(os.sep, " › ")
    name = re.sub(r"[\x00-\x1f]", "", name).strip()
    return name or "Notes"


def pack_export_name(folder):
    return pack_folder_name(folder) + " revision pack"


def revision_pack_markdown(notes, folder, when=None, tables=False):
    """One Markdown document for a folder of notes, in the order given.
    notes: [(name, lines), ...]. Each note is a top-level section; its headings drop one level,
    its // comments are left out, and its [^1] becomes [^n1-1] so it doesn't collide with the
    next note. With tables, one Table of Cases and one Table of Legislation cover the whole pack.
    The title and date are metadata: pandoc prints them, then the contents, then this body."""
    when = when or datetime.date.today()
    parts = ["---",
             "title: " + yaml_quote(pack_folder_name(folder)),
             "date: " + yaml_quote(british_date(when)),
             'toc-title: "Contents"',
             "---",
             ""]
    if tables:
        found = authorities([line for _name, lines in notes for line in lines])
        if any(found.values()):
            parts += [tables_markdown(found).rstrip("\n"), ""]
    # Word breaks the page here; PDF (HTML) uses the div. Each format drops the other's block.
    parts += [PAGE_BREAK.strip("\n"), "",
              '```{=html}',
              '<div style="page-break-before: always;"></div>',
              "```",
              ""]
    for number, (name, lines) in enumerate(notes, 1):
        body = demote_headings(export_markdown(rename_footnotes(lines, number)).split("\n"))
        while body and body[0] == "":
            body.pop(0)
        while body and body[-1] == "":
            body.pop()
        parts += ["# " + name.replace("\n", " "), "", *body, ""]
    return "\n".join(parts).rstrip("\n") + "\n"


def export_revision_pack(folder, notes, fmt, tables=False, when=None, details=False):
    """Write every note in a folder as one .docx or .pdf in EXPORT_DIR. Returns the new file's path.
    Same pandoc treatment as one note, plus a contents list."""
    pandoc = find_tool("pandoc")
    if not pandoc:
        raise ExportError("export needs pandoc: run  brew install pandoc  (free)")
    name = pack_export_name(folder)
    text = revision_pack_markdown(notes, folder, when, tables)
    return export_document(name, text, fmt, pandoc, pack=True, details=details)


def load_abbreviations(path=None):
    """The built-in abbreviations plus yours ("SHORT = Long form" lines; yours win)."""
    out = dict(DEFAULT_ABBREVIATIONS)
    target = path or ABBREV_FILE
    if TUTORIAL_MODE and not _tutorial_path_safe(target, NOTES_DIR):
        return out
    try:
        for line in _safe_read_text(target, tutorial=TUTORIAL_MODE, root=NOTES_DIR).splitlines():
            short, sep, long = line.partition("=")
            if sep and short.strip() and not short.strip().startswith("#") and not abbreviation_problem(short.strip()):
                if long.strip():
                    out[short.strip()] = long.strip()
                else:
                    out.pop(short.strip(), None)  # "CL =" turns a built-in one off
    except (OSError, UnicodeError):
        pass
    return out


def abbreviation_problem(short):
    """Why a short form can't be an abbreviation, or None if it can."""
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]*", short):
        return "Use letters and digits only, starting with a letter (e.g. CT)"
    if len(short) == 1:
        return "One letter is too short: D, V and C are party labels, and single letters appear in names"
    if short in NEVER_EXPAND:
        return f"{short} is part of citations, courts and judges' titles, so it can't expand"
    return None


SUGGESTED_MARK = "# Suggested from your notes"
SUGGESTION_LINE = re.compile(r"# [A-Za-z][A-Za-z0-9]* = .*")


def abbreviation_rejects(path=None):
    """["AC (why)", …] for lines in your list that can't be abbreviations, so aren't used."""
    out = []
    target = path or ABBREV_FILE
    if TUTORIAL_MODE and not _tutorial_path_safe(target, NOTES_DIR):
        return out
    try:
        for line in _safe_read_text(target, tutorial=TUTORIAL_MODE, root=NOTES_DIR).splitlines():
            short, sep, _ = line.partition("=")
            short = short.strip()
            if sep and short and not short.startswith("#") and abbreviation_problem(short):
                out.append(f"{short} ({abbreviation_problem(short)})")
    except (OSError, UnicodeError):
        pass
    return out


def abbreviations_text(text, suggested):
    """Your list with its suggestions block (the end of the file, from the line starting with
    SUGGESTED_MARK) rewritten for the suggestions that apply now. Everything above it is left exactly
    as you wrote it; lines of yours inside the block (a suggestion you un-commented) move above it."""
    if not text.strip():
        mine = (ABBREV_HEADER + "".join(f"{s} = {l}\n" for s, l in DEFAULT_ABBREVIATIONS.items())).rstrip("\n")
    else:
        lines = text.split("\n")
        at = next((i for i, line in enumerate(lines) if line.startswith(SUGGESTED_MARK)), len(lines))
        kept = [line for line in lines[at + 1:] if line.strip() and not SUGGESTION_LINE.fullmatch(line)]
        mine = "\n".join(["\n".join(lines[:at]).rstrip("\n")] + kept).rstrip("\n")
    if not suggested:
        return mine + "\n"
    return (mine + "\n\n" + SUGGESTED_MARK + " (shorthand they already use). To use one, delete the # in front:\n"
            + "".join(f"# {s} = {l}\n" for s, l, _ in suggested))


def abbreviation_suggestions(notes, current):
    """[(short, long, uses)] for suggested abbreviations your notes already use and you don't have."""
    out = []
    for short, long in SUGGESTED_ABBREVIATIONS.items():
        if short in current:
            continue
        word = re.compile(rf"(?<![\w/]){re.escape(short)}(?![\w/])")
        uses = sum(len(word.findall(line)) for lines in notes for line in lines)
        if uses:
            out.append((short, long, uses))
    return sorted(out, key=lambda s: -s[2])


def expand_abbreviation(line, cx, abbreviations):
    """If the word just before cx is an abbreviation, the line with it expanded and the new cursor
    column; else None. Whole words and exact case only (CLR and cl stay as they are)."""
    m = re.search(r"(?:^|(?<=[\s(\[\"'\u201c\u2018/]))([A-Za-z][A-Za-z0-9]*)$", line[:cx])
    if not m or m.group(1) not in abbreviations or line.rfind("[[", 0, cx) > line.rfind("]]", 0, cx):
        return None
    long = abbreviations[m.group(1)]
    return line[:m.start(1)] + long + line[cx:], m.start(1) + len(long)


def table_from_text(text):
    """A table copied from Word (or Excel, Pages) arrives as plain text: cells separated by tabs,
    rows by line breaks. Returns it as a Markdown pipe table with lined-up columns, or None if
    the text isn't a table. A tab-free line after a complete row is taken as another paragraph
    of that row's last cell (Word's plain text can't tell this from a new row's first cell)."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").strip("\n").split("\n")
    if len(lines) < 2 or 2 * sum("\t" in line for line in lines) < len(lines):
        return None
    cols = max(line.count("\t") for line in lines) + 1
    rows, cur = [], None
    for line in lines:
        if cur is None and rows and "\t" not in line:
            rows[-1] += "<br>" + line      # more paragraphs of the previous row's last cell
            continue
        cur = line if cur is None else cur + "<br>" + line
        if cur.count("\t") >= cols - 1:
            rows.append(cur)
            cur = None
    if cur is not None:
        rows.append(cur)
    if len(rows) < 2:
        return None
    cells = [[clean_text(c).strip().replace("|", "\\|") for c in row.split("\t")] for row in rows]
    for row in cells:
        row += [""] * (cols - len(row))
    widths = [max(3, max(len(row[i]) for row in cells)) for i in range(cols)]
    line = lambda row: "| " + " | ".join(c.ljust(w) for c, w in zip(row, widths)) + " |"
    rule = "|" + "|".join("-" * (w + 2) for w in widths) + "|"
    return "\n".join([line(cells[0]), rule] + [line(row) for row in cells[1:]])


def clean_text(text):
    """Pasted text: keep special spaces (as spaces) and line separators, drop control codes."""
    text = unicodedata.normalize("NFC", text.replace("\r\n", "\n").replace("\r", "\n").expandtabs(4))
    out = []
    for c in text:
        cat = unicodedata.category(c)
        if c == "\n" or c.isprintable():
            out.append(c)
        elif cat == "Zs":  # non-breaking and thin spaces from Westlaw, Lexis and PDFs
            out.append(" ")
        elif cat in ("Zl", "Zp"):
            out.append("\n")
    return "".join(out)


def clipboard_set(text):
    try:
        subprocess.run(["pbcopy"], input=text.encode(), check=True, timeout=3,
                       env={**os.environ, "LC_CTYPE": "UTF-8"})
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def clipboard_get():
    try:
        r = subprocess.run(["pbpaste"], capture_output=True, timeout=3, env={**os.environ, "LC_CTYPE": "UTF-8"})
        return r.stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return None


# --- Revision cards ------------------------------------------------------------

# Progress lives in the notes folder, so every Mac shares it; history keeps only notes, not this.
REVISION_FILE = os.path.join(NOTES_DIR, ".revision.json")
REVIEW_DAYS = (0, 1, 3, 7, 14, 30, 60)  # days until a card is due again, by box (Leitner)
EMPTY_FIELD_RE = re.compile(r"^\s*(?:[-*+]\s+)?\*\*[^*]+(?::\*\*|\*\*:)\s*$")  # "- **Obiter:** " left blank
CITATION_FIELD_RE = re.compile(r"^\s*(?:[-*+]\s+)?\*\*Citation:?\*\*:?", re.I)


def first_case(text):
    """The first case name in text and the citation right after it ('' if none), or (None, '')."""
    m = CASE_RE.search(text)
    if not m:
        return None, ""
    rest = text[m.end():]
    cm = CITE_RE.match(text, m.end() + len(rest) - len(rest.lstrip(" ,*_")))
    return m, cm.group() if cm else ""


def card_back(lines):
    """The back of a card: no comments or blank template fields, no runs of blank lines."""
    out = []
    for line in lines:
        line = COMMENT_RE.sub("", line).rstrip()
        if EMPTY_FIELD_RE.match(line) or re.fullmatch(r"\s*[-*+]", line):
            continue
        if line.strip() or (out and out[-1]):
            out.append(line)
    while out and not out[-1]:
        out.pop()
    return out


def note_cards(rel, lines):
    """Revision cards in one note, in note order: [{id, name, front, back, rel, line}].
    A case brief (a heading that starts with a case name) is a card: the case and its citation on
    the front, the brief on the back. A bullet naming a case elsewhere is a lighter card: the case
    on the front, the bullet and its sub-bullets on the back, if they say more than the name and
    citation. One card per case per note: its brief, or else the first bullet that says something
    about it (later mentions tend to apply the case, e.g. in a problem answer, not explain it)."""
    cards, covered = {}, set()

    def add(m, front, back, i):
        name = " ".join(m.group().split())
        if name.lower() not in cards:
            cards[name.lower()] = {"id": f"{rel}::{name.lower()}", "name": name, "front": front, "back": back,
                                   "rel": rel, "line": i}

    for i, line in enumerate(lines):
        h = HEADING_RE.match(line)
        m, cite = first_case(line[h.end():].strip().lstrip("*_ ")) if h else (None, "")
        if not m or m.start() != 0:  # "# Duty of care", "## Problem: … Caparo v Dickman": not briefs
            continue
        end = i + 1
        while end < len(lines) and not (HEADING_RE.match(lines[end])
                                        and len(HEADING_RE.match(lines[end]).group(1)) <= len(h.group(1))):
            end += 1
        covered.update(range(i, end))
        body = []
        for l in lines[i + 1:end]:
            cm = CITE_RE.search(l) if CITATION_FIELD_RE.match(l) else None
            if cm:  # "- **Citation:** [1932] AC 562" goes on the front
                cite = cite or cm.group()
                continue
            body.append(l)
        back = card_back(body)
        if back:  # a template not filled in yet isn't a card
            add(m, " ".join(f"{m.group()} {cite}".split()), back, i)

    for i, line in enumerate(lines):
        bm = BULLET_RE.match(line)
        if i in covered or not bm or bm.group(2) == ">" or bm.group(4):  # quotes and to-dos aren't cards
            continue
        m, _ = first_case(line[bm.end():])
        if not m or " ".join(m.group().split()).lower() in cards:
            continue
        end = i + 1
        while (end < len(lines) and lines[end].strip() and not HEADING_RE.match(lines[end])
               and len(lines[end]) - len(lines[end].lstrip()) > len(bm.group(1))):
            end += 1
        block = lines[i:end]
        said = CITE_RE.sub(" ", CASE_RE.sub(" ", " ".join(COMMENT_RE.sub("", l) for l in block)))
        if len(re.findall(r"[A-Za-z]{2,}", said)) < 2:  # just "- Anns v Merton [1978] AC 728"
            continue
        add(m, " ".join(m.group().split()), card_back(l[len(bm.group(1)):] for l in block), i)
    return sorted(cards.values(), key=lambda c: c["line"])


def _review_time(rec):
    try:
        return float(rec.get("at", 0))
    except (AttributeError, TypeError, ValueError):
        return 0.0


def merge_progress(*stores):
    """Per card, the latest review wins: revising on two Macs before iCloud syncs loses nothing."""
    out = {}
    for store in stores:
        for cid, rec in store.items():
            if isinstance(rec, dict) and (cid not in out or _review_time(rec) > _review_time(out[cid])):
                out[cid] = rec
    return out


def read_progress(path, strict=False):
    """The cards in a progress file; {} if there is none. An unreadable one (half-synced, damaged)
    is also {}, or None when strict, so saving can leave it alone."""
    if TUTORIAL_MODE and not _tutorial_path_safe(path, NOTES_DIR):
        return None if strict else {}
    try:
        cards = json.loads(_safe_read_text(path, tutorial=TUTORIAL_MODE, root=NOTES_DIR, max_bytes=None)).get("cards")
        # schedule() writes flat records; nested values can outgrow the JSON encoder's stack.
        if (isinstance(cards, dict)
                and all(isinstance(rec, dict) and all(type(v) in (str, int, float, bool, type(None))
                                                  for v in rec.values()) for rec in cards.values())):
            return cards
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, UnicodeError, AttributeError, RecursionError):
        pass
    return None if strict else {}


def progress_copies():
    """Conflict copies iCloud made of REVISION_FILE (".revision 2.json"): merged, then removed."""
    folder, base = os.path.split(REVISION_FILE)
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    pattern = re.compile(re.escape(base[:-5]) + r" (?:[2-9]|[1-9][0-9]+)\.json")
    out = [os.path.join(folder, n) for n in sorted(names) if pattern.fullmatch(n)]
    if TUTORIAL_MODE:
        out = [p for p in out if _tutorial_path_safe(p, NOTES_DIR)]
    return out


def load_progress():
    return merge_progress(read_progress(REVISION_FILE), *(read_progress(p) for p in progress_copies()))


def save_progress(updates):
    """Merge updates into the progress on disk (read again: another Mac may have written it since)
    and write it so it's never half-written. Returns the merged progress; raises OSError."""
    if TUTORIAL_MODE and (os.path.islink(REVISION_FILE) or not _tutorial_path_safe(REVISION_FILE, NOTES_DIR)):
        raise PermissionError("Tutorial progress path escapes sandbox")
    current = read_progress(REVISION_FILE, strict=True)
    if current is None:
        raise OSError(errno.EIO, "your saved progress couldn't be read (iCloud may still be syncing it), "
                                 "so it was left as it is")
    copies = {p: read_progress(p, strict=True) for p in progress_copies()}
    copies = {p: cards for p, cards in copies.items() if cards is not None}  # unreadable: kept, not merged
    merged = merge_progress(current, *copies.values(), updates)
    try:
        buf = io.StringIO()
        json.dump({"version": 1, "cards": merged}, buf, indent=1, sort_keys=True, ensure_ascii=False)
        _atomic_write_text(
            REVISION_FILE,
            buf.getvalue(),
            prefix=".revision-",
            suffix=".saving~",
            fsync=True,
            tutorial=TUTORIAL_MODE,
        )
    except (RecursionError, ValueError, TypeError) as e:
        raise OSError(errno.EIO, "your saved progress couldn't be written, so it was left as it is") from e
    for p in copies:
        with contextlib.suppress(OSError):
            os.remove(p)
    return merged


def schedule(rec, rating, now):
    """A card's progress after a rating: 1 again (due today), 2 hard (same interval, at least a
    day), 3 good (the next box: 1, 3, 7, 14, 30, then 60 days)."""
    rec = rec if isinstance(rec, dict) else {}
    try:
        box = max(0, min(int(rec.get("box", 0)), len(REVIEW_DAYS) - 1))
        reviews = int(rec.get("reviews", 0))
    except (TypeError, ValueError):
        box = reviews = 0
    box = 0 if rating == 1 else max(1, box) if rating == 2 else min(box + 1, len(REVIEW_DAYS) - 1)
    due = datetime.date.fromtimestamp(now) + datetime.timedelta(days=REVIEW_DAYS[box])
    return {"box": box, "due": due.isoformat(), "at": round(now, 3), "reviews": reviews + 1}


def revision_queue(cards, progress, today):
    """Cards due (longest overdue first), then new ones in note order; the rest wait. today: ISO date."""
    due, new = [], []
    for n, c in enumerate(cards):
        rec = progress.get(c["id"])
        if not isinstance(rec, dict) or not isinstance(rec.get("due"), str):
            new.append(c)
        elif rec["due"] <= today:
            due.append((rec["due"], n, c))
    return [c for _, _, c in sorted(due, key=lambda d: d[:2])] + new


def notes_location():
    """Where the notes really are, in words: 'iCloud Drive/Law Notes' or '~/Law Notes'."""
    real, icloud = os.path.realpath(NOTES_DIR), os.path.realpath(ICLOUD_DIR)
    if real.startswith(icloud + os.sep):
        return "iCloud Drive/" + os.path.relpath(real, icloud)
    return NOTES_DIR.replace(os.path.expanduser("~"), "~", 1)


def help_notes_line():
    """The help screen's sentence about where the notes are, true for this Mac's folder."""
    folder = NOTES_DIR.replace(os.path.expanduser("~"), "~", 1)
    where = notes_location()
    if where.startswith("iCloud Drive/"):
        return (f"Notes are plain Markdown files in {folder}, which points to {where.replace('/', ' → ')}, so they're "
                "backed up off this Mac and open on iPhone or iPad (Files app). Any other app can open them too.")
    return (f"Notes are plain Markdown files in {folder}, on this Mac only (not in iCloud Drive). "
            "Any other app can open them too.")


def themes_guide():
    where = notes_location()
    if where.startswith("iCloud Drive/"):
        return f"Yours are in {where[len('iCloud Drive/'):].replace('/', ' → ')} → .themes, so every Mac has them."
    return f"Yours are in {where} → .themes."


class History:
    """Automatic snapshots of the notes folder in a private git store (HISTORY_DIR).

    Snapshots run in the background every few minutes while you work, when you switch
    notes and when you quit; ^R lists the versions of the open note."""

    def __init__(self, isolated=False):
        self.git_exe = (GIT_PATH or None) if GIT_PATH is not None else shutil.which("git")
        self.ok = self.git_exe is not None
        self.isolated = bool(isolated)
        self.last = 0.0
        self.lock = threading.Lock()

    def _tutorial_history_safe(self):
        if os.path.islink(NOTES_DIR):
            return False
        abs_hist = os.path.abspath(HISTORY_DIR)
        hist_parent = os.path.dirname(abs_hist)
        default_real_hist = os.path.realpath(os.path.expanduser("~/Library/Application Support/lawnotes/history.git"))
        if (os.path.islink(hist_parent) or os.path.islink(abs_hist)
                or not _tutorial_path_safe(abs_hist, hist_parent)
                or os.path.realpath(abs_hist) == default_real_hist):
            return False
        if not _tutorial_path_safe(os.path.join(abs_hist, "info", "exclude"), abs_hist):
            return False
        return True

    def git(self, *args):
        if (self.isolated or TUTORIAL_MODE) and not self._tutorial_history_safe():
            raise PermissionError("tutorial history path escapes sandbox")
        abs_hist = os.path.abspath(HISTORY_DIR)
        real_notes = os.path.realpath(NOTES_DIR)
        return subprocess.run(
            [self.git_exe, f"--git-dir={abs_hist}", f"--work-tree={real_notes}", "-c", "user.name=lawnotes",
             "-c", "user.email=lawnotes@localhost", "-c", "core.quotepath=off", "-c", "commit.gpgsign=false", *args],
            cwd=real_notes if os.path.isdir(real_notes) else None,
            capture_output=True, timeout=60)

    def _ensure(self):
        is_tut = bool(self.isolated or TUTORIAL_MODE)
        if is_tut and not self._tutorial_history_safe():
            raise PermissionError("tutorial history path escapes sandbox")
        abs_hist = os.path.abspath(HISTORY_DIR)
        if not os.path.exists(os.path.join(abs_hist, "HEAD")):
            os.makedirs(os.path.dirname(abs_hist), exist_ok=True)
            subprocess.run([self.git_exe, "init", "-q", "--bare", abs_hist], check=True, capture_output=True, timeout=30)
        exclude = os.path.join(abs_hist, "info", "exclude")
        os.makedirs(os.path.dirname(exclude), exist_ok=True)
        try:
            current = _safe_read_text(exclude, tutorial=is_tut, root=abs_hist)
        except FileNotFoundError:
            current = ""
        except (OSError, UnicodeError):
            if is_tut:
                raise
            current = ""
        if current != HISTORY_EXCLUDE:
            _atomic_write_text(
                exclude,
                HISTORY_EXCLUDE,
                prefix=".exclude-",
                suffix=".tmp",
                fsync=False,
                tutorial=is_tut,
                root=abs_hist,
            )
            self.git("rm", "-r", "-q", "--cached", "--ignore-unmatch", ".")  # forget non-notes added before

    def snapshot(self, wait=False):
        """Commit the notes as they are now. With wait, returns whether every note is now in history."""
        if not self.ok:
            return False
        self.last = time.time()

        def work():
            with self.lock:
                extra = list(getattr(self, "_extra_snapshot_paths", None) or ())
                self._extra_snapshot_paths = None
                try:
                    self._ensure()
                    if self.git("add", "-A", ".").returncode != 0:
                        raise OSError("git add failed")
                    real_notes = os.path.realpath(NOTES_DIR)
                    for ep in extra:
                        if not isinstance(ep, str) or not ep or ep.startswith("/") or ".." in ep.split("/"):
                            continue
                        if ".git" in ep.split("/") or os.path.splitext(ep)[1].lower() not in NOTE_EXTS:
                            continue
                        if not os.path.isfile(os.path.join(real_notes, ep)):
                            continue
                        if self.git("--literal-pathspecs", "add", "-f", "--", ep).returncode != 0:
                            raise OSError("git add failed")
                    if self.git("diff", "--cached", "--quiet").returncode == 1:
                        if self.git("commit", "-q", "-m",
                                    f"Snapshot {datetime.datetime.now():%Y-%m-%d %H:%M}").returncode != 0:
                            raise OSError("git commit failed")
                    ls = self.git("ls-tree", "--full-tree", "-r", "-z", "HEAD")
                    if ls.returncode == 0:
                        tracked = set()
                        for rec in ls.stdout.decode("utf-8", "surrogateescape").split("\x00"):
                            if "\t" not in rec:
                                continue
                            meta, rel_p = rec.split("\t", 1)
                            mode = meta.split(" ", 1)[0]
                            if mode in ("100644", "100755") and rel_p:
                                tracked.add(unicodedata.normalize("NFC", rel_p))
                        self._last_snapshot_tracked = tracked
                    else:
                        self._last_snapshot_tracked = set()
                    self.export_bundle()
                    return True
                except (OSError, subprocess.SubprocessError) as e:
                    log(f"history snapshot failed: {type(e).__name__}: {e}")
                    return False
        if wait:
            return work()
        threading.Thread(target=work, daemon=True).start()

    @staticmethod
    def mac_name():
        try:
            name = subprocess.run(["scutil", "--get", "ComputerName"], capture_output=True, text=True,
                                  timeout=5).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            name = ""
        return re.sub(r"[/:]", "-", name or os.uname().nodename)

    def export_bundle(self):
        """Weekly: copy this Mac's history into iCloud Drive as one file (safe to sync,
        unlike a live git store), so it survives this Mac and other Macs can read it."""
        if self.isolated or TUTORIAL_MODE or not os.path.isdir(ICLOUD_DIR):
            return
        target = os.path.join(HISTORY_BUNDLES, self.mac_name() + ".bundle")
        try:
            if time.time() - os.path.getmtime(target) < BUNDLE_EVERY:
                return
        except OSError:
            pass
        os.makedirs(HISTORY_BUNDLES, exist_ok=True)
        tmp = os.path.join(HISTORY_BUNDLES, "." + os.path.basename(target) + ".tmp")
        if self.git("bundle", "create", tmp, "--branches").returncode == 0:
            os.replace(tmp, target)

    def import_bundles(self):
        """Read the other Macs' weekly history copies, so ^R can offer their versions too."""
        if self.isolated or TUTORIAL_MODE:
            return
        own = self.mac_name() + ".bundle"
        try:
            names = [n for n in os.listdir(HISTORY_BUNDLES) if n.endswith(".bundle") and n != own]
        except OSError:
            return
        for n in names:
            mac = re.sub(r"[^\w.-]", "_", n[:-len(".bundle")])
            self.git("fetch", "-q", os.path.join(HISTORY_BUNDLES, n), f"+refs/heads/*:refs/remotes/{mac}/*")

    def rel(self, path):
        return _notes_target_rel(path)

    def versions(self, path):
        """[(commit, unix time, other Mac's name or "")] newest first, for one note."""
        rel = self.rel(path)
        if not (self.ok and rel and os.path.exists(os.path.join(HISTORY_DIR, "HEAD"))):
            return []
        with self.lock:
            self.import_bundles()
            r = self.git("--literal-pathspecs", "log", "--all", "--source", "--format=%H %ct %S", "--", rel)
        out, seen = [], set()
        for line in r.stdout.decode().splitlines():
            parts = line.split(" ", 2)
            if len(parts) < 2 or parts[0] in seen:
                continue
            seen.add(parts[0])
            ref = parts[2] if len(parts) > 2 else ""
            mac = ref.split("/")[2] if ref.startswith("refs/remotes/") else ""
            out.append((parts[0], int(parts[1]), mac))
        return sorted(out, key=lambda v: -v[1])

    def content(self, commit, path):
        r = self.git("show", f"{commit}:{self.rel(path)}")
        return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else None


# --- Panes ---------------------------------------------------------------------

class Pane:
    """One view of a note: which note, where it's scrolled, its cursor and selection."""

    def __init__(self):
        self.buf = None
        self.top = self.top_seg = 0
        self.want_x = self.anchor = None
        self.free_view = self.hold_selection = False
        self.row_map = []
        self.rows, self.left, self.wrapw = 20, 0, 80
        self.cy = self.cx = 0
        self.rect = (0, 0, 24, 80)  # top, left, height, width on screen
        self.exam = None             # timed exam on this pane, or None; closing the pane drops it


class Layout:
    """A tree of splits: a leaf holds a pane; 'v' puts children side by side, 'h' stacks them."""

    MIN_W, MIN_H = 16, 3  # smallest pane a border drag can leave

    def __init__(self, kind, a=None, b=None, pane=None):
        self.kind, self.a, self.b, self.pane = kind, a, b, pane
        self.ratio = 0.5            # share of the space the first child gets
        self.rect = (0, 0, 0, 0)

    @classmethod
    def leaf(cls, pane):
        return cls("leaf", pane=pane)

    def leaves(self):
        return [self.pane] if self.kind == "leaf" else self.a.leaves() + self.b.leaves()

    def replace(self, pane, node):
        """Put node where the leaf holding pane is."""
        if self.kind == "leaf":
            if self.pane is pane:
                self.kind, self.a, self.b, self.pane = node.kind, node.a, node.b, node.pane
                self.ratio = node.ratio
                return True
            return False
        return self.a.replace(pane, node) or self.b.replace(pane, node)

    def remove(self, pane):
        """Remove pane's leaf; its sibling takes the parent's place. Returns that sibling."""
        for child, other in ((self.a, self.b), (self.b, self.a)):
            if child is None:
                continue
            if child.kind == "leaf" and child.pane is pane:
                self.kind, self.a, self.b, self.pane = other.kind, other.a, other.b, other.pane
                self.ratio = other.ratio
                return self
            if child.kind != "leaf":
                found = child.remove(pane)
                if found:
                    return found
        return None

    def place(self, y, x, h, w):
        """Give every pane its rectangle. Returns the borders that can be dragged with the
        mouse: ("v", node, y, x, height) for the line between side-by-side panes, and
        ("h", node, y, x, width) for the status line above the border of stacked panes."""
        self.rect = (y, x, h, w)
        if self.kind == "leaf":
            self.pane.rect = (y, x, h, w)
            return []
        if self.kind == "v":
            w1 = min(max(1, round((w - 1) * self.ratio)), max(1, w - 2))
            return (self.a.place(y, x, h, w1) + [("v", self, y, x + w1, h)]
                    + self.b.place(y, x + w1 + 1, h, w - w1 - 1))
        h1 = min(max(1, round(h * self.ratio)), max(1, h - 1))
        return (self.a.place(y, x, h1, w) + [("h", self, y + h1 - 1, x, w)]
                + self.b.place(y + h1, x, h - h1, w))

    def drag_to(self, y, x):
        """Move this split's border to the mouse position, keeping both sides usable."""
        ny, nx, nh, nw = self.rect
        if self.kind == "v":
            w1 = min(max(x - nx, self.MIN_W), nw - 1 - self.MIN_W)
            self.ratio = w1 / max(1, nw - 1)
        else:
            h1 = min(max(y - ny + 1, self.MIN_H), nh - self.MIN_H)
            self.ratio = h1 / max(1, nh)


class Tab:
    """One workspace tab: owns its own split Layout tree, active pane, and pinned state."""

    def __init__(self, tab_id, pane=None, pinned=False):
        self.id = tab_id
        self.pane = pane if pane is not None else Pane()
        self.layout = Layout.leaf(self.pane)
        self.borders = []
        self.resizing = None
        self.pinned = pinned
        self.last_used = time.monotonic()
        self.last_note_path = None


def format_exam_left(remaining):
    """Compact exam time remaining string for tab badges."""
    if remaining <= 0:
        return exam_over(-remaining)
    mins = int(remaining) // 60
    if mins >= 10:
        return f"{mins}m"
    return exam_clock(remaining)


# --- Terminal UI -------------------------------------------------------------
HINTS = [("^G", "Help"), ("^S", "Save"), ("^O", "Open"), ("^P", "Search all"), ("^B", "Cases"),
         ("^F", "Find"), ("^T", "Template"), ("^W", "Spelling"), ("^R", "History"), ("⌥D", "Split"),
         ("^Q", "Quit"), ("⌥E", "Export"), ("⌥C", "Cards"), ("⌥J", "To-dos"), ("⌥K", "OSCOLA"), ("⌥X", "Exam")]

# ^G help screen: (key, description); key "#" marks a section heading, "" a plain line.
HELP = [
    ("", "Law Notes is in beta: it's tested and your notes are plain Markdown files, but expect rough edges. If it ever closes unexpectedly, the reason is in iCloud Drive → Law Notes Logs."),
    ("#", "Notes and folders"),
    ("Option+P", "Command palette: search and run any command, menu action or study tool."),
    ("^O", "Open a note. Type to filter the list; click a note or press Enter to open it."),
    ("^N", "New note. Use Folder/Name to file it in a folder, e.g. Contract/Offer — the folder is created for you."),
    ("[[", "Link to another note: type [[ and pick the note (Enter writes [[Folder/Name]]). [[Folder/Name#Heading]] goes to a heading; [[Folder/Name|other words]] shows other words when exported. A bare [[Name]] works when only one note has that name. Links to notes that don't exist yet are dimmed."),
    ("Option+L", "On a link: open the note it links to (or create it, if it doesn't exist yet). Elsewhere: Notes linking here, every link to this note from your other notes; Enter goes there."),
    ("^S", "Save now. Notes also save by themselves a few seconds after you stop typing, and when you quit."),
    ("^Q", "Save and quit."),
    ("#", "Writing"),
    ("Enter", "New line. Continues bullets and numbered lists; Enter on an empty bullet ends the list."),
    ("Shift+Enter", "New line under the same bullet, without a new bullet. Option+Enter does the same."),
    ("Tab", "At the end of 3 or more letters starting a case name, complete its name and most used citation. Choose from a list if several match; Esc leaves your text. Otherwise indent a bullet or add four spaces. Shift+Tab outdents. Selected lines indent / outdent together. ^Z undoes a completion."),
    ("^T", "Insert a template: case brief, problem question (IRAC), statute, essay plan, lecture notes."),
    ("Option+N", "Insert the next numbered footnote [^N] at the cursor and jump to its definition at the bottom of the note."),
    ("^W", "Spelling: on a misspelt word the status bar shows the correction; ^W makes it, ^W again tries the next suggestion, then the full list (add to your dictionary, ignore). Away from one, ^W goes to the next mistake."),
    ("#", "Searching"),
    ("^P", "Search all notes: every line that mentions what you type, in every note. Enter jumps there."),
    ("^B", "Case index: every case cited in any note, with its citation and the notes that mention it."),
    ("Option+J", "Open to-dos in all notes. Type to filter; Enter jumps to a to-do, x ticks it. F10 does the same."),
    ("Option+K", "Check this note for likely OSCOLA slips. Enter jumps to one; f fixes a mechanical slip and refreshes the list. F9 does the same."),
    ("^L", "Outline: jump to any heading or case in this note."),
    ("#", "Revising"),
    ("Option+C", "Revision cards: each case brief (^T), and each bullet that names a case and says something about it, is a card. Choose this note, its folder or all notes. Space shows the answer; then 1 again, 2 hard, 3 good. Esc ends. F7 does the same."),
    ("Option+X", "Exam mode: asks the minutes, then a word limit (blank for none). The status bar shows time left and words, and you can keep writing after time is up. Leave the minutes blank to keep a word limit in the note as // Word limit 2,000 (c change, r remove, e exam, once one exists). Option+X again stops an exam. F8 does the same."),
    ("#", "Moving around"),
    ("^F", "Find. Press ^F and Enter again (or F3) for the next match; Esc clears the highlight."),
    ("Option+R", "Find and replace, e.g. Donohue → Donoghue. Type what to replace (it starts as the selected text or your ^F search), then what to put instead, then choose this note, all notes, or one match at a time (y replace, n skip, a all the rest, Esc stops). ^Z undoes it. F4 does the same."),
    ("^A  ^E", "Start / end of the line."),
    ("Option+↑ ↓", "Top / bottom of the note."),
    ("Option+⌫", "Delete the word before the cursor (Option+Fn+⌫: the word after it)."),
    ("Option+←→", "Previous / next word."),
    ("PgUp PgDn", "Page up / down."),
    ("#", "Selecting, copying and pasting"),
    ("Shift+arrows", "Select text (Shift+Option+arrows selects by word). Click with the mouse to place the cursor, drag to select."),
    ("Double-click", "Selects a word, or a whole case name, citation or statute. Triple-click selects the line."),
    ("Scroll", "The mouse wheel moves the view only; the cursor stays where it was, and typing carries on there."),
    ("Right-click", "A menu: fixes for a misspelt word, cut / copy / paste, highlight, italic, bold, undo, split panes, exam, export, themes."),
    ("//", "A comment to yourself: everything after // on a line is highlighted, and left out when you export."),
    ("CL  EL  LCh", "Abbreviations expand as you type: CL → Common Law, EL → Equity Law, LCh → Lord Chancellor. ^Z undoes an expansion."),
    ("Option+A", "Your abbreviations, in a pane beside the note: one  SHORT = Long form  per line, ^S applies them, Option+W closes the pane. At the end are suggestions from the shorthand your notes already use (EQ, CT, esp…): delete the # to use one. Select a phrase first to make an abbreviation for it."),
    ("Tables", "Copy a table in Word and paste it (⌘V or ^V): it becomes a Markdown table with lined-up columns, and exports back to Word as a real table."),
    ("^C  ^X  ^V", "Copy / cut / paste using the Mac clipboard: what you copy flashes green. With nothing selected, ^C and ^X take the whole line. ⌘V pastes too, but ⌘C can't copy text selected inside Law Notes (Terminal takes ⌘C): use ^C."),
    ("Typing", "With text selected, typing or Backspace replaces it."),
    ("=  Option+H", "Highlight: with text selected, = highlights it (shown as ==text==, exported to Word as a yellow highlight); press again to remove. Option+H highlights the word under the cursor."),
    ("*  _", "With text selected, * wraps it in *italics*; press again for **bold**. _ works the same way."),
    ("#", "Editing"),
    ("^K", "Cut the line (press repeatedly to cut several lines)."),
    ("^U", "Paste the cut lines above the cursor."),
    ("^Z  ^Y", "Undo / redo. Undo also brings back a selection you clicked or moved away from."),
    ("Option+E", "Export the note to Word (.docx) or PDF, into Downloads: case names in italics (OSCOLA), [^1] footnotes as real footnotes. For an essay pick “with tables of cases and legislation”. Revision pack: every note in this note's folder as one document. F5 does the same."),
    ("^R", "Version history: snapshots of your notes are taken automatically every few minutes while you work. Pick one to restore it (^Z undoes the restore)."),
    ("#", "Formatting (Markdown)"),
    ("# Title", "Heading;  ## Section  for a subheading."),
    ("- item", "Bullet;  1. item  numbered;  - [ ] item  to-do;  > text  quote."),
    ("**bold**", "Bold;  *italic*  italic."),
    ("#", "Panes"),
    ("Option+D", "Split side by side; Option+Shift+D splits one above the other. The new pane shows the note list: click a note or press Enter (Esc keeps the same note)."),
    ("Option+O", "Next pane. Clicking a pane also switches to it."),
    ("Option+W", "Close the pane (the note is saved first)."),
    ("Drag", "Drag the line between side-by-side panes to resize them; for stacked panes, drag the upper pane's status bar."),
    ("", "The same note in two panes stays in sync: both show your edits as you type."),
    ("#", "Colours"),
    ("Option+T", "Themes: pick NERV (dark red), Unit-01 (purple and green), Paper (light), or one of yours. New theme copies the current one into a file you can change: save it and Law Notes updates straight away. F6 does the same."),
    ("", "Case names gold, citations like [1932] AC 562 pink, statutes like s 2(1) or Human Rights Act 1998 green, links to other notes underlined, **bold** white and *italic* pale blue (each theme has its own), misspelt words highlighted in red."),
    ("D  V  C", "Party labels in problem answers: D (defendant) orange, V (victim) pink, C (claimant) blue; also D1, D2, D's."),
    ("", "If Law Notes ever closes or crashes unexpectedly, the reason is logged in iCloud Drive → Law Notes Logs."),
    ("", "{notes}"),  # replaced by help_notes_line() when the help is shown
]
ENTER = ("\n", "\r", curses.KEY_ENTER)
# Escape sequences curses may pass through untranslated (e.g. arrows sent as ESC [ A)
CSI_KEYS = {
    "[A": curses.KEY_UP, "OA": curses.KEY_UP, "[B": curses.KEY_DOWN, "OB": curses.KEY_DOWN,
    "[C": curses.KEY_RIGHT, "OC": curses.KEY_RIGHT, "[D": curses.KEY_LEFT, "OD": curses.KEY_LEFT,
    "[H": curses.KEY_HOME, "OH": curses.KEY_HOME, "[1~": curses.KEY_HOME, "[7~": curses.KEY_HOME,
    "[F": curses.KEY_END, "OF": curses.KEY_END, "[4~": curses.KEY_END, "[8~": curses.KEY_END,
    "[3~": curses.KEY_DC, "[5~": curses.KEY_PPAGE, "[6~": curses.KEY_NPAGE, "[Z": curses.KEY_BTAB,
    "[19~": curses.KEY_F8, "[20~": curses.KEY_F9, "[21~": curses.KEY_F10,  # if curses didn't translate them
    "[27;2;13~": "shift-enter", "[13;2u": "shift-enter",
    "[1;3D": "word-left", "[1;5D": "word-left", "[1;3C": "word-right", "[1;5C": "word-right",
    "[3;3~": "delete-word-right", "[3;5~": "delete-word-right",
    "[1;2D": curses.KEY_SLEFT, "[1;2C": curses.KEY_SRIGHT, "[1;2A": curses.KEY_SR, "[1;2B": curses.KEY_SF,
    "[1;2H": curses.KEY_SHOME, "[1;2F": curses.KEY_SEND,
    "[1;4D": "sel-word-left", "[1;6D": "sel-word-left", "[1;4C": "sel-word-right", "[1;6C": "sel-word-right",
    "[1;3A": "doc-start", "[1;9A": "doc-start", "[1;3B": "doc-end", "[1;9B": "doc-end",
}
# Option/Ctrl(+Shift)+arrows as curses names them
NAMED_KEYS = {"kLFT3": "word-left", "kLFT5": "word-left", "kRIT3": "word-right", "kRIT5": "word-right",
              "kLFT4": "sel-word-left", "kLFT6": "sel-word-left", "kRIT4": "sel-word-right", "kRIT6": "sel-word-right",
              "kDC3": "delete-word-right", "kDC5": "delete-word-right", "kUP3": "doc-start", "kDN3": "doc-end"}
# Option+arrow sent as Esc followed by an arrow (Terminal with Option as Meta)
def sgr_mouse(body):
    """An SGR mouse report after its ESC [ < ("0;12;5M"): (button, x, y, pressed), 0-based; else None."""
    m = re.fullmatch(r"(\d+);(\d+);(\d+)([Mm])", body)
    return (int(m.group(1)), int(m.group(2)) - 1, int(m.group(3)) - 1, m.group(4) == "M") if m else None


OPTION_ARROWS = {curses.KEY_UP: "doc-start", curses.KEY_DOWN: "doc-end", curses.KEY_LEFT: "word-left",
                 curses.KEY_RIGHT: "word-right", curses.KEY_SLEFT: "sel-word-left", curses.KEY_SRIGHT: "sel-word-right"}
# Shifted movement extends the selection
SELECT_MOVES = {curses.KEY_SLEFT: curses.KEY_LEFT, curses.KEY_SRIGHT: curses.KEY_RIGHT,
                curses.KEY_SR: curses.KEY_UP, curses.KEY_SF: curses.KEY_DOWN,
                curses.KEY_SHOME: curses.KEY_HOME, curses.KEY_SEND: curses.KEY_END,
                curses.KEY_SPREVIOUS: curses.KEY_PPAGE, curses.KEY_SNEXT: curses.KEY_NPAGE,
                "sel-word-left": "word-left", "sel-word-right": "word-right"}
BACKSPACE = ("\x7f", "\x08", curses.KEY_BACKSPACE)


Command = namedtuple("Command", "keys method label shortcut args", defaults=("", "", ()))
# A key that does one thing. keys: every key (control character, name or F-key) that triggers it, the
# first being what the right-click menu queues. method: the App method _handle calls with args; None when
# _handle does it as explicit code (it keeps the selection, cuts, undoes, ...) and the entry is there for
# the menu. label and shortcut: the right-click menu's text.
COMMANDS = [
    Command(("\x16",), "paste_clipboard", "Paste", "^V"),
    Command(("\x18",), None, "Cut", "^X"),
    Command(("\x03",), None, "Copy", "^C"),
    Command(("highlight",), None, "Highlight word", "Option+H"),
    Command(("\x1a",), None, "Undo", "^Z"),
    Command(("\x19",), None, "Redo", "^Y"),
    Command(("split-right",), "split", "Split side by side", "Option+D", ("v",)),
    Command(("split-down",), "split", "Split one above the other", "Option+Shift+D", ("h",)),
    Command(("next-pane",), "next_pane", "Next pane", "Option+O"),
    Command(("close-pane",), "close_pane", "Close this pane", "Option+W"),
    Command(("links",), "links", "Notes linking here", "Option+L"),
    Command(("replace", curses.KEY_F4), "replace", "Replace…", "Option+R"),
    Command(("cards", curses.KEY_F7), "revise", "Revision cards…", "Option+C"),
    Command(("todos", curses.KEY_F10), "todos", "Open to-dos…", "Option+J"),
    Command(("oscola", curses.KEY_F9), "check_oscola", "Check OSCOLA…", "Option+K"),
    Command(("exam", curses.KEY_F8), None, "Exam…", "Option+X"),
    Command(("abbreviations",), "edit_abbreviations", "Abbreviations…", "Option+A"),
    Command(("export", curses.KEY_F5), "export", "Export…", "Option+E"),
    Command(("themes", curses.KEY_F6), "choose_theme", "Themes…", "Option+T"),
    Command(("\x10",), "search_all"),
    Command(("\x02",), "case_index"),
    Command(("\x12",), "history_menu"),
    Command(("\x0f",), "open_picker"),
    Command(("\x0e",), "new_note"),
    Command(("\x06",), "find"),
    Command(("\x07", curses.KEY_F1), "show_help"),
    Command(("\x17",), "fix_spelling"),
    Command(("\x14",), "insert_template"),
    Command(("\x0c",), "outline"),
    Command(("new-tab",), "new_tab", "New tab…"),
    Command(("close-tab",), "close_tab", "Close tab"),
    Command(("next-tab",), "next_tab", "Next tab"),
    Command(("prev-tab",), "next_tab", "Previous tab", "", (-1,)),
    Command(("pin-tab",), "pin_tab", "Pin / unpin tab"),
    Command(("duplicate-tab",), "duplicate_tab", "Duplicate tab"),
    Command(("close-other-tabs",), "close_other_tabs", "Close other tabs"),
    Command(("footnote",), "insert_footnote", "Insert footnote", "Option+N"),
    Command(("renumber-footnotes",), "renumber_note_footnotes", "Renumber footnotes"),
    Command(("check-irac",), "check_irac", "Check IRAC structure"),
    Command(("export-matrix",), "export_authority_matrix", "Export case & statute matrix"),
    Command(("export-attack-sheet",), "export_attack_sheet", "Export exam attack sheet"),
    Command(("palette",), "command_palette", "Command palette…", "Option+P"),
]
COMMAND_BY_KEY = {key: c for c in COMMANDS for key in c.keys}
CALLS = {key: c for key, c in COMMAND_BY_KEY.items() if c.method}  # the keys _handle just calls a method for


def palette_match_score(query, title, category="", shortcut=""):
    """Score a command palette entry against query (higher is better), or None if no match."""
    q = " ".join(query.lower().split())
    if not q:
        return (0, 0, title.lower())
    t = title.lower()
    hay = f"{t} {category.lower()} {shortcut.lower()}"
    words = q.split()
    if all(w in hay for w in words):
        if t.startswith(q):
            tier = 4
        elif t.startswith(words[0]):
            tier = 3
        elif q in t:
            tier = 2
        else:
            tier = 1
        return (tier, -len(t), t)
    if len(words) == 1:
        pos, gaps = 0, 0
        for ch in q:
            idx = t.find(ch, pos)
            if idx < 0:
                return None
            gaps += idx - pos
            pos = idx + 1
        return (0, -gaps - len(t), t)
    return None


def command_item(key, label=None):
    """A right-click menu item for the command on key: (label, shortcut, keys to queue)."""
    c = COMMAND_BY_KEY[key]
    return (label or c.label, c.shortcut, [c.keys[0]])


class App:
    tutorial_mode = False
    tutorial = None

    def _ensure_tabs(self):
        if "tabs" not in self.__dict__:
            self._tab_seq = getattr(self, "_tab_seq", 0) + 1
            self.tabs = [Tab(f"tab-{self._tab_seq}")]
            self.tab_index = 0

    @property
    def tab(self):
        self._ensure_tabs()
        return self.tabs[self.tab_index]

    @property
    def layout(self):
        self._ensure_tabs()
        return self.tabs[self.tab_index].layout

    @layout.setter
    def layout(self, value):
        self._ensure_tabs()
        self.tabs[self.tab_index].layout = value

    @property
    def pane(self):
        self._ensure_tabs()
        return self.tabs[self.tab_index].pane

    @pane.setter
    def pane(self, value):
        self._ensure_tabs()
        self.tabs[self.tab_index].pane = value

    @property
    def borders(self):
        self._ensure_tabs()
        return self.tabs[self.tab_index].borders

    @borders.setter
    def borders(self, value):
        self._ensure_tabs()
        self.tabs[self.tab_index].borders = value

    @property
    def resizing(self):
        self._ensure_tabs()
        return self.tabs[self.tab_index].resizing

    @resizing.setter
    def resizing(self, value):
        self._ensure_tabs()
        self.tabs[self.tab_index].resizing = value

    @property
    def save_failed(self):
        b = getattr(self, "buf", None)
        if b is not None:
            return getattr(b, "save_failed", False)
        return getattr(self, "_save_failed", False)

    @save_failed.setter
    def save_failed(self, value):
        val = bool(value)
        self._save_failed = val
        b = getattr(self, "buf", None)
        if b is not None:
            b.save_failed = val

    @property
    def last_save_try(self):
        b = getattr(self, "buf", None)
        if b is not None:
            return getattr(b, "last_save_try", 0.0)
        return getattr(self, "_last_save_try", 0.0)

    @last_save_try.setter
    def last_save_try(self, value):
        val = float(value)
        self._last_save_try = val
        b = getattr(self, "buf", None)
        if b is not None:
            b.last_save_try = val

    def __init__(self, scr, tutorial=False):
        self.scr = scr
        self.buf = None
        self._tab_seq = 0
        self._inbox_signal = False
        self._scan_cursor = 0
        self._scan_digest = None
        self._singlefile_tail = []
        self._spool_dir = None
        self._spool_backlog = {}
        self._spool_sweeping = False
        self._spool_overflow = False
        self._spool_scan_error = False
        self._spool_sweep_cap = None
        self._max_seen_fence_seq = 0
        self._ack_seq = 0
        self._rejected_seqs = {}
        self._running_cmd_depth = 0
        self._reported_tabs = None
        self._tabs_report_gen = 0
        self._deferred_nav_cmds = None
        self._pending_nav_cmds = []
        self._modal_msg = None
        self.tab_row = None
        self._tab_clicks = []
        self.tabs = [self._make_tab()]
        self.tab_index = 0
        self.tutorial_mode = bool(tutorial) or TUTORIAL_MODE
        self.tutorial = TutorialTracker() if self.tutorial_mode else None
        self.top_offset = 0
        self.tutorial_row = None
        self.top = self.top_seg = 0
        self.want_x = None
        self.rows, self.left, self.wrapw = 20, 0, 80
        self.msg, self.msg_until = "", 0.0
        self._save_failed, self._last_save_try, self.recovery_path = False, 0.0, None
        self.search = ""
        self.clip, self.cutting = [], False
        self._hl = {}
        self.ignored = set()
        self.anchor = None      # selection start (line, col); the cursor is the other end
        self.free_view = False  # scrolled with the wheel: the view moves, the cursor stays put
        self.flash = None       # ((line, col), (line, col), until): what ^C just copied, flashed green
        self.last_click = (0.0, None, 0)  # time, position, count: for double and triple clicks
        self.hold_selection = False       # a double/triple click's release mustn't collapse it
        self.row_map = []       # screen row -> (line, start, end, last segment, x offset) for mouse clicks
        self.mouse_event = None  # a mouse report curses half-decoded as KEY_MOUSE (see get_key)
        self.partial = b""      # the first bytes of a character still arriving (see read_char)
        self.spell_cycle = None  # after ^W fixed a word: the word, its suggestions and which one is in
        self.queued = []  # keys a menu chose, handled as if typed
        self._links = (0.0, None)  # when the notes were last listed for links, and their link_index
        self._cases = (0.0, None, None)  # last file check, file stamps, case entries
        self._case_scans = {}  # path -> (key, hits): each note's case hits, rescanned only when its key changes
        self.history = History(isolated=self.tutorial_mode)
        self.abbreviations = load_abbreviations()
        self.speller = Speller(SPELL_LANG) if SPELL_ON and sys.platform == "darwin" else None
        curses.raw()  # deliver ^S ^Q ^Z ^C to us instead of the terminal
        scr.timeout(1000)
        self.theme = load_settings().get("theme") or DEFAULT_THEME
        problems = self.init_colors()
        if problems:
            self.say(f"Theme “{self.theme}”: {problems[0]}", 10)

    def init_colors(self):
        """Colours from the chosen theme (NERV unless you picked another); returns the problems
        found in a theme file of yours."""
        italic = getattr(curses, "A_ITALIC", 0)
        colors = curses.has_colors()
        if colors and not getattr(self, "colors_started", False):
            curses.start_color()
            self.colors_started = True
        rich = colors and curses.COLORS >= 256
        C = curses
        theme, problems = load_theme(self.theme)
        # 8-colour terminals ignore themes and get these
        basic = {
            "text": (C.COLOR_WHITE, C.COLOR_RED), "h1": (C.COLOR_YELLOW, C.COLOR_RED),
            "h": (C.COLOR_YELLOW, C.COLOR_RED), "case": (C.COLOR_YELLOW, C.COLOR_RED),
            "cite": (C.COLOR_WHITE, C.COLOR_RED), "statute": (C.COLOR_GREEN, C.COLOR_RED),
            "bullet": (C.COLOR_MAGENTA, C.COLOR_RED), "quote": (C.COLOR_WHITE, C.COLOR_RED),
            "match": (C.COLOR_BLACK, C.COLOR_YELLOW), "bar": (C.COLOR_WHITE, C.COLOR_BLACK),
            "key": (C.COLOR_BLACK, C.COLOR_YELLOW), "dim": (C.COLOR_WHITE, C.COLOR_RED),
            "sel": (C.COLOR_BLACK, C.COLOR_YELLOW), "spell": (C.COLOR_WHITE, C.COLOR_MAGENTA),
            "party_D": (C.COLOR_BLACK, C.COLOR_YELLOW), "party_V": (C.COLOR_BLACK, C.COLOR_MAGENTA),
            "party_C": (C.COLOR_BLACK, C.COLOR_CYAN), "copied": (C.COLOR_BLACK, C.COLOR_GREEN),
            "bar_off": (C.COLOR_WHITE, C.COLOR_BLACK), "comment": (C.COLOR_BLACK, C.COLOR_YELLOW),
            "mark": (C.COLOR_BLACK, C.COLOR_YELLOW), "link": (C.COLOR_CYAN, C.COLOR_RED),
            "bold": (C.COLOR_WHITE, C.COLOR_RED), "italic": (C.COLOR_CYAN, C.COLOR_RED),
        }
        palette = {role: (theme[role], c8) for role, c8 in basic.items()}
        pairs = {}
        for n, (role, (c256, c8)) in enumerate(palette.items(), start=1):
            if colors:
                curses.init_pair(n, *(c256 if rich else c8))
                pairs[role] = curses.color_pair(n)
            else:
                pairs[role] = curses.A_REVERSE if role in ("match", "bar", "key", "sel") else 0
        # Words inside case names, citations, statutes and links (dim: broken ones) are never marked as misspelt
        self.protected = {pair_of(pairs[r]) for r in ("case", "cite", "statute", "link", "dim")} if colors else set()
        self.scr.bkgd(" ", pairs["text"])

        self.A = {
            "text": pairs["text"],
            "h1": pairs["h1"] | curses.A_BOLD,
            "h": pairs["h"] | curses.A_BOLD,
            "case": pairs["case"] | italic,
            "cite": pairs["cite"],
            "statute": pairs["statute"],
            "bullet": pairs["bullet"] | curses.A_BOLD,
            "quote": pairs["quote"] | italic,
            "match": pairs["match"],
            "bar": pairs["bar"],
            "key": pairs["key"] | curses.A_BOLD,
            "dim": pairs["dim"],
            "sel": pairs["sel"] | curses.A_BOLD,
            "spell": pairs["spell"] | curses.A_UNDERLINE,
            "party_D": pairs["party_D"] | curses.A_BOLD,
            "party_V": pairs["party_V"] | curses.A_BOLD,
            "party_C": pairs["party_C"] | curses.A_BOLD,
            "copied": pairs["copied"] | curses.A_BOLD,
            "bar_off": pairs["bar_off"],
            "comment": pairs["comment"],
            "mark": pairs["mark"] | curses.A_BOLD,
            "link": pairs["link"] | curses.A_UNDERLINE,
            "bold": pairs["bold"] | curses.A_BOLD,
            "italic": pairs["italic"] | italic,
        }
        self.italic = italic
        return problems

    def apply_theme(self, name):
        """Switch to a theme straight away; say what's wrong with it, if anything."""
        self.theme = name
        problems = self.init_colors()
        self.scr.clear()  # repaint everything in the new colours
        if problems:
            self.say(f"Theme “{name}”: {problems[0]}" + (f" (and {len(problems) - 1} more)" if len(problems) > 1 else ""), 10)
        return not problems

    def choose_theme(self):
        """Option+T: pick a theme, make a new one (a copy of the current one) or edit yours."""
        def build(query):
            items = [(f"{'●' if name == self.theme else ' '} {name}   {'built in' if name in THEMES else 'yours'}",
                      ("use", name)) for name in theme_names()]
            items.append((f"+ New theme: a copy of “{self.theme}” to change", ("new", None)))
            if self.theme not in THEMES:
                items.append((f"  Edit “{self.theme}”", ("edit", self.theme)))
            return [it for it in items if query.lower() in it[0].lower()]
        choice = self.pick("Themes", build, guide=themes_guide(), enter="switch")
        if not choice:
            return
        action, name = choice
        if action == "new":
            name = self.prompt("Name for the new theme: ")
            name = (name or "").strip()
            if not name:
                return
            if not re.fullmatch(r"[\w][\w '\u2019-]{0,39}", name) or name.lower() in (t.lower() for t in theme_names()):
                self.say(f"“{name}” can't be used: pick a new name (letters, numbers, spaces, - and ')", 8)
                return
            tpath = theme_path(name)
            in_tut = bool(getattr(self, "tutorial_mode", False) or TUTORIAL_MODE)
            if in_tut and (os.path.islink(THEMES_DIR) or not _tutorial_path_safe(THEMES_DIR, NOTES_DIR)
                           or os.path.islink(tpath) or not _tutorial_path_safe(tpath, NOTES_DIR)):
                self.say("Tutorial mode cannot create themes outside the tutorial folder", 8)
                return
            try:
                os.makedirs(THEMES_DIR, exist_ok=True)
                if in_tut and (os.path.islink(THEMES_DIR) or not _tutorial_path_safe(THEMES_DIR, NOTES_DIR)
                               or os.path.islink(tpath) or not _tutorial_path_safe(tpath, NOTES_DIR)):
                    raise PermissionError("Tutorial mode cannot create themes outside the tutorial folder")
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(tpath, flags, 0o644)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(theme_text(name, load_theme(self.theme)[0]))
            except OSError as e:
                self.say(f"Couldn't create the theme: {e.strerror or e}", 8)
                return
            action = "edit"
        if action == "edit":
            self.use_theme(name)
            if self.open(theme_path(name)):
                self.say("Change a colour and save (^S): Law Notes updates straight away. ^O goes back to your notes.", 12)
            return
        self.use_theme(name)
        self.say(f"Theme: {name}")

    def use_theme(self, name):
        self.apply_theme(name)
        try:
            save_setting("theme", name)
        except OSError as e:
            self.say(f"Couldn't remember the theme: {e.strerror or e}", 8)

    def log_once(self, event):
        seen = self.__dict__.setdefault("_logged", set())
        if event not in seen and len(seen) < 30:
            seen.add(event)
            log(event)

    def say(self, msg, secs=4):
        self.msg, self.msg_until = msg, time.time() + secs

    def _set_modal_msg(self, msg, secs=3):
        self.say(msg, secs)
        self._modal_msg = (msg, time.time() + secs)

    def _active_modal_msg(self):
        modal = getattr(self, "_modal_msg", None)
        if modal and time.time() < modal[1]:
            return modal[0]
        return None

    # Files
    def list_notes(self):
        in_tut = getattr(self, "tutorial_mode", False) or TUTORIAL_MODE
        if in_tut and os.path.islink(NOTES_DIR):
            return []
        found = []
        for root, dirs, files in os.walk(NOTES_DIR):
            if in_tut:
                dirs[:] = sorted(d for d in dirs if not d.startswith(".") and not os.path.islink(os.path.join(root, d)))
            else:
                dirs[:] = sorted(d for d in dirs if not d.startswith("."))
            for f in files:
                if is_note_name(f):
                    p = os.path.join(root, f)
                    if in_tut and (os.path.islink(p) or not _tutorial_path_safe(p, NOTES_DIR)):
                        continue
                    found.append((os.path.getmtime(p), os.path.relpath(p, NOTES_DIR), p))
        found.sort(reverse=True)
        return found

    def remember_position(self):
        """Note where the cursor is in the open note, for next time (at most 300 notes)."""
        b = self.buf
        if not b:
            return
        tut = bool(getattr(self, "tutorial_mode", False) or TUTORIAL_MODE)
        if tut and (os.path.islink(POSITIONS_FILE) or not _tutorial_path_safe(POSITIONS_FILE, NOTES_DIR)):
            return
        try:
            positions = json.loads(_safe_read_text(POSITIONS_FILE, tutorial=tut, root=NOTES_DIR))
            if not isinstance(positions, dict):
                positions = {}
        except (OSError, ValueError, UnicodeError):
            positions = {}
        key = os.path.realpath(b.path)
        positions.pop(key, None)
        positions[key] = [b.cy, b.cx]
        positions = dict(list(positions.items())[-300:])
        try:
            _atomic_write_text(
                POSITIONS_FILE,
                json.dumps(positions),
                prefix=".positions-",
                suffix=".tmp",
                fsync=False,
                tutorial=tut,
            )
        except OSError:
            pass

    def recall_position(self):
        tut = bool(getattr(self, "tutorial_mode", False) or TUTORIAL_MODE)
        if tut and not _tutorial_path_safe(POSITIONS_FILE, NOTES_DIR):
            return
        try:
            positions = json.loads(_safe_read_text(POSITIONS_FILE, tutorial=tut, root=NOTES_DIR))
            cy, cx = positions[os.path.realpath(self.buf.path)]
            b = self.buf
            b.cy = max(0, min(int(cy), len(b.lines) - 1))
            b.cx = max(0, min(int(cx), len(b.lines[b.cy])))
        except (OSError, ValueError, UnicodeError, KeyError, TypeError):
            pass

    def open(self, path, create=True):
        if (getattr(self, "tutorial_mode", False) or TUTORIAL_MODE) and not _tutorial_path_safe(path, NOTES_DIR):
            self.say("Tutorial mode only opens notes inside the tutorial folder", 6)
            return False
        if not create and not os.path.isfile(path):
            return False
        if os.path.exists(path) and not os.path.isfile(path):
            self.say("Not a file", 6)
            return False
        leaving = not (self.buf and os.path.realpath(self.buf.path) == os.path.realpath(path))
        if not self.save_if_dirty():
            self.say("Can't switch notes until this one saves", 8)
            return False
        self.history.snapshot()
        self.remember_position()
        target_real = os.path.realpath(path)
        shared = [
            p.buf
            for tab in self.tabs
            for p in tab.layout.leaves()
            if p is not self.pane and p.buf is not None and os.path.realpath(p.buf.path) == target_real
        ]
        try:
            new_buf = shared[0] if shared else Buffer(path)  # same note in two panes: one shared text
        except OSError as e:
            if not create:
                return False
            self.say(f"Could not open note: {e.strerror or e}", 6)
            return False
        if not shared and not os.path.exists(path) and not create:
            return False
        reopening = bool(shared) and new_buf is self.buf  # same shared Buffer: keep caret and scroll
        self.buf = new_buf
        if getattr(self, "tabs", None) and os.path.realpath(new_buf.path) != os.path.realpath(ABBREV_FILE):
            self.tabs[self.tab_index].last_note_path = os.path.abspath(new_buf.path)
        if leaving:
            self.pane.exam = None  # the exam was for the note this pane is leaving
        if shared and not reopening:
            self.buf.cy = self.buf.cx = 0
        if not reopening:
            self.top = self.top_seg = 0
            self.free_view = False
        self.search = ""
        self.recovery_path = getattr(self.buf, "recovery_path", None)
        if not shared and not os.path.exists(path):
            title = os.path.splitext(os.path.basename(path))[0].replace("-", " ").replace("_", " ")
            self.buf.lines = [f"# {title}", "", ""]
            self.buf.cy = 2
            if self.safe_save():
                self.say("New note created · ^T inserts a template")
        else:
            if not shared:
                self.recall_position()  # back where you left off
            if self.buf.note:
                self.say(self.buf.note, 8)
        return True

    def safe_save(self, announce=False):
        """Save without ever crashing. On failure keep the text, write a recovery copy and
        show a warning that stays until a save succeeds. Returns True if saved."""
        b = self.buf
        if not b:
            return True
        b.last_save_try = time.time()
        self._last_save_try = b.last_save_try
        try:
            note = b.save()
        except OSError as e:
            b.save_failed = True
            self._save_failed = True
            self.say(f"SAVE FAILED ({e.strerror or e}) — {self.write_recovery()}", 3600)
            return False
        if os.path.realpath(b.path) == os.path.realpath(ABBREV_FILE):
            self.abbreviations = load_abbreviations()
            rejects = abbreviation_rejects()
            if not note and (announce or rejects):
                note = ("Not used: " + "; ".join(rejects)) if rejects else "Abbreviations updated ✓"
        theme_ok = None
        if os.path.realpath(b.path) == os.path.realpath(theme_path(self.theme)):
            theme_ok = self.apply_theme(self.theme)  # the theme in use: show the change now
        if note:
            self.say(note, 12)
        elif theme_ok:
            self.say(f"Theme “{self.theme}” updated ✓")
        elif theme_ok is None and (b.save_failed or announce):
            self.say("Saved ✓")
        b.save_failed = False
        self._save_failed = False
        b.recovery_path = None
        self.recovery_path = None
        self._cases = (0.0, None, None)
        if time.time() - self.history.last >= SNAPSHOT_EVERY:
            self.history.snapshot()
        return True

    def write_recovery(self):
        b = self.buf
        if not b:
            return ""
        rec = getattr(b, "recovery_path", None)
        if not rec:
            name = os.path.splitext(os.path.basename(b.path))[0] or "Untitled"
            tag = hashlib.sha1(os.path.abspath(b.path).encode("utf-8", "replace")).hexdigest()[:6]
            rec = os.path.join(
                CACHE_DIR, "recovery", f"{name} {datetime.datetime.now():%Y-%m-%d %H.%M.%S}-{tag}.md")
            b.recovery_path = rec
            self.recovery_path = rec
        rec_dir = os.path.dirname(rec)
        tmp = None
        try:
            os.makedirs(rec_dir, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".rec-", suffix=".tmp", dir=rec_dir)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write("\n".join(b.lines) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, rec)
            tmp = None
            return "a copy is in " + rec.replace(os.path.expanduser("~"), "~", 1)
        except OSError:
            if tmp and os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            return "no copy could be written either: keep this pane open and copy your text out"

    def save_pane_buffer(self, pane):
        with self.viewing(pane):
            return self.save_if_dirty()

    def save_if_dirty(self):
        if self.buf and self.buf.dirty:
            return self.safe_save()
        return True

    def check_outside_change(self):
        """A note open here but changed elsewhere (another Mac via iCloud, another app):
        reload it while it has no unsaved changes, instead of making a conflict copy later."""
        b = self.buf
        if b.dirty or b.disk_mtime is None:
            return
        in_tut = bool(getattr(self, "tutorial_mode", False) or TUTORIAL_MODE)
        if in_tut and (os.path.islink(b.path) or not _tutorial_path_safe(b.path, NOTES_DIR)):
            return
        try:
            st = os.lstat(b.path) if in_tut else os.stat(os.path.realpath(b.path))
        except OSError:
            return
        if in_tut and (stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode)):
            return
        mtime = st.st_mtime_ns
        if mtime != b.disk_mtime:
            if in_tut and (os.path.islink(b.path) or not _tutorial_path_safe(b.path, NOTES_DIR)):
                return
            cy, cx = b.cy, b.cx
            b.load()
            b.cy = min(cy, len(b.lines) - 1)
            b.cx = min(cx, len(b.lines[b.cy]))
            b.undo_stack.clear()  # undoing past the reload would overwrite the other version
            b.redo_stack.clear()
            self._cases = (0.0, None, None)
            self.say("This note changed on another Mac or in another app — reloaded", 8)

    SESSION_MAX_FILE_BYTES = 64 * 1024
    SESSION_MAX_FILES_PER_PASS = 64
    SESSION_MAX_CMDS_PER_PASS = 64
    SESSION_MAX_SCAN_ENTRIES = 1024
    SESSION_MAX_BACKLOG = 4096
    MAX_OSC_PARTS = 64
    _SESSION_FENCED_RE = re.compile(r"^fenced-(\d+)-.+\.json$")
    _SESSION_SEQ_RE = re.compile(r"^(\d+)(?:-|\.)")
    _NAV_SESSION_CMDS = ("open", "new_tab", "switch_tab")

    def _is_picker_nav_cmd(self, c):
        if not isinstance(c, dict):
            return False
        cmd_name = c.get("cmd")
        if cmd_name in self._NAV_SESSION_CMDS:
            return True
        if cmd_name == "close_tab":
            fb = c.get("fallback_path")
            return bool(isinstance(fb, str) and fb and session_note_path(
                fb, allow_create=False, tutorial=getattr(self, "tutorial_mode", False)))
        return False

    def _run_session_cmd(self, cmd):
        if not isinstance(cmd, dict):
            return
        name = cmd.get("cmd")
        if not isinstance(name, str):
            return
        has_id = "id" in cmd
        raw_id = cmd.get("id")
        if has_id and not (isinstance(raw_id, str) and raw_id):
            return
        has_idx = "index" in cmd
        raw_idx = cmd.get("index")
        if has_idx and not (isinstance(raw_idx, int) and not isinstance(raw_idx, bool)):
            return
        has_path = "path" in cmd
        raw_path = cmd.get("path")
        if has_path and not (isinstance(raw_path, str) and raw_path):
            return
        has_line = "line" in cmd
        raw_line = cmd.get("line")
        if has_line and not (isinstance(raw_line, int) and not isinstance(raw_line, bool)):
            return
        has_pinned = "pinned" in cmd
        raw_pinned = cmd.get("pinned")
        if has_pinned and not isinstance(raw_pinned, bool):
            return
        has_fb_path = "fallback_path" in cmd
        raw_fb_path = cmd.get("fallback_path")
        if has_fb_path and not (isinstance(raw_fb_path, str) and raw_fb_path):
            return
        has_fb_pinned = "fallback_pinned" in cmd
        raw_fb_pinned = cmd.get("fallback_pinned")
        if has_fb_pinned and not isinstance(raw_fb_pinned, bool):
            return
        cmd_id, cmd_idx, cmd_path, cmd_line = raw_id, raw_idx, raw_path, raw_line
        target = cmd_id if cmd_id is not None else (cmd_idx if cmd_idx is not None else cmd_path)

        if name == "open":
            if not cmd_path:
                return
            allow_create = True if cmd.get("create") is None else bool(cmd.get("create"))
            path = session_note_path(cmd_path, allow_create=allow_create, tutorial=getattr(self, "tutorial_mode", False))
            if not path:
                return
            if cmd.get("new_tab"):
                self.new_tab(path, pinned=bool(raw_pinned), index=cmd_idx)
                return
            idx = self._resolve_tab(path)
            if idx is not None and not cmd.get("in_active"):
                self.switch_tab(idx)
                return
            self.goto(path, cmd_line, create=allow_create)
            if "pinned" in cmd and self.buf and os.path.realpath(self.buf.path) == os.path.realpath(path):
                self.pin_tab(self.tab_index, pinned=bool(raw_pinned))
        elif name == "new_tab":
            if cmd_path is not None:
                path = session_note_path(cmd_path, allow_create=True, tutorial=getattr(self, "tutorial_mode", False))
                if not path:
                    return
                self.new_tab(path, pinned=bool(raw_pinned), index=cmd_idx)
            else:
                self.new_tab(None, pinned=bool(raw_pinned), index=cmd_idx)
        elif name == "switch_tab":
            if target is not None:
                self.switch_tab(target)
        elif name == "close_tab":
            fb_path = None
            if raw_fb_path is not None:
                fb_path = session_note_path(raw_fb_path, allow_create=False, tutorial=getattr(self, "tutorial_mode", False))
            self.close_tab(target, fallback_path=fb_path, fallback_pinned=bool(raw_fb_pinned))
        elif name == "pin_tab":
            self.pin_tab(target, pinned=raw_pinned)
        elif name == "reorder_tab":
            src_target = cmd_id if cmd_id is not None else cmd_path
            if src_target is not None and cmd_idx is not None:
                self.reorder_tab(src_target, cmd_idx)
        elif name == "close_others":
            self.close_other_tabs(target)
        elif name == "duplicate_tab":
            self.duplicate_tab(target)
        elif name == "renumber_footnotes":
            self.renumber_note_footnotes()
        elif name == "check_irac":
            self.check_irac()
        elif name == "export_matrix":
            self.export_authority_matrix()
        elif name == "export_attack_sheet":
            self.export_attack_sheet()
        elif name == "tutorial_event":
            ev = cmd.get("event")
            if isinstance(ev, str) and self.tutorial:
                self.tutorial.mark(ev)

    def _safe_read_spool(self, fpath, label):
        self._last_spool_transient_error = False
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(fpath, flags)
        except FileNotFoundError:
            return None
        except OSError as e:
            if e.errno == errno.ELOOP:
                log(f"session cmd symlink skipped ({label})")
            else:
                self._last_spool_transient_error = True
            return None
        raw_parts = []
        total = 0
        try:
            try:
                st = os.fstat(fd)
            except OSError:
                self._last_spool_transient_error = True
                return None
            if not stat.S_ISREG(st.st_mode):
                log(f"session cmd non-regular file skipped ({label})")
                return None
            while total <= self.SESSION_MAX_FILE_BYTES:
                try:
                    chunk = os.read(fd, self.SESSION_MAX_FILE_BYTES + 1 - total)
                except OSError as e:
                    if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                        continue
                    self._last_spool_transient_error = True
                    return None
                if not chunk:
                    break
                raw_parts.append(chunk)
                total += len(chunk)
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
        raw = b"".join(raw_parts)
        if len(raw) > self.SESSION_MAX_FILE_BYTES:
            log(f"session cmd oversized ({label}: >{self.SESSION_MAX_FILE_BYTES} bytes)")
            return None
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as e:
            log(f"session cmd bad utf-8 ({label}): {e}")
            return None

    def _remove_spool_file(self, fpath, name):
        done = getattr(self, "_done_spool_names", None)
        if done is None:
            done = set()
            self._done_spool_names = done
        logged = getattr(self, "_remove_defer_logged", None)
        if logged is None:
            logged = set()
            self._remove_defer_logged = logged
        try:
            os.remove(fpath)
            done.discard(name)
            logged.discard(name)
            return True
        except FileNotFoundError:
            done.discard(name)
            logged.discard(name)
            return True
        except OSError as e:
            done.add(name)
            if name not in logged:
                logged.add(name)
                log(f"session spool remove deferred ({name}): {e}")
            return False

    def _prune_done_spool_names(self, seen_names):
        """After a full sweep, forget done markers the sweep did not see and that are gone from disk,
        so vanished names cannot wedge the 4,096 cap or swallow a reused filename."""
        done = getattr(self, "_done_spool_names", None)
        if done:
            for name in [nm for nm in done if nm not in seen_names]:
                try:
                    os.lstat(os.path.join(SESSION_FILE, name))
                except FileNotFoundError:
                    done.discard(name)
                except OSError:
                    pass  # can't tell; keep the marker so the file is never replayed
        logged = getattr(self, "_remove_defer_logged", None)
        if logged:
            logged.intersection_update(done or ())

    def _parse_chunk_unbounded(self, text):
        stripped = text.strip()
        if not stripped:
            return []
        parsed_cmds = None
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, dict):
                cmds_val = parsed.get("cmds")
                parsed_cmds = cmds_val if isinstance(cmds_val, list) else [parsed]
            elif isinstance(parsed, list):
                parsed_cmds = parsed
        except (ValueError, TypeError, RecursionError) as e:
            if isinstance(e, RecursionError):
                log(f"session cmd nested json rejected: {e}")
            parsed_cmds = None
        if parsed_cmds is None:
            parsed_cmds = []
            for line in stripped.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    parsed_cmds.append(json.loads(line))
                except (ValueError, TypeError, RecursionError) as e:
                    log(f"session cmd bad json: {e}")
        return parsed_cmds

    def _read_session_chunks(self, max_seq=None):
        if not SESSION_FILE:
            return []
        self._singlefile_more = False
        if max_seq is not None:
            self._max_seen_fence_seq = max(getattr(self, "_max_seen_fence_seq", 0), max_seq)
        fence_cap = getattr(self, "_max_seen_fence_seq", 0)
        chunks = []
        try:
            root_st = os.stat(SESSION_FILE)
        except FileNotFoundError:
            root_st = None
        except OSError:
            self._spool_scan_error = True
            return []
        if root_st is not None and stat.S_ISDIR(root_st.st_mode):
            if SESSION_FILE != getattr(self, "_spool_dir", None):
                self._spool_dir = SESSION_FILE
                self._spool_backlog = {}
                self._spool_sweeping = False
                self._spool_overflow = False
                self._spool_scan_error = False
                self._done_spool_names = set()
                self._remove_defer_logged = set()
                self._stale_done_scan = []
                self._spool_sweep_cap = None
                self._scan_cursor = 0
            eligible = []
            stale_done = []
            scanned = 0
            truncated_scan = False
            try:
                with os.scandir(SESSION_FILE) as it:
                    for entry in it:
                        scanned += 1
                        if scanned > self.SESSION_MAX_SCAN_ENTRIES:
                            truncated_scan = True
                            break
                        name = entry.name
                        if not name.endswith(".json") or name.startswith("."):
                            continue
                        done = getattr(self, "_done_spool_names", None)
                        if done and name in done:
                            stale_done.append((entry.path, name))
                            continue
                        m = self._SESSION_FENCED_RE.match(name)
                        if m:
                            seq = int(m.group(1))
                            if seq <= fence_cap:
                                eligible.append(((seq, 1, name), entry.path, name))
                        else:
                            sm = self._SESSION_SEQ_RE.match(name)
                            seq = int(sm.group(1)) if sm else -1
                            eligible.append(((seq, 0, name), entry.path, name))
            except OSError:
                self._spool_scan_error = True
                return []
            if not truncated_scan:
                seen_done_names = {nm for _, nm in stale_done}
                for p, nm in stale_done:
                    self._remove_spool_file(p, nm)
                self._prune_done_spool_names(seen_done_names)
            done = getattr(self, "_done_spool_names", None)
            if done and len(done) >= 4096:
                self._spool_scan_error = True
                return []
            self._spool_scan_error = False
            if truncated_scan:
                self._inbox_signal = True
            eligible.sort(key=lambda item: item[0])
            if len(eligible) > self.SESSION_MAX_FILES_PER_PASS:
                eligible = eligible[:self.SESSION_MAX_FILES_PER_PASS]
                self._inbox_signal = True
            for _, fpath, name in eligible:
                done = getattr(self, "_done_spool_names", None)
                if done and len(done) >= 4096:
                    self._spool_scan_error = True
                    break
                text = self._safe_read_spool(fpath, name)
                if getattr(self, "_last_spool_transient_error", False):
                    self._spool_scan_error = True
                    break
                if text is not None:
                    chunks.append(text)
                if not self._remove_spool_file(fpath, name):
                    done = getattr(self, "_done_spool_names", None)
                    if done and len(done) >= 4096:
                        self._spool_scan_error = True
                        break
            return chunks
        taking = f"{SESSION_FILE}.taking.{os.getpid()}"
        have_taking = False
        taking_st = None
        try:
            taking_st = os.lstat(taking)
            if stat.S_ISREG(taking_st.st_mode):
                have_taking = True
            else:
                try:
                    os.remove(taking)
                except OSError:
                    self._spool_scan_error = True
                    return []
        except FileNotFoundError:
            have_taking = False
            self._consumed_taking_id = None
        except OSError:
            self._spool_scan_error = True
            return []
        if have_taking and (taking, taking_st.st_dev, taking_st.st_ino, taking_st.st_size,
                            taking_st.st_mtime_ns) == getattr(self, "_consumed_taking_id", None):
            # Already read and run; only its unlink failed. Never replay it.
            try:
                os.remove(taking)
            except FileNotFoundError:
                pass
            except OSError:
                self._spool_scan_error = True
                return []
            self._consumed_taking_id = None
            have_taking = False
        if not have_taking:
            try:
                st = os.lstat(SESSION_FILE)
            except FileNotFoundError:
                self._spool_scan_error = False
                return []
            except OSError:
                self._spool_scan_error = True
                return []
            if not stat.S_ISREG(st.st_mode):
                self._spool_scan_error = False
                log("session cmd non-regular file skipped")
                return []
            try:
                os.replace(SESSION_FILE, taking)
            except FileNotFoundError:
                self._spool_scan_error = False
                return []
            except OSError:
                self._spool_scan_error = True
                return []
            try:
                taking_st = os.lstat(taking)
            except FileNotFoundError:
                self._spool_scan_error = False
                return []
            except OSError:
                self._spool_scan_error = True
                return []
        text = self._safe_read_spool(taking, os.path.basename(SESSION_FILE))
        if getattr(self, "_last_spool_transient_error", False):
            self._spool_scan_error = True
            return []
        out = [text] if text is not None else []
        try:
            os.remove(taking)
        except FileNotFoundError:
            pass
        except OSError:
            # Hold the ack while the stuck .taking blocks delivery; the next poll retries only the unlink.
            self._consumed_taking_id = (taking, taking_st.st_dev, taking_st.st_ino, taking_st.st_size,
                                        taking_st.st_mtime_ns)
            self._spool_scan_error = True
            return out
        self._consumed_taking_id = None
        try:
            st2 = os.lstat(SESSION_FILE)
        except FileNotFoundError:
            self._spool_scan_error = False
            return out
        except OSError:
            self._spool_scan_error = True
            return out
        self._spool_scan_error = False
        if stat.S_ISREG(st2.st_mode):
            self._singlefile_more = True  # a newer command file landed while this one was in flight
            self._inbox_signal = True
        return out

    def _drain_session_commands(self, discard=False, max_seq=None, signal_more=True, return_seqs=False):
        def _ret(had, items, seqs=None):
            if return_seqs:
                return had, items, ([0] * len(items) if seqs is None else seqs)
            return had, items

        if not SESSION_FILE:
            return _ret(False, [])
        self._singlefile_more = False
        if max_seq is not None:
            self._max_seen_fence_seq = max(getattr(self, "_max_seen_fence_seq", 0), max_seq)
        fence_cap = getattr(self, "_max_seen_fence_seq", 0)
        tail = getattr(self, "_singlefile_tail", None)
        if tail:
            # A legacy single file's commands past one pass run before anything newer is read; the ack waits.
            self._singlefile_more = True
            if signal_more:
                self._inbox_signal = True
            if discard:
                self._singlefile_tail = []
                return _ret(True, [])
            self._singlefile_tail = tail[self.SESSION_MAX_CMDS_PER_PASS:]
            return _ret(True, tail[:self.SESSION_MAX_CMDS_PER_PASS])
        try:
            root_st = os.stat(SESSION_FILE)
        except FileNotFoundError:
            root_st = None
        except OSError:
            backlog = getattr(self, "_spool_backlog", None)
            if isinstance(backlog, dict):
                backlog.clear()
            stale_done = getattr(self, "_stale_done_scan", None)
            if isinstance(stale_done, list):
                stale_done.clear()
            self._scan_cursor = 0
            self._spool_sweeping = False
            self._spool_overflow = False
            self._spool_scan_error = True
            return _ret(False, [])
        if root_st is not None and stat.S_ISDIR(root_st.st_mode):
            if SESSION_FILE != getattr(self, "_spool_dir", None):
                self._spool_dir = SESSION_FILE
                self._spool_backlog = {}
                self._spool_sweeping = False
                self._spool_overflow = False
                self._spool_scan_error = False
                self._done_spool_names = set()
                self._remove_defer_logged = set()
                self._stale_done_scan = []
                self._spool_sweep_cap = None
                self._scan_cursor = 0
            backlog = getattr(self, "_spool_backlog", None)
            if backlog is None:
                backlog = {}
                self._spool_backlog = backlog
            stale_done = getattr(self, "_stale_done_scan", None)
            if stale_done is None:
                stale_done = []
                self._stale_done_scan = stale_done
            if getattr(self, "_spool_sweep_cap", None) != fence_cap:
                if getattr(self, "_spool_sweeping", False) or backlog:
                    self._scan_cursor = 0
                    self._spool_sweeping = False
                    backlog.clear()
                    stale_done.clear()
                    self._spool_overflow = False
                self._spool_sweep_cap = fence_cap

            def _scan_spool(skip_first, prefix_digest):
                # Pages resume by offset, so a digest of the skipped names proves the prefix did not
                # shift (a publisher's temp file renamed or removed); a shifted prefix returns digest None.
                found = []
                page_stale = []
                skipped = 0
                inspected = 0
                reached_eof = True
                prefix_hash = hashlib.blake2b(digest_size=16)
                seen_hash = hashlib.blake2b(digest_size=16)
                try:
                    with os.scandir(SESSION_FILE) as it:
                        for entry in it:
                            if skipped < skip_first:
                                skipped += 1
                                key = os.fsencode(entry.name) + b"\0"
                                prefix_hash.update(key)
                                seen_hash.update(key)
                                continue
                            inspected += 1
                            if inspected > self.SESSION_MAX_SCAN_ENTRIES:
                                reached_eof = False
                                break
                            name = entry.name
                            seen_hash.update(os.fsencode(name) + b"\0")
                            if not name.endswith(".json") or name.startswith("."):
                                continue
                            done = getattr(self, "_done_spool_names", None)
                            if done and name in done:
                                page_stale.append((entry.path, name))
                                continue
                            m = self._SESSION_FENCED_RE.match(name)
                            if m:
                                seq = int(m.group(1))
                                if seq <= fence_cap:
                                    found.append(((seq, 1, name), entry.path, name))
                            else:
                                sm = self._SESSION_SEQ_RE.match(name)
                                seq = int(sm.group(1)) if sm else -1
                                found.append(((seq, 0, name), entry.path, name))
                except OSError:
                    return None, True, [], None
                if skip_first and (skipped < skip_first or prefix_hash.digest() != prefix_digest):
                    return [], False, [], None
                return found, reached_eof, page_stale, seen_hash.digest()

            def _record_scanned(entries):
                for item in entries:
                    backlog[item[2]] = item
                if len(backlog) > self.SESSION_MAX_BACKLOG:
                    kept = sorted(backlog.values(), key=lambda x: x[0])[:self.SESSION_MAX_BACKLOG]
                    backlog.clear()
                    for item in kept:
                        backlog[item[2]] = item
                    self._spool_overflow = True

            # Phase 1: sweep without deleting until EOF so batches are globally FIFO across scans.
            if not backlog or getattr(self, "_spool_sweeping", False):
                start_cursor = getattr(self, "_scan_cursor", 0)
                if start_cursor == 0:
                    self._spool_sweep_cap = fence_cap
                    self._spool_overflow = False
                    stale_done.clear()
                found, reached_eof, page_stale, scan_digest = _scan_spool(
                    start_cursor, getattr(self, "_scan_digest", None) if start_cursor else None)
                if found is not None and scan_digest is None:
                    # The scanned prefix changed between pages: resweep from the start, holding the ack.
                    self._scan_cursor = 0
                    self._scan_digest = None
                    stale_done.clear()
                    self._spool_sweeping = True
                    self._inbox_scan_progressed = True
                    if signal_more:
                        self._inbox_signal = True
                    return _ret(False, [])
                if found is None:
                    backlog.clear()
                    stale_done.clear()
                    self._scan_cursor = 0
                    self._spool_sweeping = False
                    self._spool_overflow = False
                    self._spool_scan_error = True
                    return _ret(False, [])
                _record_scanned(found)
                stale_done.extend(page_stale)
                if not reached_eof:
                    self._scan_cursor = start_cursor + self.SESSION_MAX_SCAN_ENTRIES
                    self._scan_digest = scan_digest
                    self._spool_sweeping = True
                    self._inbox_scan_progressed = True
                    if signal_more:
                        self._inbox_signal = True
                    return _ret(False, [])
                # stale_done holds every done marker seen on each page since cursor 0.
                seen_done_names = {nm for _, nm in stale_done}
                for stale_path, stale_name in stale_done:
                    self._remove_spool_file(stale_path, stale_name)
                stale_done.clear()
                self._prune_done_spool_names(seen_done_names)
                done = getattr(self, "_done_spool_names", None)
                if done and len(done) >= 4096:
                    backlog.clear()
                    self._scan_cursor = 0
                    self._spool_sweeping = False
                    self._spool_overflow = False
                    self._spool_scan_error = True
                    return _ret(False, [])
                self._scan_cursor = 0
                self._spool_sweeping = False
                self._spool_scan_error = False

            if not backlog:
                if getattr(self, "_spool_overflow", False):
                    self._spool_overflow = False
                return _ret(False, [])

            def _done_cap_hit():
                # A full done set holds the ack and stops the batch before a 4,097th marker is added.
                done = getattr(self, "_done_spool_names", None)
                if not (done and len(done) >= 4096):
                    return False
                backlog.clear()
                self._scan_cursor = 0
                self._spool_sweeping = False
                self._spool_overflow = False
                self._spool_scan_error = True
                return True

            # Phase 2: drain globally sorted backlog cleanly within per-pass limits.
            batch = sorted(backlog.values(), key=lambda item: item[0])[:self.SESSION_MAX_FILES_PER_PASS]
            if discard:
                for _, fpath, name in batch:
                    if _done_cap_hit():
                        break
                    removed = self._remove_spool_file(fpath, name)
                    backlog.pop(name, None)
                    if not removed and _done_cap_hit():
                        break
                if (backlog or getattr(self, "_spool_overflow", False)) and signal_more:
                    self._inbox_signal = True
                return _ret(True, [])
            cmds = []
            cmd_seqs = []
            had_any = False
            for sort_key, fpath, name in batch:
                if _done_cap_hit():
                    break
                file_seq = sort_key[0] if sort_key[0] > 0 else 0
                text = self._safe_read_spool(fpath, name)
                if getattr(self, "_last_spool_transient_error", False):
                    backlog.clear()
                    self._scan_cursor = 0
                    self._spool_sweeping = False
                    self._spool_overflow = False
                    self._spool_scan_error = True
                    break
                if text is None:
                    had_any = True
                    removed = self._remove_spool_file(fpath, name)
                    backlog.pop(name, None)
                    if not removed and _done_cap_hit():
                        break
                    continue
                file_cmds = self._parse_chunk_unbounded(text)
                if cmds and len(cmds) + len(file_cmds) > self.SESSION_MAX_CMDS_PER_PASS:
                    break
                if not cmds and len(file_cmds) > self.SESSION_MAX_CMDS_PER_PASS:
                    head = file_cmds[:self.SESSION_MAX_CMDS_PER_PASS]
                    tail = file_cmds[self.SESSION_MAX_CMDS_PER_PASS:]
                    try:
                        rem_text = json.dumps({"cmds": tail}, ensure_ascii=False, separators=(",", ":")) + "\n"
                        try:
                            rem_text.encode("utf-8")
                        except UnicodeEncodeError:
                            rem_text = json.dumps({"cmds": tail}, ensure_ascii=True, separators=(",", ":")) + "\n"
                        _atomic_write_text(
                            fpath,
                            rem_text,
                            prefix=".spool-",
                            suffix=".tmp",
                            mode=0o600,
                            fsync=False,
                        )
                    except OSError as e:
                        log(f"session spool rewrite deferred for {name}: {e}")
                        backlog.clear()
                        self._scan_cursor = 0
                        self._spool_sweeping = False
                        self._spool_overflow = False
                        self._spool_scan_error = True
                        break
                    except (RecursionError, ValueError, TypeError) as e:
                        log(f"session spool rewrite failed for {name}: {e}")
                        removed = self._remove_spool_file(fpath, name)
                        backlog.pop(name, None)
                        had_any = True
                        cmds.extend(head)
                        cmd_seqs.extend([file_seq] * len(head))
                        if not removed:
                            _done_cap_hit()
                        break
                    log(f"session cmd pass deferred {len(tail)} of {len(file_cmds)} cmds in {name}")
                    had_any = True
                    cmds.extend(head)
                    cmd_seqs.extend([file_seq] * len(head))
                    break
                had_any = True
                cmds.extend(file_cmds)
                cmd_seqs.extend([file_seq] * len(file_cmds))
                removed = self._remove_spool_file(fpath, name)
                backlog.pop(name, None)
                if not removed and _done_cap_hit():
                    break
            if (backlog or getattr(self, "_spool_overflow", False)) and signal_more:
                self._inbox_signal = True
            return _ret(had_any, cmds, cmd_seqs)
        chunks = self._read_session_chunks(max_seq=max_seq)
        if not chunks:
            return _ret(False, [])
        if discard:
            return _ret(True, [])
        cmds = [item for text in chunks for item in self._parse_chunk_unbounded(text)]
        if len(cmds) > self.SESSION_MAX_CMDS_PER_PASS:
            log(f"session cmd pass deferred {len(cmds) - self.SESSION_MAX_CMDS_PER_PASS} of {len(cmds)} single-file cmds")
            self._singlefile_tail = cmds[self.SESSION_MAX_CMDS_PER_PASS:]
            cmds = cmds[:self.SESSION_MAX_CMDS_PER_PASS]
            self._singlefile_more = True
            if signal_more:
                self._inbox_signal = True
        return _ret(True, cmds)

    def _drain_pending_cmds(self, extra=None, prepend=False):
        pending = getattr(self, "_pending_nav_cmds", None)
        if pending is None:
            pending = []
            self._pending_nav_cmds = pending
        if extra:
            if prepend:
                pending[:0] = extra
            else:
                pending.extend(extra)
        try:
            while pending:
                item = pending.pop(0)
                self._running_cmd_depth = getattr(self, "_running_cmd_depth", 0) + 1
                try:
                    self._run_session_cmd(item)
                except Exception as e:
                    log(f"session cmd failed: {type(e).__name__}: {e}")
                finally:
                    self._running_cmd_depth = max(0, getattr(self, "_running_cmd_depth", 1) - 1)
        except BaseException:
            pending.clear()
            raise
        if (not pending
                and not getattr(self, "_running_cmd_depth", 0)
                and not getattr(self, "_spool_sweeping", False)
                and not getattr(self, "_spool_backlog", None)
                and not getattr(self, "_spool_overflow", False)
                and not getattr(self, "_singlefile_more", False)
                and not getattr(self, "_spool_scan_error", False)):
            self._ack_seq = max(getattr(self, "_ack_seq", 0), getattr(self, "_max_seen_fence_seq", 0))

    def _consume_session_file(self, discard=False, max_seq=None, signal_more=True):
        had_work, cmds = self._drain_session_commands(discard=discard, max_seq=max_seq, signal_more=signal_more)
        if not had_work:
            return False
        self._reported_tabs = None
        if discard:
            return True
        self._drain_pending_cmds(extra=cmds)
        return True

    def _has_pending_inbox_work(self):
        return (
            bool(getattr(self, "_inbox_signal", False))
            or bool(getattr(self, "_spool_sweeping", False))
            or bool(getattr(self, "_spool_backlog", None))
            or bool(getattr(self, "_spool_overflow", False))
            or bool(getattr(self, "_singlefile_more", False))
            or bool(getattr(self, "_pending_nav_cmds", None))
        )

    def _consume_session_until_idle(self, discard=False, max_seq=None, max_passes=64, deadline=None):
        any_work = False
        hit_deadline = False
        self._inbox_scan_progressed = False
        for pass_idx in range(max_passes):
            if deadline is not None and pass_idx > 0 and time.monotonic() >= deadline:
                hit_deadline = True
                break
            worked = self._consume_session_file(discard=discard, max_seq=max_seq, signal_more=False)
            if worked:
                any_work = True
            sweeping = getattr(self, "_spool_sweeping", False)
            backlog = getattr(self, "_spool_backlog", None)
            overflow = getattr(self, "_spool_overflow", False)
            more = getattr(self, "_singlefile_more", False)
            if not (sweeping or backlog or overflow or more):
                break
            if not worked and not sweeping and not overflow and not more:
                break
        if (
            not hit_deadline
            and not discard
            and getattr(self, "_pending_nav_cmds", None)
            and not getattr(self, "_running_cmd_depth", 0)
        ):
            before_pending = len(self._pending_nav_cmds)
            self._drain_pending_cmds()
            if len(self._pending_nav_cmds) < before_pending:
                any_work = True
        self._inbox_last_worked = bool(any_work or getattr(self, "_inbox_scan_progressed", False))
        still_pending = (
            getattr(self, "_spool_sweeping", False)
            or bool(getattr(self, "_spool_backlog", None))
            or getattr(self, "_spool_overflow", False)
            or getattr(self, "_singlefile_more", False)
        )
        if still_pending or (hit_deadline and any_work):
            self._inbox_signal = True
        elif (not hit_deadline
              and not getattr(self, "_spool_scan_error", False)
              and not getattr(self, "_pending_nav_cmds", None)
              and not getattr(self, "_running_cmd_depth", 0)):
            self._ack_seq = max(getattr(self, "_ack_seq", 0), getattr(self, "_max_seen_fence_seq", 0))
        return any_work

    def _drain_modal_inbox(self, allow_nav=False, max_seq=None):
        had_work, cmds, cmd_seqs = False, [], []
        for _ in range(64):
            res = self._drain_session_commands(discard=False, max_seq=max_seq, signal_more=False, return_seqs=True)
            if len(res) == 3:
                had_work, cmds, cmd_seqs = res
            else:
                had_work, cmds = res
                cmd_seqs = [0] * len(cmds)
            if had_work or not (getattr(self, "_spool_sweeping", False) or getattr(self, "_spool_overflow", False)
                                or getattr(self, "_singlefile_more", False)):
                break
        still_pending = (
            getattr(self, "_spool_sweeping", False)
            or bool(getattr(self, "_spool_backlog", None))
            or getattr(self, "_spool_overflow", False)
            or getattr(self, "_singlefile_more", False)
        )
        if still_pending:
            self._inbox_signal = True
        seen_seq = getattr(self, "_max_seen_fence_seq", 0)
        rej = getattr(self, "_rejected_seqs", None)
        if rej is None:
            rej = {}
            self._rejected_seqs = rej
        can_ack = (
            not still_pending
            and not getattr(self, "_spool_scan_error", False)
            and not getattr(self, "_pending_nav_cmds", None)
            and not getattr(self, "_running_cmd_depth", 0)
        )
        if not had_work:
            if can_ack:
                self._ack_seq = max(getattr(self, "_ack_seq", 0), seen_seq)
            return []
        rem_pairs = []
        for c, cseq in zip(cmds, cmd_seqs):
            if isinstance(c, dict) and c.get("cmd") == "tutorial_event":
                ev = c.get("event")
                if isinstance(ev, str) and self.tutorial:
                    self.tutorial.mark(ev)
            else:
                rem_pairs.append((c, cseq if cseq > 0 else seen_seq))
        if not rem_pairs:
            if can_ack:
                self._ack_seq = max(getattr(self, "_ack_seq", 0), seen_seq)
            return []
        self._reported_tabs = None
        if not allow_nav:
            self._set_modal_msg("Close this dialog first", 3)
            rej_seq_by_kind = {}
            for c, cseq in rem_pairs:
                key = c.get("cmd") if isinstance(c, dict) and c.get("cmd") in ("close_others", "reorder_tab") else "other"
                rej_seq_by_kind[key] = max(rej_seq_by_kind.get(key, 0), cseq)
            log("session cmd rejected during modal: " + ",".join(sorted(rej_seq_by_kind)))
            if can_ack:
                self._ack_seq = max(getattr(self, "_ack_seq", 0), seen_seq)
                if REPORT_TABS:
                    self.report_tabs(note=False, rejected=True, rejected_cmds=sorted(rej_seq_by_kind), rejected_seqs=rej_seq_by_kind)
            elif REPORT_TABS:
                for key, cseq in rej_seq_by_kind.items():
                    rej[key] = max(rej.get(key, 0), cseq)
            return []
        first_nav = next((i for i, (c, _) in enumerate(rem_pairs) if self._is_picker_nav_cmd(c)), None)
        if first_nav is None:
            self._set_modal_msg("Close this dialog first", 3)
            rej_seq_by_kind = {}
            for c, cseq in rem_pairs:
                key = c.get("cmd") if isinstance(c, dict) and c.get("cmd") in ("close_others", "reorder_tab") else "other"
                rej_seq_by_kind[key] = max(rej_seq_by_kind.get(key, 0), cseq)
            log("session cmd rejected during modal: " + ",".join(sorted(rej_seq_by_kind)))
            if can_ack:
                self._ack_seq = max(getattr(self, "_ack_seq", 0), seen_seq)
                if REPORT_TABS:
                    self.report_tabs(note=False, rejected=True, rejected_cmds=sorted(rej_seq_by_kind), rejected_seqs=rej_seq_by_kind)
            elif REPORT_TABS:
                for key, cseq in rej_seq_by_kind.items():
                    rej[key] = max(rej.get(key, 0), cseq)
            return []
        if first_nav > 0:
            self._set_modal_msg("Close this dialog first", 3)
            dropped_pairs = rem_pairs[:first_nav]
            kept_pairs = rem_pairs[first_nav:]
            kept_identities = {
                (c.get("cmd"), kseq)
                for c, kseq in kept_pairs
                if isinstance(c, dict) and isinstance(c.get("cmd"), str)
            }
            logged_rej = set()
            for c, dseq in dropped_pairs:
                cname = c.get("cmd") if isinstance(c, dict) and isinstance(c.get("cmd"), str) else None
                key = cname if cname in ("close_others", "reorder_tab") else "other"
                if (cname, dseq) not in kept_identities:
                    logged_rej.add(key)
                    if REPORT_TABS and cname in ("close_others", "reorder_tab"):
                        rej[cname] = max(rej.get(cname, 0), dseq)
            if logged_rej:
                log("session cmd rejected during modal: " + ",".join(sorted(logged_rej)))
        return [c for c, _ in rem_pairs[first_nav:]]

    def check_inbox(self, deadline=None):
        """Requests from the launcher ("open this note") and host-window session commands."""
        self._inbox_signal = False
        self._inbox_last_worked = False
        self._consume_session_until_idle(deadline=deadline)
        if not (getattr(self, "tutorial_mode", False) or TUTORIAL_MODE):
            try:
                with open(REQUEST_FILE) as f:
                    req = json.load(f)
                os.remove(REQUEST_FILE)
                path = requested_note(req)
                if path:
                    self.goto(path, 0)
            except (OSError, ValueError, TypeError):
                pass
        if IGNORE_UPDATE_MESSAGE:
            return bool(getattr(self, "_inbox_signal", False))
        try:
            with open(MESSAGE_FILE, encoding="utf-8", errors="replace") as f:
                msg = f.read().strip()
            os.remove(MESSAGE_FILE)
            if msg:
                self.say(msg, 15)
        except OSError:
            pass
        return bool(getattr(self, "_inbox_signal", False))

    def autosave(self):
        b, now = self.buf, time.time()
        if not b or not b.dirty:
            return
        if b.save_failed and now - b.last_save_try < 10:
            return  # retry a failing save every 10 s, not every keystroke
        if now - b.changed_at >= AUTOSAVE_AFTER or now - (b.dirty_since or now) >= AUTOSAVE_MAX:
            self.safe_save()

    def open_draft(self):
        """Open an in-memory untitled note (written to disk only once edited)."""
        n = 1
        while True:
            name = "Untitled" if n == 1 else f"Untitled {n}"
            path = note_path(name)
            if not os.path.exists(path):
                break
            n += 1
        self.buf = Buffer(path)
        self.buf.lines = ["# Untitled", "", ""]
        self.buf.cy, self.buf.cx = 2, 0
        self.top = self.top_seg = 0
        self.free_view = False
        self.search = ""
        self.recovery_path = getattr(self.buf, "recovery_path", None)
        self.say("Start typing · ^O opens notes · ^T inserts a template · ^G shows shortcuts", 8)

    def open_picker(self, pane=None, defer_nav=False):
        """The note list (inside a pane when given): open a note or make a new one."""
        notes = self.list_notes()

        def build(query):
            words = query.lower().split()
            items = []
            for mtime, rel, path in notes:
                if all(w in rel.lower() for w in words):
                    when = datetime.datetime.fromtimestamp(mtime).strftime("%d %b %H:%M")
                    items.append((f"{rel}  ·  {when}", ("open", path)))
            name = query.strip().strip("/")
            if name:
                folder, _, base = name.rpartition("/")
                label = f"+ New note “{base}” in folder {folder}/" if folder else f"+ New note “{name}”"
                items.append((label, ("new", name)))
            return items

        choice = self.pick(f"Notes in {notes_location()}", build,
                           "No notes yet. Type a name and press Enter.",
                           guide="New note or folder: type Folder/Name to make it, e.g. Contract/Offer "
                                 "makes the Contract folder (Contract/Offer/Postal rule nests deeper).",
                           pane=pane, enter="open", allow_nav=(pane is None))
        if choice is None:
            return False
        if isinstance(choice, tuple) and choice[0] == "_session_nav":
            nav_cmds = list(choice[1])
            if nav_cmds:
                pending = getattr(self, "_pending_nav_cmds", None)
                if pending is None:
                    self._pending_nav_cmds = list(nav_cmds)
                else:
                    pending.extend(nav_cmds)
            if defer_nav:
                self._has_deferred_nav = True
                return False
            self._drain_pending_cmds()
            return self.buf is not None
        action, arg = choice
        if action == "new":
            try:
                arg = note_path(arg)
            except ValueError as e:
                self.say(str(e), 6)
                return False
        return self.open(arg)

    # Layout helpers
    def segs(self, i):
        return wrap_layout(self.buf.lines[i], self.wrapw)[0]

    def hang_of(self, i):
        """How far in the continuation rows of line i are drawn (the first row is never shifted)."""
        return wrap_layout(self.buf.lines[i], self.wrapw)[1]

    def seg_of(self, i, cx):
        starts = self.segs(i)
        return bisect.bisect_right(starts, cx) - 1, starts

    def scroll(self):
        b = self.buf
        self.top = min(self.top, len(b.lines) - 1)
        self.top_seg = min(self.top_seg, len(self.segs(self.top)) - 1)
        ck, _ = self.seg_of(b.cy, b.cx)
        if (b.cy, ck) < (self.top, self.top_seg):
            self.top, self.top_seg = b.cy, ck
            return
        if b.cy - self.top <= self.rows:
            if b.cy == self.top:
                count = ck - self.top_seg + 1
            else:
                count = len(self.segs(self.top)) - self.top_seg + ck + 1
                count += sum(len(self.segs(j)) for j in range(self.top + 1, b.cy))
            if count <= self.rows:
                return
        i, s = b.cy, ck
        for _ in range(self.rows - 1):
            if s > 0:
                s -= 1
            elif i > 0:
                i -= 1
                s = len(self.segs(i)) - 1
            else:
                break
        self.top, self.top_seg = i, s

    def highlight(self, line):
        if line in self._hl:
            return self._hl[line]
        A, n = self.A, len(line)
        m = HEADING_RE.match(line)
        if m:
            attrs = [A["h1"] if len(m.group(1)) == 1 else A["h"]] * n
        else:
            quote = line.lstrip().startswith(">")
            attrs = [A["quote"] if quote else A["text"]] * n
            for mm in PARTY_RE.finditer(line):
                attrs[mm.start():mm.end()] = [A["party_" + mm.group(1)]] * (mm.end() - mm.start())
            for rx, key in ((STATUTE_RE, "statute"), (CITE_RE, "cite"), (CASE_RE, "case")):
                for mm in rx.finditer(line):
                    attrs[mm.start():mm.end()] = [A[key]] * (mm.end() - mm.start())
            plain = (A["text"], A["quote"])
            for rx, extra, look in ((BOLD_RE, curses.A_BOLD, A["bold"]), (ITALIC_RE, self.italic, A["italic"])):
                for mm in rx.finditer(line):  # **bold** and *italic* in their own colours; case names
                    for k in range(mm.start(), mm.end()):  # and citations inside keep theirs
                        attrs[k] = look if attrs[k] in plain else attrs[k] | extra
            bm = BULLET_RE.match(line)
            if bm and not quote:
                attrs[bm.start(2):bm.end(2)] = [A["bullet"]] * len(bm.group(2))
        if "[[" in line:  # links to other notes; dimmed when there's no such note (yet)
            index = self.link_targets()
            for mm in LINK_RE.finditer(line):
                look = A["link"] if len(link_matches(mm.group(1), index)) == 1 else A["dim"]
                attrs[mm.start():mm.end()] = [look] * (mm.end() - mm.start())
        for mm in MARK_RE.finditer(line):     # ==highlighted text==
            attrs[mm.start():mm.end()] = [A["mark"]] * (mm.end() - mm.start())
        for cm in COMMENT_RE.finditer(line):  # // comments, like a highlighter pen
            attrs[cm.start():] = [A["comment"]] * (len(line) - cm.start())
        if len(self._hl) > 5000:
            self._hl.clear()
        self._hl[line] = attrs
        return attrs

    # Drawing
    def report_note(self, note):
        """Tell a host window (LAWNOTES_REPORT_NOTE) which note the active pane shows, as OSC 7 with a file URL,
        empty when none is shown (the note list, help). Sent between frames, only when it changes, so it never
        lands inside curses output."""
        path = os.path.abspath(self.buf.path) if note and self.buf else ""
        if path and os.path.realpath(path) == os.path.realpath(ABBREV_FILE):
            path = ""  # Option+A's list of abbreviations is a pane, not a note
        if path == getattr(self, "_reported_note", None):
            return
        self._reported_note = path
        from urllib.parse import quote
        sys.stdout.write("\x1b]7;" + ("file://" + quote(path, safe="/") if path else "") + "\x07")
        sys.stdout.flush()

    def tab_oscola_count(self, b):
        cached = getattr(b, "_oscola_badge", None)
        if cached and cached[0] == b.version:
            return cached[1]
        count = len(oscola_issues(b.lines))
        b._oscola_badge = (b.version, count)
        return count

    def _tab_representative(self, tab):
        """Return (rep_buf, rep_pane, path, leaves) for a workspace tab, resolving away .abbreviations.txt."""
        p = tab.pane
        b = self.buf if p is self.pane else p.buf
        leaves = tab.layout.leaves()
        if b is None:
            return None, None, None, leaves
        abbrev_real = os.path.realpath(ABBREV_FILE)
        path = os.path.abspath(b.path)
        if os.path.realpath(path) != abbrev_real:
            tab.last_note_path = path
            return b, p, path, leaves
        for leaf in leaves:
            lb = self.buf if leaf is self.pane else leaf.buf
            if lb is not None and os.path.realpath(lb.path) != abbrev_real:
                return lb, leaf, os.path.abspath(lb.path), leaves
        if getattr(tab, "last_note_path", None):
            return None, None, tab.last_note_path, leaves
        return None, None, None, leaves

    def report_tabs(self, note=True, rejected=False, rejected_cmds=None, rejected_seqs=None):
        """Tell a host window (LAWNOTES_REPORT_TABS) the open workspace tabs as OSC 7770;<json>."""
        ack = int(getattr(self, "_ack_seq", 0))
        rej = getattr(self, "_rejected_seqs", None)
        rej_kinds = set(rejected_cmds or ())
        rej_seq_map = {k: int(v) for k, v in (rejected_seqs or {}).items() if v is not None}
        if rej:
            ready = [(k, seq) for k, seq in rej.items() if seq <= ack]
            if ready:
                rejected = True
                for k, seq in ready:
                    rej_kinds.add(k)
                    rej_seq_map[k] = max(rej_seq_map.get(k, 0), seq)
                    rej.pop(k, None)
        rej_list = sorted(rej_kinds) if rejected and rej_kinds else []
        rej_seq_out = {k: rej_seq_map[k] for k in sorted(rej_seq_map)} if rejected and rej_seq_map else {}
        items = []
        active_id = ""
        for idx, t in enumerate(self.tabs):
            rep_buf, _, path, leaves = self._tab_representative(t)
            if path is None:
                continue
            dirty = False
            exam_left = ""
            for leaf in leaves:
                lb = self.buf if leaf is self.pane else leaf.buf
                if lb and lb.dirty:
                    dirty = True
                if leaf.exam and not exam_left:
                    exam_left = format_exam_left(leaf.exam["end"] - time.time())
            title = os.path.splitext(os.path.basename(path))[0]
            if rep_buf is not None:
                lines = [ln.strip() for ln in rep_buf.lines if ln.strip()][:3]
                preview = "\n".join(lines)[:220]
                oscola_count = self.tab_oscola_count(rep_buf)
            else:
                preview = ""
                oscola_count = 0
            if idx == self.tab_index:
                active_id = t.id
            items.append({
                "id": t.id,
                "path": path,
                "title": title,
                "dirty": dirty,
                "pinned": bool(t.pinned),
                "pane_count": len(leaves),
                "exam_left": exam_left,
                "oscola_count": oscola_count,
                "preview": preview,
            })
        def _encode_tabs(tab_items):
            obj = {"ack": int(getattr(self, "_ack_seq", 0)), "active": active_id, "tabs": tab_items}
            if rejected:
                obj["rejected"] = True
                if rej_list:
                    obj["rejected_cmds"] = rej_list
                if rej_seq_out:
                    obj["rejected_seqs"] = rej_seq_out
            return json.dumps(obj, separators=(",", ":"), sort_keys=True)

        max_bytes = 56 * 1024
        raw_payload = _encode_tabs(items)
        payload = raw_payload
        if len(payload.encode("utf-8")) > max_bytes:
            for item in items:
                item["preview"] = item["preview"][:60]
            payload = _encode_tabs(items)
        if len(payload.encode("utf-8")) > max_bytes:
            for item in items:
                item["preview"] = ""
            payload = _encode_tabs(items)
        if len(payload.encode("utf-8")) <= max_bytes:
            if not rejected and payload == self._reported_tabs:
                return
            self._reported_tabs = None if rejected else payload
            sys.stdout.write("\x1b]7770;" + payload + "\x07")
            sys.stdout.flush()
            return
        if not rejected and raw_payload == self._reported_tabs:
            return
        next_gen = getattr(self, "_tabs_report_gen", 0) + 1

        def _encode_chunk(chunk_items, part_idx, total_cnt):
            obj = {
                "ack": int(getattr(self, "_ack_seq", 0)),
                "active": active_id,
                "gen": next_gen,
                "part": part_idx,
                "total": total_cnt,
                "tabs": chunk_items,
            }
            if rejected:
                obj["rejected"] = True
                if rej_list:
                    obj["rejected_cmds"] = rej_list
                if rej_seq_out:
                    obj["rejected_seqs"] = rej_seq_out
            return json.dumps(obj, separators=(",", ":"), sort_keys=True)

        def _pack_chunks(tab_items):
            packed = []
            cur = []
            cap_bound = max(len(tab_items), self.MAX_OSC_PARTS)
            for item in tab_items:
                candidate = cur + [item]
                if cur and len(_encode_chunk(candidate, cap_bound, cap_bound).encode("utf-8")) > max_bytes:
                    packed.append(cur)
                    cur = [item]
                else:
                    cur = candidate
            if cur:
                packed.append(cur)
            return packed

        chunks = _pack_chunks(items)
        if len(chunks) > self.MAX_OSC_PARTS:
            ranked = sorted(
                range(len(items)),
                key=lambda i: (0 if items[i]["id"] == active_id else (1 if items[i]["pinned"] else 2), i),
            )
            lo, hi = 0, len(ranked)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                keep_set = set(ranked[:mid])
                cand_items = [items[i] for i in range(len(items)) if i in keep_set]
                if len(_pack_chunks(cand_items)) <= self.MAX_OSC_PARTS:
                    lo = mid
                else:
                    hi = mid - 1
            keep_set = set(ranked[:lo])
            kept_items = [items[i] for i in range(len(items)) if i in keep_set]
            log(f"report_tabs truncated from {len(items)} to {len(kept_items)} tabs ({self.MAX_OSC_PARTS} OSC part cap)")
            chunks = _pack_chunks(kept_items)
            payload = _encode_tabs(kept_items)
            if not rejected and payload == self._reported_tabs:
                return
        self._tabs_report_gen = next_gen
        total = len(chunks)
        for part_idx, chunk in enumerate(chunks):
            frame = _encode_chunk(chunk, part_idx, total)
            sys.stdout.write("\x1b]7770;" + frame + "\x07")
        sys.stdout.flush()
        self._reported_tabs = None if rejected else raw_payload

    def refresh(self, note=True):
        """Send the screen as one synchronised update, so the terminal never shows a half-drawn
        frame (lists and menus scrolled with the wheel flickered without it). Ignored where unsupported."""
        if REPORT_TABS:
            self.report_tabs(note)
        if REPORT_NOTE:
            self.report_note(note)
        sys.stdout.write("\x1b[?2026h")
        sys.stdout.flush()
        self.scr.refresh()
        sys.stdout.write("\x1b[?2026l")
        sys.stdout.flush()

    def put(self, y, x, text, attr=0):
        try:
            self.scr.addstr(y, x, text, attr)
        except (curses.error, ValueError):
            pass

    # Panes: each has its own note, view, cursor and selection. The App's view attributes
    # always hold the active pane's state; other panes are swapped in briefly (viewing()).
    VIEW_ATTRS = ("buf", "top", "top_seg", "want_x", "anchor", "free_view", "row_map",
                  "rows", "left", "wrapw", "hold_selection")

    def store_view(self):
        for a in self.VIEW_ATTRS:
            setattr(self.pane, a, getattr(self, a))
        if self.buf:
            self.pane.cy, self.pane.cx = self.buf.cy, self.buf.cx

    def load_view(self, pane):
        for a in self.VIEW_ATTRS:
            setattr(self, a, getattr(pane, a))
        self.pane = pane
        if self.buf:  # panes showing the same note share its text but keep their own cursor
            self.buf.cy = min(pane.cy, len(self.buf.lines) - 1)
            self.buf.cx = min(pane.cx, len(self.buf.lines[self.buf.cy]))

    @contextlib.contextmanager
    def viewing(self, pane):
        if pane is self.pane:
            yield
            return
        active_tab = self.tab_index
        active = self.pane
        self.store_view()
        self.tab_index = next((i for i, t in enumerate(self.tabs) if pane in t.layout.leaves()), active_tab)
        self.load_view(pane)
        try:
            yield
        finally:
            self.store_view()
            self.tab_index = active_tab
            self.load_view(active)

    def _make_tab(self, pane=None, pinned=False):
        self._tab_seq += 1
        return Tab(f"tab-{self._tab_seq}", pane=pane, pinned=pinned)

    def _resolve_tab(self, ref):
        if ref is None or isinstance(ref, bool):
            return None
        if isinstance(ref, int):
            return ref if 0 <= ref < len(self.tabs) else None
        if isinstance(ref, str):
            for i, t in enumerate(self.tabs):
                if t.id == ref:
                    return i
            target_real = os.path.realpath(ref)
            target_abs = os.path.abspath(ref)
            for i, t in enumerate(self.tabs):
                b = self.buf if t.pane is self.pane else t.pane.buf
                if b and (os.path.abspath(b.path) == target_abs or os.path.realpath(b.path) == target_real):
                    return i
        return None

    MAX_TABS = 12

    def _tab_dirty(self, tab):
        for p in tab.layout.leaves():
            b = self.buf if p is self.pane else p.buf
            if b and b.dirty:
                return True
        return False

    def _trim_tabs(self):
        active_tab = self.tabs[self.tab_index]
        closed = []
        while len(self.tabs) > self.MAX_TABS:
            candidates = [t for t in self.tabs if t is not active_tab and not t.pinned and not self._tab_dirty(t)]
            if not candidates:
                break
            victim = min(candidates, key=lambda t: t.last_used)
            vb = victim.pane.buf
            if vb is not None:
                closed.append(os.path.splitext(os.path.basename(vb.path))[0])
                with self.viewing(victim.pane):
                    self.remember_position()
            self.tabs.remove(victim)
            self.tab_index = self.tabs.index(active_tab)
        if closed and time.time() >= self.msg_until:
            shown = ", ".join(closed[:2]) + (f" (+{len(closed) - 2} more)" if len(closed) > 2 else "")
            self.say(f"Tab limit ({self.MAX_TABS}) reached — closed {shown}", 5)

    def switch_tab(self, ref):
        idx = self._resolve_tab(ref)
        if idx is None or idx == self.tab_index:
            return False
        if self.buf is not None and self.tabs[idx].pane.buf is not self.buf:
            self.save_if_dirty()
        self.store_view()
        self.tab_index = idx
        self.tabs[idx].last_used = time.monotonic()
        self.load_view(self.tabs[idx].pane)
        return True

    def next_tab(self, step=1):
        if len(self.tabs) > 1:
            return self.switch_tab((self.tab_index + step) % len(self.tabs))
        return False

    def new_tab(self, path=None, pinned=False, index=None):
        if path and len(self.tabs) == 1 and self.buf is None and self.tabs[0].pane.buf is None:
            self.goto(path, None, create=True)
            if self.buf is not None:
                self.tabs[0].pinned = bool(pinned)
                return True
            return False
        same_buf = bool(path and self.buf and os.path.realpath(self.buf.path) == os.path.realpath(path))
        if self.buf is not None and not same_buf:
            self.save_if_dirty()
        self.store_view()
        prev_tab = self.tabs[self.tab_index]
        tab = self._make_tab(pinned=pinned)
        pin_end = sum(1 for t in self.tabs if t.pinned)
        if pinned:
            dest = pin_end if index is None else max(0, min(int(index), pin_end))
        else:
            dest = len(self.tabs) if index is None else max(pin_end, min(int(index), len(self.tabs)))
        self.tabs.insert(dest, tab)
        self.tab_index = dest
        self.load_view(tab.pane)
        if path:
            opened = False
            try:
                self.goto(path, None, create=True)
                opened = self.buf is not None
            except OSError as e:
                self.say(f"Could not open note: {e.strerror or e}", 6)
            if opened:
                self._trim_tabs()
                return True
        elif self.open_picker(defer_nav=True):
            self._trim_tabs()
            return True
        self.tabs.remove(tab)
        self.tab_index = self.tabs.index(prev_tab)
        self.load_view(self.tabs[self.tab_index].pane)
        if getattr(self, "_has_deferred_nav", False):
            self._has_deferred_nav = False
            self._drain_pending_cmds()
            return self.buf is not None
        return False

    def close_tab(self, ref=None, fallback_path=None, fallback_pinned=False):
        idx = self.tab_index if ref is None else self._resolve_tab(ref)
        if idx is None:
            return False
        target = self.tabs[idx]
        if len(self.tabs) == 1:
            if not fallback_path or not os.path.isfile(fallback_path):
                self.say("This is the last open tab" if REPORT_TABS else "This is the only tab", 3)
                return False
            for p in target.layout.leaves():
                b = self.buf if p is self.pane else p.buf
                if b and b.dirty and not self.save_pane_buffer(p):
                    return False
            if not self.new_tab(fallback_path, pinned=bool(fallback_pinned)) or len(self.tabs) < 2:
                return False
            new_tab = self.tabs[self.tab_index]
            if target in self.tabs:
                self.tabs.remove(target)
            self.tab_index = self.tabs.index(new_tab)
            self.store_view()
            return True
        other_bufs = {id(self.buf if p is self.pane else p.buf)
                      for j, t in enumerate(self.tabs) if j != idx for p in t.layout.leaves()}
        for p in target.layout.leaves():
            b = self.buf if p is self.pane else p.buf
            if b and b.dirty and id(b) not in other_bufs:
                if not self.save_pane_buffer(p):
                    return False
        active_tab = self.tabs[self.tab_index]
        closing_active = (idx == self.tab_index)
        self.tabs.pop(idx)
        if closing_active:
            self.tab_index = min(idx, len(self.tabs) - 1)
            self.load_view(self.tabs[self.tab_index].pane)
        else:
            self.tab_index = self.tabs.index(active_tab)
        return True

    def pin_tab(self, ref=None, pinned=None):
        idx = self.tab_index if ref is None else self._resolve_tab(ref)
        if idx is None:
            return False
        active_tab = self.tabs[self.tab_index]
        target = self.tabs[idx]
        target.pinned = (not target.pinned) if pinned is None else bool(pinned)
        self.tabs = [t for t in self.tabs if t.pinned] + [t for t in self.tabs if not t.pinned]
        self.tab_index = self.tabs.index(active_tab)
        return True

    def reorder_tab(self, src_ref, dest_index):
        src_idx = self._resolve_tab(src_ref)
        if src_idx is None:
            return False
        active_tab = self.tabs[self.tab_index]
        target = self.tabs[src_idx]
        pin_count = sum(1 for t in self.tabs if t.pinned)
        low, high = (0, max(0, pin_count - 1)) if target.pinned else (pin_count, len(self.tabs) - 1)
        dest = max(low, min(int(dest_index), high))
        self.tabs.pop(src_idx)
        self.tabs.insert(dest, target)
        self.tab_index = self.tabs.index(active_tab)
        return True

    def close_other_tabs(self, keep_ref=None):
        keep_idx = self.tab_index if keep_ref is None else self._resolve_tab(keep_ref)
        if keep_idx is None:
            return False
        keep_tab = self.tabs[keep_idx]
        victims = [t.id for t in self.tabs if t is not keep_tab and not t.pinned]
        for tid in victims:
            if not self.close_tab(tid):
                return False
        return True

    def duplicate_tab(self, ref=None):
        idx = self.tab_index if ref is None else self._resolve_tab(ref)
        if idx is None:
            return False
        src = self.tabs[idx]
        rep_buf, rep_pane, path, _ = self._tab_representative(src)
        if not path:
            return False
        cy = cx = None
        if rep_pane is not None and rep_buf is not None:
            cy = rep_buf.cy if rep_pane is self.pane else rep_pane.cy
            cx = rep_buf.cx if rep_pane is self.pane else rep_pane.cx
        if not self.new_tab(path):
            return False
        if self.buf and cy is not None and cx is not None:
            self.buf.cy = min(cy, len(self.buf.lines) - 1)
            self.buf.cx = min(cx, len(self.buf.lines[self.buf.cy]))
        return True

    def activate(self, pane):
        if pane is not self.pane:
            self.store_view()
            self.load_view(pane)

    def panes(self):
        return self.layout.leaves()

    def buffers(self):
        """(pane, buffer) for each note open across tabs, once per note."""
        seen, out = set(), []
        for tab in self.tabs:
            for p in tab.layout.leaves():
                b = self.buf if p is self.pane else p.buf
                if b and id(b) not in seen:
                    seen.add(id(b))
                    out.append((p, b))
        return out

    def split(self, kind, path=None):
        """Option+D (side by side) or Option+Shift+D (stacked): the new pane opens the note list,
        or the note at path. False if there's no room."""
        rect = self.pane.rect
        if (kind == "v" and rect[3] < 50) or (kind == "h" and rect[2] < 8):
            if not path:
                self.say("Not enough room to split this pane", 5)
            return False
        self.store_view()
        new = Pane()
        for a in self.VIEW_ATTRS:  # starts on the same note, same place
            setattr(new, a, getattr(self.pane, a))
        new.cy, new.cx, new.anchor = self.pane.cy, self.pane.cx, None
        self.layout.replace(self.pane, Layout(kind, Layout.leaf(self.pane), Layout.leaf(new)))
        self.load_view(new)
        self.draw()  # lays out the panes, so the new one has its place
        if path:
            self.open(path)
        elif not self.open_picker(pane=self.pane):
            self.say("Both panes show this note; Option+W closes a pane", 5)
        return True

    def close_pane(self):
        if len(self.panes()) == 1:
            self.say("This is the only pane; ^Q quits", 4)
            return
        b = self.buf
        if b.dirty and sum(1 for tab in self.tabs for p in tab.layout.leaves()
                           if (self.buf if p is self.pane else p.buf) is b) == 1:
            if not self.safe_save():
                return
        sibling = self.layout.remove(self.pane)
        self.pane = sibling.leaves()[0]  # the closed pane's state is simply dropped
        for a in self.VIEW_ATTRS:
            setattr(self, a, getattr(self.pane, a))
        self.load_view(self.pane)

    def next_pane(self):
        panes = self.panes()
        if len(panes) > 1:
            self.activate(panes[(panes.index(self.pane) + 1) % len(panes)])

    def pane_at(self, y, x):
        for pane in self.panes():
            py, px, ph, pw = pane.rect
            if py <= y < py + ph and px <= x < px + pw:
                return pane
        return None

    def draw(self, refresh=True):
        scr = self.scr
        if self._links[1] is not None:
            self.link_targets()  # a note made or deleted elsewhere re-colours the links to it
        scr.erase()
        H, W = scr.getmaxyx()
        if H < 5 or W < 30:
            self.put(0, 0, "Window too small"[:W - 1])
            self.refresh()
            return
        self.top_offset = 0
        self.tab_row = None
        self._tab_clicks = []
        if not REPORT_TABS and len(self.tabs) > 1 and H >= 6:
            self.tab_row = self.top_offset
            self.top_offset += 1
            tx = 0
            self.put(self.tab_row, 0, " " * (W - 1), self.A["bar_off"])
            for idx, t in enumerate(self.tabs):
                tb = self.buf if t.pane is self.pane else t.pane.buf
                tname = os.path.splitext(os.path.basename(tb.path))[0] if tb else "New tab"
                prefix = "📌 " if t.pinned else ""
                dot = "● " if tb and tb.dirty else ""
                label = f" {prefix}{dot}{tname} "
                if tx + len(label) >= W - 1:
                    break
                look = self.A["bar"] if idx == self.tab_index else self.A["bar_off"]
                self.put(self.tab_row, tx, label, look)
                self._tab_clicks.append((tx, tx + len(label), idx))
                tx += len(label) + 1
        self.tutorial_row = None
        if self.tutorial and not self.tutorial.dismissed and H >= 6:
            self.tutorial_row = self.top_offset
            self.top_offset += 1
            hide_btn = " [Hide] "
            banner = self.tutorial.banner()
            max_left = max(1, W - 1 - len(hide_btn))
            text = banner[:max_left].ljust(max_left)
            self.put(self.tutorial_row, 0, text, self.A["bar"])
            if W - 1 > len(hide_btn):
                self.put(self.tutorial_row, max_left, hide_btn, self.A["key"])
        self.borders = self.layout.place(self.top_offset, 0, H - 1 - self.top_offset, W)
        for kind, node, y, x, h in self.borders:  # the line between side-by-side panes
            if kind == "v":
                look = self.A["key"] if node is self.resizing else self.A["dim"]
                for r in range(h):
                    self.put(y + r, x, "│", look)
        cursor = None
        for pane in self.panes():
            with self.viewing(pane):
                c = self.draw_pane(*pane.rect, active=pane is self.pane)
            if pane is self.pane:
                cursor = c
        x = 1
        for key, label in HINTS:
            if x + len(key) + len(label) + 2 >= W:
                break
            self.put(H - 1, x, key, self.A["key"])
            self.put(H - 1, x + len(key) + 1, label, self.A["dim"])
            x += len(key) + len(label) + 3

        try:
            curses.curs_set(1 if cursor else 0)  # scrolled away from the cursor: hide it
        except curses.error:
            pass
        if cursor:
            scr.move(*cursor)
        if not refresh:  # the caller draws more on top first
            return
        self.refresh()

    def draw_pane(self, top_y, left_x, height, width, active):
        """Draw the current view into a rectangle: text rows, then this pane's status line.
        Returns where the cursor goes (screen coordinates), or None."""
        b = self.buf
        H, W = self.scr.getmaxyx()
        self.rows = max(1, height - 1)
        textw = min(MAX_TEXT_WIDTH, width - 1 - LEFT_PAD)
        self.left = left_x + LEFT_PAD  # a little room between the border and the text
        self.wrapw = max(10, textw - 1)
        if self.free_view:  # keep the scrolled view; just make sure it's still inside the note
            self.top = min(self.top, len(b.lines) - 1)
            self.top_seg = min(self.top_seg, len(self.segs(self.top)) - 1)
        else:
            self.scroll()

        ck, _ = self.seg_of(b.cy, b.cx)
        q = self.search.lower()
        cursor = None
        sel = self.selection()
        self.row_map = []
        y, i, s = 0, self.top, self.top_seg
        while y < self.rows and i < len(b.lines):
            line = b.lines[i]
            starts, hang = wrap_layout(line, self.wrapw)
            attrs = self.highlight(line)
            typos = self.misspelt(line)
            if typos:
                attrs = attrs[:]
                for a, e in typos:
                    if i == b.cy and e == b.cx:
                        continue  # still typing this word
                    attrs[a:e] = [self.A["spell"]] * (e - a)
            flash = self.flash[:2] if self.flash and time.time() < self.flash[2] else None
            for span, look in ((sel, "sel"), (flash, "copied")):
                if span and span[0][0] <= i <= span[1][0]:
                    attrs = attrs[:]
                    s0 = span[0][1] if i == span[0][0] else 0
                    s1 = span[1][1] if i == span[1][0] else len(line)
                    attrs[s0:s1] = [self.A[look]] * (s1 - s0)
            if q and q in line.lower():
                attrs = attrs[:]
                low, j = line.lower(), line.lower().find(q)
                while j >= 0:
                    attrs[j:j + len(q)] = [self.A["match"]] * len(q)
                    j = low.find(q, j + len(q))
            for k in range(s, len(starts)):
                if y >= self.rows:
                    break
                a = starts[k]
                e = starts[k + 1] if k + 1 < len(starts) else len(line)
                off = hang if k else 0  # continuation rows hang under the item's text
                j = a
                while j < e:
                    r = j
                    while r < e and attrs[r] == attrs[j]:
                        r += 1
                    self.put(top_y + y, self.left + off + j - a, line[j:r], attrs[j])
                    j = r
                if i == b.cy and k == ck:
                    cursor = (top_y + y, self.left + off + b.cx - a)
                self.row_map.append((i, a, e, k == len(starts) - 1, off))
                y += 1
            i, s = i + 1, 0

        # Status bar
        path = b.path
        name = os.path.relpath(path, NOTES_DIR) if path.startswith(NOTES_DIR + os.sep) else path
        barw = width - (1 if left_x + width >= W else 0)  # never write the screen's last cell
        if self.pane.exam:
            self.draw_exam_bar(top_y + height - 1, left_x, barw, name, active, b)
            return cursor if active else None
        if b.word_limit():
            self.draw_essay_bar(top_y + height - 1, left_x, barw, name, active, b)
            return cursor if active else None
        words = b.word_count()
        left = f" {name}  {'● unsaved' if b.dirty else '✓ saved'}"
        if active and time.time() < self.msg_until:
            left += f"   {self.msg}"
        elif active and self.spell_hint():
            left += "   " + self.spell_hint()
        elif active and self.link_hint():
            left += "   " + self.link_hint()
        elif active and self.speller and self.speller.state == "compiling":
            left += "   preparing spell check…"
        right = f"Ln {b.cy + 1}/{len(b.lines)}   {words:,} words "
        barw = width - (1 if left_x + width >= W else 0)  # never write the screen's last cell
        if active and time.time() < self.msg_until and len(left) > barw and len(self.msg) + 1 <= barw:
            left = " " + self.msg  # show the whole message in a narrow pane
        bar = left + " " * max(1, barw - len(left) - len(right)) + right
        look = ("match" if self.save_failed else "bar") if active else "bar_off"
        self.put(top_y + height - 1, left_x, bar[:barw].ljust(barw), self.A[look])
        return cursor if active else None

    def put_count_bar(self, y, x, barw, shown, active, count, over):
        """Draw a status line, with the word count in the warning colour when it is over the limit."""
        look = ("match" if self.save_failed else "bar") if active else "bar_off"
        if barw < 1:
            return
        self.put(y, x, shown[:barw].ljust(barw), self.A[look])
        if over:
            at = shown.rfind(count)
            if 0 <= at < barw:
                self.put(y, x + at, count[:barw - at], self.A["spell"])

    def draw_exam_bar(self, y, x, barw, name, active, b):
        """Status line during an exam: time left and body words.

        The main loop redraws once a second when no key arrives, and that is what moves
        the clock and fires the 10- and 5-minute notes. Over the word limit the count uses
        the theme's warning colour, which is the misspelt-word highlight."""
        exam = self.pane.exam
        remaining = exam["end"] - time.time()
        if active:
            msg, exam["told10"], exam["told5"] = exam_warning(
                exam["minutes"], remaining, exam["told10"], exam["told5"])
            if msg:
                self.say(msg)
        text, count, over = exam_status(remaining, b.body_word_count(), exam["limit"])
        message = self.msg if active and time.time() < self.msg_until else ""
        shown = exam_bar_text(name, message, text, barw)
        self.put_count_bar(y, x, barw, shown, active, count, over)

    def draw_essay_bar(self, y, x, barw, name, active, b):
        """Status line for a note that carries a word limit.

        The count stays whole, with a space before it. With no message, ● unsaved or ✓ saved
        comes next and the name is cut first. A message stays whole and the save state is
        dropped before it. A message that cannot show six characters is left off.
        Past the limit the count uses the theme's warning colour, the same highlight as a
        misspelt word. A running exam draws its own bar instead of this one."""
        text, count, over = essay_status(b.body_word_count(), b.word_limit(), b.footnote_count())
        message = ""
        if active and time.time() < self.msg_until:
            message = self.msg
        elif active and self.spell_hint():
            message = self.spell_hint()
        elif active and self.link_hint():
            message = self.link_hint()
        shown = essay_bar_text(name, message, text, b.dirty, barw)
        self.put_count_bar(y, x, barw, shown, active, count, over)

    def set_word_limit(self, n):
        """Write the limit at the top, or replace the limit line already in the note."""
        b = self.buf
        new = word_limit_line(n)
        idx, _ = word_limit_at(b.lines)
        if idx is not None and b.lines[idx] == new:
            self.say(f"Word limit {n:,}")
            return
        b.checkpoint("essay")
        if idx is None:
            b.lines.insert(0, new)
            b.cy += 1
            if self.top:
                self.top += 1
            if self.anchor:
                self.anchor = (self.anchor[0] + 1, self.anchor[1])
        else:
            b.lines[idx] = new
        b.cy = min(b.cy, len(b.lines) - 1)
        b.cx = min(b.cx, len(b.lines[b.cy]))
        if self.anchor:
            ay = min(self.anchor[0], len(b.lines) - 1)
            self.anchor = (ay, min(self.anchor[1], len(b.lines[ay])))
        b.sel_anchor = self.anchor
        b._after = (b.cy, b.cx)
        self.say(f"Word limit {n:,}")

    def clear_word_limit(self):
        """Delete the note's word-limit line. The limit lives only in that line."""
        b = self.buf
        idx, _ = word_limit_at(b.lines)
        if idx is None:
            return
        b.checkpoint("essay")
        del b.lines[idx]
        if not b.lines:
            b.lines.append("")
        if b.cy > idx:
            b.cy -= 1
        elif b.cy == idx:
            b.cy = min(idx, len(b.lines) - 1)
            b.cx = 0
        if self.top > idx:
            self.top -= 1
        elif self.top == idx:
            self.top_seg = 0
        self.top = min(self.top, max(0, len(b.lines) - 1))
        b.cy = min(b.cy, len(b.lines) - 1)
        b.cx = min(b.cx, len(b.lines[b.cy]))
        if self.anchor:
            ay, ax = self.anchor
            if ay > idx:
                ay -= 1
            elif ay == idx:
                ay, ax = min(idx, len(b.lines) - 1), 0
            ay = min(ay, len(b.lines) - 1)
            self.anchor = (ay, min(ax, len(b.lines[ay])))
        b.sel_anchor = self.anchor
        b._after = (b.cy, b.cx)
        self.say("Word limit removed")

    def exam_mode(self):
        """Option+X or F8. An exam already running: offer to stop it.
        A word-limit line in the note: change it, remove it, or start a timed exam.
        Otherwise ask for minutes. Blank minutes sets a word limit on this note
        (// Word limit 2,000 at the top). A number of minutes starts an exam, as before.
        The note stays editable. Closing the pane, opening another note, or quitting ends an exam."""
        if not self.buf:
            return
        if self.pane.exam:
            if self.ask("Stop the exam?  y yes · n no", "yn") == "y":
                self.pane.exam = None
                self.say("Exam stopped")
            return

        def number(label, retry, limit, blank=False):
            """A whole number from the bottom line, or None if Esc cancels.
            An empty line is 0 only when blank is set: essay mode's minutes, or an exam
            with no word limit. A timed exam's minutes prompt leaves it unset, so an
            empty line is asked again."""
            while True:
                raw = self.prompt(label)
                if raw is None:
                    return None
                text = raw.strip().replace(",", "")
                if text == "" and blank:
                    return 0
                try:
                    n = int(text)
                except ValueError:
                    n = 0
                if 0 < n <= limit:
                    return n
                label = retry

        def begin_exam(minutes):
            limit = number("Word limit (blank for none): ", "A number, or blank for none: ", 1000000, blank=True)
            if limit is None:
                return
            self.pane.exam = {"end": time.time() + minutes * 60, "limit": limit or None,
                              "minutes": minutes, "told10": False, "told5": False}

        def start_exam():
            minutes = number("Minutes (e.g. 90): ", "Minutes as a number, e.g. 90: ", 9999)
            if not minutes:
                return
            begin_exam(minutes)

        if self.buf.word_limit():
            key = self.ask("c change · r remove · e exam", "cre")
            if key == "c":
                n = number("New word limit: ", "A number, e.g. 2,000: ", 1000000)
                if n:
                    self.set_word_limit(n)
            elif key == "r":
                self.clear_word_limit()
            elif key == "e":
                start_exam()
            return

        minutes = number("Minutes (blank for word limit): ", "Minutes as a number, e.g. 90: ", 9999, blank=True)
        if minutes is None:
            return
        if not minutes:
            n = number("Word limit for this note: ", "A number, e.g. 2,000: ", 1000000)
            if n:
                self.set_word_limit(n)
            return
        begin_exam(minutes)

    # Input helpers
    def read_char(self):
        """One key: a character, a curses key code, or None when nothing arrived in time.
        Bytes are read and decoded here because get_wch(), after one byte that isn't UTF-8,
        swallows the next 50-odd keystrokes (or everything until a pause)."""
        while True:
            try:
                c = self.scr.getch()
            except (curses.error, InterruptedError):
                return None
            if c < 0:
                return None
            if c > 255:  # a key curses decoded (arrows, F-keys, mouse, resize)
                self.partial = b""
                return c
            if 0x80 <= c <= 0xBF and self.partial:  # the next byte of a character
                self.partial += bytes([c])
                try:
                    ch = self.partial.decode("utf-8")
                except UnicodeDecodeError as e:
                    if "unexpected end" in e.reason:
                        continue  # more bytes to come
                    self.partial = b""
                    continue  # not UTF-8: dropped, and only that
                self.partial = b""
                return ch
            self.partial = b""
            if c < 0x80:
                return chr(c)
            if 0xC2 <= c <= 0xF4:  # the first byte of a character
                self.partial = bytes([c])
            # any other byte isn't UTF-8: dropped, and only that

    def get_key(self):
        key = self.read_char()
        if key == curses.KEY_MOUSE:
            # Some terminals' terminfo (Ghostty's) says mouse reports start with ESC [ <, so curses
            # takes that much as KEY_MOUSE and leaves the rest ("0;12;5M"): read it here, or it
            # would be typed into the note.
            self.mouse_event = self.read_mouse_rest()
        return key

    def read_mouse_rest(self):
        """The rest of an SGR mouse report after its ESC [ <: (button, x, y, pressed) or None."""
        self.scr.timeout(ESCAPE_WAIT)
        seq = ""
        try:
            while len(seq) < 24:
                ch = self.read_char()
                if not isinstance(ch, str):
                    break
                seq += ch
                if not (ch.isdigit() or ch == ";"):
                    break
        finally:
            self.scr.timeout(1000)
        return sgr_mouse(seq)

    def read_escape(self):
        """After ESC: ('paste', text), ('alt', 'b'|'f'), ('key', name) or None for a plain Esc."""
        self.scr.timeout(ESCAPE_WAIT)
        try:
            first = self.get_key()
            if first in ("\r", "\n"):
                return ("key", "shift-enter")  # Option+Enter on terminals using Option as Meta
            if first in ("b", "f", "e", "d", "D", "w", "o", "h", "t", "c", "r", "l", "a", "j", "k", "x", "p", "n", "\x7f", "\x08"):
                return ("alt", first)
            if isinstance(first, int):  # Esc + an arrow curses already decoded: Option+arrow
                return ("key", OPTION_ARROWS.get(first))
            if first == "\x1b":          # Esc + an arrow sequence curses didn't decode
                inner = self.read_escape()
                if inner and inner[0] == "key" and inner[1] in OPTION_ARROWS:
                    return ("key", OPTION_ARROWS[inner[1]])
                return inner
            if first not in ("[", "O"):
                if isinstance(first, str) and first < " ":
                    curses.ungetch(ord(first))  # Esc then ^Q or ^S: its own key, not part of the Esc
                return None
            seq = first
            while len(seq) < 24:
                ch = self.get_key()
                if not isinstance(ch, str):
                    break
                seq += ch
                if "@" <= ch <= "~":  # final byte of the sequence
                    break
            if seq == "[200~":
                return ("paste", self.read_paste())
            if seq.startswith("[7770;") and seq.endswith("~") and seq[6:-1].isdigit():
                return ("inbox", int(seq[6:-1]))
            if seq.startswith("[<") and sgr_mouse(seq[2:]):  # SGR mouse report
                return ("mouse", sgr_mouse(seq[2:]))
            if seq not in CSI_KEYS:
                self.log_once("unrecognised key sequence ESC" + repr(seq)[1:-1])
            return ("key", CSI_KEYS.get(seq))  # None: a key we don't use, swallowed whole
        finally:
            self.scr.timeout(1000)

    def read_paste(self):
        chars, end = [], list("\x1b[201~")
        self.scr.timeout(500)
        while True:
            ch = self.get_key()
            if ch is None:
                break
            if isinstance(ch, int):
                if ch != curses.KEY_ENTER:
                    continue
                ch = "\n"
            chars.append(ch)
            if chars[-6:] == end:
                del chars[-6:]
                break
        return "".join(chars)  # raw: tabs matter for tables; callers clean it

    def prompt(self, label, text=""):
        while True:
            H, W = self.scr.getmaxyx()
            shown = (label + text)[-(W - 2):]
            self.scr.move(H - 1, 0)
            self.scr.clrtoeol()
            self.put(H - 1, 1, shown, self.A["h"])
            self.scr.move(H - 1, min(1 + len(shown), W - 1))
            self.refresh()
            k = self.get_key()
            if getattr(self, "_inbox_signal", False) or k is None:
                self._inbox_signal = False
                self._drain_modal_inbox(allow_nav=False)
            if k is None:
                continue
            if k in ENTER:
                return text
            if k == "\x1b":
                r = self.read_escape()
                if r is None:
                    return None
                if r[0] == "inbox":
                    self._drain_modal_inbox(allow_nav=False, max_seq=r[1])
                    continue
                if r[0] == "paste":
                    text += clean_text(r[1]).split("\n")[0]
            elif k in ("\x03", "\x07", "\x11"):
                return None
            elif k in BACKSPACE:
                text = text[:-1]
            elif isinstance(k, str) and k.isprintable():
                text += k

    def pick(self, title, build, empty_hint="", guide="", pane=None, on_key=None, enter="choose", allow_nav=False):
        """Filterable list, full screen or inside a pane (the other panes stay in view).
        build(query) -> [(label, value)]. Click an item or press Enter. Returns value or None.
        `enter` is the verb the footer gives for Enter (open, jump, export...); the guide must not repeat it."""
        self._pick_quit = False
        query, sel, off, pressed_on = "", 0, 0, None
        while True:
            pending = getattr(self, "_pending_nav_cmds", None)
            if (allow_nav and pending
                    and any(self._is_picker_nav_cmd(c) for c in pending)):
                return ("_session_nav", [])
            if allow_nav and (getattr(self, "_inbox_signal", False) or SESSION_FILE):
                self._inbox_signal = False
                nav = self._drain_modal_inbox(allow_nav=True)
                if nav:
                    return ("_session_nav", nav)
            items = build(query)
            sel = max(0, min(sel, len(items) - 1))
            if pane:
                self.draw(refresh=False)  # the other panes, as they are
                Y, X, H, W = pane.rect
                for r in range(H):
                    self.put(Y + r, X, " " * (W - (1 if X + W >= self.scr.getmaxyx()[1] else 0)), self.A["text"])
            else:
                Y, X = 0, 0
                H, W = self.scr.getmaxyx()
                self.scr.erase()
            guide_rows = textwrap.wrap(guide, max(10, W - 2))[:4] if guide else []  # narrow panes: wrapped
            top = 3 + len(guide_rows)  # first row of the list
            listh = max(1, H - top - 2)
            off = min(off, sel)
            off = max(off, sel - listh + 1)
            self.put(Y, X + 1, (title() if callable(title) else title)[:W - 2], self.A["h1"])
            self.put(Y + 1, X + 1, ("Filter: " + query)[:W - 2])
            for r, text in enumerate(guide_rows):
                self.put(Y + 2 + r, X + 1, text[:W - 2], self.A["dim"])
            hint = empty_hint(query) if callable(empty_hint) else empty_hint
            if not items and hint:
                self.put(Y + top, X + 1, hint[:W - 2], self.A["dim"])
            for r, (label, _) in enumerate(items[off:off + listh]):
                attr = self.A["sel"] if off + r == sel else self.A["text"]
                self.put(Y + top + r, X, (" " + label)[:W - 1].ljust(W - 1), attr)
            self.put(Y + H - 1, X + 1, (self._active_modal_msg() or pick_footer(enter, W - 3))[:W - 2], self.A["dim"])
            try:
                curses.curs_set(1)
            except curses.error:
                pass
            self.scr.move(Y + 1, X + min(9 + len(query), W - 1))
            self.refresh(note=False)

            k = self.get_key()
            if getattr(self, "_inbox_signal", False) or k is None:
                self._inbox_signal = False
                nav = self._drain_modal_inbox(allow_nav=allow_nav)
                if nav:
                    return ("_session_nav", nav)
            if k is None or k == curses.KEY_RESIZE:
                continue
            if k in ENTER:
                return items[sel][1] if items else None
            event = None
            if k == curses.KEY_MOUSE:
                event, self.mouse_event = self.mouse_event, None
            if k == "\x1b":
                r = self.read_escape()
                if r is None:
                    return None
                if r[0] == "inbox":
                    nav = self._drain_modal_inbox(allow_nav=allow_nav, max_seq=r[1])
                    if nav:
                        return ("_session_nav", nav)
                    continue
                if r[0] == "paste":
                    query, sel = query + clean_text(r[1]).split("\n")[0], 0
                if r[0] == "mouse":
                    event = r[1]
                if r[0] == "key" and isinstance(r[1], int):
                    k = r[1]  # arrows the terminal sent as ESC [ A etc.
            if event:
                button, x, y, down = event
                row = off + y - Y - top if Y + top <= y < Y + top + listh and X <= x < X + W else None
                if button & 64:  # wheel
                    sel += 3 if button & 1 else -3
                elif button & (3 | 32):
                    pass
                elif down:  # opens on release, so the release doesn't land in the note
                    pressed_on = row if row is not None and row < len(items) else None
                    if pressed_on is not None:
                        sel = pressed_on
                    elif pane and not (Y <= y < Y + H and X <= x < X + W):
                        return None  # clicked another pane: keep this one as it is
                elif pressed_on is not None and row == pressed_on:
                    return items[row][1]
                else:
                    pressed_on = None
                continue
            if k in ("\x03", "\x11"):
                if k == "\x11":
                    self._pick_quit = True
                return None
            done = on_key(k, items[sel][1] if items else None) if on_key else False
            if done == "close":
                return None
            if done:  # on_key handled the key; the list stays, rebuilt
                continue
            elif k == curses.KEY_UP:
                sel -= 1
            elif k == curses.KEY_DOWN:
                sel += 1
            elif k == curses.KEY_PPAGE:
                sel -= listh
            elif k == curses.KEY_NPAGE:
                sel += listh
            elif k in BACKSPACE:
                query, sel = query[:-1], 0
            elif isinstance(k, str) and k.isprintable():
                query, sel = query + k, 0

    # Commands
    def move_vertical(self, delta):
        b = self.buf
        k, starts = self.seg_of(b.cy, b.cx)
        hang = self.hang_of(b.cy)
        if self.want_x is None:  # the visual column, indent included
            self.want_x = b.cx - starts[k] + (hang if k else 0)
        for _ in range(abs(delta)):
            if delta < 0:
                if k > 0:
                    k -= 1
                elif b.cy > 0:
                    b.cy -= 1
                    starts, hang = wrap_layout(b.lines[b.cy], self.wrapw)
                    k = len(starts) - 1
                else:
                    b.cx = 0
                    return
            else:
                if k < len(starts) - 1:
                    k += 1
                elif b.cy < len(b.lines) - 1:
                    b.cy += 1
                    starts, hang = wrap_layout(b.lines[b.cy], self.wrapw)
                    k = 0
                else:
                    b.cx = len(b.lines[b.cy])
                    return
        end = starts[k + 1] - 1 if k + 1 < len(starts) else len(b.lines[b.cy])
        b.cx = min(starts[k] + max(0, self.want_x - (hang if k else 0)), end)

    def misspelt(self, line):
        """(start, end) of words to mark as misspelt; skips names, citations and legal Latin."""
        bad = self.speller.lookup(line) if self.speller else ()
        if not bad:
            return []
        hl = self.highlight(line)
        out = []
        for a, n in bad:
            e = min(a + n, len(line))
            word = line[a:e]
            if (not word or word[0].isupper() or any(c.isdigit() for c in word)
                    or word.lower() in LAW_WORDS or word.lower() in self.ignored
                    or any(pair_of(hl[k]) in self.protected for k in range(a, e))):
                continue
            out.append((a, e))
        return out

    def typo_at_cursor(self):
        """(start, end) of the misspelt word under the cursor, or else the nearest one before it on
        the line; not the word still being typed. None if there's none (or not checked yet)."""
        b, found = self.buf, None
        for a, e in self.misspelt(b.lines[b.cy]):
            if a <= b.cx and e != b.cx:
                found = (a, e)
        return found

    def cycling(self):
        """The ^W cycle still applies: the fixed word is untouched and the cursor right after it."""
        c, b = self.spell_cycle, self.buf
        return c if c and c["buf"] is b and c["version"] == b.version and (b.cy, b.cx) == (
            c["line"], c["a"] + len(c["now"])) else None

    def spell_hint(self):
        """The status bar's spelling preview: the correction ^W would make."""
        sp = self.speller
        if not sp or sp.state != "ready":
            return None
        c = self.cycling()
        if c:
            n, guesses = c["n"], c["guesses"]
            nxt = f"^W next: {guesses[n + 1]}" if n + 1 < min(len(guesses), SPELL_CYCLE) else "^W more options"
            return f"✓ {c['word']} → {c['now']}   {nxt} · ^Z undo"
        t = self.typo_at_cursor()
        if not t:
            return None
        word = self.buf.lines[self.buf.cy][t[0]:t[1]]
        guesses = sp.suggestions(word)
        if guesses is None:
            return f"“{word}”  ^W spelling"
        if not guesses:
            return f"“{word}”: no suggestions  ^W add to dictionary"
        return f"{word} → {guesses[0]}   ^W to fix"

    def set_word(self, c, word):
        b = self.buf
        line = b.lines[c["line"]]
        b.lines[c["line"]] = line[:c["a"]] + word + line[c["a"] + len(c["now"]):]
        b.cy, b.cx = c["line"], c["a"] + len(word)
        c["now"] = word

    def fix_spelling(self):
        """^W: fix the misspelt word at the cursor with the suggestion the status bar shows; ^W
        again tries the next one, then the full list. Not on a mistake: go to the next one."""
        sp = self.speller
        if not sp or sp.state == "off":
            self.say("Spell check isn't available on this computer")
            return
        if sp.state != "ready":
            self.say("Spell check is still starting — try again in a moment")
            return
        b = self.buf
        c = self.cycling()
        if c:
            c["n"] += 1
            if c["n"] < min(len(c["guesses"]), SPELL_CYCLE):
                self.set_word(c, c["guesses"][c["n"]])
                b.touch()
                c["version"] = b.version
                return
            self.set_word(c, c["word"])  # none of those: back to what you typed, and the full list
            b.touch()
            self.spell_cycle = None
            self.spelling_menu(c["line"], c["a"], c["word"], c["guesses"])
            return
        self.spell_cycle = None
        sp.wait_for([b.lines[b.cy]])
        t = self.typo_at_cursor()
        if not t:
            self.next_typo()
            return
        a, e = t
        word = b.lines[b.cy][a:e]
        guesses = sp.suggestions(word)
        if guesses is None:
            guesses = sp.guesses[word] = ((sp.call("suggest", word) or {}).get("words") or [])[:10]
        if not guesses:
            self.spelling_menu(b.cy, a, word, [])
            return
        b.checkpoint("spell")
        c = {"buf": b, "line": b.cy, "a": a, "word": word, "now": word, "guesses": guesses, "n": 0}
        self.set_word(c, guesses[0])
        c["version"] = b.version
        self.spell_cycle = c

    def next_typo(self):
        """Move to the next misspelt word (wrapping round): the status bar then shows its fix."""
        b, sp = self.buf, self.speller
        sp.wait_for(b.lines)
        n = len(b.lines)
        for step in range(n + 1):
            i = (b.cy + step) % n
            for a, e in self.misspelt(b.lines[i]):
                if (step == 0 and a <= b.cx) or (step == n and a > b.cx):
                    continue
                b.cy, b.cx = i, a
                sp.suggestions(b.lines[i][a:e])
                return
        self.say("No spelling mistakes found ✓")

    def spelling_menu(self, i, a, word, guesses):
        """Every suggestion, add to your dictionary, ignore, or type the right spelling."""
        sp, b = self.speller, self.buf
        line = b.lines[i]
        e = a + len(word)
        items = [(g, ("replace", g)) for g in guesses]
        items += [(f"+ Add “{word}” to my dictionary", ("learn", word)),
                  (f"  Ignore “{word}” in this session", ("ignore", word))]

        def build(query):
            hits = [it for it in items if query.lower() in it[0].lower()]
            return hits + ([(f"Replace with “{query}”", ("replace", query))] if query.strip() else [])

        context = line[max(0, a - 25):e + 25].strip()
        choice = self.pick(f"Spelling: “{word}”  in  …{context}…", build, "Type the correct spelling and press Enter.", enter="choose")
        if not choice:
            return
        action, value = choice
        if action == "replace":
            b.checkpoint("spell")
            b.lines[i] = line[:a] + value + line[e:]
            b.cy, b.cx = i, a + len(value)
        elif action == "learn":
            sp.call("learn", word)
            sp.cache.clear()
            self.say(f"Added “{word}” to your Mac's dictionary")
        else:
            self.ignored.add(word.lower())

    def show_help(self):
        top = 0
        while True:
            H, W = self.scr.getmaxyx()
            keyw = min(13, max(8, W // 4))
            rows = []  # (text, attr, key, x) after wrapping to the window
            for key, desc in HELP:
                desc = desc.replace("{notes}", help_notes_line())
                if key == "#":
                    rows += [("", 0, "", 1), (desc, self.A["h1"], "", 1)]
                    continue
                x = keyw + 2 if key else 1
                for n, part in enumerate(textwrap.wrap(desc, max(10, W - x - 1))):
                    rows.append((part, self.A["text"], key if n == 0 else "", x))
            view = max(1, H - 3)
            top = max(0, min(top, len(rows) - view))
            self.scr.erase()
            self.put(0, 1, HELP_TITLE[:W - 2], self.A["h1"])
            for r, (text, attr, key, x) in enumerate(rows[top:top + view]):
                if key:
                    self.put(r + 1, 1, key[:keyw], self.A["key"])
                self.put(r + 1, x, text, attr)
            more = "↑↓ scroll · " if len(rows) > view else ""
            footer = self._active_modal_msg() or (more + "any other key closes help")
            self.put(H - 1, 1, footer[:W - 2], self.A["dim"])
            self.refresh(note=False)
            k = self.get_key()
            if getattr(self, "_inbox_signal", False) or k is None:
                self._inbox_signal = False
                self._drain_modal_inbox(allow_nav=False)
            if k is None or k == curses.KEY_RESIZE:
                continue
            if k == "\x1b":
                r = self.read_escape()
                if r and r[0] == "inbox":
                    self._drain_modal_inbox(allow_nav=False, max_seq=r[1])
                    continue
                if r and r[0] == "key" and r[1] in (curses.KEY_UP, curses.KEY_DOWN):
                    k = r[1]
                else:
                    return
            if k == curses.KEY_UP:
                top -= 1
            elif k == curses.KEY_DOWN:
                top += 1
            elif k == curses.KEY_PPAGE:
                top -= view
            elif k == curses.KEY_NPAGE:
                top += view
            else:
                return

    def all_notes(self, only=None):
        """[(path, relative name, lines)] for every note; live open tabs use their unsaved text.
        With `only` (a set of paths), the other notes on disk are not read."""
        live = {}
        order_live = []
        if self.buf:
            rk = os.path.realpath(self.buf.path)
            live[rk] = self.buf
            order_live.append(rk)
        for _, b in self.buffers():
            rk = os.path.realpath(b.path)
            if rk not in live:
                live[rk] = b
                order_live.append(rk)
        out = []
        seen_real = set()
        for _, rel, path in self.list_notes():
            rk = os.path.realpath(path)
            if rk in seen_real:
                continue
            seen_real.add(rk)
            if only is not None and path not in only:
                continue
            b = live.get(rk)
            if b is not None:
                out.append((path, rel, b.lines))
            else:
                try:
                    out.append((path, rel, read_note(path)[0]))
                except OSError:
                    pass
        for rk in reversed(order_live):
            if rk in seen_real:
                continue
            b = live.get(rk)
            if b is not None and (only is None or b.path in only):
                rel = os.path.relpath(b.path, NOTES_DIR) if inside_notes(b.path) else os.path.basename(b.path)
                out.insert(0, (b.path, rel, b.lines))
        return out

    def goto(self, path, line=None, col=0, create=True):
        if (not self.buf or os.path.realpath(path) != os.path.realpath(self.buf.path)) and not self.open(path, create=create):
            return
        b = self.buf
        if isinstance(line, int) and not isinstance(line, bool):
            b.cy = max(0, min(line, len(b.lines) - 1))
            safe_col = col if (isinstance(col, int) and not isinstance(col, bool)) else 0
            b.cx = max(0, min(safe_col, len(b.lines[b.cy])))

    def check_oscola(self):
        """Option+K: likely OSCOLA slips in this note. Enter jumps to one; f fixes it as one undo
        step, and the list then shows what's left."""
        b = self.buf
        if not oscola_issues(b.lines):
            self.say("No OSCOLA slips found in this note")
            return

        def build(query):
            items = []
            for issue in oscola_issues(b.lines):
                i, col, end, message, fix = issue
                label = f"{i + 1}  {message}  {self.snippet(b.lines[i], col, max(1, end - col))}"
                if query.lower() in label.lower():
                    items.append((label, issue))
            return items

        def on_key(key, issue):
            if key != "f" or issue is None:
                return False
            i, col, end, message, fix = issue
            if fix is None:
                self.say("This one needs your judgement")
                return True
            b.checkpoint("oscola")
            b.lines[i] = b.lines[i][:col] + fix + b.lines[i][end:]
            b.cy, b.cx = i, col + len(fix)
            if oscola_issues(b.lines):
                return True
            self.say("No OSCOLA slips found in this note")
            return "close"

        choice = self.pick(lambda: f"OSCOLA — {len(oscola_issues(b.lines))} slips", build,
                           guide="f fixes the selected slip", on_key=on_key, enter="jump")
        if choice:
            self.goto(b.path, choice[0], choice[1])

    def insert_footnote(self):
        """Option+N: insert the next numbered footnote [^N] and jump to its bottom definition."""
        b = self.buf
        code_mask = _code_line_mask(b.lines)
        masked = _mask_footnote_lines(b.lines, code_mask)
        existing = [
            int(m.group(1))
            for idx, clean in enumerate(masked)
            if not code_mask[idx]
            for m in re.finditer(r"\[\^(\d+)\]", clean)
        ]
        next_n = (max(existing) + 1) if existing else 1
        ref = f"[^{next_n}]"
        defn = f"[^{next_n}]: "
        b.checkpoint("footnote")
        line = b.lines[b.cy]
        b.lines[b.cy] = line[:b.cx] + ref + line[b.cx:]
        while len(b.lines) > 1 and not b.lines[-1].strip():
            b.lines.pop()
        if b.lines and FOOTNOTE_DEF_RE.match(b.lines[-1]):
            b.lines.append(defn)
        else:
            b.lines.extend(["", defn])
        b.cy = len(b.lines) - 1
        b.cx = len(b.lines[b.cy])
        self.want_x = None
        self.say(f"Inserted footnote {ref}", 3)

    def renumber_note_footnotes(self):
        """Renumber all footnotes and OSCOLA (n X) cross-references sequentially from 1."""
        b = self.buf
        new_lines, mapping, err = renumber_footnotes_checked(b.lines)
        if err:
            self.say(err, 8)
            return
        if not mapping:
            self.say("No numbered footnotes found in this note")
            return
        if new_lines == b.lines:
            self.say("Footnotes are already numbered in order")
            return
        b.checkpoint("renumber-footnotes")
        b.lines = new_lines
        b.cy = min(b.cy, len(b.lines) - 1)
        b.cx = min(b.cx, len(b.lines[b.cy]))
        self.want_x = None
        self.say(f"Renumbered {len(mapping)} footnote{'s' * (len(mapping) != 1)}")

    def check_irac(self):
        """Check Problem Question / IRAC structure for missing, empty, or uncited sections."""
        b = self.buf
        issues = irac_issues(b.lines)
        if not issues:
            self.say("No IRAC gaps found in this note")
            return
        items = [(f"{i + 1}  {msg}  {self.snippet(b.lines[i], col, max(1, end - col))}", (i, col))
                 for i, col, end, msg in issues]
        choice = self.pick(f"IRAC check — {len(items)} item{'s' * (len(items) != 1)}",
                           lambda q: [it for it in items if all(w in it[0].lower() for w in q.lower().split())],
                           enter="jump")
        if choice:
            self.goto(b.path, choice[0], choice[1])

    @staticmethod
    def snippet(line, j, n):
        a = max(0, j - 30)
        return ("…" if a else "") + line[a:j + n + 50].strip()

    def search_all(self):
        notes = self.all_notes()

        def build(query):
            q = query.strip().lower()
            if len(q) < 2:
                return []
            room = (self.scr.getmaxyx()[1] - 2) if hasattr(self, "scr") else 1000  # the row is drawn after a space
            items = []
            for path, rel, lines in notes:
                for i, line in enumerate(lines):
                    j = line.lower().find(q)
                    if j >= 0:
                        items.append((search_row(rel, i + 1, line, j, len(q), room), (path, i, j, query.strip())))
                        if len(items) >= 400:
                            return items
            return items

        choice = self.pick(f"Search all notes ({len(notes)})", build,
                           lambda q: "Type at least two letters." if len(q.strip()) < 2 else "No matches.",
                           enter="jump")
        if choice:
            path, i, j, q = choice
            self.goto(path, i, j)
            self.search = q  # highlight it in the note; Esc clears

    def todos(self):
        entries = []
        for path, rel, lines in self.all_notes():
            for i, line in enumerate(lines):
                m = TODO_RE.match(line)
                if m:
                    label = f"{line[m.end():].strip()} · {os.path.splitext(rel)[0]}"
                    entries.append((label, (path, rel, i, line)))
        if not entries:
            self.say("No open to-dos in your notes")
            return

        def title():
            count = len(entries)
            notes = len({value[1] for _, value in entries})
            return f"To-dos · {count} in {notes} note{'s' * (notes != 1)}"

        def build(query):
            words = query.lower().split()
            width = self.scr.getmaxyx()[1] - 2 if hasattr(self, "scr") else 1000
            items = []
            for label, value in entries:
                if not all(w in label.lower() for w in words):
                    continue
                text, note = label.rsplit(" · ", 1)
                items.append((todo_row(text, note, width), value))
            return items

        def on_key(key, value):
            if key != "x" or value is None:
                return False
            path, rel, i, original = value
            if os.path.realpath(path) != os.path.realpath(self.buf.path) and not os.path.exists(path):
                self.say("This note has moved; reopen the to-do list", 8)
                entries[:] = [entry for entry in entries if entry[1] != value]
                return True
            self.goto(path, i)
            if os.path.realpath(self.buf.path) != os.path.realpath(path):
                return True  # open() showed why it could not switch notes
            b = self.buf
            if i >= len(b.lines) or b.lines[i] != original or not TODO_RE.match(b.lines[i]):
                self.say("This to-do changed; reopen the list", 8)
            else:
                b.cy, b.cx = i, TODO_RE.match(original).start(1)
                b.sel_anchor = self.anchor = None
                b.checkpoint("todo")
                b.lines[i] = original[:b.cx] + "x" + original[b.cx + 1:]
            entries[:] = [entry for entry in entries if entry[1] != value]
            return True

        choice = self.pick(title, build, "No open to-dos here.",
                           guide="x ticks the selected to-do", on_key=on_key, enter="jump")
        if choice:
            path, _, i, _ = choice
            self.goto(path, i)

    def case_entries(self):
        """The case index, reused by ^B and Tab. Check file stamps at most every five seconds."""
        checked, stamps, entries = self._cases
        now = time.time()
        open_buffers = {os.path.realpath(b.path): b for _, b in self.buffers()}
        versions = tuple(sorted((path, b.version) for path, b in open_buffers.items()))
        if entries is not None and now - checked < 5 and versions == stamps[1]:
            return entries
        listed = self.list_notes()
        fresh = (tuple((path, mtime) for mtime, _, path in listed), versions)
        if entries is not None and fresh == stamps:
            self._cases = (now, stamps, entries)
            return entries
        # The notes in the order all_notes() gives them: an open note from outside the folder first,
        # then the folder's notes, then any other open notes from outside it.
        current = os.path.realpath(self.buf.path)
        sources = []  # (path, relative name, open buffer or None)
        in_folder = set()
        for mtime, rel, path in listed:
            real = os.path.realpath(path)
            in_folder.add(real)
            sources.append((path, rel, open_buffers.get(real) or (self.buf if real == current else None), mtime))
        if current not in in_folder:
            sources.insert(0, (self.buf.path, os.path.basename(self.buf.path), open_buffers.get(current) or self.buf, None))
        sources += [(b.path, os.path.basename(b.path), b, None) for real, b in open_buffers.items()
                    if real not in in_folder and real != current]
        scans, kept = getattr(self, "_case_scans", {}), {}
        keys = [(buf, buf.version) if buf else mtime for _, _, buf, mtime in sources]
        stale = {path for (path, _, _, _), key in zip(sources, keys)
                 if path not in scans or scans[path][0] != key}
        fetched = {path: lines for path, _, lines in self.all_notes(only=stale)} if stale else {}
        cases = {}
        for (path, rel, buf, mtime), key in zip(sources, keys):
            if path not in stale:
                hits = scans[path][1]
            elif buf:
                hits = scan_cases(buf.lines)
            elif path in fetched:
                hits = scan_cases(fetched[path])
            else:  # unreadable
                continue
            kept[path] = (key, hits)
            for i, start, length, name, cite in hits:
                c = cases.setdefault(name.lower(), {"name": name, "cite": "", "hits": [], "cites": {}})
                if cite:
                    if not c["cite"]:
                        c["cite"] = cite
                    c["cites"][cite] = c["cites"].get(cite, 0) + 1
                c["hits"].append((path, rel, i, start, length))
        self._case_scans = kept
        entries = []
        for c in sorted(cases.values(), key=lambda c: c["name"].lower()):
            c["best_cite"] = max(c["cites"], key=c["cites"].get) if c["cites"] else ""
            notes = len({h[1] for h in c["hits"]})
            label = f"{c['name']} {c['cite']}".strip() + f"   · {notes} note{'s' * (notes != 1)}"
            entries.append((label, c))
        self._cases = (now, fresh, entries)
        return entries

    def complete_case(self):
        """Complete a first party's name at the end of a word; leave other Tabs alone."""
        b = self.buf
        line, col = b.lines[b.cy], b.cx
        if line[col:].strip():
            return False
        before = line[:col]
        word = re.search(r"(?<![\w'’\-])([^\W\d_]+(?:['’\-][^\W\d_]+)*)$", before)
        if not word or sum(c.isalpha() for c in word.group()) < 3:
            return False
        if not re.match(_STOP, word.group().capitalize()) or word.group().lower() in (
                "for", "not", "with", "was", "are", "has", "its", "his", "her", "who", "any", "all", "may", "can"):
            return False
        comment = COMMENT_RE.search(line)
        if comment and comment.start() < col:
            return False
        if before.count("`") % 2 or before.rfind("[[") > before.rfind("]]"):
            return False
        if before.rfind("[^") > before.rfind("]"):
            return False
        prefix = word.group().lower().replace("’", "'")
        matches = [c for _, c in self.case_entries()
                   if c["name"].lower().replace("’", "'").startswith(prefix)]
        if not matches:
            return False
        matches.sort(key=lambda c: (-len(c["hits"]), c["name"].lower()))
        if len(matches) > 1:
            choice = self.pick("Complete case", lambda q: [
                (f"{c['name']} {c['best_cite']}".strip(), c) for c in matches
                if q.lower() in (c["name"] + " " + c["best_cite"]).lower()][:10],
                guide="Cancelling leaves what you typed.", enter="complete")
            if not choice:
                return True
        else:
            choice = matches[0]
        full = f"{choice['name']} {choice['best_cite']}".strip()
        b.checkpoint("case")
        b.lines[b.cy] = line[:word.start()] + full + line[col:]
        b.cx = word.start() + len(full)
        return True

    def case_index(self):
        case_entries = self.case_entries()
        statutes = authority_hub_entries(self.all_notes())["statutes"]
        statute_entries = []
        for s in statutes:
            n_notes = len({h[1] for h in s["hits"]})
            label = f"[Statute] {s['name']}   · {n_notes} note{'s' * (n_notes != 1)}"
            statute_entries.append((label, s))
        entries = list(case_entries) + statute_entries

        def build(query):
            words = query.lower().split()
            return [e for e in entries if all(w in e[0].lower() for w in words)]

        c = self.pick(f"Case index — {len(case_entries)} cases, {len(statute_entries)} statutes across all notes", build,
                      "No cases or statutes found yet. Case names like  Donoghue v Stevenson  are picked up automatically.",
                      enter="open")
        if not c:
            return
        open_lines = {os.path.realpath(b.path): b.lines for _, b in self.buffers()}
        lines_by_path = {p: open_lines.get(os.path.realpath(p), l) for p, _, l in self.all_notes()}
        for _, b in self.buffers():
            lines_by_path.setdefault(b.path, b.lines)
        hits = [h for h in c["hits"] if os.path.isfile(h[0]) and h[0] in lines_by_path
                and 0 <= h[2] < len(lines_by_path[h[0]])]
        if not hits:
            self.say("This case is no longer in the notes")
            return
        if len(hits) > 1:
            items = [(f"{rel}:{i + 1}   {self.snippet(lines_by_path[path][i], j, n)}", h)
                     for h in hits for path, rel, i, j, n in [h]]
            hit = self.pick(f"{c['name']} — where it's mentioned", lambda q: [
                it for it in items if q.lower() in it[0].lower()], enter="jump")
            if not hit:
                return
        else:
            hit = hits[0]
        path, _, i, j, _ = hit
        if not os.path.isfile(path):
            self.say("This note is no longer there")
            return
        self.goto(path, i, j, create=False)

    def revise(self):
        """Option+C / F7: revision cards from the case briefs and case bullets in this note, its
        folder or all notes. Cards due come first, then new ones; Esc ends with a summary."""
        here, cards, rel_here = os.path.realpath(self.buf.path), [], None
        for path, rel, lines in self.all_notes():
            if os.path.realpath(path) == here:
                rel_here = rel
            cards += note_cards(rel, lines)
        progress = load_progress()
        today = datetime.date.today().isoformat()
        folder = os.path.dirname(rel_here or "")
        scopes = [(f"This note: {rel_here}", "this note", lambda r: r == rel_here)]
        if folder:
            scopes.append((f"This folder: {folder}/", f"{folder}/", lambda r: r.startswith(folder + "/")))
        scopes.append(("All notes", "all notes", lambda r: True))
        items = []
        for label, name, wanted in scopes:
            mine = [c for c in cards if wanted(c["rel"])]
            queue = revision_queue(mine, progress, today)
            new = sum(c["id"] not in progress for c in queue)
            items.append((f"{label}   · {len(queue) - new} due, {new} new, {len(mine)} cards", (name, mine, queue)))
        choice = self.pick("Revision cards — what to revise", lambda q: [
            it for it in items if q.lower() in it[0].lower()],
            guide="Each case brief (^T) is a card, and so is a bullet that names a case and says something about it.",
            enter="revise")
        if not choice:
            return
        name, mine, queue = choice
        if not mine:
            self.say(f"No cards in {name} yet: write a case brief (^T), or a bullet naming a case", 10)
            return
        if not queue:
            try:
                when = min(progress[c["id"]]["due"] for c in mine)
                day = datetime.date.fromisoformat(when).strftime("%a %d %b")
            except (KeyError, TypeError, ValueError):  # a hand-edited or damaged progress file
                day = "later"
            self.say(f"Nothing due in {name}: the next card is due {day}", 10)
            return
        tally, failed, shown, top, done = {1: 0, 2: 0, 3: 0}, None, False, 0, 0
        while queue:
            card = queue[0]
            top = self.draw_card(card, shown, top, f"{name} · {done + 1} of {done + len(queue)}",
                                 card["id"] not in progress)
            key = self.get_key()
            if getattr(self, "_inbox_signal", False) or key is None:
                self._inbox_signal = False
                self._drain_modal_inbox(allow_nav=False)
            if key is None or key == curses.KEY_RESIZE:
                continue
            key = self.normalise(key)
            if isinstance(key, tuple) and key[0] == "inbox":
                self._drain_modal_inbox(allow_nav=False, max_seq=key[1])
                continue
            if key in ("esc", "\x03", "\x07", "\x11"):
                break
            if not shown:
                shown = key in ENTER or key == " "
                top = 0
            elif key in (curses.KEY_UP, curses.KEY_DOWN, curses.KEY_PPAGE, curses.KEY_NPAGE):
                top += {curses.KEY_UP: -1, curses.KEY_DOWN: 1, curses.KEY_PPAGE: -10, curses.KEY_NPAGE: 10}[key]
            elif key in ("1", "2", "3"):
                rating = int(key)
                rec = progress[card["id"]] = schedule(progress.get(card["id"]), rating, time.time())
                try:
                    progress = save_progress({card["id"]: rec})  # with any progress from other Macs
                except OSError as e:
                    failed = e.strerror or str(e)
                tally[rating] += 1
                queue.pop(0)
                if rating == 1:
                    queue.append(card)  # again: once more before the session ends
                shown, done = False, done + 1
        rated = sum(tally.values())
        msg = (f"Revised {rated} card{'s' * (rated != 1)}: {tally[3]} good, {tally[2]} hard, {tally[1]} again"
               if rated else "Revision ended: no cards rated")
        if queue:
            msg += f" · {len(queue)} left"
        if failed:
            _, left_x, _, width = self.pane.rect
            screen_width = self.scr.getmaxyx()[1]
            barw = width - (1 if left_x + width >= screen_width else 0)
            full = msg + " · PROGRESS NOT SAVED"
            short = "PROGRESS NOT SAVED; file left alone"
            if len(full) + 1 <= barw:
                msg = full
            elif len(short) + 1 <= barw:
                msg = short
            else:
                msg = "PROGRESS NOT SAVED"
        self.say(msg, 12)

    def draw_card(self, card, shown, top, where, new):
        """One revision card, full screen: the front, and the back once shown (wrapped, coloured
        like the note, scrolled from row `top`). Returns `top`, kept inside the back."""
        H, W = self.scr.getmaxyx()
        self.scr.erase()
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        if H < 6 or W < 20:
            self.put(0, 0, "Window too small"[:W - 1])
            self.refresh(note=False)
            return top
        width = max(10, min(MAX_TEXT_WIDTH, W - 3))

        def rows(line, bold=0):
            attrs = [a | bold for a in self.highlight(line)]
            starts = wrap_starts(line, width)
            return [(line, a, starts[k + 1] if k + 1 < len(starts) else len(line), attrs)
                    for k, a in enumerate(starts)]

        def show(y, row):
            line, a, e, attrs = row
            j = a
            while j < e:
                r = j
                while r < e and attrs[r] == attrs[j]:
                    r += 1
                self.put(y, 1 + j - a, line[j:r], attrs[j])
                j = r

        self.put(0, 1, f"Revision — {where}"[:W - 2], self.A["h1"])
        self.put(1, 1, (card["rel"] + (" · new card" if new else ""))[:W - 2], self.A["dim"])
        y = 3
        for row in rows(card["front"], curses.A_BOLD)[:max(1, H - 6)]:
            show(y, row)
            y += 1
        hints = [("Space", "Show the answer"), ("Esc", "End")]
        if shown:
            self.put(y, 1, "─" * width, self.A["dim"])
            y += 1
            back = [r for line in card["back"] for r in rows(line)]
            view = max(1, H - 1 - y)
            top = max(0, min(top, len(back) - view))
            for row in back[top:top + view]:
                show(y, row)
                y += 1
            hints = [("1", "Again"), ("2", "Hard"), ("3", "Good"), ("Esc", "End")]
            if len(back) > view:
                hints.insert(3, ("↑↓", "More"))
        x = 1
        for key, label in hints:  # like the editor's bottom bar: what fits
            if x + len(key) + len(label) + 2 >= W:
                break
            self.put(H - 1, x, key, self.A["key"])
            self.put(H - 1, x + len(key) + 1, label, self.A["dim"])
            x += len(key) + len(label) + 3
        self.refresh(note=False)
        return top

    def history_menu(self):
        b, h = self.buf, self.history
        if not h.ok:
            self.say("Version history needs git, which isn't installed")
            return
        if not h.rel(b.path):
            self.say("Version history only covers notes in the notes folder")
            return
        self.safe_save()
        h.snapshot(wait=True)  # so the list includes the latest version
        versions = h.versions(b.path)[:40]
        current = b.lines
        items = []
        for n, (commit, when, mac) in enumerate(versions):
            text = h.content(commit, b.path)
            if text is None:
                continue
            lines = text.split("\n")
            if len(lines) > 1 and lines[-1] == "":
                lines.pop()
            changed = sum(max(i2 - i1, j2 - j1) for tag, i1, i2, j1, j2 in
                          difflib.SequenceMatcher(None, lines, current, autojunk=False).get_opcodes() if tag != "equal")
            stamp = datetime.datetime.fromtimestamp(when).strftime("%a %d %b %H:%M")
            words = sum(len(l.split()) for l in lines)
            diff = "same as now" if not changed else f"{changed} line{'s' * (changed != 1)} different"
            where = f" · from {mac.replace('_', ' ')}" if mac else ""
            items.append((f"{stamp}   {words:,} words · {diff}{where}", (lines, stamp)))
        if not items:
            self.say("No earlier versions yet — snapshots are taken every few minutes while you work")
            return
        choice = self.pick("Version history of this note (^Z undoes a restore)", lambda q: [
            it for it in items if q.lower() in it[0].lower()], enter="restore")
        if choice:
            lines, stamp = choice
            b.checkpoint("restore")
            b.lines = lines[:] or [""]
            b.cy = min(b.cy, len(b.lines) - 1)
            b.cx = min(b.cx, len(b.lines[b.cy]))
            self.say(f"Restored the version from {stamp} · ^Z to undo", 8)

    def find(self, again=False):
        if not (again and self.search):
            text = self.prompt("Find: ", self.search)
            if not text:
                return
            self.search = text
        b, q = self.buf, self.search.lower()
        n = len(b.lines)
        for step in range(n + 1):
            i = (b.cy + step) % n
            line = b.lines[i].lower()
            j = line.find(q, b.cx + 1) if step == 0 else line.find(q)
            if j >= 0:
                wrapped = step > 0 and i <= b.cy
                b.cy, b.cx = i, j
                if wrapped:
                    self.say("Search wrapped to top")
                return
        self.say(f"“{self.search}” not found")

    # Find and replace
    def replace(self):
        """Option+R / F4: replace text in this note, in every note, or one match at a time."""
        b, sel = self.buf, self.selection()
        start = self.selected_text() if sel and sel[0][0] == sel[1][0] else self.search
        find = self.prompt("Replace: ", start)
        if not find:
            return
        repl = self.prompt(f"Replace “{clipped(find)}” with: ")
        if repl is None:
            return
        if repl == find:
            self.say("Nothing to change: that's the same text")
            return
        here = sum(line.count(find) for line in b.lines)
        notes = self.notes_containing(find)
        total = sum(n for _, _, _, n in notes)
        if not (here or total):
            self.say(f"“{find}” isn't in any note (capitals must match)", 6)
            return
        items = []
        if here:
            items.append((f"This note — {here:,} match{'es' * (here != 1)}", "note"))
        if total:
            items.append((f"All notes — {total:,} match{'es' * (total != 1)} in {len(notes)} "
                          f"note{'s' * (len(notes) != 1)}", "all"))
        if here:
            items.append(("One at a time in this note — y replace, n skip, a all remaining, Esc stop", "review"))
        instead = f"“{repl}”" if repl else "nothing"
        choice = self.pick(f"Replace “{find}” with {instead}", lambda q: [
            it for it in items if q.lower() in it[0].lower()], enter="choose")
        if choice == "note":
            n = self.replace_in_view(find, repl)
            self.search = repl  # the replacements are highlighted; Esc clears
            self.say(f"Replaced {n:,} in this note · ^Z undoes it", 8)
        elif choice == "all":
            self.replace_everywhere(find, repl, notes)
        elif choice == "review":
            self.replace_review(find, repl, instead)

    def notes_containing(self, find):
        """(path, name, buffer if open in a pane, matches) for each note with `find` in it. Notes open
        in a pane are read from there, unsaved changes included. Only .md / .txt notes, never hidden files."""
        open_bufs = {}
        for _, b in self.buffers():
            try:
                st = os.stat(b.path)
            except OSError:
                continue
            open_bufs[st.st_dev, st.st_ino] = b
        out, seen = [], set()
        for _, rel, path in self.list_notes():
            real = os.path.realpath(path)
            name = os.path.basename(real)
            if not is_note_name(name):  # links too
                continue
            try:
                st = os.stat(path)
                key = st.st_dev, st.st_ino
                if key in seen:
                    continue
                seen.add(key)
                buf = open_bufs.get(key)
                lines = buf.lines if buf is not None else read_note(path)[0]
            except OSError:
                continue
            n = sum(line.count(find) for line in lines)
            if n:
                out.append((path, rel, buf, n))
        return out

    def replace_in_view(self, find, repl):
        """Replace every match in the note in view, as one undo step. Cursors keep their place in the text."""
        b = self.buf
        lines, n = replace_lines(b.lines, find, repl)
        if not n:
            return 0
        b.checkpoint("replace")
        for p in self.panes():  # the same note in another pane: its cursor moves with the text too
            if p is not self.pane and p.buf is b and p.cy < len(b.lines):
                p.cx, p.anchor = moved_col(b.lines[p.cy], p.cx, find, repl), None
        b.cx = moved_col(b.lines[b.cy], b.cx, find, repl)
        b.lines = lines
        b.touch()  # checkpoint ran before the text changed; the caches must see these lines
        self.anchor = None
        return n

    def replace_everywhere(self, find, repl, notes):
        """Replace in every note. Notes open in a pane are changed there (^Z undoes it) and saved; the
        others are saved the way the editor saves, after a version history snapshot so ^R can restore them."""
        self.say("Replacing in all notes…", 60)
        self.draw()
        self.history._last_snapshot_tracked = None
        real_notes = os.path.realpath(NOTES_DIR)
        abs_notes = os.path.abspath(NOTES_DIR)
        extra_paths = []
        seen_extra = set()
        for path, _, buf, _ in notes:
            if buf is not None:
                continue
            trel = _notes_target_rel(path, real_notes)
            if trel is None:
                continue
            rel_orig = os.path.relpath(os.path.abspath(path), abs_notes).replace(os.sep, "/")
            if (os.path.islink(path) or rel_orig != trel) and trel not in seen_extra:
                if os.path.isfile(os.path.realpath(path)) and os.access(path, os.W_OK):
                    seen_extra.add(trel)
                    extra_paths.append(trel)
        self.history._extra_snapshot_paths = extra_paths or None
        try:
            backed_up = (not any(buf is None for _, _, buf, _ in notes)
                         or self.history.snapshot(wait=True))  # every note as it was, before anything changes
        finally:
            self.history._extra_snapshot_paths = None
        tracked = getattr(self.history, "_last_snapshot_tracked", None)
        tracked_by_lower = {}
        if tracked is not None:
            for tp in tracked:
                tracked_by_lower.setdefault(tp.casefold(), []).append(tp)
        panes = {id(b): p for p, b in self.buffers()}
        done, changed, problems = 0, 0, []
        for path, rel, buf, _ in notes:
            target_rel = None
            if buf is None:
                target_rel = _notes_target_rel(path, real_notes)
                if target_rel is None:
                    problems.append((f"{rel} — linked from outside the notes folder: open it to replace there", path))
                    continue
            if not os.access(path, os.W_OK):
                problems.append((f"{rel} — read-only: not changed", path))
                continue
            if buf is not None:
                with self.viewing(panes[id(buf)]):
                    n = self.replace_in_view(find, repl)
                    saved = self.save_if_dirty()
                if not saved:
                    problems.append((f"{rel} — couldn't be saved; the change is in its pane, not saved yet", path))
                    continue
                if os.path.realpath(buf.path) != os.path.realpath(path):
                    problems.append((f"Saved as a conflict copy: {rel} — merge “{os.path.basename(buf.path)}”",
                                     buf.path))
                    continue
            else:
                if not backed_up:
                    problems.append((f"{rel} — not changed: version history isn't working, so it couldn't "
                                     f"be kept first. Open the note to replace there", path))
                    continue
                if tracked is not None:
                    norm_trel = unicodedata.normalize("NFC", target_rel)
                    target_ok = norm_trel in tracked
                    if not target_ok:
                        real_target = os.path.realpath(path)
                        for tp in tracked_by_lower.get(norm_trel.casefold(), ()):
                            try:
                                if os.path.samefile(os.path.join(real_notes, tp), real_target):
                                    target_ok = True
                                    break
                            except OSError:
                                pass
                    if not target_ok:
                        problems.append((f"{rel} — not changed: version history did not record this file, "
                                         f"so it wasn't backed up. Open the note to replace there", path))
                        continue
                try:
                    note = Buffer(path)
                    if not saves_as_is(path, note):
                        problems.append((f"{rel} — not changed: it has tabs, Windows line endings or "
                                         f"another encoding. Open the note to replace there", path))
                        continue
                    note.lines, n = replace_lines(note.lines, find, repl)
                    conflict = note.save() if n else None  # atomic; never over a newer version
                except OSError as e:
                    problems.append((f"{rel} — not changed: {e.strerror or e}", path))
                    log(f"replace: couldn't write {rel}: {e}")
                    continue
                if conflict:  # changed on another Mac this very moment: it's left as it was
                    problems.append((f"{rel} — changed elsewhere meanwhile, so left as it was; the replaced "
                                     f"version is “{os.path.basename(note.path)}”", path))
                    continue
            done += n
            changed += n > 0
        if done:
            self.search = repl  # the replacements are highlighted; Esc clears
            self._cases = (0.0, None, None)
            self._case_scans = {}
        summary = f"Replaced {done:,} in {changed} note{'s' * (changed != 1)}"
        self.say(summary + " · ^Z undoes it in an open note; ^R restores an earlier version of the others", 10)
        if problems:
            path = self.pick(f"{summary} — {len(problems)} to check",
                             lambda q: [it for it in problems if q.lower() in it[0].lower()], enter="open")
            if path:
                self.goto(path, 0)
            self.say(f"{summary} · {len(problems)} to check", 10)

    def replace_review(self, find, repl, instead):
        """One match at a time in this note: y replaces it, n skips it, a replaces it and all the rest,
        Esc stops. Whatever is replaced is one undo step."""
        b = self.buf
        total = sum(line.count(find) for line in b.lines)
        home, search = (b.cy, b.cx), self.search
        self.search = ""  # only the match in question stands out (selected)
        i, j, seen, done, end = 0, 0, 0, 0, None
        while True:
            j = b.lines[i].find(find, j)
            while j < 0 and i + 1 < len(b.lines):
                i += 1
                j = b.lines[i].find(find)
            if j < 0:
                break
            seen += 1
            self.anchor, b.cy, b.cx = (i, j), i, j + len(find)  # the view moves to it
            key = self.ask(f"({seen} of {max(seen, total)}) y replace · n skip · a all · Esc stop · "
                           f"with {instead}", "yna")  # the keys first: a narrow pane cuts the end
            if key is None:
                break
            if key == "n":
                j += len(find)
                continue
            if not done:  # one undo step for all of it, which goes back to where the cursor was
                b.cy, b.cx = home
                b.checkpoint("replace")
            line = b.lines[i]
            if key == "a":
                done += line[j:].count(find) + sum(l.count(find) for l in b.lines[i + 1:])
                b.lines[i] = line[:j] + line[j:].replace(find, repl)
                b.lines[i + 1:] = [l.replace(find, repl) for l in b.lines[i + 1:]]
                b.touch()  # one undo step covers every match; each edit still refreshes the caches
                end = (i, j + len(repl))
                break
            b.lines[i] = line[:j] + repl + line[j + len(find):]
            b.touch()
            done += 1
            j += len(repl)
            end = (i, j)
        self.anchor = None
        b.cy, b.cx = end or home
        self.search = repl if done else search
        self.say(f"Replaced {done:,} of {total:,}" + (" · ^Z undoes them all" if done else ""), 8)

    def ask(self, question, keys):
        """The note, with a question on the bottom line: one of `keys` (lower case), or None for Esc."""
        while True:
            self.draw(refresh=False)
            H, W = self.scr.getmaxyx()
            self.scr.move(H - 1, 0)
            self.scr.clrtoeol()
            self.put(H - 1, 1, question[:W - 2], self.A["h"])
            self.refresh()
            k = self.get_key()
            if getattr(self, "_inbox_signal", False) or k is None:
                self._inbox_signal = False
                self._drain_modal_inbox(allow_nav=False)
            if k is None or k == curses.KEY_RESIZE:
                continue
            if k == "\x1b":
                r = self.read_escape()
                if r is None:
                    return None
                if r[0] == "inbox":
                    self._drain_modal_inbox(allow_nav=False, max_seq=r[1])
                continue  # a click or a paste: not an answer
            if k in ("\x03", "\x07", "\x11"):
                return None
            if isinstance(k, str) and k.lower() in keys:
                return k.lower()

    def outline(self):
        entries, seen = [], set()
        for i, line in enumerate(self.buf.lines):
            m = HEADING_RE.match(line)
            if m:
                entries.append(("  " * (len(m.group(1)) - 1) + line[m.end():].strip(), (i, 0)))
                continue
            for cm in CASE_RE.finditer(line):
                name = cm.group()
                if name not in seen:
                    seen.add(name)
                    entries.append(("      ⚖  " + name, (i, cm.start())))

        def build(query):
            words = query.lower().split()
            return [e for e in entries if all(w in e[0].lower() for w in words)]

        target = self.pick("Outline — headings and cases in this note", build,
                           "No headings or cases found yet.", enter="jump")
        if target:
            self.buf.cy, self.buf.cx = target

    def command_palette(self):
        actions = [
            ("Open note…", "Notes", "^O", "\x0f"),
            ("New note…", "Notes", "^N", "\x0e"),
            ("Save note", "Notes", "^S", "\x13"),
            ("Search all notes…", "Search", "^P", "\x10"),
            ("Case index…", "Search", "^B", "\x02"),
            ("Outline (headings & cases)…", "Search", "^L", "\x0c"),
            ("Find in note…", "Search", "^F", "\x06"),
            ("Find and replace…", "Search", "Option+R", "replace"),
            ("Check OSCOLA…", "Study", "Option+K", "oscola"),
            ("Insert footnote", "Writing", "Option+N", "footnote"),
            ("Renumber footnotes", "Writing", "", "renumber-footnotes"),
            ("Check IRAC structure…", "Study", "", "check-irac"),
            ("Open to-dos…", "Study", "Option+J", "todos"),
            ("Revision cards…", "Study", "Option+C", "cards"),
            ("Exam / essay timer…", "Study", "Option+X", "exam"),
            ("Export Case & Statute Matrix…", "Study", "", "export-matrix"),
            ("Export Exam Attack Sheet…", "Study", "", "export-attack-sheet"),
            ("Insert template…", "Writing", "^T", "\x14"),
            ("Notes linking here…", "Writing", "Option+L", "links"),
            ("Abbreviations…", "Writing", "Option+A", "abbreviations"),
            ("Spelling & dictionary", "Writing", "^W", "\x17"),
            ("Highlight word or selection", "Writing", "Option+H", "highlight"),
            ("Version history…", "Notes", "^R", "\x12"),
            ("Export Word / PDF…", "Notes", "Option+E", "export"),
            ("Themes…", "View", "Option+T", "themes"),
            ("Split side by side", "Panes", "Option+D", "split-right"),
            ("Split top and bottom", "Panes", "Option+Shift+D", "split-down"),
            ("Next pane", "Panes", "Option+O", "next-pane"),
            ("Close pane", "Panes", "Option+W", "close-pane"),
            ("New tab…", "Tabs", "Cmd+T" if REPORT_TABS else "", "new-tab"),
            ("Close tab", "Tabs", "Cmd+Shift+W" if REPORT_TABS else "", "close-tab"),
            ("Next tab", "Tabs", "Ctrl+Tab", "next-tab"),
            ("Previous tab", "Tabs", "Ctrl+Shift+Tab", "prev-tab"),
            ("Pin / unpin tab", "Tabs", "", "pin-tab"),
            ("Duplicate tab", "Tabs", "", "duplicate-tab"),
            ("Close other tabs", "Tabs", "", "close-other-tabs"),
            ("Help & shortcuts", "Help", "^G", "\x07"),
            ("Save and quit", "Notes", "^Q", "\x11"),
        ]

        def build(query):
            ranked = []
            for idx, (title, category, shortcut, action_key) in enumerate(actions):
                score = palette_match_score(query, title, category, shortcut)
                if score is None:
                    continue
                label = f"{category}: {title}" + (f"  [{shortcut}]" if shortcut else "")
                ranked.append((score if query.strip() else (0, -idx, ""), label, action_key))
            if query.strip():
                ranked.sort(key=lambda item: item[0], reverse=True)
            return [(label, action_key) for _, label, action_key in ranked]

        choice = self.pick("Command palette", build, "No matching commands.", enter="run")
        if choice is not None:
            if choice == "\x11":
                self.queued.append("\x11")
            else:
                self._handle(choice)

    def insert_template(self):
        choice = self.pick("Insert template", lambda q: [
            (name, lines) for name, lines in TEMPLATES if q.lower() in name.lower()], enter="insert")
        if not choice:
            return
        b = self.buf
        today = datetime.date.today().strftime("%a %d %B %Y")
        lines = [l.replace("{date}", today) for l in choice]
        b.checkpoint("template")
        if b.lines[b.cy].strip():
            b.lines[b.cy + 1:b.cy + 1] = [""] + lines
            b.cy += 2
        else:
            b.lines[b.cy:b.cy + 1] = lines
        b.cx = len(b.lines[b.cy])
        self.say("Type the heading, then ↓ to fill in each line")

    def new_note(self):
        name = self.prompt("New note (Folder/Name makes the folder, e.g. Contract/Offer): ")
        if not name or not name.strip("/ "):
            return
        try:
            self.open(note_path(name))
        except ValueError as e:
            self.say(str(e), 6)

    # Links between notes
    def link_targets(self, fresh=False):
        """link_index() of every note, listed again at most every few seconds: it decides which
        links show as broken, so a change re-colours them."""
        when, index = self._links
        if fresh or index is None or time.time() - when > 5:
            new = link_index(rel for _, rel, _ in self.list_notes())
            if new != index:
                self._hl.clear()
            self._links = (time.time(), new)
        return self._links[1]

    def link_at(self):
        """The [[link]] under the cursor (or just before it) as a match, or None."""
        b, before = self.buf, None
        for m in LINK_RE.finditer(b.lines[b.cy]):
            if m.start() <= b.cx < m.end():
                return m
            if m.end() == b.cx:
                before = m
        return before

    def link_hint(self):
        """The status bar on a link: where it goes, or that the note doesn't exist yet."""
        m = self.link_at()
        if not m:
            return None
        target, found = m.group(1).strip(), link_matches(m.group(1), self.link_targets())
        if len(found) == 1:
            return f"→ {link_name(found[0])}   Option+L opens it"
        if found:
            return f"{len(found)} notes are called “{target}”   Option+L to choose"
        return f"No note “{target}” yet   Option+L creates it"

    def link_picker(self):
        """[[ typed: pick the note to link to; Enter writes its name and the closing ]]."""
        names = [n for n in (link_name(rel) for _, rel, _ in self.list_notes())
                 if not any(c in n for c in "#|[]")]  # a link can't hold these, so these notes can't be linked

        def build(query):
            words = query.lower().split()
            items = [(n, n) for n in names if all(w in n.lower() for w in words)]
            name = query.strip().strip("/")
            if name and name.lower() not in (n.lower() for n in names):
                items.append((f"+ Link to “{name}”, a note you haven't written yet (Option+L on it creates it)", name))
            return items

        choice = self.pick("Link to a note", build, "No notes yet. Type a name to link to a note you'll write later.",
                           guide="Writes the link, e.g. [[Tort/Negligence]]; add #Heading to go to a heading. "
                                 "Cancelling leaves the [[ as typed.", enter="insert")
        if choice:
            self.buf.insert(choice + "]]", kind="link")

    def links(self):
        """Option+L: on a [[link]], open the note it links to (or offer to make it); elsewhere,
        list the notes that link to this one."""
        m = self.link_at()
        if not m:
            self.backlinks()
            return
        target, heading = m.group(1).strip(), (m.group(2) or "").strip()
        found = link_matches(target, self.link_targets(fresh=True))
        if not found:  # like ^N, with the name filled in
            name = self.prompt(f"No note “{clipped(target)}” yet. New note: ", target)
            if not name or not name.strip("/ "):
                return
            try:
                path = note_path(name)
            except ValueError as e:
                self.say(str(e), 6)
                return
            if self.open(path):
                self.link_targets(fresh=True)  # the link isn't broken any more
            return
        rel = found[0] if len(found) == 1 else self.pick(
            f"{len(found)} notes are called “{target}”: which one? (write [[Folder/{target}]] to say)",
            lambda q: [(link_name(r), r) for r in found if q.lower() in r.lower()], enter="open")
        if not rel:
            return
        path = os.path.join(NOTES_DIR, rel)
        if os.path.realpath(path) != os.path.realpath(self.buf.path):
            if not self.open(path):
                return
        elif not heading:
            self.say("That link is to this note")
        if heading:
            self.goto_heading(heading)

    def goto_heading(self, heading):
        """The heading a [[Note#Heading]] link names: the same text (any case), else the first containing it."""
        b, want = self.buf, " ".join(heading.split()).lower()
        heads = []
        for i, line in enumerate(b.lines):
            m = HEADING_RE.match(line)
            if m:
                heads.append((i, " ".join(line[m.end():].strip(" #").split()).lower()))
        for i, text in [h for h in heads if h[1] == want] + [h for h in heads if want in h[1]]:
            b.cy, b.cx = i, 0
            return
        self.say(f"No heading “{heading}” in this note")

    def backlinks(self):
        """Notes linking here: every [[link]] in any note that leads to this one. Enter goes to it."""
        notes, me = self.all_notes(), os.path.realpath(self.buf.path)
        mine = next((rel for path, rel, _ in notes if os.path.realpath(path) == me), None)
        if not mine or not inside_notes(self.buf.path):
            self.say("Only notes in the notes folder can be linked to")
            return
        index = link_index(rel for _, rel, _ in notes)
        items = []
        seen_lines = set()
        for path, rel, lines in notes:
            for i, line in enumerate(lines):
                if "[[" not in line:
                    continue
                for m in LINK_RE.finditer(line):
                    if link_matches(m.group(1), index) == [mine]:
                        seen_lines.add((os.path.realpath(path), i))
                        items.append((f"{rel}:{i + 1}   {self.snippet(line, m.start(), len(m.group()))}",
                                      (path, i, m.start())))
        # Implicit mentions of any case or statute named in this note's title or headings
        featured = set()
        probe_lines = [link_name(mine)] + [l for l in self.buf.lines if HEADING_RE.match(l)]
        for probe in probe_lines:
            clean = COMMENT_RE.sub("", probe)
            for m in CASE_RE.finditer(clean):
                featured.add(("case", re.sub(r"\bv\.(?=\s)", "v", " ".join(m.group().split())).lower().replace("’", "'")))
            for m in STATUTE_RE.finditer(clean):
                featured.add(("statute", " ".join(m.group().split()).lower().replace("’", "'")))
        if featured:
            for path, rel, lines in notes:
                if os.path.realpath(path) == me:
                    continue
                for i, line in enumerate(lines):
                    if (os.path.realpath(path), i) in seen_lines:
                        continue
                    clean = COMMENT_RE.sub("", line)
                    matched = None
                    for m in CASE_RE.finditer(clean):
                        key = ("case", re.sub(r"\bv\.(?=\s)", "v", " ".join(m.group().split())).lower().replace("’", "'"))
                        if key in featured:
                            matched = m
                            break
                    if not matched:
                        for m in STATUTE_RE.finditer(clean):
                            key = ("statute", " ".join(m.group().split()).lower().replace("’", "'"))
                            if key in featured:
                                matched = m
                                break
                    if matched:
                        seen_lines.add((os.path.realpath(path), i))
                        items.append((f"[implicit] {rel}:{i + 1}   {self.snippet(line, matched.start(), len(matched.group()))}",
                                      (path, i, matched.start())))
        count = len({it[1][0] for it in items})
        choice = self.pick(f"Notes linking here — {count} note{'s' * (count != 1)} link to {link_name(mine)}",
                           lambda q: [it for it in items if all(w in it[0].lower() for w in q.lower().split())],
                           f"No notes link here yet. To link to this one, type [[ in another note and pick {link_name(mine)}.",
                           enter="open")
        if choice:
            self.goto(*choice)

    # Selection, clipboard, mouse
    def selection(self):
        """((line, col), (line, col)) in order, or None when nothing is selected."""
        if self.anchor is None:
            return None
        b = self.buf
        ay = min(self.anchor[0], len(b.lines) - 1)
        a, c = (ay, min(self.anchor[1], len(b.lines[ay]))), (b.cy, b.cx)
        if a == c:
            return None
        return (a, c) if a < c else (c, a)

    def edit_abbreviations(self):
        """Option+A: your list of abbreviations in a pane beside the note (below it when the pane is
        narrow), ending with suggestions from the shorthand your notes already use. With a phrase
        selected, a new line for it waits for you to type its short form. Saving it applies it."""
        tut = bool(getattr(self, "tutorial_mode", False) or TUTORIAL_MODE)
        if tut and (os.path.islink(ABBREV_FILE) or not _tutorial_path_safe(ABBREV_FILE, NOTES_DIR)):
            self.say("Tutorial mode cannot edit abbreviations outside the tutorial folder", 6)
            return
        phrase = self.selected_text().strip() if self.selection() else ""
        if "\n" in phrase or len(phrase) > 80:
            phrase = ""
        self.anchor = None
        same = lambda path: os.path.realpath(path) == os.path.realpath(ABBREV_FILE)
        there = [p for p in self.panes() if p is not self.pane and p.buf and same(p.buf.path)]
        if there:
            self.activate(there[0])
        elif not same(self.buf.path):
            if not os.path.exists(ABBREV_FILE) or not any(same(b.path) for _, b in self.buffers()):
                try:  # refresh the suggestions, unless the list is open with changes of yours
                    try:
                        text = _safe_read_text(ABBREV_FILE, tutorial=tut, root=NOTES_DIR)
                    except FileNotFoundError:
                        text = ""
                    suggested = abbreviation_suggestions([lines for _, _, lines in self.all_notes()],
                                                         self.abbreviations)
                    new = abbreviations_text(text, suggested)
                    if new != text:
                        target = ABBREV_FILE if tut else os.path.realpath(ABBREV_FILE)
                        _atomic_write_text(
                            target,
                            new,
                            prefix=".abbrev-",
                            suffix=".tmp",
                            fsync=True,
                            tutorial=tut,
                        )
                except UnicodeError:
                    pass  # not UTF-8: opened as it is, suggestions left alone
                except OSError as e:
                    self.say(f"Couldn't open your abbreviations ({e.strerror or e})", 8)
                    return
            if not (self.split("v", ABBREV_FILE) or self.split("h", ABBREV_FILE)):
                note = self.buf.path
                if self.open(ABBREV_FILE):  # no room for a second pane: here instead, ^O goes back
                    self.say(f"No room for a second pane, so the list is here: ^S applies it, "
                             f"^O goes back to {os.path.basename(note)}", 12)
                    if not phrase:
                        return
        b = self.buf
        if not same(b.path):
            return
        if phrase:
            end = next((i for i, line in enumerate(b.lines) if line.startswith(SUGGESTED_MARK)), len(b.lines))
            while end > 1 and not b.lines[end - 1].strip():
                end -= 1
            b.cy, b.cx = max(end - 1, 0), len(b.lines[max(end - 1, 0)])
            b.insert(f"\n = {phrase}", kind="paste")
            b.cx = 0
            back = "Option+W closes this pane" if len(self.panes()) > 1 else "^O goes back to your note"
            self.say(f"Type the short form for “{clipped(phrase)}”, then ^S. {back}", 12)
        elif abbreviation_rejects():
            self.say("Not used: " + "; ".join(abbreviation_rejects()), 15)
        else:
            self.say("SHORT = Long form, one per line; ^S applies them. Option+W closes this pane", 10)

    def selected_text(self):
        (y1, x1), (y2, x2) = self.selection()
        lines = self.buf.lines
        if y1 == y2:
            return lines[y1][x1:x2]
        return "\n".join([lines[y1][x1:], *lines[y1 + 1:y2], lines[y2][:x2]])

    def delete_selection(self):
        (y1, x1), (y2, x2) = self.selection()
        b = self.buf
        b.checkpoint("cut")
        b.lines[y1:y2 + 1] = [b.lines[y1][:x1] + b.lines[y2][x2:]]
        b.cy, b.cx = y1, x1
        self.anchor = None

    def folder_notes(self, folder):
        """[(name, lines), ...] for every note in folder, by name.
        A note open in a pane is taken as it is on screen, including edits not saved yet."""
        live = {}
        order_live = []
        if self.buf:
            rk = os.path.realpath(self.buf.path)
            live[rk] = self.buf
            order_live.append(rk)
        for _, b in self.buffers():
            rk = os.path.realpath(b.path)
            if rk not in live:
                live[rk] = b
                order_live.append(rk)
        notes = []
        seen_real = set()
        for name, path in notes_in_folder(self.list_notes(), folder):
            rk = os.path.realpath(path)
            if rk in seen_real:
                continue
            seen_real.add(rk)
            b = live.get(rk)
            if b is not None:
                lines = b.lines
            else:
                try:
                    lines = read_note(path)[0]
                except OSError:
                    continue
            notes.append((name, lines))
        folder_norm = folder.replace(os.sep, "/").strip("/")
        prefix = folder_norm + "/"
        for rk in order_live:
            if rk in seen_real:
                continue
            b = live[rk]
            if not inside_notes(b.path) or os.path.basename(b.path).startswith("."):
                continue
            rel = os.path.relpath(b.path, NOTES_DIR).replace(os.sep, "/")
            if rel.startswith(prefix):
                seen_real.add(rk)
                notes.append((pack_note_name(rel, folder_norm), b.lines))
        return sorted(notes, key=lambda it: _natural_sort_key(it[0]))

    def _write_markdown_export(self, name, content, label):
        self.safe_save()
        try:
            def render(tmp):
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write(content)
            out, reason = write_export(name, "md", render)
            self.say(os.path.basename(out) + " saved" + (": " + reason if reason else ""), 10)
            log(f"exported {label}")
            return out
        except (ExportError, OSError) as e:
            self.say(f"Export failed: {e}", 12)
            return None

    def export_authority_matrix(self):
        """Export a Case & Statute Matrix across all notes to Markdown."""
        notes = self.all_notes()
        md = authority_matrix_markdown(notes)
        return self._write_markdown_export("Case and Statute Matrix", md, "authority matrix")

    def export_attack_sheet(self):
        """Condense highlights, rules/ratios, and authorities from the active folder or all notes."""
        folder = note_folder(self.buf.path)
        if folder:
            notes = self.folder_notes(folder)
            if not notes:
                self.say(f"No notes in {folder}", 8)
                return None
            safe_folder = pack_folder_name(folder)
            md = condense_attack_sheet(notes, title=f"{safe_folder} Exam Attack Sheet", strip_ext=False)
            return self._write_markdown_export(f"{safe_folder} Attack Sheet", md, f"{safe_folder} attack sheet")
        notes = [(rel, lines) for _, rel, lines in self.all_notes()]
        md = condense_attack_sheet(notes, title="Exam Attack Sheet")
        return self._write_markdown_export("Exam Attack Sheet", md, "attack sheet")

    def export(self):
        formats = (
            ("Word document (.docx) — footnotes stay footnotes", ("docx", False)),
            ("PDF (A4, Times 12, footnotes as endnotes)", ("pdf", False)),
            ("Word (.docx) with tables of cases and legislation — for essays", ("docx", True)),
            ("PDF with tables of cases and legislation — for essays", ("pdf", True)),
        )
        folder = note_folder(self.buf.path)
        items = list(formats)
        label = f"Revision pack: every note in {folder}" if folder else ""
        if folder:
            items.append((label, ("pack",)))
        items.append(("Case & Statute Matrix (.md) — every note", ("matrix",)))
        items.append(("Exam Attack Sheet (.md) — condensed rules & highlights", ("attack",)))
        # At 40 columns a long folder is cut off the row, so the guide (which wraps) repeats it.
        guide = label if len(label) > 38 else ""
        choice = self.pick("Export this note — saved to " + EXPORT_DIR.replace(os.path.expanduser("~"), "~", 1),
                           lambda q: [it for it in items if q.lower() in it[0].lower()], guide=guide, enter="export")
        if not choice:
            return
        if choice[0] == "matrix":
            self.export_authority_matrix()
            return
        if choice[0] == "attack":
            self.export_attack_sheet()
            return
        notes = None
        if choice[0] == "pack":
            choice = self.pick(label, lambda q: [it for it in formats if q.lower() in it[0].lower()],
                               guide="Word or PDF. “With tables” is one table of cases and one of legislation, for every note.", enter="export")
            if not choice:
                return
            notes = self.folder_notes(folder)
            if not notes:
                self.say(f"No notes in {folder}", 8)
                return
        fmt, tables = choice
        self.safe_save()
        self.say("Exporting…", 30)
        self.draw()
        try:
            if notes is None:
                out, reason = export_note(self.buf.path, self.buf.lines, fmt, tables, details=True)
                none = tables and not any(authorities(self.buf.lines).values())
                what = os.path.basename(self.buf.path)
            else:
                out, reason = export_revision_pack(folder, notes, fmt, tables, details=True)
                found = authorities([line for _, lines in notes for line in lines])
                none = tables and not any(found.values())
                what = folder + " revision pack"
            self.say(os.path.basename(out) + " saved" + (": " + reason if reason else "")
                     + (" (no cases or legislation found for the tables)" if none else ""), 10)
            log(f"exported {what} as {fmt}{' with tables' * tables}")
        except (ExportError, OSError, subprocess.SubprocessError) as e:
            self.say(f"Export failed: {e}", 12)

    def indent_selection(self, direction):
        """Indent (1) or outdent (-1) every selected line by two spaces, keeping the selection.
        A selection ending at the start of a line doesn't include that line; blank lines stay blank."""
        (y1, x1), (y2, x2) = self.selection()
        last = y2 - 1 if x2 == 0 and y2 > y1 else y2
        b = self.buf
        b.checkpoint("indent")
        shift = {}
        for y in range(y1, last + 1):
            line = b.lines[y]
            if direction > 0:
                if line.strip():
                    b.lines[y], shift[y] = "  " + line, 2
            else:
                n = min(2, len(line) - len(line.lstrip(" ")))
                b.lines[y], shift[y] = line[n:], -n

        def moved(y, x):  # a point at the start of a line stays there, so whole lines stay selected
            return (y, x) if x == 0 else (y, max(0, x + shift.get(y, 0)))
        self.anchor = moved(*self.anchor)
        b.cy, b.cx = moved(b.cy, b.cx)
        self.want_x = None

    def toggle_highlight(self):
        """==highlight== the selection, or the word under the cursor; again to remove it."""
        b = self.buf
        if not self.selection():
            line = b.lines[b.cy]
            span = self.word_at(b.cy, b.cx) or (self.word_at(b.cy, b.cx - 1) if b.cx else None)
            if not span:
                self.say("Select some text (or put the cursor on a word) to highlight it", 4)
                return
            self.anchor, b.cx = (b.cy, span[0]), span[1]
        (y1, x1), (y2, x2) = self.selection()
        first, last = b.lines[y1], b.lines[y2]
        b.checkpoint("highlight")
        if first[max(0, x1 - 2):x1] == "==" and last[x2:x2 + 2] == "==":  # already highlighted: remove
            b.lines[y2] = last[:x2] + last[x2 + 2:]
            line = b.lines[y1]
            b.lines[y1] = line[:x1 - 2] + line[x1:]
            self.anchor = (y1, x1 - 2)
            b.cy, b.cx = y2, x2 - (2 if y1 == y2 else 0)
        else:
            b.lines[y2] = last[:x2] + "==" + last[x2:]
            line = b.lines[y1]
            b.lines[y1] = line[:x1] + "==" + line[x1:]
            self.anchor = (y1, x1 + 2)
            b.cy, b.cx = y2, x2 + (2 if y1 == y2 else 0)
        self.want_x = None

    def wrap_selection(self, mark):
        (y1, x1), (y2, x2) = self.selection()
        b = self.buf
        b.checkpoint("wrap")
        b.lines[y2] = b.lines[y2][:x2] + mark + b.lines[y2][x2:]
        b.lines[y1] = b.lines[y1][:x1] + mark + b.lines[y1][x1:]
        self.anchor = (y1, x1 + 1)  # select the same words, now inside the marks
        b.cy, b.cx = y2, x2 + (1 if y1 == y2 else 0)
        self.want_x = None

    def copy(self, cut=False):
        b = self.buf
        if self.selection():
            text = self.selected_text()
        else:  # nothing selected: the whole line
            text = b.lines[b.cy] + "\n"
        self.clip_text = text
        where = "clipboard" if clipboard_set(text) else "editor clipboard"
        if not cut:  # flash what was copied green (a whole line isn't selected, so typing can't replace it)
            span = self.selection() or ((b.cy, 0), (b.cy, len(b.lines[b.cy])))
            self.flash = (span[0], span[1], time.time() + 0.7)
        words = len(text.split())
        if cut:
            if self.selection():
                self.delete_selection()
            else:
                b.cut_line()
        what = f"{words} word{'s' * (words != 1)}" if words else "it"
        self.say(f"✓ {'Cut' if cut else 'Copied'} {what} to the {where}" + ("" if cut else " — paste with ^V or ⌘V"), 5)

    def paste_clipboard(self):
        text = clipboard_get()
        self.paste_text(text if text is not None else getattr(self, "clip_text", ""))

    def expand_abbreviation(self):
        """A word just finished by typing: expand it if it's an abbreviation (^Z undoes it)."""
        b = self.buf
        done = expand_abbreviation(b.lines[b.cy], b.cx, self.abbreviations)
        if done:
            b.checkpoint("expand")
            b.lines[b.cy], b.cx = done

    def paste_text(self, raw):
        """Paste (⌘V or ^V): a table from Word becomes a Markdown table on its own lines."""
        b = self.buf
        table = table_from_text(raw)
        if table:
            before = b.lines[b.cy][:b.cx]
            b.insert(("\n\n" if before.strip() else "") + table + "\n", kind="paste")
            rows = table.count("\n") - 1
            self.say(f"Pasted a table: {rows} row{'s' * (rows != 1)} (exports to Word as a real table)", 6)
            return
        text = clean_text(raw)
        if text:
            b.insert(text, kind="paste")

    def screen_to_buf(self, y, x):
        if not self.row_map or not 0 <= y < self.rows:
            return None
        if y >= len(self.row_map):  # below the text: end of the last line
            i = self.row_map[-1][0]
            return i, len(self.buf.lines[i])
        i, a, e, last, off = self.row_map[y]
        return i, min(a + max(0, x - self.left - off), e if last else max(a, e - 1))

    def mouse(self, button, x, y, pressed):
        """Click places the cursor, drag selects, Shift+click extends, wheel scrolls.
        Returns True to keep the selection."""
        if self.resizing is not None:  # dragging a pane border
            if button & 32:
                self.resizing.drag_to(y, x)
            elif not pressed:
                self.resizing = None
            return self.anchor is not None
        if pressed and not button & (3 | 32 | 64):
            for kind, node, by, bx, size in self.borders:
                if (kind == "v" and x == bx and by <= y < by + size) or \
                        (kind == "h" and y == by and bx <= x < bx + size):
                    self.resizing = node  # grabbed a border: drag to resize
                    return self.anchor is not None
        if self.tab_row is not None and y == self.tab_row:
            if pressed and not (button & (3 | 32 | 64)):
                for sx0, sx1, idx in self._tab_clicks:
                    if sx0 <= x < sx1:
                        self.switch_tab(idx)
                        break
            return self.anchor is not None
        if self.tutorial and not self.tutorial.dismissed and self.tutorial_row is not None and y == self.tutorial_row:
            if pressed and not (button & (3 | 32 | 64)):
                _, W = self.scr.getmaxyx()
                if x >= max(0, W - 9):
                    self.tutorial.dismissed = True
            return self.anchor is not None
        pane = self.pane_at(y, x)
        if pane is None:
            return self.anchor is not None
        if pane is not self.pane:
            self.activate(pane)  # clicking or scrolling a pane makes it the active one
        y -= pane.rect[0]
        b = self.buf
        if button & 64:  # wheel (64 up, 65 down): move the view only, the cursor stays put
            self.scroll_view(3 if button & 1 else -3)
            return self.anchor is not None
        if button & 3 == 2 and pressed and not button & 32:  # right-click: the context menu
            pos = self.screen_to_buf(y, x)
            sel = self.selection()
            if pos and not (sel and sel[0] <= pos <= sel[1]):
                self.anchor = None  # outside the selection: the menu is about what's under the mouse
                b.cy, b.cx = pos
            self.context_menu(y + pane.rect[0], x)
            return self.anchor is not None
        if button & 3:  # middle button, and the right button's release: ignore
            return self.anchor is not None
        pos = self.screen_to_buf(y, x)
        if pos is None:
            return self.anchor is not None
        if button & 32:  # dragging with the button held
            self.hold_selection = False
            b.cy, b.cx = pos
            return True
        if pressed:
            if button & 4:  # Shift+click extends the selection
                self.anchor = self.anchor or (b.cy, b.cx)
                b.cy, b.cx = pos
                return True
            now, (t, p, n) = time.time(), self.last_click
            n = n + 1 if now - t < 0.4 and p and p[0] == pos[0] and abs(p[1] - pos[1]) <= 1 else 1
            self.last_click = (now, pos, n)
            if n >= 2:  # double click: a word (or a whole case name); triple: the line
                span = self.word_at(*pos) if n == 2 else (0, len(b.lines[pos[0]]))
                if span:
                    self.anchor = (pos[0], span[0])
                    b.cy, b.cx = pos[0], span[1]
                    self.hold_selection = True
                    return True
            self.anchor = pos
            b.cy, b.cx = pos
            return True
        if self.hold_selection:  # release after a double or triple click
            self.hold_selection = False
            return True
        b.cy, b.cx = pos  # released
        return self.anchor is not None and self.anchor != pos

    def context_menu(self, sy, sx):
        """Right-click: a small menu at the mouse. On a misspelt word, its fixes come first."""
        b, sel = self.buf, self.selection()
        items = []  # (label, shortcut, action), or None for a line
        typo = next(((a, e) for a, e in self.misspelt(b.lines[b.cy]) if a <= b.cx < e), None)
        if typo and not sel:
            word = b.lines[b.cy][typo[0]:typo[1]]
            guesses = self.speller.suggestions(word)
            if guesses is None:
                guesses = self.speller.guesses[word] = ((self.speller.call("suggest", word) or {}).get("words") or [])[:10]
            items += [(g, "", ("spell", typo, g)) for g in guesses[:5]]
            items += [(f"Add “{word}” to dictionary", "", ("learn", word)),
                      (f"Ignore “{word}”", "", ("ignore", word)), None]
        if sel:
            items += [command_item("\x18"), command_item("\x03"), command_item("\x16"), None,
                      ("Highlight", "=", ["="]), ("Italic", "*", ["*"]), ("Bold", "**", ["*", "*"])]
        else:
            items += [command_item("\x16"), ("Select word", "double-click", ("select-word",)),
                      command_item("highlight")]
        items += [None, command_item("\x1a"), command_item("\x19"), None,
                  command_item("split-right"), command_item("split-down")]
        if len(list(self.panes())) > 1:
            items += [command_item("next-pane"), command_item("close-pane")]
        items += [None, command_item("links", "Open linked note" if self.link_at() else None),
                  command_item("replace"), command_item("cards"), command_item("todos"), command_item("oscola"),
                  command_item("exam", "Stop exam" if self.pane.exam else None),
                  command_item("abbreviations"), command_item("export"), command_item("themes")]
        H, W = self.scr.getmaxyx()
        if len(items) + 2 > H - 1:  # a short pane: no separators, and only what fits
            items = [it for it in items if it][:max(1, H - 3)]
        choices = [i for i, it in enumerate(items) if it]
        width = max(len(it[0]) + len(it[1]) for it in items if it) + 5
        top = sy + 1 if sy + 1 + len(items) + 2 <= H - 1 else max(0, sy - len(items) - 2)
        left = max(0, min(sx, W - width - 3))
        at = 0
        while True:
            self.draw()
            box = self.A["bar"]
            self.put(top, left, "┌" + "─" * width + "┐", box)
            for r, it in enumerate(items):
                if it is None:
                    self.put(top + 1 + r, left, "├" + "─" * width + "┤", box)
                    continue
                look = self.A["key"] if r == choices[at] else box
                self.put(top + 1 + r, left, "│", box)
                self.put(top + 1 + r, left + 1, f" {it[0]}".ljust(width - len(it[1]) - 1) + it[1] + " ", look)
                self.put(top + 1 + r, left + width + 1, "│", box)
            self.put(top + len(items) + 1, left, "└" + "─" * width + "┘", box)
            try:
                curses.curs_set(0)
            except curses.error:
                pass
            self.refresh()
            key = self.get_key()
            if getattr(self, "_inbox_signal", False) or key is None:
                self._inbox_signal = False
                self._drain_modal_inbox(allow_nav=False)
            if key is None or key == curses.KEY_RESIZE:
                continue
            key = self.normalise(key)
            if isinstance(key, tuple) and key[0] == "inbox":
                self._drain_modal_inbox(allow_nav=False, max_seq=key[1])
                continue
            if key in ("esc", "\x03", "\x07", "\x11"):
                return
            if key == curses.KEY_UP:
                at = (at - 1) % len(choices)
            elif key == curses.KEY_DOWN:
                at = (at + 1) % len(choices)
            elif key in ENTER:
                break
            elif isinstance(key, tuple) and key[0] == "mouse":
                button, x, y, pressed = key[1]
                r = y - top - 1
                inside = left < x <= left + width and 0 <= r < len(items) and items[r]
                if button & 64:
                    continue
                if button & 32:  # moving with a button held: follow it
                    if inside:
                        at = choices.index(r)
                    continue
                if inside and (pressed or button & 3 == 2):  # a click, or letting go of the right button
                    at = choices.index(r)
                    if pressed or (y, x) != (sy, sx):
                        break
                elif pressed:
                    return  # clicked outside: close
        action = items[choices[at]][2]
        if isinstance(action, list):
            self.queued += action  # done as if typed, once this click is finished
        elif action[0] == "spell":
            (a, e), word = action[1], action[2]
            b.checkpoint("spell")
            b.lines[b.cy] = b.lines[b.cy][:a] + word + b.lines[b.cy][e:]
            b.cx = a + len(word)
        elif action[0] == "learn":
            self.speller.call("learn", action[1])
            self.speller.cache.clear()
            self.say(f"Added “{action[1]}” to your Mac's dictionary")
        elif action[0] == "ignore":
            self.ignored.add(action[1].lower())
        elif action[0] == "select-word":
            span = self.word_at(b.cy, b.cx)
            if span:
                self.anchor = (b.cy, span[0])
                b.cx = span[1]

    def word_at(self, y, x):
        """What a double click selects: a case name, citation or statute if x is inside one,
        else the word under x. (start, end) or None."""
        line = self.buf.lines[y]
        for rx in (CASE_RE, CITE_RE, STATUTE_RE, re.compile(r"[\w\u2019'-]+")):
            for m in rx.finditer(line):
                if m.start() <= x < m.end():
                    return m.start(), m.end()
        return None

    def scroll_view(self, rows):
        self.free_view = True
        i, s = self.top, self.top_seg
        for _ in range(abs(rows)):
            if rows > 0:
                if s < len(self.segs(i)) - 1:
                    s += 1
                elif i < len(self.buf.lines) - 1:
                    i, s = i + 1, 0
            elif s > 0:
                s -= 1
            elif i > 0:
                i -= 1
                s = len(self.segs(i)) - 1
        self.top, self.top_seg = i, s

    def normalise(self, key):
        """One key name for every way a terminal can send it."""
        if key == "\x1b":
            r = self.read_escape()
            if r is None:
                return "esc"
            if r[0] in ("paste", "mouse", "inbox"):
                return r
            if r[0] == "alt":
                return {"b": "word-left", "f": "word-right", "e": "export", "d": "split-right",
                        "D": "split-down", "w": "close-pane", "o": "next-pane", "h": "highlight", "t": "themes",
                        "c": "cards", "r": "replace", "l": "links", "a": "abbreviations", "j": "todos",
                        "k": "oscola", "x": "exam", "p": "palette", "n": "footnote",
                        "\x7f": "delete-word-left", "\x08": "delete-word-left"}[r[1]]
            return r[1]  # a curses key, a name, or None for keys we don't use
        if key == curses.KEY_MOUSE:
            event, self.mouse_event = self.mouse_event, None
            return ("mouse", event) if event else None
        if isinstance(key, int) and key != curses.KEY_RESIZE:
            return NAMED_KEYS.get(curses.keyname(key).decode(errors="ignore"), key)
        return key

    def handle(self, key):
        b, pane, had = self.buf, self.pane, self.selection()
        before = (b.version, b.cy, b.cx, self.anchor)
        b.sel_anchor = self.anchor  # kept with any undo step this key makes
        norm_key = key if key is None or isinstance(key, tuple) else None
        result = self._handle(key)
        if self.tutorial and self.buf is not None:
            edited = (self.buf is b and self.buf.version > before[0])
            obs_key = self._last_norm_key if hasattr(self, "_last_norm_key") else norm_key
            self.tutorial.observe(obs_key, lines=self.buf.lines, cy=self.buf.cy, cx=self.buf.cx, edited=edited)
        if (had and self.pane is pane and self.buf is b and b.version == before[0]
                and not self.selection() and key not in ("\x1a", "\x19")):
            b.remember_selection(*before[1:])  # clicked or moved away: ^Z brings the selection back
        while self.queued and result != "quit":
            result = self.handle(self.queued.pop(0))
        return result

    def _handle(self, key):
        key = self.normalise(key)
        self._last_norm_key = key
        if key is None:
            return
        if isinstance(key, tuple) and key[0] == "inbox":
            self._consume_session_until_idle(max_seq=key[1], deadline=time.monotonic() + 0.05)
            return "inbox"
        b = self.buf
        self.flash = None
        if not (isinstance(key, tuple) and key[0] == "mouse" and key[1][0] & 64):
            self.free_view = False  # anything but the wheel brings the view back to the cursor
        extend = key in SELECT_MOVES
        if extend:
            key = SELECT_MOVES[key]
            if self.anchor is None:
                self.anchor = (b.cy, b.cx)
        keep_selection = extend
        vertical = key in (curses.KEY_UP, curses.KEY_DOWN, curses.KEY_PPAGE, curses.KEY_NPAGE)
        was_cutting, self.cutting = self.cutting, False

        # Tab / Shift+Tab with lines selected indent / outdent them all
        if key in ("\t", curses.KEY_BTAB) and self.selection():
            self.indent_selection(-1 if key == curses.KEY_BTAB else 1)
            return
        # = with text selected highlights it (or removes the highlight); Option+H does the same,
        # and with nothing selected highlights the word under the cursor
        if (key == "=" and self.selection()) or key == "highlight":
            self.toggle_highlight()
            return
        # * or _ with text selected wraps it (Markdown italic; again for bold) and keeps it selected
        if key in ("*", "_") and self.selection():
            self.wrap_selection(key)
            return

        # Typing, Enter, paste or Backspace replace selected text
        deleting = key in BACKSPACE or key in (curses.KEY_DC, "\x04", "delete-word-left", "delete-word-right")
        typing = ((isinstance(key, tuple) and key[0] == "paste") or key in ENTER or key in ("shift-enter", "\t", "\x16")
                  or (isinstance(key, str) and len(key) == 1
                      and (key.isprintable() or unicodedata.category(key) == "Zs")))
        if (typing or deleting) and self.selection():
            self.delete_selection()
            if deleting:
                key = None

        if key is None:
            pass
        elif isinstance(key, tuple) and key[0] == "mouse":
            self.log_once("mouse events are arriving")
            keep_selection = self.mouse(*key[1])
        elif isinstance(key, tuple):  # bracketed paste (⌘V)
            self.paste_text(key[1])
        elif key == "esc":
            self.search = ""
        elif key == "shift-enter":
            self.expand_abbreviation()
            b.newline(plain=True)
        elif key == "delete-word-left":
            b.delete_word_left()
        elif key == "delete-word-right":
            b.delete_word_right()
        elif key == "word-left":
            b.word_left()
        elif key == "word-right":
            b.word_right()
        elif key == "doc-start":
            b.cy = b.cx = 0
        elif key == "doc-end":
            b.cy = len(b.lines) - 1
            b.cx = len(b.lines[b.cy])
        elif key in ENTER:
            self.expand_abbreviation()
            b.newline()
        elif key in BACKSPACE:
            b.backspace()
        elif key == curses.KEY_DC or key == "\x04":
            b.delete()
        elif key == "\t":
            if self.complete_case():
                pass
            elif BULLET_RE.match(b.lines[b.cy]):
                b.indent()
            else:
                b.insert("    ", kind="tab")
        elif key == curses.KEY_BTAB:
            b.outdent()
        elif key == "\x13":
            self.safe_save(announce=True)
        elif key == "\x11":
            if all(self.save_pane_buffer(p) for p, _ in self.buffers()):
                return "quit"
            self.say("Not quitting: the note couldn't be saved. " + self.msg, 3600)
        elif key == "\x03":
            self.copy()
            keep_selection = True
        elif key == "\x18":
            self.copy(cut=True)
        elif key in CALLS:  # one key, one call
            getattr(self, CALLS[key].method)(*CALLS[key].args)
        elif key == curses.KEY_F3:
            self.find(again=True)
        elif key in ("exam", curses.KEY_F8):
            self.exam_mode()
            keep_selection = self.anchor is not None  # setting or clearing a limit keeps the selection
        elif key == "\x0b":
            if self.selection():
                self.copy(cut=True)
            else:
                line = b.cut_line()
                self.clip = (self.clip if was_cutting else []) + [line]
                self.cutting = True
        elif key == "\x15":
            if self.clip:
                b.cx = 0
                b.insert("\n".join(self.clip) + "\n", kind="paste")
        elif key in ("\x1a", "\x19"):
            if not (b.undo() if key == "\x1a" else b.redo()):
                self.say("Nothing to undo" if key == "\x1a" else "Nothing to redo")
            else:
                self.anchor = b.sel_anchor  # the selection there was at that point, if any
                keep_selection = self.anchor is not None
        elif key in ("\x01", curses.KEY_HOME):
            b.cx = 0
        elif key in ("\x05", curses.KEY_END):
            b.cx = len(b.lines[b.cy])
        elif key == curses.KEY_LEFT:
            b.left()
        elif key == curses.KEY_RIGHT:
            b.right()
        elif key == curses.KEY_UP:
            self.move_vertical(-1)
        elif key == curses.KEY_DOWN:
            self.move_vertical(1)
        elif key == curses.KEY_PPAGE:
            self.move_vertical(-(self.rows - 1))
        elif key == curses.KEY_NPAGE:
            self.move_vertical(self.rows - 1)
        elif isinstance(key, str) and len(key) == 1 and key.isprintable():
            if key in ABBREV_ENDS:
                self.expand_abbreviation()
            b.insert(key)
            if key == "[" and re.search(r"(?<!\[)\[\[$", b.lines[b.cy][:b.cx]):
                self.link_picker()  # [[ starts a link: pick the note
        elif isinstance(key, str) and len(key) == 1 and unicodedata.category(key) == "Zs":
            b.insert(" ")  # e.g. Option+Space types a non-breaking space

        if not keep_selection:
            self.anchor = None
        if not vertical:
            self.want_x = None

    def run(self, path):
        # Closing the pane, quitting herdr or closing Terminal sends SIGHUP: save on the way out
        def stop(signum, frame):
            # Closing a window or pane can deliver SIGHUP twice (the terminal hanging up, and
            # whatever closed it); a second one must not interrupt the save on the way out.
            for sig in (signal.SIGHUP, signal.SIGTERM):
                signal.signal(sig, signal.SIG_IGN)
            self.exit_reason = {signal.SIGHUP: "window or pane closed (SIGHUP)",
                                signal.SIGTERM: "asked to quit (SIGTERM)"}.get(signum, f"signal {signum}")
            raise SystemExit(0)
        for sig in (signal.SIGHUP, signal.SIGTERM):
            signal.signal(sig, stop)
        def wake_inbox(signum, frame):
            self._inbox_signal = True
        if hasattr(signal, "SIGUSR1"):
            signal.signal(signal.SIGUSR1, wake_inbox)
            try:
                signal.siginterrupt(signal.SIGUSR1, True)
            except (AttributeError, OSError):
                pass
        # Bracketed paste (pasted lists aren't re-bulleted) and modifyOtherKeys 1 (Shift+Enter differs from Enter)
        sys.stdout.write("\x1b[?2004h\x1b[>4;1m")
        if MOUSE_ON:  # button presses and drags, in the SGR format (wheel-down works, unlike X10)
            sys.stdout.write("\x1b[?1000h\x1b[?1002h\x1b[?1006h")
        sys.stdout.flush()
        if not (getattr(self, "tutorial_mode", False) or TUTORIAL_MODE):
            write_running()
        self.exit_reason = "unknown"
        H, W = self.scr.getmaxyx()
        where = (f"herdr pane {os.environ['HERDR_PANE_ID']}" if os.environ.get("HERDR_PANE_ID")
                 else os.environ.get("TERM_PROGRAM", "a terminal"))
        log(f"started Law Notes {VERSION} in {where}, {W}x{H}")
        try:
            if not path and not (getattr(self, "tutorial_mode", False) or TUTORIAL_MODE):
                path = take_request()  # the launcher asked for a note before this window opened
            if path:
                self.open(path)
            if abbreviation_rejects():
                self.say("Some of your abbreviations aren't used any more: Option+A shows which, and why", 10)
            if self.buf is None and not self.open_picker():
                if REPORT_NOTE and not getattr(self, "_pick_quit", False):
                    self.open_draft()
                else:
                    self.exit_reason = "note list closed before opening a note (Esc or ^Q)"
                    return
            if time.time() >= self.msg_until:
                self.say("Tip: ^G shows every shortcut")

            inbox_continues = 0
            while True:
                inbox_deadline = time.monotonic() + 0.05
                inbox_worked = False
                for _ in range(1024):
                    more = self.check_inbox(deadline=inbox_deadline)
                    if getattr(self, "_inbox_last_worked", False):
                        inbox_worked = True
                    if not more or time.monotonic() >= inbox_deadline:
                        break
                if self.speller:
                    self.speller.poll()
                self.draw()
                if inbox_worked and self._has_pending_inbox_work() and inbox_continues < 32:
                    inbox_continues += 1
                    continue
                inbox_continues = 0
                busy = self.speller and self.speller.busy
                self.scr.timeout(0 if getattr(self, "_inbox_signal", False) else (50 if busy or self.flash else 1000))  # redraw when a flash ends; once a second the exam clock moves
                key = self.get_key()
                self.scr.timeout(1000)
                if key is None:
                    if self.flash and time.time() >= self.flash[2]:
                        self.flash = None
                    for pane, _ in self.buffers():
                        with self.viewing(pane):
                            self.autosave()
                            self.check_outside_change()
                    continue
                # Apply everything already typed before redrawing, so fast typing never queues
                quit = False
                for _ in range(500):
                    res = self.handle(key)
                    if res == "quit":
                        quit = True
                        break
                    if res == "inbox":
                        break
                    self.scr.timeout(0)
                    key = self.get_key()
                    self.scr.timeout(1000)
                    if key is None:
                        break
                if quit:
                    self.exit_reason = "quit with ^Q"
                    break
                for pane, b in self.buffers():
                    if b.dirty:
                        with self.viewing(pane):
                            self.autosave()
        finally:
            for pane, b in self.buffers():
                with self.viewing(pane):
                    self.remember_position()
                    if self.buf and self.buf.dirty and not self.safe_save():
                        self.write_recovery()
            self.history.snapshot(wait=True)
            if not (getattr(self, "tutorial_mode", False) or TUTORIAL_MODE):
                clear_running()
            if sys.exc_info()[0] not in (None, SystemExit):
                self.exit_reason = "crashed (see the traceback below)"
            log("exited: " + self.exit_reason)
            if self.speller:
                self.speller.close()
            try:
                sys.stdout.write("\x1b[?2004l\x1b[>4;0m\x1b[?1006l\x1b[?1002l\x1b[?1000l")
                sys.stdout.flush()
            except OSError:  # the terminal is gone: don't let Python fail flushing it at exit
                sys.stdout = open(os.devnull, "w")


def log(event, detail=""):
    """Append to this Mac's Law Notes log, locally and in iCloud Drive (if it's on), so a close
    or crash can be explained afterwards. Never raises; keeps each file under ~200 KB."""
    line = f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S} [{os.getpid()}] {event}\n" + detail
    targets = [LOG_FILE]
    if os.path.isdir(ICLOUD_DIR):
        targets.append(os.path.join(ICLOUD_LOGS, History.mac_name() + ".log"))
    for path in targets:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            if os.path.exists(path) and os.path.getsize(path) > 200_000:
                with open(path) as f:
                    keep = f.read()[-100_000:]
                with open(path, "w") as f:
                    f.write(keep)
            with open(path, "a") as f:
                f.write(line)
        except OSError:
            pass


def inside_notes(path):
    notes = os.path.realpath(NOTES_DIR)
    return os.path.realpath(path).startswith(notes + os.sep)


def clipped(text, n=24):
    """text, cut to n characters with … so a prompt fits a narrow pane."""
    return text if len(text) <= n else text[:n - 1] + "…"


def note_path(name):
    """A note name ('Tort/Duty') as a path in the notes folder. Raises ValueError for names that
    would leave the folder ('../../x') or contain control characters."""
    if CONTROL_RE.search(name):
        raise ValueError("a note name can't contain control characters")
    path = os.path.normpath(os.path.join(NOTES_DIR, name.strip().strip("/")))
    if not path.lower().endswith(NOTE_EXTS):
        path += ".md"
    if not inside_notes(path) or (TUTORIAL_MODE and not _tutorial_path_safe(path, NOTES_DIR)):
        raise ValueError(f"“{name}” would be outside the notes folder")
    parts = os.path.relpath(path, NOTES_DIR).split(os.sep)
    if any(part.startswith(".") for part in parts):
        raise ValueError("a note or folder name can't start with a dot")
    if any(len(part.encode()) > 250 for part in parts):
        raise ValueError("that name is too long for a file: keep each part under 250 letters")
    folder, base = os.path.split(path)
    if not os.path.exists(path) and os.path.exists(os.path.join(folder, f".{base}.icloud")):
        raise ValueError(f"“{name}” is in iCloud but not downloaded to this Mac yet: open it in Finder, then try again")
    return path


def run_curses(fn):
    """Like curses.wrapper, but restoring the terminal can't fail: after the window or pane is
    closed (SIGHUP) the terminal is gone, and nocbreak()/endwin() return ERR."""
    scr = curses.initscr()
    try:
        curses.noecho()
        curses.cbreak()
        scr.keypad(True)
        return fn(scr)
    finally:
        for step in (lambda: scr.keypad(False), curses.echo, curses.nocbreak, curses.endwin):
            try:
                step()
            except curses.error:
                pass


def resolve_note(arg):
    """'Tort/Duty' means Tort/Duty.md in the notes folder; an existing file path is used as is."""
    if CONTROL_RE.search(arg):
        raise ValueError("a note name can't contain control characters")
    path = os.path.expanduser(arg.strip())
    if not os.path.isabs(path) and not os.path.exists(path):
        return note_path(path)
    return os.path.abspath(path)


def requested_note(req):
    """A note asked for through REQUEST_FILE, which any program on this Mac could write: only
    notes inside the notes folder, or existing .md/.txt files, are accepted."""
    if not (isinstance(req, dict) and isinstance(req.get("note"), str) and req["note"]
            and time.time() - float(req.get("time", 0)) < 120):
        return None
    path = resolve_note(req["note"])
    if inside_notes(path) or (os.path.isfile(path) and path.lower().endswith(NOTE_EXTS)):
        return path
    log("ignored a request to open " + repr(path) + " (not a note)")
    return None


def session_note_path(raw_path, allow_create=False, tutorial=False):
    """Validate a path from the per-instance session inbox using REQUEST_FILE containment rules."""
    if not isinstance(raw_path, str) or not raw_path.strip() or CONTROL_RE.search(raw_path):
        return None
    try:
        path = resolve_note(raw_path)
    except ValueError as e:
        log(f"ignored invalid session path {raw_path!r}: {e}")
        return None
    if not path.lower().endswith(NOTE_EXTS):
        log("ignored non-note session path: " + repr(path))
        return None
    if os.path.exists(path) and not os.path.isfile(path):
        log("ignored non-file session path: " + repr(path))
        return None
    if tutorial or TUTORIAL_MODE:
        if _tutorial_path_safe(path, NOTES_DIR) and (os.path.isfile(path) or allow_create):
            return path
        log("ignored session path outside tutorial sandbox: " + repr(path))
        return None
    if os.path.isfile(path):
        return path
    if allow_create and inside_notes(path):
        return path
    log("ignored session path outside workspace: " + repr(path))
    return None


def take_request():
    try:
        with open(REQUEST_FILE) as f:
            req = json.load(f)
        os.remove(REQUEST_FILE)
        return requested_note(req)
    except (OSError, ValueError, TypeError):
        pass
    return None


def write_running():
    """Tell the launcher Law Notes is open here, so it focuses this copy instead of starting another."""
    if TUTORIAL_MODE:
        return
    try:
        tty = os.ttyname(sys.stdin.fileno())
    except OSError:
        tty = ""
    info = {"pid": os.getpid(), "pane": os.environ.get("HERDR_PANE_ID", ""), "tty": tty,
            "terminal": os.environ.get("TERM_PROGRAM", ""), "started": time.time()}
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        tmp = RUNNING_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(info, f)
        os.replace(tmp, RUNNING_FILE)
    except OSError:
        pass


def clear_running():
    if TUTORIAL_MODE:
        return
    try:
        with open(RUNNING_FILE) as f:
            if json.load(f).get("pid") == os.getpid():
                os.remove(RUNNING_FILE)
    except (OSError, ValueError):
        pass


def self_test():
    """Quick checks of the parts that keep notes safe; update.py runs this before switching
    to a new version, so a broken release is never used."""
    import tempfile
    results = []

    def check(name, fn):
        try:
            results.append((name, bool(fn()), ""))
        except Exception as e:  # report, don't crash: the point is a clear pass/fail
            results.append((name, False, f"{type(e).__name__}: {e}"))

    with tempfile.TemporaryDirectory() as d:
        note = os.path.join(d, "Tort", "Duty.md")

        def save_and_reload():
            b = Buffer(note)
            b.insert("- Duty: Donoghue v Stevenson [1932] AC 562")
            b.newline()
            b.insert("Caparo")
            b.save()
            return Buffer(note).lines == ["- Duty: Donoghue v Stevenson [1932] AC 562", "- Caparo"]

        def conflict_copy():
            b = Buffer(note)
            time.sleep(0.02)
            with open(note, "w") as f:
                f.write("changed elsewhere\n")
            b.insert("mine ")
            msg = b.save()
            return msg and open(note).read() == "changed elsewhere\n" and os.path.exists(b.path) and b.path != note

        def windows_text():
            p = os.path.join(d, "w.md")
            with open(p, "wb") as f:
                f.write("Lord Atkin\u2019s test".encode("cp1252"))
            return Buffer(p).lines == ["Lord Atkin\u2019s test"]

        check("save and reload a note", save_and_reload)
        check("never overwrite a note changed elsewhere", conflict_copy)
        check("open Windows-encoded notes", windows_text)
        check("keep spaces in pasted citations", lambda: clean_text("v\u00a0Stevenson") == "v Stevenson")
        check("find case names", lambda: [m.group() for m in CASE_RE.finditer(
            "Lord Atkin in Donoghue v Stevenson")] == ["Donoghue v Stevenson"])
        check("build a table of cases", lambda: authorities(["R v Brown; Donoghue v Stevenson [1932] AC 562"])["cases"]
              == [("UK cases", [("R v Brown", ""), ("Donoghue v Stevenson", "[1932] AC 562")])])
        check("replace exact text only", lambda: replace_lines(
            ["Donohue v Stevenson; donohue", "Donohue"], "Donohue", "Donoghue") == (
            ["Donoghue v Stevenson; donohue", "Donoghue"], 2))
        check("wrap lines", lambda: wrap_starts("hello world foo", 8) == (0, 6, 12))
        check("terminal library", lambda: callable(curses.wrapper))
    for name, ok, err in results:
        print(f"{'ok  ' if ok else 'FAIL'}  {name}{('  ' + err) if err else ''}")
    failed = sum(not ok for _, ok, _ in results)
    print(f"Law Notes {VERSION} self-test: {'passed' if not failed else f'{failed} failed'}")
    return 0 if not failed else 1


def main():
    args = sys.argv[1:]
    if args and args[0] == "--self-test":
        sys.exit(self_test())
    if args and args[0] == "--export":
        if len(args) not in (3, 4) or args[2] not in ("docx", "pdf") or args[3:] not in ([], ["--tables"]):
            print("usage: lawnotes --export NOTE docx|pdf [--tables]", file=sys.stderr)
            sys.exit(2)
        try:
            note = resolve_note(args[1])
            print(export_note(note, Buffer(note).lines, args[2], tables=len(args) == 4))
        except (ExportError, ValueError, OSError) as e:
            print(f"lawnotes: {e}", file=sys.stderr)
            sys.exit(1)
        return
    if args and args[0] == "--attack-sheet":
        if len(args) > 2:
            print("usage: lawnotes --attack-sheet [NOTE_OR_FOLDER]", file=sys.stderr)
            sys.exit(2)
        try:
            if len(args) == 2:
                arg = args[1]
                cand_dir = arg if os.path.isdir(arg) else os.path.join(NOTES_DIR, arg)
                if os.path.isdir(cand_dir):
                    base_title = os.path.basename(os.path.abspath(cand_dir)) or "Folder"
                    collected = []
                    for dp, dirs, fns in os.walk(cand_dir):
                        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
                        for fn in sorted(fns):
                            if is_note_name(fn):
                                p = os.path.join(dp, fn)
                                collected.append((os.path.relpath(p, cand_dir), Buffer(p).lines))
                    title = f"{base_title} Exam Attack Sheet"
                    out_name = f"{base_title} Attack Sheet"
                else:
                    note = resolve_note(arg)
                    if not os.path.isfile(note):
                        raise FileNotFoundError(f"note not found: {arg}")
                    rel = os.path.relpath(note, NOTES_DIR) if inside_notes(note) else os.path.basename(note)
                    collected = [(rel, Buffer(note).lines)]
                    stem = os.path.splitext(os.path.basename(note))[0]
                    title = f"{stem} Exam Attack Sheet"
                    out_name = f"{stem} Attack Sheet"
            else:
                collected = []
                for dp, dirs, fns in os.walk(NOTES_DIR):
                    dirs[:] = sorted(d for d in dirs if not d.startswith("."))
                    for fn in sorted(fns):
                        if is_note_name(fn):
                            p = os.path.join(dp, fn)
                            collected.append((os.path.relpath(p, NOTES_DIR), Buffer(p).lines))
                title = "Exam Attack Sheet"
                out_name = "Exam Attack Sheet"
            md = condense_attack_sheet(collected, title=title)
            def _write_md(tmp):
                with open(tmp, "w", encoding="utf-8") as fh:
                    fh.write(md)
            out, _ = write_export(out_name, "md", _write_md)
            print(out)
        except (ExportError, ValueError, OSError) as e:
            print(f"lawnotes: {e}", file=sys.stderr)
            sys.exit(1)
        return
    if args and args[0] in ("-h", "--help"):
        print(__doc__)
        return
    if args and args[0] in ("-V", "--version"):
        print(f"Law Notes CLI {VERSION} (beta)")
        return
    tutorial_mode = False
    if args and args[0] == "--tutorial":
        tutorial_mode = True
        reset = "--reset" in args[1:]
        path = activate_tutorial_env(reset=reset)
    elif os.environ.get("LAWNOTES_TUTORIAL"):
        tutorial_mode = True
        path = activate_tutorial_env(reset=os.environ.get("LAWNOTES_TUTORIAL") == "reset")
    else:
        try:
            path = resolve_note(args[0]) if args and args[0].strip() else None
        except ValueError as e:
            print(f"lawnotes: {e}", file=sys.stderr)
            sys.exit(2)
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        # Run from a script or another app's command box (such as ! in Claude Code): curses can't
        # take the keyboard there, so say so instead of logging it as a crash.
        log("not started: no terminal window")
        print("Law Notes CLI needs a terminal window. Open it in Terminal, Ghostty or a herdr pane.",
              file=sys.stderr)
        sys.exit(1)
    os.makedirs(NOTES_DIR, exist_ok=True)
    locale.setlocale(locale.LC_ALL, "")
    os.environ.setdefault("ESCDELAY", "25")
    try:
        run_curses(lambda scr: App(scr, tutorial=tutorial_mode).run(path))
    except Exception:
        log("CRASH", traceback.format_exc())
        where = "iCloud Drive → Law Notes Logs" if os.path.isdir(ICLOUD_DIR) else LOG_FILE
        print(f"lawnotes stopped with an error. Your note was saved first if at all possible "
              f"(otherwise see {CACHE_DIR}/recovery). Details are in {where}.", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
