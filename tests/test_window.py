"""Tests for app/window/*.swift, the native window prototype, without opening a window.

Compiles the Swift file once, then drives its headless modes: --render (the screen model), --keys (key
encoding) and --run (a program on a pty). The editor tests need a pseudo-terminal and are skipped without one.
Skipped as a whole when swiftc is missing.

Run: python3 -m unittest discover -s tests -v
Uses only temporary folders; never touches your notes, history or install.
"""
import curses
import glob
import json
import os
import pty
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unicodedata
import unittest
from collections import deque
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_lawnotes as base  # noqa: E402  (first: it points every Law Notes folder at a temporary one)

lawnotes = base.lawnotes
SOURCES = sorted(glob.glob(os.path.join(base.ROOT, "app", "window", "*.swift")))
EXE = None


def setUpModule():
    global EXE
    swiftc = lawnotes.find_tool("swiftc")
    if not swiftc:
        raise unittest.SkipTest("swiftc is not installed")
    build = tempfile.mkdtemp(prefix="window-build-", dir=base.TMP)
    exe = os.path.join(build, "window")
    r = subprocess.run([swiftc, "-O", "-swift-version", "6", *SOURCES, "-o", exe], capture_output=True, text=True,
                       timeout=900)
    if r.returncode != 0:
        raise AssertionError("app/window/*.swift did not compile:\n" + r.stderr[-3000:])
    if "warning" in r.stderr:
        raise AssertionError("app/window/*.swift compiled with warnings:\n" + r.stderr[-3000:])
    EXE = exe


def have_pty():
    try:
        for fd in pty.openpty():
            os.close(fd)
        return True
    except OSError:
        return False


def render(data, cols=100, rows=30, *flags):
    """Run --render on raw terminal bytes: (rows of text, (cursor row, cursor col), attribute lines)."""
    r = subprocess.run([EXE, "--render", str(cols), str(rows), *flags], input=data, capture_output=True, timeout=60)
    assert r.returncode == 0, r.stderr.decode()
    lines = r.stdout.decode("utf-8").split("\n")
    cursor = tuple(int(n) for n in lines[rows].split()[1:])
    return lines[:rows], cursor, [line for line in lines[rows + 1:] if line.startswith("A ")]


def text(data, cols=40, rows=5):
    return render(data, cols, rows)[0]


def runs(attr_lines, row):
    """The attribute runs of a 1-based row: [(first col, last col, fg, bg, flags)], columns 1-based."""
    out = []
    for line in attr_lines:
        m = re.fullmatch(r"A (\d+) (\d+)-(\d+) fg=(\S+) bg=(\S+) flags=(\S+)", line)
        if int(m.group(1)) == row:
            out.append((int(m.group(2)), int(m.group(3)), m.group(4), m.group(5), m.group(6)))
    return out


def run_at(attr_lines, row, col):
    for first, last, fg, bg, flags in runs(attr_lines, row):
        if first <= col <= last:
            return fg, bg, flags
    raise AssertionError(f"no run at row {row} column {col}")


STRAY = re.compile(r"\x1b|\d;\d+[HmrR]|\?\d{4}[hl]")  # a sequence the parser failed to swallow


class ScreenModelTests(unittest.TestCase):
    def test_text_and_cursor(self):
        rows, cursor, _ = render(b"hello\r\nworld", 20, 4)
        self.assertEqual(rows, ["hello", "world", "", ""])
        self.assertEqual(cursor, (2, 6))

    def test_utf8_and_box_drawing(self):
        rows = text("café ├─┤ › … 日本".encode())
        self.assertEqual(rows[0], "café ├─┤ › … 日本")

    def test_wide_characters_take_two_cells(self):
        rows, cursor, _ = render("日本a".encode(), 10, 2)
        self.assertEqual(rows[0], "日本a")
        self.assertEqual(cursor, (1, 6))                       # 2 + 2 + 1 cells, cursor in column 6
        rows, cursor, _ = render("日\x1b[1;2Hx".encode(), 10, 2)  # x lands on the second half: the first half goes
        self.assertEqual(rows[0], " x")
        rows, _, _ = render("日本\x1b[1;1Hy".encode(), 10, 2)       # y lands on a first half: its second half goes
        self.assertEqual(rows[0], "y 本")

    def test_wide_character_that_does_not_fit_wraps(self):
        rows, cursor, _ = render("abc日".encode(), 4, 3)
        self.assertEqual(rows[:2], ["abc", "日"])
        self.assertEqual(cursor, (2, 3))

    def test_combining_marks_join_their_base(self):
        rows, cursor, _ = render("e\u0301x".encode(), 10, 2)
        self.assertEqual(unicodedata.normalize("NFC", rows[0]), "éx")
        self.assertEqual(cursor, (1, 3))                       # two cells, not three
        rows, cursor, _ = render("a\u200db".encode(), 10, 2)   # a zero-width joiner takes no cell
        self.assertEqual(cursor, (1, 3))

    def test_wrap_is_deferred_until_the_next_character(self):
        rows, cursor, _ = render(b"abcd", 4, 3)
        self.assertEqual((rows[0], cursor), ("abcd", (1, 4)))
        rows, cursor, _ = render(b"abcde", 4, 3)
        self.assertEqual((rows[:2], cursor), (["abcd", "e"], (2, 2)))
        rows, _, _ = render(b"abcd\r\nx", 4, 3)                 # CR LF after a full row: no blank row between
        self.assertEqual(rows[:2], ["abcd", "x"])

    def test_invalid_utf8_shows_a_replacement_and_goes_on(self):
        rows = text(b"a\xffb\xc3(c")
        self.assertEqual(rows[0], "a\ufffdb\ufffd(c")

    def test_unknown_sequences_are_swallowed(self):
        stream = (b"A\x1b]0;a title\x07B\x1b[?9999hC\x1bPsome dcs\x1b\\D\x1b[>4;1mE\x1b(0F\x1b=G\x1b>H"
                  b"\x1b[5 qI\x1b[?1;2;3$pJ\x1b[1;2;3;4;5tK\x1b]52;c;aGk=\x1b\\L")
        self.assertEqual(text(stream, 40, 2)[0], "ABCDEFGHIJKL")

    def test_erase_variants(self):
        fill = b"".join(b"\x1b[%d;1H" % r + b"abcde" for r in (1, 2, 3))
        self.assertEqual(text(fill + b"\x1b[2;3H\x1b[J", 5, 3), ["abcde", "ab", ""])         # to the end
        self.assertEqual(text(fill + b"\x1b[2;3H\x1b[1J", 5, 3), ["", "   de", "abcde"])     # to the start
        self.assertEqual(text(fill + b"\x1b[2;3H\x1b[2J", 5, 3), ["", "", ""])
        self.assertEqual(text(fill + b"\x1b[2;3H\x1b[K", 5, 3), ["abcde", "ab", "abcde"])
        self.assertEqual(text(fill + b"\x1b[2;3H\x1b[1K", 5, 3), ["abcde", "   de", "abcde"])
        self.assertEqual(text(fill + b"\x1b[2;3H\x1b[2K", 5, 3), ["abcde", "", "abcde"])
        self.assertEqual(text(fill + b"\x1b[2;2H\x1b[2X", 5, 3), ["abcde", "a  de", "abcde"])

    def test_erase_in_the_middle_of_a_wide_character_leaves_no_half(self):
        self.assertEqual(text("日本\x1b[1;2H\x1b[K".encode(), 6, 2)[0], "")
        self.assertEqual(text("日本\x1b[1;4H\x1b[1K".encode(), 6, 2)[0], "")

    def test_insert_and_delete(self):
        self.assertEqual(text(b"abcdef\x1b[1;3H\x1b[2@", 8, 2)[0], "ab  cdef")
        self.assertEqual(text(b"abcdef\x1b[1;3H\x1b[2P", 8, 2)[0], "abef")
        self.assertEqual(text(b"abcdefgh\x1b[1;7H\x1b[5@", 8, 2)[0], "abcdef")        # pushed off the edge
        lines = b"\x1b[1;1Hone\x1b[2;1Htwo\x1b[3;1Hthree"
        self.assertEqual(text(lines + b"\x1b[2;1H\x1b[L", 8, 4), ["one", "", "two", "three"])
        self.assertEqual(text(lines + b"\x1b[2;1H\x1b[M", 8, 4), ["one", "three", "", ""])
        self.assertEqual(text(b"ab\x1b[4h\x1b[1;1HXY\x1b[4l", 8, 2)[0], "XYab")           # insert mode

    def test_scroll_region(self):
        rows = text(b"\x1b[1;1Htop\x1b[2;1Ha\x1b[3;1Hb\x1b[4;1Hc\x1b[5;1Hbottom"
                    b"\x1b[2;4r\x1b[4;1H\n\n", 10, 5)
        self.assertEqual(rows, ["top", "c", "", "", "bottom"])   # a, b scrolled out; the outside rows stay
        rows = text(b"\x1b[1;1Htop\x1b[2;1Ha\x1b[3;1Hb\x1b[4;1Hc\x1b[5;1Hbottom\x1b[2;4r\x1b[2;1H\x1bM", 10, 5)
        self.assertEqual(rows, ["top", "", "a", "b", "bottom"])  # reverse index at the top margin scrolls down
        rows = text(b"1\r\n2\r\n3\r\n4\r\n5\x1b[2;4r\x1b[1S", 10, 5)
        self.assertEqual(rows, ["1", "3", "4", "", "5"])
        rows = text(b"1\r\n2\r\n3\r\n4\r\n5\x1b[2;4r\x1b[1T", 10, 5)
        self.assertEqual(rows, ["1", "", "2", "3", "5"])
        rows, cursor, _ = render(b"x\x1b[2;4r", 10, 5)                                    # setting it homes the cursor
        self.assertEqual(cursor, (1, 1))

    def test_full_screen_scroll_on_line_feed(self):
        self.assertEqual(text(b"1\r\n2\r\n3\r\n4", 5, 3), ["2", "3", "4"])

    def test_alternate_screen_in_and_out(self):
        main = b"main text\r\nline two"
        rows, cursor, _ = render(main + b"\x1b[?1049h\x1b[2Jalt\x1b[?1049l", 20, 4)
        self.assertEqual(rows[:2], ["main text", "line two"])
        self.assertEqual(cursor, (2, 9))                                                  # cursor comes back too
        rows, _, _ = render(main + b"\x1b[?1049h\x1b[Halt only", 20, 4)
        self.assertEqual(rows[0], "alt only")                                              # the main text is hidden
        self.assertEqual(rows[1], "")

    def test_save_and_restore_cursor(self):
        _, cursor, _ = render(b"\x1b[3;4H\x1b7\x1b[1;1H\x1b8", 10, 5)
        self.assertEqual(cursor, (3, 4))
        _, cursor, _ = render(b"\x1b[3;4H\x1b[s\x1b[1;1H\x1b[u", 10, 5)
        self.assertEqual(cursor, (3, 4))

    def test_cursor_moves(self):
        _, cursor, _ = render(b"\x1b[3;5H\x1b[2A\x1b[3C\x1b[1B\x1b[2D", 20, 6)
        self.assertEqual(cursor, (2, 6))
        _, cursor, _ = render(b"\x1b[3;5H\x1b[2E", 20, 6)
        self.assertEqual(cursor, (5, 1))
        _, cursor, _ = render(b"\x1b[3;5H\x1b[1F\x1b[7G\x1b[5d", 20, 6)
        self.assertEqual(cursor, (5, 7))
        _, cursor, _ = render(b"\tx\ty", 20, 2)
        self.assertEqual(cursor, (1, 18))                                                  # tab stops every 8

    def test_repeat_character(self):
        self.assertEqual(text(b"ab\x1b[3b", 10, 2)[0], "abbbb")

    def test_sgr_colours_and_attributes(self):
        stream = (b"\x1b[1;38;5;141mA\x1b[0m\x1b[3;48;5;52mB\x1b[0m\x1b[7;4mC\x1b[27;24m\x1b[38;2;10;20;30mD\x1b[0m"
                  b"\x1b[31;42mE\x1b[91;104mF\x1b[0m\x1b[9;2mG\x1b[22;29;39;49mH")
        _, _, attrs = render(stream, 20, 2, "--attrs")
        self.assertEqual(run_at(attrs, 1, 1), ("141", "default", "b"))
        self.assertEqual(run_at(attrs, 1, 2), ("default", "52", "i"))
        self.assertEqual(run_at(attrs, 1, 3), ("default", "default", "ru"))
        self.assertEqual(run_at(attrs, 1, 4), ("#0a141e", "default", "-"))
        self.assertEqual(run_at(attrs, 1, 5), ("1", "2", "-"))
        self.assertEqual(run_at(attrs, 1, 6), ("9", "12", "-"))
        self.assertEqual(run_at(attrs, 1, 7), ("default", "default", "ds"))
        self.assertEqual(run_at(attrs, 1, 8), ("default", "default", "-"))
        stream = b"\x1b[38:5:99mA\x1b[48:2::1:2:3mB\x1b[38;5;208;48;5;52mC"            # colon and combined forms
        _, _, attrs = render(stream, 20, 2, "--attrs")
        self.assertEqual(run_at(attrs, 1, 1)[0], "99")
        self.assertEqual(run_at(attrs, 1, 2)[1], "#010203")
        self.assertEqual(run_at(attrs, 1, 3)[:2], ("208", "52"))

    def test_erased_cells_take_the_current_background(self):
        _, _, attrs = render(b"\x1b[48;5;52m\x1b[2J\x1b[0mx", 10, 2, "--attrs")
        self.assertEqual(run_at(attrs, 2, 5)[1], "52")
        self.assertEqual(run_at(attrs, 1, 1)[1], "default")                               # the x, written after reset

    def test_synchronised_update_modes_do_not_disturb_the_grid(self):
        self.assertEqual(text(b"a\x1b[?2026hb\x1b[?2026lc", 10, 2)[0], "abc")

    def test_bytes_cut_at_every_point_give_the_same_screen(self):
        stream = ("héllo 日本 e\u0301\x1b[1;31m red \x1b[0m\x1b[2;1H\x1b[38;5;208mx\x1b[K\x1b[?1049h\x1b[2Jalt"
                  "\x1b[?1049l\x1b[2;4r\x1b[4;1H\n\n\x1b[1;2;3m\x1b]0;t\x07\x1b[38;2;1;2;3mz\x1b7\x1b8\x1b[3@\x1b[2P"
                  "abc\x1b[3b\x1bM").encode()
        r = subprocess.run([EXE, "--render", "20", "6", "--splits", "1"], input=stream, capture_output=True)
        self.assertEqual(r.stdout.decode().strip(), f"splits ok {len(stream) + 1} of {len(stream)}", r.stderr)

    def test_one_byte_at_a_time_gives_the_same_screen(self):
        stream = "日本\x1b[1;31mred\x1b[0m café\r\n\x1b[2;4r\x1b[38;5;99mq\x1b[K".encode()
        self.assertEqual(render(stream, 20, 5, "--attrs"), render(stream, 20, 5, "--attrs", "--chunk", "1"))


