"""The editor tells a host window which note its active pane shows (LAWNOTES_REPORT_NOTE), as OSC 7.

Opt-in: with the variable unset the editor writes no such sequence at all. Needs a pseudo-terminal.

Run: python3 -m unittest discover -s tests -v
Uses only temporary folders; never touches your notes, history or install.
"""
import os
import re
import sys
import tempfile
import unittest
from urllib.parse import unquote

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_lawnotes as base  # noqa: E402  (first: it points every Law Notes folder at a temporary one)

REPORT = re.compile(rb"\x1b\]7;([^\x07\x1b]*)\x07")


def reports(data):
    """The paths reported in a stream, in order; '' is 'no note shown'."""
    out = []
    for m in REPORT.finditer(data):
        url = m.group(1).decode("ascii")  # percent-encoded: always plain ASCII
        out.append(unquote(url[len("file://"):]) if url else "")
    return out


class ReportNoteTests(unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(os.path.join(tempfile.mkdtemp(dir=base.TMP), "notes"))
        os.makedirs(os.path.join(self.root, "Tort"))
        self.a = os.path.join(self.root, "Tort", "Duty.md")
        self.b = os.path.join(self.root, "Contract.md")
        self.odd = os.path.join(self.root, "Café 50% off #1.md")
        for path in (self.a, self.b, self.odd):
            with open(path, "w", encoding="utf-8") as f:
                f.write("# " + os.path.basename(path) + "\n\ntext\n")

    def start(self, note, report=True, size=(30, 100)):
        env = {"LAWNOTES_DIR": self.root}
        if report:
            env["LAWNOTES_REPORT_NOTE"] = "1"
        s = base.Session(note, env=env, size=size)
        self.addCleanup(self.stop, s)
        for _ in range(100):                      # a slow start may not have drawn yet
            if b"\x1b[?2026l" in s.out:
                break
            s.out += s.read(0.1)
        s.keys(b"", 0.3)
        return s

    @staticmethod
    def stop(s):
        try:
            os.kill(s.pid, 9)
            os.waitpid(s.pid, 0)
        except OSError:
            pass
        os.close(s.fd)

    def test_opening_a_note_reports_its_absolute_path(self):
        s = self.start(self.a)
        self.assertEqual(reports(s.out), [self.a])

    def test_it_reports_only_when_the_note_changes(self):
        s = self.start(self.a)
        s.keys(b"hello", 0.5)
        s.keys(b"\x1b[B", 0.5)
        self.assertEqual(reports(s.out), [self.a])

    def test_switching_note_help_and_the_list_report_the_note_or_nothing(self):
        s = self.start(self.a)
        s.keys(b"\x07", 0.8)                      # help: no note shown
        s.keys(b"\x1b", 0.8)
        s.keys(b"\x0f", 0.8)                      # the note list
        s.keys(b"Contract", 0.6)
        s.keys(b"\r", 0.8)                        # open it
        self.assertEqual(reports(s.out), [self.a, "", self.a, "", self.b])

    def test_a_split_reports_the_active_pane(self):
        s = self.start(self.a)
        s.keys(b"\x1bd", 1.0)                     # the new pane shows the note list, and is active
        s.keys(b"Contract", 0.6)
        s.keys(b"\r", 0.8)                        # the new pane now shows Contract
        s.keys(b"\x1bo", 0.8)                     # next pane: back to the first
        s.keys(b"\x1bo", 0.8)
        self.assertEqual(reports(s.out), [self.a, "", self.b, self.a, self.b])

    def test_closing_a_pane_reports_the_pane_that_is_left(self):
        s = self.start(self.a)
        s.keys(b"\x1bd", 1.0)
        s.keys(b"Contract\r", 0.8)
        s.keys(b"\x1bw", 1.0)                     # close the active pane (Contract)
        self.assertEqual(reports(s.out)[-1], self.a)

    def test_a_narrow_window_still_reports_the_whole_path(self):
        s = self.start(self.a, size=(30, 30))
        self.assertEqual(reports(s.out), [self.a])

    def test_spaces_unicode_and_percent_survive(self):
        s = self.start(self.odd)
        self.assertEqual(reports(s.out), [self.odd])
        raw = REPORT.search(s.out).group(1).decode("ascii")
        self.assertNotIn(" ", raw)
        self.assertIn("%25", raw)

    def test_the_abbreviations_pane_is_not_a_note(self):
        s = self.start(self.a)
        s.keys(b"\x1ba", 1.5)                     # Option+A: the list of abbreviations in a pane beside the note
        self.assertEqual(reports(s.out), [self.a, ""])

    def test_unset_the_editor_writes_no_such_sequence(self):
        s = self.start(self.a, report=False)
        s.keys(b"\x07", 0.8)
        s.keys(b"\x1b", 0.8)
        s.keys(b"\x0f", 0.8)
        s.keys(b"\x1b", 0.8)
        s.keys(b"\x1bd", 1.0)
        self.assertNotIn(b"\x1b]", s.out)


if __name__ == "__main__":
    unittest.main()
