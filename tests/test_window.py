"""Tests for app/window.swift, the native window prototype, without opening a window.

Compiles the Swift file once, then drives its headless modes: --render (the screen model), --keys (key
encoding) and --run (a program on a pty). The editor tests need a pseudo-terminal and are skipped without one.
Skipped as a whole when swiftc is missing.

Run: python3 -m unittest discover -s tests -v
Uses only temporary folders; never touches your notes, history or install.
"""
import curses
import os
import pty
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unicodedata
import unittest
from collections import deque
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_lawnotes as base  # noqa: E402  (first: it points every Law Notes folder at a temporary one)

lawnotes = base.lawnotes
SOURCE = os.path.join(base.ROOT, "app", "window.swift")
EXE = None


def setUpModule():
    global EXE
    swiftc = lawnotes.find_tool("swiftc")
    if not swiftc:
        raise unittest.SkipTest("swiftc is not installed")
    build = tempfile.mkdtemp(prefix="window-build-", dir=base.TMP)
    exe = os.path.join(build, "window")
    r = subprocess.run([swiftc, "-O", "-swift-version", "6", SOURCE, "-o", exe], capture_output=True, text=True,
                       timeout=900)
    if r.returncode != 0:
        raise AssertionError("app/window.swift did not compile:\n" + r.stderr[-3000:])
    if "warning" in r.stderr:
        raise AssertionError("app/window.swift compiled with warnings:\n" + r.stderr[-3000:])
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


if __name__ == "__main__":
    unittest.main()