class KeyEncodingTests(unittest.TestCase):
    @staticmethod
    def encode(*specs):
        """The bytes `--keys` prints for each spec (None for text input, "" for swallowed, "paste")."""
        r = subprocess.run([EXE, "--keys"], input="\n".join(specs).encode(), capture_output=True, timeout=30)
        assert r.returncode == 0, r.stderr.decode()
        out = []
        for line in r.stdout.decode().splitlines():
            shown = line.rsplit(" -> ", 1)[1]
            if shown in ("(text)", "(none)", "(paste)", "?"):
                out.append({"(text)": None, "(none)": "", "(paste)": "paste", "?": "?"}[shown])
            else:
                out.append(shown.encode().decode("unicode_escape").encode("latin-1"))
        return out

    # What curses hands the editor when the terminal sends one of terminfo's key strings.
    CAPS = {"kcuu1": curses.KEY_UP, "kcud1": curses.KEY_DOWN, "kcub1": curses.KEY_LEFT, "kcuf1": curses.KEY_RIGHT,
            "khome": curses.KEY_HOME, "kend": curses.KEY_END, "kdch1": curses.KEY_DC, "kpp": curses.KEY_PPAGE,
            "knp": curses.KEY_NPAGE, "kcbt": curses.KEY_BTAB, "kLFT": curses.KEY_SLEFT, "kRIT": curses.KEY_SRIGHT,
            "kHOM": curses.KEY_SHOME, "kEND": curses.KEY_SEND, "kPRV": curses.KEY_SPREVIOUS, "kNXT": curses.KEY_SNEXT,
            **{f"kf{n}": getattr(curses, f"KEY_F{n}") for n in range(1, 13)}}

    @classmethod
    def setUpClass(cls):
        curses.setupterm("xterm-256color", os.open(os.devnull, os.O_WRONLY))
        cls.terminfo = {}
        for cap, code in cls.CAPS.items():
            seq = curses.tigetstr(cap)
            if seq:
                cls.terminfo[seq] = code

    def editor_key(self, data):
        """What the editor's own key reading makes of these bytes (the key name _handle works with)."""
        pending = deque()
        app = lawnotes.App.__new__(lawnotes.App)
        app.scr = mock.Mock()
        app.mouse_event = None
        app.log_once = lambda *a, **k: None
        app.get_key = lambda: pending.popleft() if pending else None
        if data in self.terminfo:
            first = self.terminfo[data]
        else:
            chars = data.decode("utf-8")
            first, rest = chars[0], chars[1:]
            pending.extend(rest)
        with mock.patch.object(lawnotes.curses, "keyname", lambda k: b"KEY"):
            return app.normalise(first)

    def test_every_option_shortcut_in_the_key_table_reaches_its_command(self):
        checked = 0
        for c in lawnotes.COMMANDS:
            m = re.fullmatch(r"Option\+(Shift\+)?(\w)", c.shortcut)
            if not m:
                continue
            spec = ("shift+" if m.group(1) else "") + "opt+" + m.group(2).lower()
            data = self.encode(spec)[0]
            with self.subTest(spec=spec, command=c.label):
                self.assertEqual(self.editor_key(data), c.keys[0])
            checked += 1
        self.assertGreaterEqual(checked, 12)

    def test_every_function_key_in_the_key_table_reaches_its_command(self):
        checked = 0
        for c in lawnotes.COMMANDS:
            for key in c.keys:
                if isinstance(key, int):
                    n = next(n for n in range(1, 13) if getattr(curses, f"KEY_F{n}") == key)
                    with self.subTest(f=n, command=c.label):
                        self.assertEqual(self.editor_key(self.encode(f"f{n}")[0]), key)
                    checked += 1
        self.assertGreaterEqual(checked, 8)

    def test_every_control_shortcut_in_the_key_table_reaches_its_command(self):
        checked = 0
        for c in lawnotes.COMMANDS:
            m = re.fullmatch(r"\^(\w)", c.shortcut)
            if m:
                data = self.encode("ctrl+" + m.group(1).lower())[0]
                with self.subTest(shortcut=c.shortcut):
                    self.assertIn(self.editor_key(data), c.keys)
                checked += 1
        for c in lawnotes.COMMANDS:          # keys with no menu entry: ^F find, ^G help, ^N, ^O ...
            for key in c.keys:
                if isinstance(key, str) and len(key) == 1 and ord(key) < 32:
                    data = self.encode("ctrl+" + chr(ord(key) + 96))[0]
                    with self.subTest(key=repr(key)):
                        self.assertEqual(data, key.encode())
                        self.assertEqual(self.editor_key(data), key)
        self.assertGreaterEqual(checked, 5)

    def test_arrows_and_movement_keys_use_the_editors_tables(self):
        arrows = {"left": curses.KEY_LEFT, "right": curses.KEY_RIGHT, "up": curses.KEY_UP, "down": curses.KEY_DOWN}
        for name, code in arrows.items():
            for app_mode in ("off", "on"):    # the editor turns application cursor keys on; plain CSI works too
                with self.subTest(key=name, appcursor=app_mode):
                    r = subprocess.run([EXE, "--keys"], input=f"appcursor {app_mode}\n{name}".encode(), capture_output=True)
                    data = r.stdout.decode().split(" -> ")[1].strip().encode().decode("unicode_escape").encode("latin-1")
                    self.assertEqual(self.editor_key(data), code)
            with self.subTest(key="shift+" + name):
                shifted = {curses.KEY_LEFT: curses.KEY_SLEFT, curses.KEY_RIGHT: curses.KEY_SRIGHT,
                           curses.KEY_UP: curses.KEY_SR, curses.KEY_DOWN: curses.KEY_SF}[code]
                self.assertIn(shifted, lawnotes.SELECT_MOVES)
                self.assertEqual(self.editor_key(self.encode("shift+" + name)[0]), shifted)
        for name, code in {"home": curses.KEY_HOME, "end": curses.KEY_END, "pageup": curses.KEY_PPAGE,
                           "pagedown": curses.KEY_NPAGE, "delete": curses.KEY_DC}.items():
            with self.subTest(key=name):
                self.assertEqual(self.editor_key(self.encode(name)[0]), code)
        for name, code in {"shift+home": curses.KEY_SHOME, "shift+end": curses.KEY_SEND,
                           "shift+pageup": curses.KEY_SPREVIOUS, "shift+pagedown": curses.KEY_SNEXT,
                           "shift+tab": curses.KEY_BTAB}.items():
            with self.subTest(key=name):
                self.assertIn(code, list(lawnotes.SELECT_MOVES) + [curses.KEY_BTAB])
                self.assertEqual(self.editor_key(self.encode(name)[0]), code)

    def test_option_arrows_and_the_profiles_extra_mappings(self):
        o = lawnotes.OPTION_ARROWS
        expected = {"opt+up": o[curses.KEY_UP], "opt+down": o[curses.KEY_DOWN], "opt+left": o[curses.KEY_LEFT],
                    "opt+right": o[curses.KEY_RIGHT], "shift+opt+left": o[curses.KEY_SLEFT],
                    "shift+opt+right": o[curses.KEY_SRIGHT], "ctrl+left": o[curses.KEY_LEFT],
                    "ctrl+right": o[curses.KEY_RIGHT], "shift+enter": "shift-enter", "opt+enter": "shift-enter",
                    "opt+backspace": "delete-word-left", "opt+delete": "delete-word-right",
                    "ctrl+delete": "delete-word-right"}
        for spec, name in expected.items():
            with self.subTest(spec=spec):
                self.assertEqual(self.editor_key(self.encode(spec)[0]), name)
        # The Terminal profile's own mappings, byte for byte.
        with open(os.path.join(base.ROOT, "app", "terminal-profile.swift")) as f:
            profile = f.read()
        self.assertIn(r'"$000D": "\u{1b}[13;2u"', profile)
        self.assertEqual(self.encode("shift+enter", "shift+opt+left", "shift+opt+right", "opt+up", "opt+down"),
                         [b"\x1b[13;2u", b"\x1b[1;4D", b"\x1b[1;4C", b"\x1b[1;3A", b"\x1b[1;3B"])

    def test_option_is_meta_for_letters_but_digits_and_symbols_still_type(self):
        self.assertEqual(self.encode("opt+x", "shift+opt+d", "opt+3", "opt+space", "text:é£#"),
                         [b"\x1bx", b"\x1bD", None, None, "é£#".encode()])

    def test_every_alt_letter_the_editor_reads_is_sent(self):
        with open(os.path.join(base.ROOT, "lawnotes.py")) as f:
            src = f.read()
        m = re.search(r'if first in \(((?:"[^"]+",\s*)+"\\x08")\):\s+return \("alt", first\)', src)
        self.assertTrue(m, "the editor's Option+letter list moved: update this test")
        letters = re.findall(r'"([a-zA-Z])"', m.group(1))
        self.assertGreaterEqual(len(letters), 12)
        for letter in letters:
            spec = ("shift+" if letter.isupper() else "") + "opt+" + letter.lower()
            with self.subTest(letter=letter):
                self.assertEqual(self.encode(spec)[0], b"\x1b" + letter.encode())
                self.assertIsInstance(self.editor_key(b"\x1b" + letter.encode()), str)

    def test_mac_shortcuts_send_the_editors_own_keys(self):
        # (spec, the label the editor's help table gives that command, a word its description must have)
        mapped = [("cmd+s", "^S", "Save"), ("cmd+f", "^F", "Find"), ("cmd+z", "^Z", "Undo"), ("cmd+shift+z", "^Y", "redo"),
                  ("cmd+c", "^C", "Copy"), ("cmd+x", "^X", "cut"), ("cmd+n", "^N", "New note"),
                  ("cmd+o", "^O", "Open a note"), ("cmd+q", "^Q", "quit"), ("cmd+w", "Option+W", "Close the pane"),
                  ("cmd+g", "F3", "next match")]
        labels = {}
        for keys, description in lawnotes.HELP:
            for label in re.split(r"\s{2,}", keys):
                labels.setdefault(label, description)
        # ^F's help entry says F3 repeats the search
        labels["F3"] = labels["^F"]
        got = self.encode(*[spec for spec, _, _ in mapped])
        for (spec, label, word), data in zip(mapped, got):
            with self.subTest(spec=spec):
                self.assertIn(word.lower(), labels[label].lower())
                if label == "F3":
                    self.assertEqual(self.editor_key(data), curses.KEY_F3)
                elif label.startswith("^"):
                    self.assertEqual(data, bytes([ord(label[1]) - 64]))
                    self.assertTrue(isinstance(self.editor_key(data), str))
                else:
                    self.assertEqual(data, b"\x1bw")
                    self.assertEqual(self.editor_key(data), "close-pane")
        self.assertEqual(self.encode("cmd+v", "cmd+a"), ["paste", ""])   # paste is the view's; the editor has no select all

    def test_cmd_arrows_are_the_editors_line_and_document_moves(self):
        self.assertEqual(self.encode("cmd+left", "cmd+right", "cmd+up", "cmd+down"),
                         [b"\x01", b"\x05", b"\x1b[1;3A", b"\x1b[1;3B"])
        self.assertEqual(self.editor_key(b"\x1b[1;3A"), "doc-start")
        self.assertEqual(self.editor_key(b"\x1b[1;3B"), "doc-end")

    def test_every_sequence_sent_is_one_the_editor_knows(self):
        known = set(lawnotes.CSI_KEYS)
        specs = ["up", "down", "left", "right", "home", "end", "delete", "pageup", "pagedown", "shift+tab",
                 "shift+left", "shift+right", "shift+up", "shift+down", "shift+home", "shift+end",
                 "opt+left", "opt+right", "opt+up", "opt+down", "shift+opt+left", "shift+opt+right",
                 "ctrl+left", "ctrl+right", "opt+delete", "shift+enter"]
        for spec, data in zip(specs, self.encode(*specs)):
            with self.subTest(spec=spec):
                body = data[1:].decode()
                self.assertTrue(data in self.terminfo or body in known or body.startswith("["), data)
                self.assertNotEqual(self.editor_key(data), None, spec)

    def test_f_keys_with_modifiers_and_paste_and_text(self):
        self.assertEqual(self.encode("f1", "f4", "f5", "f6", "f7", "f8", "f9", "f10", "f11", "f12", "shift+f5"),
                         [b"\x1bOP", b"\x1bOS", b"\x1b[15~", b"\x1b[17~", b"\x1b[18~", b"\x1b[19~", b"\x1b[20~",
                          b"\x1b[21~", b"\x1b[23~", b"\x1b[24~", b"\x1b[15;2~"])
        self.assertEqual(self.encode("text:café"), ["café".encode()])
        self.assertEqual(self.encode(r"paste:a\nb", r"bpaste:a\nb"), [b"a\rb", b"\x1b[200~a\nb\x1b[201~"])
        self.assertEqual(self.encode(r"bpaste:x\e[201~y"), [b"\x1b[200~xy\x1b[201~"])

    def test_the_editors_paste_reader_accepts_bracketed_paste(self):
        pending = deque("hello\nworld\x1b[201~")   # what follows ESC [ 200~
        app = lawnotes.App.__new__(lawnotes.App)
        app.scr = mock.Mock()
        app.get_key = lambda: pending.popleft() if pending else None
        self.assertEqual(app.read_paste(), "hello\nworld")


@unittest.skipUnless(have_pty(), "no pseudo-terminals here")
class EditorScreenTests(unittest.TestCase):
    """The editor itself, in a pty: what it draws must come out of --render the way the editor meant."""

    NOTE = "# Duty of care\n\n- Neighbour principle: Donoghue v Stevenson [1932] AC 562\n- [ ] read *Caparo*\n\n" \
           "**bold** and ==mark== café s 2(1) // comment\n"

    def setUp(self):
        self.root = os.path.join(tempfile.mkdtemp(dir=base.TMP), "notes")
        os.makedirs(os.path.join(self.root, "Tort"))
        self.note = os.path.join(self.root, "Tort", "Duty.md")
        with open(self.note, "w") as f:
            f.write(self.NOTE)
        self.env = {"LAWNOTES_DIR": self.root}

    def start(self, size=(30, 100)):
        s = base.Session(self.note, env=self.env, size=size)
        self.addCleanup(self.stop, s)
        return s

    @staticmethod
    def stop(s):
        """End the editor whatever it is showing (a picker would swallow ^Q)."""
        try:
            os.kill(s.pid, 9)
            os.waitpid(s.pid, 0)
        except OSError:
            pass
        os.close(s.fd)

    def check(self, data, cols=100, rows=30):
        """Render, and check against a second parser (the tests' own Screen) and for stray fragments."""
        lines, cursor, attrs = render(data, cols, rows, "--attrs")
        oracle = base.Screen(data, rows, cols)
        for y in range(rows):
            self.assertEqual(lines[y], oracle.row(y), f"row {y + 1} differs from the test Screen")
            self.assertIsNone(STRAY.search(lines[y]), f"stray sequence in row {y + 1}: {lines[y]!r}")
        return lines, cursor, attrs

    def test_note_help_search_themes_split_and_resize(self):
        s = self.start()
        lines, cursor, attrs = self.check(s.out)
        self.assertIn("# Duty of care", lines[0])
        self.assertIn("Donoghue v Stevenson [1932] AC 562", lines[2])
        self.assertIn("café s 2(1) // comment", lines[5])
        self.assertIn("Tort/Duty.md", lines[28])                  # the status bar
        self.assertIn("saved", lines[28])
        self.assertIn("^G Help", lines[29])
        self.assertIn("^S Save", lines[29])
        # a case name is in the theme's case colour, italic; the citation after it in the citation colour
        col = lines[2].index("Donoghue") + 1
        fg, bg, flags = run_at(attrs, 3, col)
        self.assertEqual((fg, bg), (str(lawnotes.THEMES["NERV"]["case"][0]), str(lawnotes.THEMES["NERV"]["text"][1])))
        self.assertIn("i", flags)
        col = lines[2].index("[1932]") + 1
        self.assertEqual(run_at(attrs, 3, col)[0], str(lawnotes.THEMES["NERV"]["cite"][0]))
        bar = run_at(attrs, 29, 3)
        self.assertEqual((bar[0], bar[1]), tuple(str(n) for n in lawnotes.THEMES["NERV"]["bar"]))
        self.assertEqual(cursor, (1, 2))

        s.keys(b"\x07", 0.8)                                       # help
        lines, _, _ = self.check(s.out)
        self.assertIn("Help", lines[0])
        for key, description in lawnotes.HELP[:6]:
            if key != "#":
                self.assertTrue(any(description.split()[0] in line for line in lines), key)
        s.keys(b"\x1b", 0.8)

        s.keys(b"\x10", 0.6)                                       # search all notes
        s.keys(b"duty", 0.8)
        lines, cursor, _ = self.check(s.out)
        self.assertIn("Search all notes", lines[0])
        self.assertIn("Filter: duty", lines[1])
        self.assertTrue(any("Tort/Duty" in line for line in lines[2:28]))
        s.keys(b"\x1b", 0.8)

        s.keys(b"\x1bt", 0.8)                                      # themes
        lines, _, attrs = self.check(s.out)
        self.assertIn("Themes", lines[0])
        for name in ("NERV", "Unit-01", "Paper"):
            self.assertTrue(any(name in line for line in lines), name)
        s.keys(b"\x1b", 0.8)

        s.keys(b"\x1bd", 1.0)                                      # split side by side
        lines, _, _ = self.check(s.out)
        border = [y for y in range(28) if "│" in lines[y]]
        self.assertEqual(len(border), 28)
        self.assertEqual({lines[y].index("│") for y in border}, {50})
        self.assertIn("^G Help", lines[29])

        before = len(s.out)
        s.repaint()                                                # resize: one row taller
        lines, _, _ = self.check(s.out[before:], 100, 31)
        self.assertIn("^G Help", lines[30])                        # the key bar moved to the new last row
        self.assertTrue(any("Duty of care" in line for line in lines))

    def test_cut_streams_and_one_byte_reads_match_on_the_editors_output(self):
        s = self.start()
        s.keys(b"\x07", 0.8)
        s.keys(b"\x1b", 0.8)
        s.keys(b"\x1bd", 1.0)
        data = s.out
        step = max(1, len(data) // 300)
        r = subprocess.run([EXE, "--render", "100", "30", "--splits", str(step)], input=data, capture_output=True,
                           timeout=300)
        self.assertTrue(r.stdout.decode().startswith("splits ok"), r.stdout.decode() + r.stderr.decode())
        self.assertEqual(render(data, 100, 30, "--attrs"), render(data, 100, 30, "--attrs", "--chunk", "1"))
        self.assertEqual(render(data, 100, 30, "--attrs"), render(data, 100, 30, "--attrs", "--chunk", "7"))


@unittest.skipUnless(have_pty(), "no pseudo-terminals here")
class RunHeadlessTests(unittest.TestCase):
    """The window's own pty code (--run uses the same session class): spawn, size, keys, hang-up."""

    def setUp(self):
        self.root = os.path.join(tempfile.mkdtemp(dir=base.TMP), "notes")
        os.makedirs(self.root)
        self.note = os.path.join(self.root, "Run.md")
        with open(self.note, "w") as f:
            f.write("# Run\n")

    def run_window(self, script, *argv, cols=100, rows=30):
        env = {**os.environ, "LAWNOTES_DIR": self.root, "LAWNOTES_SPELL": "0"}
        r = subprocess.run([EXE, "--run", str(cols), str(rows), *argv], input=script.encode(), capture_output=True,
                           env=env, timeout=60)
        lines = r.stdout.decode().split("\n")
        end = max(i for i, line in enumerate(lines) if line.startswith("cursor "))   # the screen may have been resized
        return lines[:end], lines[end + 1], r

    def saved(self):
        with open(self.note) as f:
            return f.read()

    def test_the_program_gets_a_terminal_of_the_right_size_and_name(self):
        lines, status, r = self.run_window("", "/bin/sh", "-c", "tty; echo $TERM; stty size; echo ü", rows=24, cols=80)
        text = "\n".join(lines)
        self.assertRegex(text, r"/dev/ttys\d+")
        self.assertIn("xterm-256color", text)
        self.assertIn("24 80", text)
        self.assertIn("ü", text)
        self.assertEqual(status, "exit 0")

    def test_resize_reaches_the_program(self):
        lines, status, _ = self.run_window("wait 300\nresize 70 20\nwait 600\n", "/bin/sh", "-c",
                                           "trap 'stty size' WINCH; sleep 2 & wait; sleep 1", cols=100, rows=30)
        self.assertIn("20 70", "\n".join(lines))

    def test_keys_reach_the_editor_and_cmd_q_saves_and_quits(self):
        script = "wait 1500\nsend hello\nwait 300\nkey cmd+s\nwait 700\nkey cmd+q\n"
        lines, status, r = self.run_window(script, sys.executable, os.path.join(base.ROOT, "lawnotes.py"), self.note)
        self.assertEqual(status, "exit 0", "\n".join(lines))
        self.assertEqual(self.saved(), "hello# Run\n")

    def test_hanging_up_saves_the_note_and_exits(self):
        script = "wait 1500\nsend unsaved\nwait 200\nhup\n"
        lines, status, r = self.run_window(script, sys.executable, os.path.join(base.ROOT, "lawnotes.py"), self.note)
        self.assertTrue(status.startswith("exit"), status)
        self.assertEqual(self.saved(), "unsaved# Run\n")


class SpacesCase(unittest.TestCase):
    """Base for tests of the spaces: every run gets its own HOME, so the real ~/.config/lawnotes is never read."""

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="home-", dir=base.TMP)
        self.addCleanup(self.restore_permissions)

    def restore_permissions(self):
        for root, dirs, _files in os.walk(self.home):
            for d in dirs:
                os.chmod(os.path.join(root, d), 0o700)

    def env(self, **extra):
        env = {k: v for k, v in os.environ.items() if not k.startswith("LAWNOTES_")}
        env.update(HOME=self.home, LAWNOTES_NO_UPDATE="1", LAWNOTES_SPELL="0",
                   LAWNOTES_HISTORY=os.path.join(self.home, "history.git"))
        env.update(extra)
        return env

    def spaces(self, *args, env=None):
        r = subprocess.run([EXE, "--repo", base.ROOT, "--spaces", *args], capture_output=True,
                           env=env or self.env(), timeout=60)
        return r.returncode, r.stdout.decode(), r.stderr.decode()

    def listing(self, env=None):
        code, out, err = self.spaces("list", env=env)
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def names(self):
        return [s["name"] for s in self.listing()]

    def folder(self, name):
        path = os.path.join(self.home, name)
        os.makedirs(path, exist_ok=True)
        return path

    def where(self, env):
        r = subprocess.run([sys.executable, os.path.join(base.ROOT, "lawnotes"), "--where"], capture_output=True,
                           text=True, env=env, timeout=30)
        return r.stdout.strip()


class SpacesFileTests(SpacesCase):
    def test_first_space_exists_and_the_rest_can_be_added_renamed_moved_selected_removed(self):
        self.assertEqual(self.names(), ["Law Notes"])
        a, b, c = self.folder("A"), self.folder("B"), self.folder("C")
        for name, path in (("Alpha", a), ("Beta", b), ("Gamma", c)):
            self.assertEqual(self.spaces("add", name, path)[0], 0)
        self.assertEqual(self.names(), ["Law Notes", "Alpha", "Beta", "Gamma"])
        self.assertEqual(self.spaces("move", "Gamma", "1")[0], 0)
        self.assertEqual(self.names(), ["Law Notes", "Gamma", "Alpha", "Beta"])
        self.assertNotEqual(self.spaces("move", "Law Notes", "2")[0], 0)           # the first stays first
        self.assertEqual(self.spaces("rename", "Alpha", "Tort / “Duty”")[0], 0)
        self.assertEqual(self.spaces("select", "Tort / “Duty”")[0], 0)
        self.assertEqual([s["name"] for s in self.listing() if s["selected"]], ["Tort / “Duty”"])
        self.assertEqual(self.spaces("remove", "Beta")[0], 0)
        self.assertEqual(self.names(), ["Law Notes", "Gamma", "Tort / “Duty”"])
        self.assertTrue(os.path.isdir(b))                                            # nothing was deleted
        self.assertNotEqual(self.spaces("remove", "Law Notes")[0], 0)                # the first can't go
        with open(os.path.join(self.home, ".config", "lawnotes", "spaces.json")) as f:
            self.assertEqual(json.load(f)["version"], 1)

    def test_each_space_remembers_its_last_note(self):
        self.spaces("add", "A", self.folder("A"))
        self.assertEqual(self.spaces("last", "A", "Tort/Duty.md")[0], 0)
        self.assertEqual([s.get("last") for s in self.listing()], [None, "Tort/Duty.md"])

    def test_names_with_odd_characters_and_limits(self):
        a = self.folder("A")
        for name in ["Torts/Contract", "it's \"quoted\"", "🙂 Personal", "x" * 200, "  padded  "]:
            self.assertEqual(self.spaces("add", name, a)[0], 0, name)    # several spaces may share one folder
        self.assertEqual(self.names()[1:], ["Torts/Contract", "it's \"quoted\"", "🙂 Personal", "x" * 200, "padded"])
        for bad in ("", "   ", "x" * 201, "a\x07b"):
            self.assertNotEqual(self.spaces("add", bad, a)[0], 0, repr(bad))
        code, _out, err = self.spaces("add", "🙂 Personal", a)
        self.assertNotEqual(code, 0)
        self.assertIn("already a space", err)

    def test_folders_the_editor_refuses_are_refused_with_its_reason(self):
        afile = os.path.join(self.home, "afile")
        open(afile, "w").close()
        for bad in (self.home, "/", afile, "relative/dir", "bad\x01dir"):
            code, _out, err = self.spaces("add", "X", bad)
            self.assertNotEqual(code, 0, bad)
            self.assertIn("isn't a usable notes folder", err, bad)
        self.assertEqual(self.names(), ["Law Notes"])

    def test_a_vanished_folder_is_shown_as_missing_not_removed(self):
        gone = self.folder("Gone")
        self.spaces("add", "Gone", gone)
        shutil.rmtree(gone)
        listing = self.listing()
        self.assertEqual([(s["name"], s["exists"]) for s in listing], [("Law Notes", False), ("Gone", False)])
        code, out, _ = self.spaces("tree", "Gone")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"missing": True, "children": []})
        os.makedirs(gone)
        self.assertTrue(self.listing()[1]["exists"])

    def test_a_damaged_file_is_left_alone_and_treated_as_empty(self):
        cfg = os.path.join(self.home, ".config", "lawnotes")
        os.makedirs(cfg)
        path = os.path.join(cfg, "spaces.json")
        for junk in (b"{not json", b"[1, 2]", b""):
            with open(path, "wb") as f:
                f.write(junk)
            self.assertEqual(self.names(), ["Law Notes"])
            code, _out, err = self.spaces("add", "A", self.folder("A"))
            self.assertNotEqual(code, 0)
            self.assertIn("damaged", err)
            self.assertNotEqual(self.spaces("select", "Law Notes")[0], 0)
            with open(path, "rb") as f:
                self.assertEqual(f.read(), junk)

    def test_an_unwritable_config_folder_fails_cleanly(self):
        cfg = os.path.join(self.home, ".config", "lawnotes")
        os.makedirs(cfg)
        os.chmod(cfg, 0o500)
        code, _out, err = self.spaces("add", "A", self.folder("A"))
        self.assertNotEqual(code, 0)
        self.assertIn("couldn't save", err)
        os.chmod(cfg, 0o700)
        self.assertEqual(self.names(), ["Law Notes"])

    def test_saved_tabs_persist_pinned_state_with_version_one(self):
        a = self.folder("A")
        self.spaces("add", "A", a)
        cfg = os.path.join(self.home, ".config", "lawnotes", "spaces.json")
        with open(cfg) as f:
            data = json.load(f)
        self.assertEqual(data["version"], 1)
        data["spaces"][1]["savedTabs"] = [{"path": "Tort/Duty.md", "pinned": True}, {"path": "Contract.md", "pinned": False}]
        data["spaces"][1]["tabs"] = ["Tort/Duty.md", "Contract.md"]
        data["spaces"][1]["activeTab"] = "Contract.md"
        with open(cfg, "w") as f:
            json.dump(data, f)
        self.spaces("last", "A", "Tort/Duty.md")
        with open(cfg) as f:
            saved = json.load(f)
        self.assertEqual(saved["version"], 1)
        self.assertEqual(saved["spaces"][1]["savedTabs"],
                         [{"path": "Tort/Duty.md", "pinned": True}, {"path": "Contract.md", "pinned": False}])
        self.assertEqual(saved["spaces"][1]["tabs"], ["Tort/Duty.md", "Contract.md"])

    def test_the_editor_names_itself_and_the_window_can_say_so(self):
        code, out, _ = self.spaces("version")
        self.assertEqual(code, 0)
        expected = subprocess.run([sys.executable, os.path.join(base.ROOT, "lawnotes.py"), "--version"],
                                  capture_output=True, text=True, env=self.env()).stdout.strip()
        self.assertEqual(out.strip(), expected)
        self.assertRegex(expected, r"^Law Notes CLI \S+ \(beta\)$")


class NotesFolderTests(SpacesCase):
    def check_first_space(self, case, env):
        with self.subTest(case=case):
            first = self.listing(env=env)[0]
            self.assertEqual(first["folder"], self.where(env))
            self.assertTrue(first["primary"])
            self.assertIn(self.home, first["folder"])      # the answer came from the temp HOME
            self.assertEqual(json.loads(self.spaces("primary", env=env)[1])["source"], case)

    def test_first_space_equals_lawnotes_where_in_every_case(self):
        cfg = os.path.join(self.home, ".config", "lawnotes")
        self.check_first_space("environment", self.env(LAWNOTES_DIR=self.folder("FromEnv")))
        os.makedirs(cfg)
        with open(os.path.join(cfg, "notes_dir"), "w") as f:
            f.write(self.folder("Chosen") + "\n")
        self.check_first_space("record", self.env())
        os.remove(os.path.join(cfg, "notes_dir"))
        os.makedirs(os.path.join(self.home, "UCL", "notes"))
        self.check_first_space("legacy", self.env())
        os.rmdir(os.path.join(self.home, "UCL", "notes"))
        self.check_first_space("default", self.env())

    def test_choosing_a_folder_records_it_for_the_command_the_editor_and_the_updater(self):
        chosen = self.folder("Elsewhere")
        code, _out, err = self.spaces("set-primary", chosen)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.where(self.env()), chosen)
        self.assertEqual(self.listing()[0]["folder"], chosen)
        with mock.patch.dict(os.environ, {"HOME": self.home}):
            os.environ.pop("LAWNOTES_DIR", None)
            self.assertEqual(base.lawnotes.notesdir.resolve(), (chosen, "record"))

    def test_refused_folders_get_the_editors_own_reason(self):
        afile = os.path.join(self.home, "afile")
        open(afile, "w").close()
        for bad in (self.home, "/", afile, "nope/relative", "bad\x02"):
            with self.subTest(folder=bad):
                code, out, _err = self.spaces("set-primary", bad)
                self.assertNotEqual(code, 0)
                with mock.patch.dict(os.environ, {"HOME": self.home}):
                    with self.assertRaises(ValueError) as caught:
                        base.lawnotes.notesdir.record(bad)
                self.assertEqual(json.loads(out), {"ok": False, "text": str(caught.exception)})
        self.assertFalse(os.path.exists(os.path.join(self.home, ".config", "lawnotes", "notes_dir")))

    def test_the_environment_still_wins_over_the_record(self):
        fixed = self.folder("Fixed")
        env = self.env(LAWNOTES_DIR=fixed)
        self.assertEqual(self.spaces("set-primary", self.folder("Other"), env=env)[0], 0)
        self.assertEqual(self.listing(env=env)[0]["folder"], fixed)    # recorded for next time, not used now


class TreeTests(SpacesCase):
    def make_tree(self):
        root = self.folder("Tree")
        files = ["Week 10/Intro.md", "Week 2/Intro.md", "Week 2/b note.txt", "Contract/Offer/Postal rule.md",
                 "top.md", "Duty (conflict 01 Jan 10.00.00).md", ".hidden/Secret.md", ".dot.md", "Contract/.also.md",
                 "image.png", "Contract/readme.rst", "Week 1/Zeta.md", "Week 1/alpha.md", "Résumé/café.md"]
        for rel in files:
            path = os.path.join(root, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write("x\n")
        os.symlink(os.path.join(root, "top.md"), os.path.join(root, "Linked.md"))
        os.symlink(os.path.join(root, "Week 2"), os.path.join(root, "LinkedFolder"))
        os.makedirs(os.path.join(root, "Empty folder"))
        return root

    def test_tree_has_the_notes_the_editor_lists_in_a_natural_order(self):
        root = self.make_tree()
        self.assertEqual(self.spaces("add", "Tree", root)[0], 0)
        code, out, err = self.spaces("tree", "Tree")
        self.assertEqual(code, 0, err)
        tree = json.loads(out)
        notes = []

        def walk(nodes):
            for n in nodes:
                if n["kind"] == "note":
                    notes.append(n["rel"])
                    self.assertTrue(n["path"].endswith(n["rel"]))
                else:
                    walk(n["children"])
        walk(tree["children"])
        with mock.patch.object(base.lawnotes, "NOTES_DIR", root):
            editor = [rel for _m, rel, _p in base.lawnotes.App.list_notes(None)]
        self.assertEqual(sorted(notes), sorted(editor))
        for hidden in (".hidden/Secret.md", ".dot.md", "image.png", "Contract/readme.rst"):
            self.assertNotIn(hidden, notes)
        self.assertIn("Duty (conflict 01 Jan 10.00.00).md", notes)     # the editor counts conflict copies as notes
        self.assertIn("Linked.md", notes)                               # a symlinked note is a note
        kinds = [n["kind"] for n in tree["children"]]
        self.assertEqual(kinds, sorted(kinds, key=lambda k: k != "folder"))   # folders first
        folders = [n["name"] for n in tree["children"] if n["kind"] == "folder"]
        self.assertLess(folders.index("Week 1"), folders.index("Week 2"))
        self.assertLess(folders.index("Week 2"), folders.index("Week 10"))   # numbers in number order
        self.assertNotIn("Empty folder", folders)                       # the editor lists notes: only folders holding some
        week1 = next(n for n in tree["children"] if n["name"] == "Week 1")
        self.assertEqual([c["name"] for c in week1["children"]], ["alpha", "Zeta"])   # case-insensitive


@unittest.skipUnless(have_pty(), "no pseudo-terminals here")
class SpacesRunTests(SpacesCase):
    """The editor behind the window, switched between spaces, headless."""

    def setUp(self):
        super().setUp()
        self.a = self.folder("SpaceA")
        self.b = self.folder("SpaceB")
        for folder, rel, text in ((self.a, "Tort/Duty.md", "# Alpha duty\n"), (self.a, "Tort/Other.md", "# Alpha other\n"),
                                  (self.b, "Law/Offer.md", "# Beta offer\n")):
            os.makedirs(os.path.dirname(os.path.join(folder, rel)), exist_ok=True)
            with open(os.path.join(folder, rel), "w") as f:
                f.write(text)
        self.assertEqual(self.spaces("set-primary", self.a)[0], 0)
        self.assertEqual(self.spaces("add", "Beta", self.b)[0], 0)
        self.first = self.listing()[0]["name"]
        self.assertEqual(self.spaces("last", self.first, "Tort/Duty.md")[0], 0)
        self.assertEqual(self.spaces("last", "Beta", "Law/Offer.md")[0], 0)

    def read(self, folder, rel):
        with open(os.path.join(folder, rel)) as f:
            return f.read()

    def tree_files(self, folder):
        return sorted(os.path.relpath(os.path.join(r, f), folder) for r, _d, fs in os.walk(folder) for f in fs)

    def run_host(self, script, env=None):
        r = subprocess.run([EXE, "--repo", base.ROOT, "--spaces-run", "100", "30"], input=script.encode(),
                           capture_output=True, env=env or self.env(), timeout=90)
        out = r.stdout.decode().split("\n")
        end = max(i for i, line in enumerate(out) if line.startswith("space "))
        info = {}
        for line in out[end:]:
            key, _, value = line.partition(" ")
            info.setdefault(key.rstrip(":"), value)
        return out[:end], info, r

    def test_a_note_asked_for_through_the_request_file_opens(self):
        screen, info, r = self.run_host("wait 1500\nopen Tort/Other.md\nwait 2500\n")
        self.assertIn("# Alpha other", "\n".join(screen), r.stderr.decode())
        self.assertEqual(info["note"], "Tort/Other.md")      # the sidebar learns the open note from the status bar
        self.assertEqual(info["space"], self.first)

    def test_switching_saves_the_first_editor_and_starts_the_second_on_the_other_folder(self):
        before_a, before_b = self.tree_files(self.a), self.tree_files(self.b)
        screen, info, r = self.run_host("wait 1500\nsend unsaved \nwait 700\nselect Beta\nwait 4000\n")
        self.assertEqual(info["space"], "Beta", r.stderr.decode())
        self.assertIn("# Beta offer", "\n".join(screen))
        self.assertEqual(self.read(self.a, "Tort/Duty.md"), "unsaved # Alpha duty\n")
        self.assertEqual(self.read(self.b, "Law/Offer.md"), "# Beta offer\n")
        self.assertEqual(self.tree_files(self.a), before_a)
        self.assertEqual(self.tree_files(self.b), before_b)
        self.assertEqual([s["name"] for s in self.listing() if s["selected"]], ["Beta"])
        self.assertEqual([s.get("last") for s in self.listing()], ["Tort/Duty.md", "Law/Offer.md"])

    def test_spaces_do_not_share_one_version_history(self):
        self.run_host("wait 1500\nselect Beta\nwait 3000\nquit\nwait 3000\n")
        names = [os.path.basename(h) for h in glob.glob(os.path.join(self.home, "history*.git"))]
        self.assertIn("history.git", names)
        self.assertTrue(any(re.fullmatch(r"history-[0-9a-f]+\.git", n) for n in names), names)

    def test_a_switch_is_refused_while_the_first_editor_has_not_left(self):
        _screen, info, _r = self.run_host("wait 1500\nselect Beta\nwait 300\n", env=self.env(LAWNOTES_WINDOW_STOP_MS="1"))
        self.assertIn("hasn't finished saving", info["blocked"])
        self.assertNotEqual(info["space"], "Beta")      # never a second editor on top of the first


class TransparencyTests(unittest.TestCase):
    @staticmethod
    def ask(*lines):
        r = subprocess.run([EXE, "--appearance"], input="\n".join(lines).encode(), capture_output=True, timeout=30)
        return r.stdout.decode().split()

    def test_opacity_steps_stay_between_sixty_and_ninety_five_percent(self):
        self.assertEqual(self.ask("more 0.85", "more 0.60", "more 0.65", "less 0.90", "less 0.95", "less 0.60"),
                         ["0.80", "0.60", "0.60", "0.95", "0.95", "0.65"])
        down = ["more 0.95", "more 0.90", "more 0.85", "more 0.80", "more 0.75", "more 0.70", "more 0.65", "more 0.60"]
        self.assertEqual(self.ask(*down), ["0.90", "0.85", "0.80", "0.75", "0.70", "0.65", "0.60", "0.60"])
        self.assertEqual(self.ask("more 0.12", "less 0.99", "more 0.8300001"), ["0.60", "0.95", "0.80"])

    def test_sidebar_text_is_light_on_dark_backgrounds_and_dark_on_light_ones(self):
        self.assertEqual(self.ask("dark bg=#5f0000", "dark bg=#000000", "dark bg=#1c1c1c", "dark bg=#ffffff",
                                  "dark bg=#fdf6e3", "dark bg=#00ff00", "dark bg=#0000ff"),
                         ["dark", "dark", "dark", "light", "light", "light", "dark"])

    def test_it_is_opaque_when_off_when_reduce_transparency_is_on_and_in_full_screen(self):
        self.assertEqual(self.ask("effective off 0.80 reduce=0 full=0", "effective on 0.80 reduce=0 full=0",
                                  "effective on 0.80 reduce=1 full=0", "effective on 0.80 reduce=0 full=1",
                                  "effective on 0.10 reduce=0 full=0"),
                         ["1.00", "0.80", "1.00", "1.00", "0.60"])

    def test_which_cells_count_as_the_plain_background(self):
        self.assertEqual(self.ask("plain bg=default reverse=0 base=#5f0000",      # the terminal default
                                  "plain bg=52 reverse=0 base=#5f0000",           # the editor's NERV background, painted explicitly
                                  "plain bg=#5f0000 reverse=0 base=#5f0000",
                                  "plain bg=88 reverse=0 base=#5f0000",           # a status bar
                                  "plain bg=208 reverse=0 base=#5f0000",          # a selection or key hint
                                  "plain bg=default reverse=1 base=#5f0000",      # reversed: the text colour is its background
                                  "plain bg=52 reverse=1 base=#5f0000",
                                  "plain bg=54 reverse=0 base=#5f0087"),          # another theme's own background
                         ["plain", "plain", "plain", "opaque", "opaque", "opaque", "opaque", "plain"])


def reports_of(data, cols=60, rows=4):
    """The note reports the screen model read from raw terminal bytes (`R PATH` lines of --render --osc), and its grid."""
    r = subprocess.run([EXE, "--render", str(cols), str(rows), "--osc"], input=data, capture_output=True, timeout=60)
    assert r.returncode == 0, r.stderr.decode()
    lines = r.stdout.decode("utf-8").split("\n")
    return [line[2:] for line in lines[rows + 1:] if line.startswith("R ")], lines[:rows]


class NoteReportParserTests(unittest.TestCase):
    """The editor's OSC 7 report: read exactly, never shown, and every other OSC swallowed."""

    def test_a_report_is_percent_decoded_and_ends_at_bel_or_st(self):
        got, grid = reports_of(b"\x1b]7;file:///a%20b/caf%C3%A9%2550.md\x07\x1b]7;file://host/x/y.md\x1b\\done")
        self.assertEqual(got, ["/a b/café%50.md", "/x/y.md"])
        self.assertEqual(grid[0].rstrip(), "done")

    def test_an_empty_report_means_no_note_is_shown(self):
        self.assertEqual(reports_of(b"\x1b]7;\x07")[0], [""])

    def test_the_report_never_reaches_the_grid_and_mixes_with_normal_output(self):
        got, grid = reports_of(b"ab\x1b[1;31mcd\x1b]7;file:///n/A.md\x07ef\r\nline2\x1b]7;file:///n/B.md\x1b\\")
        self.assertEqual(got, ["/n/A.md", "/n/B.md"])
        self.assertEqual(grid[0].rstrip(), "abcdef")
        self.assertEqual(grid[1].rstrip(), "line2")
        self.assertFalse(any("file:" in line or "7;" in line for line in grid))

    def test_cut_at_every_byte_the_stream_gives_the_same_screen_and_reports(self):
        data = (b"first\x1b]7;file:///n/Caf%C3%A9.md\x07 second \x1b[7mrev\x1b[m\x1b]7;\x1b\\tail\x1b]0;a title\x07"
                b"\x1b]7;file:///n/Z.md\x07end")
        r = subprocess.run([EXE, "--render", "40", "4", "--splits", "1"], input=data, capture_output=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout.decode() + r.stderr.decode())
        self.assertRegex(r.stdout.decode(), r"splits ok \d+ of \d+")
        self.assertEqual(reports_of(data)[0], ["/n/Café.md", "", "/n/Z.md"])
        one_by_one = subprocess.run([EXE, "--render", "40", "4", "--osc", "--chunk", "1"], input=data, capture_output=True, timeout=60)
        self.assertEqual([x for x in one_by_one.stdout.decode().split("\n") if x.startswith("R ")],
                         ["R /n/Café.md", "R ", "R /n/Z.md"])

    def test_malformed_reports_are_swallowed(self):
        bad = [
            b"\x1b]7;file:///n/%ZZ.md\x07",            # not percent-encoding
            b"\x1b]7;file:///n/%0A.md\x07",            # a control character in the path
            b"\x1b]7;file:///n/%FF%FE.md\x07",         # not UTF-8
            b"\x1b]7;http://example.com/x.md\x07",     # not a file URL
            b"\x1b]7;file://nopath\x07",               # no path
            b"\x1b]7;/n/plain.md\x07",                 # not a URL at all
            b"\x1b]7;file:///n/cut\x18",               # cancelled (CAN)
            b"\x1b]7;file:///n/cut\x1ab",              # cancelled (SUB)
            b"\x1b]7;file:///n/cut\x1bb",              # ESC then something else: not a terminator
            b"\x1b]70;file:///n/x.md\x07",             # another OSC number
            b"\x1b]8;;http://x\x07", b"\x1b]52;c;aGVsbG8=\x07", b"\x1b]0;title\x07",
            b"\x1b]7;file:///" + b"a" * 20000 + b".md\x07",   # over-long
        ]
        for data in bad:
            got, grid = reports_of(data + b"ok")
            self.assertEqual(got, [], data[:40])
            self.assertTrue(grid[0].rstrip().endswith("ok"), (data[:40], grid[0]))   # what follows is ordinary text again
            self.assertNotIn("file:", "".join(grid))

    def test_a_good_report_after_an_over_long_one_still_works(self):
        got, grid = reports_of(b"\x1b]7;file:///" + b"a" * 30000 + b"\x07x\x1b]7;file:///n/B.md\x07y")
        self.assertEqual(got, ["/n/B.md"])
        self.assertEqual(grid[0].rstrip(), "xy")

    def test_osc_7770_workspace_tabs_report_is_parsed_up_to_64k_without_touching_grid(self):
        preview = "x" * 200
        payload = json.dumps({
            "active": "tab-1",
            "tabs": [{"id": "tab-1", "path": "/n/One.md", "title": "One", "dirty": True,
                      "pinned": True, "pane_count": 2, "exam_left": "12m", "oscola_count": 1, "preview": preview}] * 25
        }).encode()
        self.assertGreater(len(payload), 8192)
        stream = b"hi\x1b]7770;" + payload + b"\x07!"
        r = subprocess.run([EXE, "--render", "40", "4", "--osc"], input=stream, capture_output=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr.decode())
        lines = r.stdout.decode("utf-8").split("\n")
        self.assertEqual(lines[0].rstrip(), "hi!")
        tab_reports = [line[2:] for line in lines[5:] if line.startswith("T ")]
        self.assertEqual(len(tab_reports), 1)
        self.assertEqual(json.loads(tab_reports[0])["active"], "tab-1")


class TabModelTests(unittest.TestCase):
    """`window --tabs`: every rule of the tab strip, headless."""

    @staticmethod
    def ask(*lines):
        r = subprocess.run([EXE, "--tabs"], input="\n".join(lines).encode(), capture_output=True, timeout=30)
        assert r.returncode == 0, r.stderr.decode()
        return json.loads(r.stdout.decode().strip().split("\n")[-1])

    @staticmethod
    def paths(state):
        return [t["path"] for t in state["tabs"]]

    @staticmethod
    def active(state):
        return [t["path"] for t in state["tabs"] if t["active"]]

    def test_a_reported_note_is_appended_once_and_becomes_active(self):
        s = self.ask("open /n/A.md", "open /n/B.md", "open /n/A.md", "open /n/C.md", "open /n/B.md")
        self.assertEqual(self.paths(s), ["/n/A.md", "/n/B.md", "/n/C.md"])
        self.assertEqual(self.active(s), ["/n/B.md"])
        self.assertEqual(self.ask("open", "open /n/A.md")["tabs"][0]["path"], "/n/A.md")   # an empty report is ignored

    def test_two_spellings_of_one_file_are_one_tab(self):
        folder = os.path.realpath(tempfile.mkdtemp(dir=base.TMP))
        real = os.path.join(folder, "Real.md")
        with open(real, "w") as f:
            f.write("x")
        os.symlink(real, os.path.join(folder, "Link.md"))
        os.makedirs(os.path.join(folder, "sub"))
        s = self.ask(f"open {real}", f"open {folder}/Link.md", f"open {folder}/sub/../Real.md", f"open {folder}/./Real.md")
        self.assertEqual(len(s["tabs"]), 1, s)

    def test_closing_takes_a_tab_off_the_strip_without_telling_the_editor(self):
        s = self.ask("open /n/A.md", "open /n/B.md", "open /n/C.md", "close /n/A.md")
        self.assertEqual(self.paths(s), ["/n/B.md", "/n/C.md"])
        self.assertEqual(self.active(s), ["/n/C.md"])
        self.assertEqual(s["requests"], [])                     # a tab that was not active: nothing to ask

    def test_closing_the_active_tab_asks_for_its_neighbour(self):
        s = self.ask("open /n/A.md", "open /n/B.md", "open /n/C.md", "active /n/B.md", "close /n/B.md")
        self.assertEqual(s["requests"], ["/n/C.md"])            # the right neighbour
        self.assertEqual(self.active(s), ["/n/C.md"])
        s = self.ask("open /n/A.md", "open /n/B.md", "open /n/C.md", "close /n/C.md")
        self.assertEqual(s["requests"], ["/n/B.md"])            # no right neighbour: the left
        self.assertEqual(self.active(s), ["/n/B.md"])

    def test_closing_the_last_tab_leaves_an_empty_strip_and_asks_for_nothing(self):
        s = self.ask("open /n/A.md", "close /n/A.md")
        self.assertEqual(s["tabs"], [])
        self.assertEqual(s["requests"], [])
        self.assertEqual(self.ask("close /n/never.md")["tabs"], [])

    def test_clicking_a_tab_is_only_a_request(self):
        s = self.ask("open /n/A.md", "open /n/B.md", "click /n/A.md")
        self.assertEqual(s["requests"], ["/n/A.md"])
        self.assertEqual(self.active(s), ["/n/B.md"])           # the strip follows the editor's report, not the click

    def test_the_cap_drops_the_least_recently_active_tab(self):
        opens = [f"open /n/N{i}.md" for i in range(1, 13)]
        s = self.ask(*opens)
        self.assertEqual(len(s["tabs"]), 12)
        s = self.ask(*opens, "active /n/N1.md", "open /n/N13.md")
        self.assertEqual(len(s["tabs"]), 12)
        self.assertNotIn("/n/N2.md", self.paths(s))             # N1 was used again, so N2 is the oldest
        self.assertIn("/n/N1.md", self.paths(s))
        self.assertEqual(self.active(s), ["/n/N13.md"])
        s = self.ask(*opens, "open /n/N13.md", "open /n/N14.md", "open /n/N15.md")
        self.assertEqual(self.paths(s)[0], "/n/N4.md")
        self.assertEqual(len(s["tabs"]), 12)

    def test_notes_that_are_gone_are_pruned_at_the_rescan(self):
        s = self.ask("open /n/A.md", "open /n/B.md", "open /n/C.md", "exists /n/A.md 0")
        self.assertEqual(self.paths(s), ["/n/B.md", "/n/C.md"])
        s = self.ask("open /n/A.md", "open /n/B.md", "exists /n/B.md 0")      # the active one
        self.assertEqual(self.paths(s), ["/n/A.md"])
        self.assertEqual(self.active(s), [])
        s = self.ask("open /n/A.md", "open /n/B.md", "exists /n/B.md 0", "open /n/B2.md")   # renamed: the old goes, the new is appended
        self.assertEqual(self.paths(s), ["/n/A.md", "/n/B2.md"])

    def test_each_space_keeps_its_own_list_for_the_session(self):
        s = self.ask("space One", "open /one/A.md", "open /one/B.md", "space Two", "open /two/C.md", "space One")
        self.assertEqual(self.paths(s), ["/one/A.md", "/one/B.md"])
        self.assertEqual(s["lists"], {"One": ["/one/A.md", "/one/B.md"], "Two": ["/two/C.md"], "main": []})
        self.assertEqual(self.paths(self.ask("space One", "open /one/A.md", "space Two")), [])

    def test_titles_are_the_file_name_and_add_folders_only_for_duplicates(self):
        s = self.ask("open /n/Tort/Duty.md", "open /n/Contract/Duty.md", "open /n/Offer.md", "open /n/Notes.txt")
        self.assertEqual([t["title"] for t in s["tabs"]], ["Tort/Duty", "Contract/Duty", "Offer", "Notes"])
        s = self.ask("open /n/a/x/Duty.md", "open /n/b/x/Duty.md", "open /n/Duty.md")
        self.assertEqual([t["title"] for t in s["tabs"]], ["a/x/Duty", "b/x/Duty", "n/Duty"])
        s = self.ask("open /n/Café ☕.md")
        self.assertEqual(s["tabs"][0]["title"], "Café ☕")
        s = self.ask("open /n/Tort/Duty.md", "open /n/Contract/Duty.md", "close /n/Contract/Duty.md")
        self.assertEqual(s["tabs"][0]["title"], "Duty")          # unique again once the other is closed

    def test_next_and_previous_wrap_round(self):
        s = self.ask("open /n/A.md", "open /n/B.md", "open /n/C.md", "next", "prev", "active /n/A.md", "prev")
        self.assertEqual(s["requests"], ["/n/A.md", "/n/B.md", "/n/C.md"])
        self.assertEqual(self.ask("open /n/A.md", "next")["requests"], [])   # one tab: nothing to show

    def test_apply_report_pin_reorder_close_others_and_split_preservation(self):
        rep1 = json.dumps({"active": "t1", "tabs": [
            {"id": "t1", "path": "/n/A.md", "title": "A", "dirty": False, "pinned": False, "pane_count": 1, "exam_left": "", "oscola_count": 0, "preview": "alpha"},
            {"id": "t2", "path": "/n/B.md", "title": "B", "dirty": True, "pinned": False, "pane_count": 1, "exam_left": "12m", "oscola_count": 2, "preview": "beta"},
        ]})
        rep_split = json.dumps({"active": "t1", "tabs": [
            {"id": "t1", "path": "/n/C.md", "title": "C", "dirty": False, "pinned": False, "pane_count": 2, "exam_left": "", "oscola_count": 0, "preview": "gamma"},
            {"id": "t2", "path": "/n/B.md", "title": "B", "dirty": True, "pinned": False, "pane_count": 1, "exam_left": "12m", "oscola_count": 2, "preview": "beta"},
        ]})
        s = self.ask(f"report {rep1}", "pin /n/B.md")
        self.assertEqual([t["path"] for t in s["tabs"]], ["/n/B.md", "/n/A.md"])
        self.assertEqual([t["pinned"] for t in s["tabs"]], [True, False])
        s2 = self.ask(f"report {rep1}", "pin /n/B.md", "closeothers /n/A.md")
        self.assertEqual([t["path"] for t in s2["tabs"]], ["/n/B.md", "/n/A.md"])  # pinned B survives closeothers
        s3 = self.ask(f"report {rep1}", f"report {rep_split}")
        self.assertIn("/n/A.md", [t["path"] for t in s3["tabs"]])  # dormant A preserved on split

    def test_detach_clears_live_ids_rejects_malformed_reports_and_preserves_dormant_pins(self):
        rep_base = json.dumps({"active": "t1", "tabs": [
            {"id": "t1", "path": "/n/A.md", "title": "A", "dirty": False, "pinned": False, "pane_count": 1, "exam_left": "", "oscola_count": 0, "preview": "a"},
            {"id": "t2", "path": "/n/B.md", "title": "B", "dirty": False, "pinned": False, "pane_count": 1, "exam_left": "", "oscola_count": 0, "preview": "b"},
        ]})
        rep_dup = json.dumps({"active": "t1", "tabs": [
            {"id": "t1", "path": "/n/X.md", "title": "X", "dirty": False, "pinned": False, "pane_count": 1, "exam_left": "", "oscola_count": 0, "preview": ""},
            {"id": "t1", "path": "/n/Y.md", "title": "Y", "dirty": False, "pinned": False, "pane_count": 1, "exam_left": "", "oscola_count": 0, "preview": ""},
        ]})
        rep_empty_id = json.dumps({"active": "t1", "tabs": [
            {"id": "", "path": "/n/X.md", "title": "X", "dirty": False, "pinned": False, "pane_count": 1, "exam_left": "", "oscola_count": 0, "preview": ""},
        ]})
        rep_bad_active = json.dumps({"active": "missing", "tabs": [
            {"id": "t9", "path": "/n/Z.md", "title": "Z", "dirty": False, "pinned": False, "pane_count": 1, "exam_left": "", "oscola_count": 0, "preview": ""},
        ]})
        # Reject malformed reports without mutating existing tabs
        for bad in (rep_dup, rep_empty_id, rep_bad_active):
            s = self.ask(f"report {rep_base}", f"report {bad}")
            self.assertEqual([t["path"] for t in s["tabs"]], ["/n/A.md", "/n/B.md"])

        # Detach clears live IDs so a new editor process can re-report the same paths cleanly
        s_det = self.ask(f"report {rep_base}", "pin /n/B.md", "detach")
        self.assertEqual([t["id"] for t in s_det["tabs"]], ["", ""])
        self.assertEqual([t["pinned"] for t in s_det["tabs"]], [True, False])

        # Re-attaching with a single unpinned report preserves dormant pinned B
        rep_reattach = json.dumps({"active": "new-1", "tabs": [
            {"id": "new-1", "path": "/n/A.md", "title": "A", "dirty": False, "pinned": False, "pane_count": 1, "exam_left": "", "oscola_count": 0, "preview": ""},
        ]})
        s_re = self.ask(f"report {rep_base}", "pin /n/B.md", "detach", f"report {rep_reattach}")
        by_path = {t["path"]: t for t in s_re["tabs"]}
        self.assertTrue(by_path["/n/B.md"]["pinned"])
        self.assertEqual(by_path["/n/A.md"]["id"], "new-1")

    def test_prune_keeps_live_unsaved_drafts_and_drops_missing_dormant(self):
        rep_live = json.dumps({"active": "t1", "tabs": [
            {"id": "t1", "path": "/n/UnsavedDraft.md", "title": "UnsavedDraft", "dirty": True, "pinned": False, "pane_count": 1, "exam_left": "", "oscola_count": 0, "preview": ""},
        ]})
        s = self.ask("open /n/MissingDormant.md", f"report {rep_live}", "exists /n/MissingDormant.md 0", "exists /n/UnsavedDraft.md 0")
        self.assertEqual([t["path"] for t in s["tabs"]], ["/n/UnsavedDraft.md"])
        self.assertEqual(s["tabs"][0]["id"], "t1")

        # Duplicate-id / partial close safeguard: Dormant(B) before Live(t1, A) must close only B or preserve A once
        rep_base = json.dumps({"active": "t1", "tabs": [
            {"id": "t1", "path": "/n/A.md", "title": "A", "dirty": False, "pinned": False, "pane_count": 1, "exam_left": "", "oscola_count": 0, "preview": "a"},
            {"id": "t2", "path": "/n/B.md", "title": "B", "dirty": False, "pinned": False, "pane_count": 1, "exam_left": "", "oscola_count": 0, "preview": "b"},
        ]})
        rep_live_a = json.dumps({"active": "t1", "tabs": [
            {"id": "t1", "path": "/n/A.md", "title": "A", "dirty": False, "pinned": False, "pane_count": 1, "exam_left": "", "oscola_count": 0, "preview": ""},
        ]})
        rep_live_empty = json.dumps({"active": "", "tabs": []})
        s_slot = self.ask(f"report {rep_base}", "detach", f"report {rep_live_a}", f"report {rep_live_empty}")
        # B stayed dormant and was not mistakenly matched by live report; closing live empty keeps dormant B only
        self.assertEqual([t["path"] for t in s_slot["tabs"]], ["/n/B.md"])

        # Confirmed live reorder overrides prior strip order
        rep_reordered = json.dumps({"active": "t2", "tabs": [
            {"id": "t2", "path": "/n/B.md", "title": "B", "dirty": False, "pinned": False, "pane_count": 1, "exam_left": "", "oscola_count": 0, "preview": "b"},
            {"id": "t1", "path": "/n/A.md", "title": "A", "dirty": False, "pinned": False, "pane_count": 1, "exam_left": "", "oscola_count": 0, "preview": "a"},
        ]})
        s_ord = self.ask(f"report {rep_base}", f"report {rep_reordered}")
        self.assertEqual([t["path"] for t in s_ord["tabs"]], ["/n/B.md", "/n/A.md"])

        # Multi-part TabsReport chunk reassembly (`gen`, `part`, `total`) preserves rejected_cmds and max rejected_seqs
        chunk0 = json.dumps({
            "gen": 9, "part": 0, "total": 2, "active": "t2", "ack": 4,
            "rejected": True, "rejected_cmds": ["reorder_tab"], "rejected_seqs": {"reorder_tab": 4},
            "tabs": [
                {"id": "t1", "path": "/n/A.md", "title": "A", "dirty": False, "pinned": False, "pane_count": 1, "exam_left": "", "oscola_count": 0, "preview": "a"},
            ],
        })
        chunk1 = json.dumps({
            "gen": 9, "part": 1, "total": 2, "active": "t2", "ack": 4,
            "rejected_cmds": ["close_others"], "rejected_seqs": {"close_others": 3, "reorder_tab": 2},
            "tabs": [
                {"id": "t2", "path": "/n/B.md", "title": "B", "dirty": False, "pinned": False, "pane_count": 1, "exam_left": "", "oscola_count": 0, "preview": "b"},
            ],
        })
        s_chunked = self.ask(
            f"report {chunk0}",
            f"report {chunk1}",
            "wasrejected close_others 3",
            "wasrejected close_others 4",
            "wasrejected reorder_tab 4",
            "wasrejected reorder_tab 5",
        )
        self.assertEqual([t["path"] for t in s_chunked["tabs"]], ["/n/A.md", "/n/B.md"])
        self.assertEqual(self.active(s_chunked), ["/n/B.md"])
        self.assertTrue(s_chunked["rejected"])
        self.assertEqual(s_chunked["rejected_cmds"], ["close_others", "reorder_tab"])
        self.assertEqual(s_chunked["rejected_seqs"], {"reorder_tab": 4, "close_others": 3})
        self.assertEqual(s_chunked["requests"], ["1", "0", "1", "0"])

    def test_load_preserves_pinned_and_active_tabs_over_cap(self):
        entries = [{"path": f"/n/N{i:02d}.md", "pinned": (i < 2)} for i in range(14)]
        payload = json.dumps({"entries": entries, "active": "/n/N13.md"})
        s = self.ask(f"load {payload}")
        paths = [t["path"] for t in s["tabs"]]
        self.assertEqual(len(paths), 12)
        self.assertIn("/n/N00.md", paths)
        self.assertIn("/n/N01.md", paths)
        self.assertIn("/n/N13.md", paths)
        self.assertEqual(self.active(s), ["/n/N13.md"])

    def test_oversized_osc_frame_increments_osc_too_long_count(self):
        oversize = b"\x1b]7770;" + (b"x" * 70000) + b"\x07"
        r = subprocess.run([EXE, "--render", "20", "5", "--osc"], input=oversize, capture_output=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr.decode())
        self.assertIn("O 1", r.stdout.decode())

    def test_assembler_propagates_rejected_and_ack_across_chunks(self):
        c0 = json.dumps({"gen": 5, "part": 0, "total": 2, "active": "t1", "ack": 3, "rejected": True, "tabs": [
            {"id": "t1", "path": "/n/A.md", "title": "A", "dirty": False, "pinned": False, "pane_count": 1, "exam_left": "", "oscola_count": 0, "preview": ""},
        ]})
        c1 = json.dumps({"gen": 5, "part": 1, "total": 2, "active": "t1", "ack": 5, "tabs": [
            {"id": "t2", "path": "/n/B.md", "title": "B", "dirty": False, "pinned": False, "pane_count": 1, "exam_left": "", "oscola_count": 0, "preview": ""},
        ]})
        s = self.ask(f"report {c0}", f"report {c1}")
        self.assertEqual([t["path"] for t in s["tabs"]], ["/n/A.md", "/n/B.md"])
        self.assertEqual(s["ack"], 5)
        self.assertTrue(s["rejected"])

    def test_load_12_pinned_keeps_unpinned_active_tab(self):
        entries = [{"path": f"/n/P{i:02d}.md", "pinned": True} for i in range(12)] + [{"path": "/n/Active.md", "pinned": False}]
        payload = json.dumps({"entries": entries, "active": "/n/Active.md"})
        s = self.ask(f"load {payload}")
        paths = [t["path"] for t in s["tabs"]]
        self.assertEqual(len(paths), 13)
        self.assertIn("/n/Active.md", paths)
        self.assertEqual(self.active(s), ["/n/Active.md"])

    def test_tabs_bar_drop_destination_rightward_and_leftward_drags(self):
        s = self.ask(
            "dropdest 0 60 50 150 250 350",
            "dropdest 0 200 50 150 250 350",
            "dropdest 0 400 50 150 250 350",
            "dropdest 3 100 50 150 250 350",
            "dropdest 2 10 50 150 250 350",
        )
        self.assertEqual(s["requests"], ["0", "1", "3", "1", "0"])


class ColourHelperTests(unittest.TestCase):
    @staticmethod
    def ask(*lines):
        r = subprocess.run([EXE, "--appearance"], input="\n".join(lines).encode(), capture_output=True, timeout=30)
        return r.stdout.decode().split()

    @staticmethod
    def channels(hexcolour):
        return [int(hexcolour[i:i + 2], 16) for i in (1, 3, 5)]

    @staticmethod
    def luma(c):
        return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]

    def test_the_surround_is_the_notes_background_pulled_thirty_percent_towards_black(self):
        for base in ("#5f0000", "#1c1c1c", "#ffffff", "#fdf6e3", "#00ff00", "#000000", "#808080"):
            got = self.ask(f"surround {base}")[0]
            want = [int(c * 0.7 + 0.5) for c in self.channels(base)]
            self.assertEqual(self.channels(got), want, base)

    def test_the_surround_is_darker_than_the_card_and_the_hairline_lighter_than_the_surround(self):
        for base in ("#5f0000", "#1c1c1c", "#ffffff", "#fdf6e3", "#808080", "#0000ff"):
            surround, hairline = self.ask(f"surround {base}", f"hairline {base}")
            self.assertLess(self.luma(self.channels(surround)), self.luma(self.channels(base)), base)
            self.assertGreater(self.luma(self.channels(hairline)), self.luma(self.channels(surround)), base)
        self.assertEqual(self.ask("surround #000000", "hairline #000000")[0], "#000000")     # black has nothing to darken

    def test_text_follows_the_surround_not_the_notes_background(self):
        got = []
        for base in ("#5f0000", "#1c1c1c", "#ffffff", "#fdf6e3", "#808080", "#ffffcc"):
            surround = self.ask(f"surround {base}")[0]
            got.append(self.ask(f"dark bg={surround}")[0])
        self.assertEqual(got, ["dark", "dark", "light", "light", "dark", "light"])


@unittest.skipUnless(have_pty(), "no pseudo-terminals here")
class TabsHostTests(SpacesCase):
    """The editor behind the window, reporting its note: tabs follow, and come back next time."""

    def setUp(self):
        super().setUp()
        self.a = self.folder("SpaceA")
        for rel, text in (("Tort/Duty.md", "# Alpha duty\n"), ("Tort/Other.md", "# Alpha other\n"), ("Contract.md", "# Contract\n")):
            os.makedirs(os.path.dirname(os.path.join(self.a, rel)), exist_ok=True)
            with open(os.path.join(self.a, rel), "w") as f:
                f.write(text)
        self.assertEqual(self.spaces("set-primary", self.a)[0], 0)
        self.assertEqual(self.spaces("last", self.listing()[0]["name"], "Tort/Duty.md")[0], 0)

    def run_host(self, script, cols=100, rows=30):
        r = subprocess.run([EXE, "--repo", base.ROOT, "--spaces-run", str(cols), str(rows)], input=script.encode(),
                           capture_output=True, env=self.env(), timeout=90)
        out = r.stdout.decode().split("\n")
        end = max(i for i, line in enumerate(out) if line.startswith("space "))
        info = {}
        for line in out[end:]:
            key, _, value = line.partition(" ")
            info.setdefault(key.rstrip(":"), value)
        info["tabs"] = json.loads(info["tabs"])
        return "\n".join(out[:end]), info, r

    def test_opening_two_notes_gives_two_tabs_and_selecting_the_first_shows_it(self):
        screen, info, r = self.run_host("wait 1500\nopen Tort/Other.md\nwait 2000\n")
        self.assertEqual([t["title"] for t in info["tabs"]], ["Duty", "Other"], r.stderr.decode())
        self.assertEqual([t["active"] for t in info["tabs"]], [False, True])
        self.assertIn("# Alpha other", screen)
        screen, info, r = self.run_host("wait 1500\nopen Tort/Other.md\nwait 2000\ntab Tort/Duty.md\nwait 2500\n")
        self.assertIn("# Alpha duty", screen, r.stderr.decode())
        self.assertEqual([t["active"] for t in info["tabs"]], [True, False])
        self.assertEqual(info["note"], "Tort/Duty.md")

    def test_the_tabs_come_back_next_launch_and_missing_notes_are_dropped(self):
        self.run_host("wait 1500\nopen Tort/Other.md\nwait 2000\nopen Contract.md\nwait 2000\n")
        with open(os.path.join(self.home, ".config", "lawnotes", "spaces.json")) as f:
            saved = json.load(f)
        self.assertEqual(saved["spaces"][0]["tabs"], ["Tort/Duty.md", "Tort/Other.md", "Contract.md"])
        self.assertEqual(saved["spaces"][0]["activeTab"], "Contract.md")
        os.remove(os.path.join(self.a, "Tort", "Other.md"))
        _screen, info, _r = self.run_host("wait 800\n")
        self.assertEqual([t["path"].replace(os.path.realpath(self.a) + "/", "").replace(self.a + "/", "") for t in info["tabs"]],
                         ["Tort/Duty.md", "Contract.md"])
        # Directory named like a previously saved tab note is also dropped on restore (isRegularNoteFile)
        os.remove(os.path.join(self.a, "Contract.md"))
        os.mkdir(os.path.join(self.a, "Contract.md"))
        _screen_d, info_d, r_d = self.run_host("wait 800\n")
        self.assertEqual([t["path"].replace(os.path.realpath(self.a) + "/", "").replace(self.a + "/", "") for t in info_d["tabs"]],
                         ["Tort/Duty.md"], r_d.stderr.decode())

    def test_closing_the_active_tab_shows_its_neighbour_and_closing_another_does_nothing(self):
        screen, info, r = self.run_host("wait 1500\nopen Tort/Other.md\nwait 2000\nclosetab Tort/Other.md\nwait 2500\n")
        self.assertEqual([t["title"] for t in info["tabs"]], ["Duty"], r.stderr.decode())
        self.assertIn("# Alpha duty", screen)
        screen, info, _r = self.run_host("wait 1500\nopen Tort/Other.md\nwait 2000\nclosetab Tort/Duty.md\nwait 800\n")
        self.assertEqual([t["title"] for t in info["tabs"]], ["Other"])
        self.assertIn("# Alpha other", screen)

    def test_a_symlinked_note_and_a_hidden_file_are_handled(self):
        outside = os.path.join(self.folder("Outside"), "Real.md")
        with open(outside, "w") as f:
            f.write("# Linked\n")
        os.symlink(outside, os.path.join(self.a, "Link.md"))
        _screen, info, r = self.run_host("wait 1500\nopen Link.md\nwait 2000\n")
        self.assertEqual(info["note"], "Link.md", r.stderr.decode())      # inside the folder by its own name
        self.assertEqual([t["title"] for t in info["tabs"]], ["Duty", "Link"])

    def test_a_narrow_window_still_reports_the_right_note(self):
        _screen, info, r = self.run_host("wait 1800\nopen Tort/Other.md\nwait 2500\n", cols=30, rows=30)
        self.assertEqual(info["note"], "Tort/Other.md", r.stderr.decode())
        self.assertEqual([t["title"] for t in info["tabs"]], ["Duty", "Other"])

    def test_the_active_pane_of_a_split_decides_not_the_left_one(self):
        _screen, info, r = self.run_host("wait 1500\nsend \\ed\nwait 1200\nsend Contract\nwait 500\nsend \\r\nwait 2500\n")
        self.assertEqual(info["note"], "Contract.md", r.stderr.decode())   # the status bar of the left pane still says Duty
        self.assertEqual([t["active"] for t in info["tabs"]], [False, True])

    def test_space_switch_and_relaunch_preserves_pinned_active_tab(self):
        b_dir = self.folder("SpaceB")
        with open(os.path.join(b_dir, "Beta.md"), "w") as f:
            f.write("# Beta space\n")
        self.assertEqual(self.spaces("add", "Beta", b_dir)[0], 0)
        space_a = self.listing()[0]["name"]
        _screen, info, r = self.run_host(
            f"wait 1500\nopen Tort/Other.md\nwait 1200\npintab Tort/Other.md\nwait 1000\n"
            f"select Beta\nwait 1800\nselect {space_a}\nwait 1800\nquit\nwait 1500\n"
        )
        self.assertEqual(info["note"], "Tort/Other.md", r.stderr.decode())
        by_title = {t["title"]: t for t in info["tabs"]}
        self.assertTrue(by_title["Other"]["pinned"], info["tabs"])
        self.assertTrue(by_title["Other"]["active"], info["tabs"])

        # Relaunching the host preserves the pinned tab and active status across sessions
        _screen2, info2, r2 = self.run_host("wait 1800\n")
        by_title2 = {t["title"]: t for t in info2["tabs"]}
        self.assertEqual(info2["note"], "Tort/Other.md", r2.stderr.decode())
        self.assertTrue(by_title2["Other"]["pinned"], info2["tabs"])
        self.assertTrue(by_title2["Other"]["active"], info2["tabs"])

    def test_refused_dirty_read_only_tab_close_reconciles_with_editor(self):
        ro_dir = os.path.join(self.a, "ReadOnly")
        os.makedirs(ro_dir, exist_ok=True)
        ro_note = os.path.join(ro_dir, "Locked.md")
        with open(ro_note, "w") as f:
            f.write("# Locked\ninitial\n")
        # Make Locked.md and its directory read-only so save refuses close, then request closetab
        os.chmod(ro_note, 0o400)
        os.chmod(ro_dir, 0o500)
        try:
            _screen2, info2, r2 = self.run_host(
                "wait 1500\nopen ReadOnly/Locked.md\nwait 1200\nsend EDITED\nwait 800\nclosetab ReadOnly/Locked.md\nwait 1500\n"
            )
        finally:
            os.chmod(ro_dir, 0o700)
            os.chmod(ro_note, 0o600)
        titles = [t["title"] for t in info2["tabs"]]
        self.assertIn("Locked", titles, f"stderr={r2.stderr.decode()} info={info2}")
        locked = [t for t in info2["tabs"] if t["title"] == "Locked"][0]
        self.assertTrue(locked["dirty"], locked)

    def test_rapid_startup_command_and_typing_before_tab_switch(self):
        _screen, info, r = self.run_host(
            "wait 200\nopen Tort/Other.md\nsend RAPIDKEY\nwait 3800\nkey ctrl+s\nwait 400\n"
        )
        self.assertEqual(info["note"], "Tort/Other.md", r.stderr.decode())
        self.assertEqual([t["active"] for t in info["tabs"]], [False, True], info["tabs"])
        # Typed keys after a startup Open command must land strictly in the opened note (not Duty)
        with open(os.path.join(self.a, "Tort", "Other.md"), encoding="utf-8") as fh:
            other_text = fh.read()
        with open(os.path.join(self.a, "Tort", "Duty.md"), encoding="utf-8") as fh:
            duty_text = fh.read()
        self.assertIn("RAPIDKEY", other_text)
        self.assertNotIn("RAPIDKEY", duty_text)

    def test_closing_last_live_split_tab_activates_dormant_without_resurrecting_split_tab(self):
        self.run_host("wait 1500\nopen Tort/Other.md\nwait 1500\ntab Tort/Duty.md\nwait 1200\n")
        _screen, info, r = self.run_host(
            "wait 1500\nsend \\ed\nwait 1200\nsend Duty\nwait 500\nsend \\r\nwait 1500\nclosetab Tort/Duty.md\nwait 1500\n"
        )
        self.assertEqual(info["note"], "Tort/Other.md", r.stderr.decode())
        self.assertEqual([t["title"] for t in info["tabs"]], ["Other"], info["tabs"])
        self.assertEqual(info["tabs"][0]["pane_count"], 1, info["tabs"])

    def test_inband_fence_orders_typing_before_and_after_tab_switch(self):
        # Fresh SpaceA starts on Tort/Duty.md; in-band fence strictly separates typing BEFORE and AFTER switching to Tort/Other.md
        _screen, info, r = self.run_host(
            "wait 1500\nsend BEFORE_SWITCH \ntab Tort/Other.md\nsend AFTER_SWITCH \nwait 1500\nkey ctrl+s\nwait 400\ntab Tort/Duty.md\nwait 800\nkey ctrl+s\nwait 400\n"
        )
        self.assertEqual(info["note"], "Tort/Duty.md", r.stderr.decode())
        with open(os.path.join(self.a, "Tort", "Other.md"), encoding="utf-8") as fh:
            other_after = fh.read()
        with open(os.path.join(self.a, "Tort", "Duty.md"), encoding="utf-8") as fh:
            duty_after = fh.read()
        self.assertIn("BEFORE_SWITCH", duty_after)
        self.assertNotIn("AFTER_SWITCH", duty_after)
        self.assertIn("AFTER_SWITCH", other_after)

    def test_mixed_live_and_dormant_reorder_persists_across_refresh(self):
        # First launch creates 3 saved tabs: Duty, Other, Contract (active: Contract)
        self.run_host("wait 1500\nopen Tort/Other.md\nwait 1500\nopen Contract.md\nwait 1500\n")
        # Next launch restores Duty & Other as dormant and Contract as live; move live Contract across dormant tabs to index 0
        _screen, info, r = self.run_host("wait 1500\nreordertab Contract.md 0\nwait 1500\n")
        self.assertEqual([t["title"] for t in info["tabs"]], ["Contract", "Duty", "Other"], r.stderr.decode())
        with open(os.path.join(self.home, ".config", "lawnotes", "spaces.json")) as f:
            saved = json.load(f)
        self.assertEqual(saved["spaces"][0]["tabs"], ["Contract.md", "Tort/Duty.md", "Tort/Other.md"])

    def test_tutorial_does_not_overwrite_user_space_literally_named_interactive_tutorial(self):
        tut_named_dir = self.folder("UserTut")
        with open(os.path.join(tut_named_dir, "UserTut.md"), "w") as f:
            f.write("# User Space Note\n")
        self.assertEqual(self.spaces("add", "Interactive Tutorial", tut_named_dir)[0], 0)
        self.assertEqual(self.spaces("last", "Interactive Tutorial", "UserTut.md")[0], 0)
        self.run_host("wait 1200\nselect Interactive Tutorial\nwait 1500\ntutorial\nwait 1500\nquit\nwait 1000\n")
        with open(os.path.join(self.home, ".config", "lawnotes", "spaces.json")) as f:
            saved = json.load(f)
        user_spaces = [s for s in saved["spaces"] if s.get("name") == "Interactive Tutorial"]
        self.assertEqual(len(user_spaces), 1)
        self.assertEqual(user_spaces[0].get("last"), "UserTut.md")
        self.assertEqual(user_spaces[0].get("tabs"), ["UserTut.md"])

    def test_delayed_fenced_tab_switch_routes_typing_after_delay(self):
        _screen, info, r = self.run_host(
            "wait 1500\nsend BEFORE_DELAY \ntab Tort/Other.md\nwait 1200\nsend AFTER_DELAY \nwait 1200\nkey ctrl+s\nwait 400\n"
            "tab Tort/Duty.md\nwait 1000\nkey ctrl+s\nwait 400\n"
        )
        self.assertEqual(info["note"], "Tort/Duty.md", r.stderr.decode())
        with open(os.path.join(self.a, "Tort", "Other.md"), encoding="utf-8") as fh:
            other_after = fh.read()
        with open(os.path.join(self.a, "Tort", "Duty.md"), encoding="utf-8") as fh:
            duty_after = fh.read()
        self.assertIn("BEFORE_DELAY", duty_after)
        self.assertNotIn("AFTER_DELAY", duty_after)
        self.assertIn("AFTER_DELAY", other_after)

    def test_mixed_live_dormant_reorder_across_live_index_change(self):
        # Run 1 creates saved tabs [Tort/Duty.md, Tort/Other.md, Contract.md]
        self.run_host("wait 1500\nopen Tort/Other.md\nwait 1500\nopen Contract.md\nwait 1500\n")
        # Run 2 opens Contract (live), switches to Duty (live), leaving Other dormant in the middle:
        # [Duty (live), Other (dormant), Contract (live)]. Drag Contract across Other+Duty to 0 -> [Contract, Duty, Other].
        _screen, info, r = self.run_host("wait 1500\ntab Tort/Duty.md\nwait 1200\nreordertab Contract.md 0\nwait 1500\n")
        self.assertEqual([t["title"] for t in info["tabs"]], ["Contract", "Duty", "Other"], r.stderr.decode())

    def test_launch_restores_saved_active_tab_even_when_space_last_differs(self):
        self.run_host("wait 1500\nopen Tort/Other.md\nwait 1500\n")
        self.assertEqual(self.spaces("last", self.listing()[0]["name"], "Tort/Duty.md")[0], 0)
        _screen, info, r = self.run_host("wait 1500\n")
        self.assertEqual(info["note"], "Tort/Other.md", r.stderr.decode())

    def test_selecting_space_named_interactive_tutorial_leaves_tutorial_mode(self):
        tut_named_dir = self.folder("UserTut2")
        with open(os.path.join(tut_named_dir, "UserTut2.md"), "w") as f:
            f.write("# Real Interactive Tutorial Space\n")
        self.assertEqual(self.spaces("add", "Interactive Tutorial", tut_named_dir)[0], 0)
        self.assertEqual(self.spaces("last", "Interactive Tutorial", "UserTut2.md")[0], 0)
        _screen, info, r = self.run_host("wait 1200\ntutorial\nwait 1500\nselect Interactive Tutorial\nwait 1500\n")
        self.assertEqual(info["space"], "Interactive Tutorial", r.stderr.decode())
        self.assertEqual(info["note"], "UserTut2.md", r.stderr.decode())

    def test_closing_last_live_tab_from_fullscreen_picker_opens_dormant(self):
        # Populate dormant [Tort/Duty.md, Tort/Other.md] with Contract active on relaunch
        self.run_host("wait 1500\nopen Tort/Other.md\nwait 1500\n")
        # Open full-screen note picker (^O) while only Tort/Other.md is live and Tort/Duty.md is dormant, then close Tort/Other.md
        _screen, info, r = self.run_host(
            "wait 1500\nkey ctrl+o\nwait 800\nclosetab Tort/Other.md\nwait 1500\n"
        )
        self.assertEqual(info["note"], "Tort/Duty.md", r.stderr.decode())
        self.assertEqual([t["title"] for t in info["tabs"]], ["Duty"], info["tabs"])

    def test_close_last_live_skips_missing_dormant_and_close_others_waits_for_confirmation(self):
        # Populate dormant [Tort/Duty.md, Contract.md] with Tort/Other.md active, then delete Tort/Duty.md
        self.run_host("wait 1500\nopen Contract.md\nwait 1200\nopen Tort/Other.md\nwait 1500\n")
        os.remove(os.path.join(self.a, "Tort", "Duty.md"))
        # Closing live Tort/Other.md must skip missing Tort/Duty.md and open Contract.md
        _screen, info_close, r_close = self.run_host("wait 1500\nclosetab Tort/Other.md\nwait 1500\n")
        self.assertEqual(info_close["note"], "Contract.md", r_close.stderr.decode())
        self.assertEqual([t["title"] for t in info_close["tabs"]], ["Contract"], info_close["tabs"])

        # Re-add Tort/Duty.md + Tort/Other.md, leave Tort/Duty.md dormant, then trigger closeothers under a modal
        with open(os.path.join(self.a, "Tort", "Duty.md"), "w", encoding="utf-8") as fh:
            fh.write("# Alpha duty\n")
        self.run_host("wait 1500\nopen Tort/Duty.md\nwait 1200\nopen Tort/Other.md\nwait 1500\n")
        # Open search picker (^P) so closeothers is rejected; dormant Tort/Duty.md MUST stay
        screen_m, info_rej, r_rej = self.run_host("wait 1500\nkey ctrl+p\nwait 800\ncloseothers Tort/Other.md\nwait 1200\n")
        self.assertIn("Close this dialog first", screen_m, r_rej.stderr.decode())
        titles_rej = [t["title"] for t in info_rej["tabs"]]
        self.assertIn("Duty", titles_rej, r_rej.stderr.decode())
        # Without modal, closeothers confirms and drops dormant Tort/Duty.md too
        _screen_ok, info_ok, r_ok = self.run_host("wait 1500\ncloseothers Tort/Other.md\nwait 1500\n")
        self.assertEqual([t["title"] for t in info_ok["tabs"]], ["Other"], r_ok.stderr.decode())

        # Directory named like a dormant note is NOT treated as a valid regular-file fallback on close
        os.remove(os.path.join(self.a, "Tort", "Duty.md"))
        with open(os.path.join(self.a, "Tort", "Duty.md"), "w", encoding="utf-8") as fh:
            fh.write("# Duty note\n")
        self.run_host("wait 1500\nopen Tort/Duty.md\nwait 1200\nopen Contract.md\nwait 1200\nopen Tort/Other.md\nwait 1500\n")
        os.remove(os.path.join(self.a, "Tort", "Duty.md"))
        os.mkdir(os.path.join(self.a, "Tort", "Duty.md"))
        _screen_dir, info_dir, r_dir = self.run_host("wait 1500\nclosetab Tort/Other.md\nwait 1500\n")
        self.assertEqual(info_dir["note"], "Contract.md", r_dir.stderr.decode())
        self.assertEqual([t["title"] for t in info_dir["tabs"]], ["Contract"], r_dir.stderr.decode())

    def test_duplicate_dormant_tab_opens_two_live_tabs(self):
        # Populate dormant [Tort/Duty.md (pinned)] with Tort/Other.md active on relaunch
        self.run_host("wait 1500\npintab Tort/Duty.md\nwait 800\nopen Tort/Other.md\nwait 1500\n")
        # Duplicate pinned dormant Tort/Duty.md: opens pinned original and unpinned duplicate
        _screen, info, r = self.run_host("wait 1500\nduplicatetab Tort/Duty.md\nwait 1500\n")
        self.assertEqual(info["note"], "Tort/Duty.md", r.stderr.decode())
        duty_tabs = [t for t in info["tabs"] if t["path"].endswith("/Tort/Duty.md")]
        self.assertEqual(len(duty_tabs), 2, info["tabs"])
        self.assertEqual([bool(t["pinned"]) for t in duty_tabs], [True, False], info["tabs"])
        self.assertEqual(len(info["tabs"]), 3, info["tabs"])

    def test_startup_skips_saved_active_note_replaced_by_directory(self):
        self.run_host("wait 1500\nopen Contract.md\nwait 1500\n")
        space_name = self.listing()[0]["name"]
        self.assertEqual(self.spaces("last", space_name, "Tort/Duty.md")[0], 0)
        os.remove(os.path.join(self.a, "Contract.md"))
        os.mkdir(os.path.join(self.a, "Contract.md"))
        _screen, info, r = self.run_host("wait 1500\n")
        self.assertEqual(info["note"], "Tort/Duty.md", r.stderr.decode())

    def test_leaving_tutorial_is_blocked_when_another_editor_holds_running_file(self):
        cache_dir = os.path.join(self.home, ".cache", "lawnotes")
        os.makedirs(cache_dir, exist_ok=True)
        running_path = os.path.join(cache_dir, "running.json")
        space_name = self.listing()[0]["name"]
        payload = {"pid": os.getpid(), "terminal": "Apple_Terminal"}
        script = f"wait 1200\ntutorial\nwait 3500\nselect {space_name}\nwait 1200\n"
        r_fd, w_fd = os.pipe()
        proc = subprocess.Popen(
            [EXE, "--repo", base.ROOT, "--spaces-run", "100", "30"],
            stdin=r_fd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=self.env(),
        )
        os.close(r_fd)
        try:
            with os.fdopen(w_fd, "wb") as pin:
                pin.write(script.encode())
            deadline = time.monotonic() + 10.0
            seen_initial = False
            disappeared = False
            while time.monotonic() < deadline:
                exists = os.path.exists(running_path)
                if exists:
                    seen_initial = True
                elif seen_initial:
                    disappeared = True
                    break
                time.sleep(0.05)
            self.assertTrue(seen_initial, "SpaceA never wrote running.json before tutorial switch")
            self.assertTrue(disappeared, "SpaceA did not remove running.json after tutorial switch")
            payload["started"] = time.time()
            with open(running_path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            out_b, err_b = proc.communicate(timeout=90)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        self.assertEqual(proc.returncode, 0, err_b.decode())
        out_lines = out_b.decode().split("\n")
        end = max(i for i, line in enumerate(out_lines) if line.startswith("space "))
        info2 = {}
        for line in out_lines[end:]:
            key, _, value = line.partition(" ")
            info2.setdefault(key.rstrip(":"), value)
        self.assertIn("already open", info2.get("blocked", ""), err_b.decode())
        self.assertEqual(info2.get("space"), "Interactive Tutorial", err_b.decode())
        with open(running_path, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), payload)

    def test_saved_tab_restore_rejects_escaped_symlink_dir_and_keeps_symlinked_note_file(self):
        outside = tempfile.mkdtemp(dir=base.TMP)
        escaped_note = os.path.join(outside, "Outside.md")
        in_ws_target = os.path.join(outside, "InWorkspaceTarget.md")
        with open(escaped_note, "w", encoding="utf-8") as fh:
            fh.write("# Outside\n")
        with open(in_ws_target, "w", encoding="utf-8") as fh:
            fh.write("# Symlinked Note\n")
        os.symlink(outside, os.path.join(self.a, "EscapedDir"))
        os.symlink(in_ws_target, os.path.join(self.a, "LinkedInside.md"))

        self.run_host("wait 1500\n")
        cfg = os.path.join(self.home, ".config", "lawnotes", "spaces.json")
        with open(cfg, encoding="utf-8") as fh:
            data = json.load(fh)
        data["spaces"][0]["savedTabs"] = [
            {"path": "EscapedDir/Outside.md", "pinned": False},
            {"path": "LinkedInside.md", "pinned": False},
            {"path": "Tort/Duty.md", "pinned": False},
        ]
        data["spaces"][0]["tabs"] = ["EscapedDir/Outside.md", "LinkedInside.md", "Tort/Duty.md"]
        data["spaces"][0]["activeTab"] = "EscapedDir/Outside.md"
        with open(cfg, "w", encoding="utf-8") as fh:
            json.dump(data, fh)

        _screen, info, r = self.run_host("wait 1500\n")
        paths = [t["path"] for t in info["tabs"]]
        self.assertFalse(any(p.endswith("Outside.md") for p in paths), info["tabs"])
        self.assertTrue(any(p.endswith("/LinkedInside.md") for p in paths), info["tabs"])
        self.assertEqual(info["note"], "Tort/Duty.md", r.stderr.decode())

    def test_modal_rejected_reorder_does_not_block_close_others_dormant_cleanup(self):
        # Populate dormant Tort/Duty.md alongside Tort/Other.md and Contract.md
        self.run_host("wait 1500\ntab Tort/Other.md\nwait 1200\ntab Contract.md\nwait 1500\n")
        _screen, info, r = self.run_host(
            "wait 1500\ntab Tort/Other.md\nwait 1200\nkey ctrl+o\nwait 800\nreordertab Contract.md 0\nwait 500\ntab Contract.md\ncloseothers Contract.md\nwait 2000\n"
        )
        log_path = os.path.join(self.home, ".cache", "lawnotes", "lawnotes.log")
        with open(log_path, encoding="utf-8") as fh:
            self.assertIn("session cmd rejected during modal: reorder_tab", fh.read())
        self.assertEqual(info["note"], "Contract.md", r.stderr.decode())
        self.assertEqual([t["title"] for t in info["tabs"]], ["Contract"], info["tabs"])

class CompileTests(unittest.TestCase):
    def test_it_type_checks_without_warnings_with_and_without_the_macos_12_target(self):
        swiftc = lawnotes.find_tool("swiftc")
        for extra in ([], ["-target", "arm64-apple-macos12"]):
            r = subprocess.run([swiftc, "-typecheck", "-swift-version", "6", *extra, *SOURCES], capture_output=True, text=True,
                               timeout=900)
            self.assertEqual(r.returncode, 0, r.stderr[-3000:])
            self.assertEqual(r.stderr.strip(), "", f"warnings {extra}:\n" + r.stderr[-3000:])


class PaletteTests(unittest.TestCase):
    """`window --palette`: pure fuzzy ranking and recency order, headless."""

    @staticmethod
    def ask(*lines):
        r = subprocess.run([EXE, "--palette"], input="\n".join(lines).encode(), capture_output=True, timeout=30)
        assert r.returncode == 0, r.stderr.decode()
        return [json.loads(line) for line in r.stdout.decode().strip().splitlines() if line.strip()]

    def test_fuzzy_prefix_subsequence_and_recency(self):
        out = self.ask("query:osc", "query:spsb", "recent:themes,oscola", "query:")
        self.assertEqual(out[0][0], "oscola")
        self.assertIn("split-right", out[1])
        self.assertEqual(out[2][:2], ["themes", "oscola"])

    def test_close_pane_palette_shortcut_matches_opt_w(self):
        with open(os.path.join(base.ROOT, "app", "window", "app.swift"), encoding="utf-8") as fh:
            app_swift = fh.read()
        self.assertIn(
            '.init(action: PaletteAction(id: "close-pane", title: "Close Pane", category: "Panes", shortcut: "⌥W", symbol: "xmark")) { [weak self] in self?.sendEditor("opt+w") }',
            app_swift,
        )


if __name__ == "__main__":
    unittest.main()
