"""Editor tests: the buffer, saving, highlighting, and a real session in a pseudo-terminal.

Run: python3 -m unittest discover -s tests -v
Uses only temporary folders; never touches your notes, history or install.
"""
import contextlib
import datetime
import errno
import glob
import io
import json
import os
import pty
import re
import select
import stat
import struct
import subprocess
import sys
import tempfile
import time
import unicodedata
import unittest
from unittest import mock
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="lawnotes-tests-")
os.environ.update(LAWNOTES_DIR=os.path.join(TMP, "notes"), LAWNOTES_HISTORY=os.path.join(TMP, "history.git"),
                  LAWNOTES_SPELL="0", LAWNOTES_NO_UPDATE="1", HOME=os.path.join(TMP, "home"))
os.makedirs(os.environ["HOME"], exist_ok=True)
sys.path.insert(0, ROOT)
import lawnotes  # noqa: E402  (after the environment above)


class BufferTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=TMP)
        self.path = os.path.join(self.dir, "Tort", "Duty.md")

    def test_list_continues_and_ends(self):
        b = lawnotes.Buffer(self.path)
        b.insert("- first")
        b.newline()
        b.insert("second")
        b.newline()
        b.newline()  # Enter on an empty bullet ends the list
        self.assertEqual(b.lines, ["- first", "- second", ""])

    def test_numbered_list_and_shift_enter(self):
        b = lawnotes.Buffer(self.path)
        b.insert("1. offer")
        b.newline(plain=True)
        b.insert("unilateral")
        b.newline()
        self.assertEqual(b.lines, ["1. offer", "   unilateral", "2. "])

    def test_undo_steps(self):
        b = lawnotes.Buffer(self.path)
        b.insert("alpha")
        b.newline()
        b.insert("beta")
        b.cy, b.cx = 0, 5  # move away, then type: a separate undo step
        b.insert("!")
        b.undo()
        self.assertEqual(b.lines, ["alpha", "beta"])

    def test_delete_words(self):
        b = lawnotes.Buffer(self.path)
        b.insert("the ratio decidendi")
        b.delete_word_left()
        self.assertEqual(b.lines, ["the ratio "])
        b.delete_word_left()
        self.assertEqual(b.lines, ["the "])
        b.cx = 0
        b.delete_word_right()
        self.assertEqual(b.lines, [" "])
        b.undo()
        self.assertEqual(b.lines, ["the "])

    def test_enter_on_empty_nested_bullet_outdents(self):
        b = lawnotes.Buffer(self.path)
        b.lines, b.cy, b.cx = ["- duty", "  - "], 1, 4
        b.newline()
        self.assertEqual((b.lines, b.cy, b.cx), (["- duty", "- "], 1, 2))  # outdented, not deleted
        b.newline()
        self.assertEqual(b.lines, ["- duty", ""])                       # top level: ends the list

    def test_word_count_follows_edits(self):
        b = lawnotes.Buffer(self.path)
        b.insert("Donoghue v Stevenson")
        self.assertEqual(b.word_count(), 3)
        b.save()                              # a save starts a new undo step
        b.insert(" neighbour test")
        self.assertEqual(b.word_count(), 5)
        b.undo()
        self.assertEqual(b.word_count(), 3)

    def test_save_round_trip_and_undo(self):
        b = lawnotes.Buffer(self.path)
        b.insert("Donoghue v Stevenson")
        b.save()
        self.assertEqual(open(self.path).read(), "Donoghue v Stevenson\n")
        b.insert(" [1932] AC 562")
        self.assertTrue(b.undo())
        self.assertEqual(b.lines, ["Donoghue v Stevenson"])

    def test_conflict_copy_never_overwrites(self):
        b = lawnotes.Buffer(self.path)
        b.insert("mine")
        b.save()
        time.sleep(0.02)
        with open(self.path, "w") as f:
            f.write("from another Mac\n")
        b.insert(" more")
        note = b.save()
        self.assertIn("changed elsewhere", note)
        self.assertEqual(open(self.path).read(), "from another Mac\n")
        self.assertIn("conflict", b.path)
        self.assertEqual(open(b.path).read(), "mine more\n")

    def test_failed_save_raises_and_keeps_text(self):
        b = lawnotes.Buffer(os.path.join(self.dir, "ro", "n.md"))
        os.makedirs(os.path.dirname(b.path))
        os.chmod(os.path.dirname(b.path), 0o500)
        try:
            b.insert("keep me")
            with self.assertRaises(OSError):
                b.save()
            self.assertEqual(b.lines, ["keep me"])
            self.assertTrue(b.dirty)
        finally:
            os.chmod(os.path.dirname(b.path), 0o700)

    def test_encodings_and_control_characters(self):
        p = os.path.join(self.dir, "w.md")
        with open(p, "wb") as f:
            f.write("Lord Atkin’s “neighbour”".encode("cp1252") + b"\x00x")
        b = lawnotes.Buffer(p)
        self.assertEqual(b.lines, ["Lord Atkin’s “neighbour”�x"])
        self.assertIn("Windows-1252", b.note)

    def test_symlinked_note_stays_a_link(self):
        real = os.path.join(self.dir, "real.md")
        open(real, "w").write("a\n")
        link = os.path.join(self.dir, "link.md")
        os.symlink(real, link)
        b = lawnotes.Buffer(link)
        b.insert("b")
        b.save()
        self.assertTrue(os.path.islink(link))
        self.assertEqual(open(real).read(), "ba\n")


class AutocompleteTests(unittest.TestCase):
    def setUp(self):
        self.app = lawnotes.App.__new__(lawnotes.App)
        self.app._cases = (0.0, None, None)
        self.app.buf = lawnotes.Buffer(os.path.join(TMP, "autocomplete-draft.md"))
        self.source = os.path.join(TMP, "autocomplete-source.md")
        self.lines = ["Caparo Industries plc v Dickman [1990] AC 605",
                      "Caparo Industries plc v Dickman [1990] 2 AC 605",
                      "Caparo Industries plc v Dickman [1990] 2 AC 605",
                      "Caparo Manufacturing Ltd v Clark",
                      "Donoghue v Stevenson [1932] AC 562"]
        self.stamp = 1
        self.scans = 0
        self.app.list_notes = lambda: [(self.stamp, "Source.md", self.source)]

        def all_notes(only=None):
            self.scans += 1
            return [(self.source, "Source.md", self.lines)]

        self.app.all_notes = all_notes
        self.app.buffers = lambda: [(None, self.app.buf)]

    def draft(self, text, col=None):
        self.app.buf.lines = [text]
        self.app.buf.cy = 0
        self.app.buf.cx = len(text) if col is None else col

    def test_single_match_citation_and_one_step_undo(self):
        self.draft("dono")
        self.assertTrue(self.app.complete_case())
        self.assertEqual(self.app.buf.lines, ["Donoghue v Stevenson [1932] AC 562"])
        self.assertTrue(self.app.buf.undo())
        self.assertEqual(self.app.buf.lines, ["dono"])

    def test_multiple_matches_ranked_citation_frequency_and_cache(self):
        shown = []

        def pick(title, build, **kwargs):
            shown.extend(label for label, _ in build(""))
            return build("")[0][1]

        self.app.pick = pick
        self.draft("Capa")
        with patch.object(lawnotes.time, "time", return_value=100):
            self.assertTrue(self.app.complete_case())
        self.assertEqual(shown[0], "Caparo Industries plc v Dickman [1990] 2 AC 605")
        self.assertEqual(self.app.buf.lines[0], shown[0])
        self.assertEqual(self.scans, 1)
        self.draft("Dono")
        with patch.object(lawnotes.time, "time", return_value=101):
            self.assertTrue(self.app.complete_case())
        self.assertEqual(self.scans, 2)  # completion edited the open buffer
        with patch.object(lawnotes.time, "time", return_value=102):
            self.app.case_entries()
        self.assertEqual(self.scans, 3)
        self.lines.append("Newcastle v United")
        self.stamp += 1
        self.draft("New")
        with patch.object(lawnotes.time, "time", return_value=108):
            self.assertTrue(self.app.complete_case())
        self.assertEqual(self.scans, 4)

    def test_tab_contexts_leave_text_untouched(self):
        for text, col in (("Ca", None), ("CapaX", 4), ("// Capa", None),
                          ("read // Capa", None), ("`Capa`", 5), ("[[Capa", None),
                          ("[[Capa]]", 6), ("[^Capa", None), ("[^Capa]", 6),
                          ("Capa.", None), ("123Capa", None)):
            with self.subTest(text=text):
                self.draft(text, col)
                self.assertFalse(self.app.complete_case())
                self.assertEqual(self.app.buf.lines, [text])
        self.assertEqual(self.scans, 0)  # no scan for an excluded context

    def test_midline_and_common_words_do_not_complete(self):
        self.lines += ["Theakston v MGN Ltd", "Forbes v Smith", "Butler v Jones", "Perry v Brown"]
        self.draft("Donoghue v Stevenson", len("Donoghue"))
        self.assertFalse(self.app.complete_case())
        for word in ("the", "for", "but", "per", "not", "with", "his", "can"):
            with self.subTest(word=word):
                self.draft(word)
                self.assertFalse(self.app.complete_case())
        self.assertEqual(self.scans, 0)

    def test_unsaved_open_case_refreshes_cached_entries(self):
        b = self.app.buf
        self.app.all_notes = lambda only=None: [(self.source, "Source.md", self.lines),
                                      (b.path, "Draft.md", b.lines)]
        self.draft("Dono")
        self.assertTrue(self.app.complete_case())
        b.checkpoint("type")
        b.lines = ["Omega v Beta", "Ome"]
        b.cy, b.cx = 1, 3
        self.assertTrue(self.app.complete_case())
        self.assertEqual(b.lines[1], "Omega v Beta")

    def test_unsaved_case_in_another_pane_is_indexed(self):
        other = lawnotes.Buffer(os.path.join(TMP, "autocomplete-other.md"))
        other.lines = ["Meridian v North"]
        other.version += 1
        self.app.buffers = lambda: [(None, self.app.buf), (None, other)]
        self.assertTrue(any(c["name"] == "Meridian v North" for _, c in self.app.case_entries()))
        other.checkpoint("type")
        other.lines = ["Orion v North"]
        names = [c["name"] for _, c in self.app.case_entries()]
        self.assertIn("Orion v North", names)
        self.assertNotIn("Meridian v North", names)

    def test_apostrophe_and_hyphen_are_part_of_prefix(self):
        self.lines += ["O'Brien v Jones", "O’Connor v Smith", "Smith-Jones v Clark"]
        for prefix, expected in (("O'Bri", "O'Brien v Jones"),
                                 ("O’Con", "O’Connor v Smith"),
                                 ("Smith-Jo", "Smith-Jones v Clark")):
            with self.subTest(prefix=prefix):
                self.draft(prefix)
                self.assertTrue(self.app.complete_case())
                self.assertEqual(self.app.buf.lines, [expected])
        self.draft("O'B")
        self.assertFalse(self.app.complete_case())

    def test_picker_shows_at_most_ten_and_name_without_citation(self):
        self.lines = ["Alpha0 v Beta"] * 3 + [f"Alpha{i} v Beta" for i in range(1, 15)]
        shown = []

        def pick(title, build, **kwargs):
            shown.extend(label for label, _ in build(""))
            self.assertEqual([label for label, _ in build("Alpha9")], ["Alpha9 v Beta"])
            return None

        self.app.pick = pick
        self.draft("Alp")
        self.assertTrue(self.app.complete_case())
        self.assertEqual(len(shown), 10)
        self.assertEqual(shown[0], "Alpha0 v Beta")
        self.assertEqual(self.app.buf.lines, ["Alp"])

    def test_case_index_keeps_first_citation_and_comment_hits(self):
        self.lines.append("// Commented v Case [2020] AC 1")
        entries = self.app.case_entries()
        cap = next((label, c) for label, c in entries if c["name"] == "Caparo Industries plc v Dickman")
        self.assertIn("[1990] AC 605", cap[0])
        self.assertEqual(cap[1]["best_cite"], "[1990] 2 AC 605")
        self.assertTrue(any(c["name"] == "Commented v Case" for _, c in entries))

    def test_case_index_drops_shortened_and_renamed_hits(self):
        with open(self.source, "w") as f:
            f.write("header\nDonoghue v Stevenson\nDonoghue v Stevenson\n")
        self.lines = ["header", "Donoghue v Stevenson", "Donoghue v Stevenson"]
        choice = next(c for _, c in self.app.case_entries() if c["name"] == "Donoghue v Stevenson")
        self.app.pick = lambda *args, **kwargs: choice
        messages = []
        self.app.say = messages.append
        self.app.goto = lambda *args, **kwargs: self.fail("^B opened a stale hit")
        self.lines = [""]
        self.app.case_index()
        self.assertIn("no longer", messages[-1])

        self.app._cases = (0.0, None, None)
        self.lines = ["Donoghue v Stevenson"]
        self.app.case_entries()
        renamed = self.source + ".renamed"
        os.rename(self.source, renamed)
        self.app.all_notes = lambda only=None: [(renamed, "Renamed.md", self.lines)]
        self.app.case_index()
        self.assertFalse(os.path.exists(self.source))
        self.assertIn("no longer", messages[-1])


class TextTests(unittest.TestCase):
    def folder_texts(self, folder, shared):
        """(help sentence, themes guide, location) for a notes folder under a fresh HOME, linked
        to iCloud Drive/<shared> if given."""
        home = tempfile.mkdtemp(dir=TMP)
        icloud = os.path.join(home, "Library", "Mobile Documents", "com~apple~CloudDocs")
        os.makedirs(icloud)
        notes = os.path.join(home, *folder)
        os.makedirs(os.path.dirname(notes), exist_ok=True)
        if shared:
            os.makedirs(os.path.join(icloud, shared))
            os.symlink(os.path.join(icloud, shared), notes)
        else:
            os.makedirs(notes)
        with patch.dict(os.environ, {"HOME": home}), patch.object(lawnotes, "NOTES_DIR", notes), \
                patch.object(lawnotes, "ICLOUD_DIR", icloud):
            return lawnotes.help_notes_line(), lawnotes.themes_guide(), lawnotes.notes_location()

    def test_texts_name_the_real_notes_folder(self):
        # the existing layout reads exactly as it did when the names were fixed
        help_line, themes, where = self.folder_texts(("UCL", "notes"), "UCL Notes")
        self.assertEqual(help_line, "Notes are plain Markdown files in ~/UCL/notes, which points to iCloud Drive → UCL Notes, "
                         "so they're backed up off this Mac and open on iPhone or iPad (Files app). Any other app can open them too.")
        self.assertEqual(themes, "Yours are in UCL Notes → .themes, so every Mac has them.")
        self.assertEqual(where, "iCloud Drive/UCL Notes")
        # a new install, with and without iCloud Drive
        help_line, themes, where = self.folder_texts(("Law Notes",), "Law Notes")
        self.assertIn("in ~/Law Notes, which points to iCloud Drive → Law Notes, so", help_line)
        self.assertEqual(themes, "Yours are in Law Notes → .themes, so every Mac has them.")
        self.assertEqual(where, "iCloud Drive/Law Notes")
        help_line, themes, where = self.folder_texts(("Law Notes",), None)
        self.assertEqual(help_line, "Notes are plain Markdown files in ~/Law Notes, on this Mac only (not in iCloud Drive). "
                         "Any other app can open them too.")
        self.assertEqual(themes, "Yours are in ~/Law Notes → .themes.")
        for text in (help_line, themes, where):
            self.assertNotIn("UCL", text)
        self.assertTrue(any(desc == "{notes}" for _, desc in lawnotes.HELP))  # shown via help_notes_line()

    def test_paste_keeps_special_spaces(self):
        self.assertEqual(lawnotes.clean_text("v Stevenson [1932] AC\r\n562\x07"), "v Stevenson [1932] AC\n562")

    def test_case_and_citation_patterns(self):
        cases = lambda s: [m.group() for m in lawnotes.CASE_RE.finditer(s)]
        self.assertEqual(cases("Lord Atkin in Donoghue v Stevenson"), ["Donoghue v Stevenson"])
        self.assertEqual(cases("Caparo Industries plc v Dickman"), ["Caparo Industries plc v Dickman"])
        self.assertEqual(cases("R v Brown and Re Polemis"), ["R v Brown", "Re Polemis"])
        self.assertEqual([m.group() for m in lawnotes.CITE_RE.finditer("[2019] EWCA Civ 1234")], ["[2019] EWCA Civ 1234"])
        self.assertEqual([m.group() for m in lawnotes.STATUTE_RE.finditer("s 2(1) of the Human Rights Act 1998")],
                         ["s 2(1)", "Human Rights Act 1998"])

    def test_articles_and_treaties(self):
        statutes = lambda s: [m.group() for m in lawnotes.STATUTE_RE.finditer(s)]
        self.assertEqual(statutes("Article 1 (1) and Article 1.1. apply"), ["Article 1 (1)", "Article 1.1"])
        self.assertEqual(statutes("Read Art. 1 TEU. See Art. 3 (5) TEU and Art. 21 (1) and (2) TEU"),
                         ["Art. 1 TEU", "Art. 3 (5) TEU", "Art. 21 (1) and (2) TEU"])
        self.assertEqual(statutes("Articles 49 and 50 TEU; Articles 4 (1) and 5 (in toto)"),
                         ["Articles 49 and 50 TEU", "Articles 4 (1) and 5"])
        self.assertEqual(statutes("the TFEU and the TEU, not TEUs"), ["TFEU", "TEU"])
        self.assertEqual(statutes("Part 1 of the Arts and Humanities course"), [])

    def test_notes_citations_are_highlighted_in_full(self):
        """Citations from the notes that were missed, or coloured only in part."""
        def whole(rx, text):
            self.assertEqual([m.group() for m in rx.finditer(text)], [text], text)

        for text in ("Henningsen v. Bloomfield Motors, Inc.",
                     "Leigh v Sillavan Ltd v Aliakmon Shipping Co Ltd (The Aliakmon)",
                     "Re Baden No. 1", "Re Baden (No 1)", "Re Baden (No 2)",
                     "Re Adams and the Kensington Vestry",
                     "Re Baden’s Trust Deeds (No 1)", "Re Baden’s Deed Trusts (No 1)",
                     "Re Baden’s Deed Trusts (No 2)",
                     "R v District Auditor, ex parte West Yorkshire MCC",
                     "Morice v Bishop v Durham",
                     "Non-Marine Underwriters, Lloyds of London v Scalera",
                     "R v Deputy Governor of Parkhurst Prison, Ex parte Hague",
                     "Freeman v Home Office (No. 2)",
                     "Majrowski v Guy’s and St Thomas’s NHS Trust"):
            whole(lawnotes.CASE_RE, text)
        self.assertEqual([m.group() for m in lawnotes.CASE_RE.finditer(
            "Donoghue v Stevenson, Lord Atkin held")], ["Donoghue v Stevenson"])
        for text in ("115 NY 506", "22 NE 188 (1889)", "32 NJ 358", "161 A2d 69 (1960)",
                     "[1986] 785 (HL)", "(1870-71) LR 6 Ch App 597", "45 ER 1184",
                     "(1984) 50 P & CR 119", "(1862) 2 De G F & J 264", "(1857) 3 K&J 497",
                     "(1841) Cr & Ph 240", "[2005] 2 A.C. 373", "[2016] A.C. 219",
                     "(1844) 1 Car & Kir 257", "(1838) 8 AD & E 602", "112 ER 966",
                     "(1830) 4 Car & P 239", "172 ER 687", "87 ER 928", "129 ER 278",
                     "(1830) 4 C& P 349", "[1968] 1 Q.B. 379", "[2008] 1 A.C. 962",
                     "[1985] 1 W.L.R. 1242", "[1990] 2 A.C. 1", "124 N.W. 221 (Minn. 1910)"):
            whole(lawnotes.CITE_RE, text)
        for text in ("meet at 10 AM 30", "see page 3 Week 4", "Part 2 Chapter 3", "Year 2 Term 1",
                     "Lecture 5 Slides 12", "In 2019 Parliament 2 times"):
            self.assertEqual([m.group() for m in lawnotes.CITE_RE.finditer(text)], [], text)
        self.assertEqual([m.group() for m in lawnotes.STATUTE_RE.finditer("an Act of Parliament 2013")], [])
        for text in ("LPA 1925", "subsection 3", "Schedule 1", "S1 (2)",
                     "Sale of Goods (Amendment) Act 1995", "Law of Property Act 1925",
                     "Trusts (Jersey) Law 1984",
                     "Trusts of Land and Appointment of Trustees Act 1996",
                     "Occupiers Liability Act of 1957", "Occupiers Liability Act of 1984",
                     "The Law Reform (Contributory Negligence) Act of 1945",
                     "Protection from Harassment Act of 1997",
                     "Automated and Electric Vehicles Act 2018",
                     "European Convention", "EU Convention of Human Rights",
                     "European Convention for the Protection of Human Rights",
                     "European Convention for PHR"):
            whole(lawnotes.STATUTE_RE, text)

    # An essay as the notes write it: citations in the forms of CHANGELOG 1.5.0 and 1.5.3
    ESSAY = [
        "# Duty of Care in Negligence",
        "",
        "Lord Atkin in Donoghue v Stevenson set out the neighbour principle.  // check the HL report",
        "- Donoghue v Stevenson [1932] AC 562 (HL): the snail in the bottle",
        "- Caparo Industries plc v Dickman [1990] 2 A.C. 605, three-stage test; *R v Brown* [1994] 1 AC 212",
        "- Re Baden’s Deed Trusts (No 2) and Re Adams and the Kensington Vestry",
        "- Henningsen v. Bloomfield Motors, Inc. 161 A2d 69 (1960)",
        "- Leigh v Sillavan Ltd v Aliakmon Shipping Co Ltd (The Aliakmon) [1986] 1 AC 785",
        "- Costa v ENEL [1964] ECR 585; Osman v United Kingdom (2000) 29 EHRR 245",
        "// Fake v Case [2000] 1 AC 1 is only a comment",
        "",
        "## Statute",
        "s 2(1) of the Human Rights Act 1998, the Occupiers Liability Act of 1957 and LPA 1925.",
        "Law of Property Act 1925; The Law Reform (Contributory Negligence) Act of 1945; TLATA 1996.",
        "Trusts (Jersey) Law 1984. Articles 49 and 50 TEU; Art. 3 (5) TEU; Art. 21 (1) and (2) TEU.",
        "Article 267 TFEU and the European Convention for the Protection of Human Rights.",
    ]

    def test_tables_of_cases_and_legislation(self):
        found = lawnotes.authorities(self.ESSAY)
        self.assertEqual(found["cases"], [
            ("UK cases", [
                ("Re Adams and the Kensington Vestry", ""),          # sorted under A: "Re" is skipped
                ("Re Baden’s Deed Trusts (No 2)", ""),
                ("R v Brown", "[1994] 1 AC 212"),                     # under B: "R v" is skipped
                ("Caparo Industries plc v Dickman", "[1990] 2 AC 605"),  # OSCOLA: no full stops
                ("Donoghue v Stevenson", "[1932] AC 562 (HL)"),      # once, in its cited form
                ("Leigh v Sillavan Ltd v Aliakmon Shipping Co Ltd (The Aliakmon)", "[1986] 1 AC 785"),
            ]),
            ("EU cases", [("Costa v ENEL", "[1964] ECR 585")]),
            ("European Court of Human Rights", [("Osman v United Kingdom", "(2000) 29 EHRR 245")]),
            ("Cases from other jurisdictions", [("Henningsen v Bloomfield Motors, Inc.", "161 A2d 69 (1960)")]),
        ])
        self.assertEqual(found["legislation"], [
            ("UK statutes", ["Human Rights Act 1998", "Law of Property Act 1925",  # LPA 1925 is this Act
                             "Law Reform (Contributory Negligence) Act 1945",
                             "Occupiers Liability Act 1957", "TLATA 1996"]),     # no full title to match
            ("Other legislation", ["Trusts (Jersey) Law 1984"]),
            ("EU treaties", ["Treaty on European Union (TEU) arts 3(5), 21(1) and (2), 49 and 50",
                             "Treaty on the Functioning of the European Union (TFEU) art 267"]),
            ("Treaties and conventions", [lawnotes.ECHR_TITLE]),
        ])
        self.assertEqual(lawnotes._sort_key("The Moorcock"), ["moorcock"])
        self.assertEqual(lawnotes._sort_key("R v Deputy Governor of Parkhurst Prison, Ex parte Hague")[:2], ["deputy", "governor"])
        self.assertEqual(lawnotes.authorities(["Duty of care // see Caparo v Dickman", "no authority here"]),
                         {"cases": [], "legislation": []})

    def test_tables_go_after_the_title(self):
        md = lawnotes.export_markdown(self.ESSAY, tables=True)
        body = md.index("Lord Atkin in *Donoghue v Stevenson*")
        self.assertLess(md.index("# Duty of Care"), md.index("## Table of Cases"))
        self.assertLess(md.index("## Table of Cases"), md.index("## Table of Legislation"))
        self.assertLess(md.index('<w:br w:type="page"/>'), body)              # a new page for the essay
        self.assertIn("\nDonoghue v Stevenson \\[1932\\] AC 562 (HL)\n", md)   # roman in the table (OSCOLA)
        self.assertIn("\nR v Brown \\[1994\\] 1 AC 212\n", md)
        self.assertNotIn("Fake v Case", md)                                     # comments stay out
        self.assertEqual(md[body:], lawnotes.export_markdown(self.ESSAY)[lawnotes.export_markdown(self.ESSAY).index(
            "Lord Atkin"):])                                                    # the note itself unchanged
        self.assertEqual(lawnotes.export_markdown(["Duty of care", "Breach"], tables=True), "Duty of care\nBreach\n")
        untitled = lawnotes.export_markdown(["Donoghue v Stevenson applies"], tables=True)
        self.assertTrue(untitled.startswith("\n## Table of Cases\n\nDonoghue v Stevenson\n"))  # no title: first

    def test_theme_files(self):
        for name, palette in lawnotes.THEMES.items():
            self.assertEqual(lawnotes.parse_theme(lawnotes.theme_text(name, palette)), (palette, []), name)
        palette, problems = lawnotes.parse_theme(
            "# mine\nbackground = #000000\ntext = #ffffff\nselection = #000 on #ff8700\nbogus = 1\nkeys = #zzz\n")
        self.assertEqual(palette["text"], (231, 16))     # white on the new black background
        self.assertEqual(palette["h1"], (208, 16))       # unchanged colour, new background
        self.assertEqual(palette["sel"], (16, 208))
        self.assertEqual(palette["bar"], lawnotes.THEMES["NERV"]["bar"])  # its own background stays
        self.assertEqual(problems, ["line 5: unknown name “bogus”",
                                    "line 6: “#zzz” isn't a colour: use #rrggbb or a number 0–255"])

    def test_older_theme_files_get_a_link_colour(self):
        for name in lawnotes.THEMES:
            self.assertIn("link", lawnotes.THEMES[name], name)
        def without_links(name):
            text = lawnotes.theme_text("Old", lawnotes.THEMES[name])
            return "".join(l for l in text.splitlines(True) if not l.startswith("links ="))
        palette, problems = lawnotes.parse_theme(without_links("NERV"))   # a theme file from before links
        self.assertEqual((palette["link"], problems), (lawnotes.THEMES["NERV"]["link"], []))
        palette, problems = lawnotes.parse_theme(without_links("Paper"))  # light: NERV's colour would be unreadable
        self.assertEqual((palette["link"], problems), ((lawnotes.THEMES["Paper"]["h"][0], 230), []))

    def test_links_find_their_note(self):
        index = lawnotes.link_index(["Tort/Negligence.md", "Contract/Offer.md", "Land/Offer.md", "Index.md",
                                     "Misc/Old.txt", os.path.join("Tort", "Duty", "Breach.md")])
        find = lambda t: lawnotes.link_matches(t, index)
        self.assertEqual(find("Tort/Negligence"), ["Tort/Negligence.md"])
        self.assertEqual(find("tort/negligence "), ["Tort/Negligence.md"])      # any case, spaces trimmed
        self.assertEqual(find("Negligence"), ["Tort/Negligence.md"])            # bare name: the only one
        self.assertEqual(find("Breach"), [os.path.join("Tort", "Duty", "Breach.md")])
        self.assertEqual(find("Offer"), ["Contract/Offer.md", "Land/Offer.md"])  # two: ambiguous
        self.assertEqual(find("Land/Offer"), ["Land/Offer.md"])
        self.assertEqual(find("Index"), ["Index.md"])
        self.assertEqual(find("Misc/Old"), ["Misc/Old.txt"])
        self.assertEqual(find("Tort/Missing"), [])
        self.assertEqual(find("Missing"), [])
        self.assertEqual(lawnotes.link_name(os.path.join("Tort", "Negligence.md")), "Tort/Negligence")

    def test_link_syntax_and_export(self):
        line = "See [[Tort/Negligence#Duty of care|the duty]], [[Offer]] and [[Tort/Duty/Breach#Standard]]."
        self.assertEqual([m.groups() for m in lawnotes.LINK_RE.finditer(line)], [
            ("Tort/Negligence", "Duty of care", "the duty"), ("Offer", None, None),
            ("Tort/Duty/Breach", "Standard", None)])
        self.assertEqual([m.group() for m in lawnotes.LINK_RE.finditer("[[ ]] [x] [[]] [[a]")], [])
        md = lawnotes.export_markdown([line, "# [[Tort/Negligence]]", "[[Cases|Donoghue v Stevenson]] applies"])
        self.assertEqual(md.split("\n")[:3], ["See the duty, Offer and Breach.", "# Negligence",
                                              "*Donoghue v Stevenson* applies"])  # shown text italicised as a case

    @staticmethod
    def highlighter():
        roles = ["text", "h1", "h", "case", "cite", "statute", "bullet", "quote", "mark", "comment", "link",
                 "dim", "party_D", "party_V", "party_C", "bold", "italic"]
        app = object.__new__(lawnotes.App)
        app.A = {r: (n + 1) << 8 for n, r in enumerate(roles)}
        app._hl, app.italic, app._links = {}, 0, (0, None)
        return app

    def test_bold_and_italic_colours(self):
        app = self.highlighter()
        A = app.A
        line = "a **duty** of *care*: *Donoghue v Stevenson* [1932] AC 562"
        attrs = app.highlight(line)
        self.assertEqual(set(attrs[2:10]), {A["bold"]})               # **duty**, stars included
        self.assertEqual(set(attrs[14:20]), {A["italic"]})            # *care*
        self.assertEqual(attrs[0], A["text"])
        case = line.index("Donoghue")
        self.assertEqual(attrs[case], A["case"])                       # a case name keeps its own colour
        self.assertEqual(attrs[line.index("*Donoghue")], A["italic"])  # its stars take the italic colour
        quote = app.highlight("> **held**")
        self.assertEqual(quote[3], A["bold"])                          # in quotes too
        palette, problems = lawnotes.parse_theme("background = #ffffd7\ntext = #262626\n")
        self.assertEqual((problems, palette["bold"][0], palette["italic"][0]), ([], 235, 235))  # older light theme files: plain

    def test_link_highlight_and_hint(self):
        app = self.highlighter()
        app._links = (time.time() + 60, lawnotes.link_index(["Tort/Negligence.md"]))
        line = "a [[Negligence]] b [[Nowhere]]"
        attrs = app.highlight(line)
        self.assertEqual(attrs[2], app.A["link"])
        self.assertEqual(attrs[19], app.A["dim"])      # no such note: dimmed
        self.assertEqual(attrs[0], app.A["text"])
        app.buf = lawnotes.Buffer(os.path.join(TMP, "Hint.md"))
        app.buf.lines, app.buf.cy, app.buf.cx = [line], 0, 16      # just after the first link
        self.assertEqual(app.link_hint(), "→ Tort/Negligence   Option+L opens it")
        app.buf.cx = 22
        self.assertEqual(app.link_hint(), "No note “Nowhere” yet   Option+L creates it")
        app.buf.cx = 17
        self.assertIsNone(app.link_hint())

    def test_spelling_preview_and_next_suggestion(self):
        class Speller:
            state = "ready"
            guesses = {"recieve": ["receive", "relieve", "reprieve", "recede"]}

            def lookup(self, line):
                i = line.find("recieve")
                return ((i, 7),) if i >= 0 else ()

            def wait_for(self, lines):
                pass

            def suggestions(self, word):
                return self.guesses.get(word, [])
        app = object.__new__(lawnotes.App)
        app.speller, app.ignored, app.protected, app.spell_cycle = Speller(), set(), set(), None
        app.highlight = lambda line: [0] * len(line)
        menus = []
        app.spelling_menu = lambda *args: menus.append(args)
        b = app.buf = lawnotes.Buffer(os.path.join(TMP, "Spell.md"))
        b.lines, b.cy, b.cx = ["fine", "I recieve it"], 0, 0
        self.assertIsNone(app.spell_hint())
        app.fix_spelling()                                    # not on a mistake: go to the next one
        self.assertEqual((b.cy, b.cx), (1, 2))
        self.assertEqual(app.spell_hint(), "recieve → receive   ^W to fix")
        app.fix_spelling()                                    # makes the correction shown
        self.assertEqual(b.lines[1], "I receive it")
        self.assertEqual(app.spell_hint(), "✓ recieve → receive   ^W next: relieve · ^Z undo")
        app.fix_spelling()
        app.fix_spelling()
        self.assertEqual(b.lines[1], "I reprieve it")
        self.assertEqual(app.spell_hint(), "✓ recieve → reprieve   ^W more options · ^Z undo")
        b.undo()                                              # one ^Z undoes the whole fix
        self.assertEqual(b.lines[1], "I recieve it")
        b.cy, b.cx = 1, 12
        app.fix_spelling()
        app.fix_spelling()
        app.fix_spelling()
        app.fix_spelling()                                    # past the third: back, and the full list
        self.assertEqual(b.lines[1], "I recieve it")
        self.assertEqual(menus, [(1, 2, "recieve", ["receive", "relieve", "reprieve", "recede"])])

    def test_italic_typo_does_not_crash(self):
        """Scrolling tort.md crashed: pair_number() overflowed on an italic misspelt word."""
        import curses
        self.assertEqual(lawnotes.pair_of(curses.A_ITALIC | curses.A_BOLD | (3 << 8)), 3)

        class Speller:
            def lookup(self, line):
                return ((0, 3),)  # "teh"
        app = object.__new__(lawnotes.App)
        app.speller, app.ignored, app.protected = Speller(), set(), {9}
        app.highlight = lambda line: [curses.A_ITALIC | (1 << 8)] * len(line)
        self.assertEqual(app.misspelt("teh case"), [(0, 3)])

    def test_word_table_becomes_markdown(self):
        word = ("Case\tCourt\tHeld\r"
                "Donoghue v Stevenson\tHL\tDuty of care owed\r"
                "Caparo v Dickman\tHL\tThree-stage test\rFair, just | reasonable\r")
        self.assertEqual(lawnotes.table_from_text(word), "\n".join([
            "| Case                 | Court | Held                                         |",
            "|----------------------|-------|----------------------------------------------|",
            "| Donoghue v Stevenson | HL    | Duty of care owed                            |",
            "| Caparo v Dickman     | HL    | Three-stage test<br>Fair, just \\| reasonable |",
        ]))
        self.assertIsNone(lawnotes.table_from_text("one line\twith a tab"))     # not a table
        self.assertIsNone(lawnotes.table_from_text("Para one\nPara\ttwo\nThree\nFour"))

    def test_comments(self):
        spans = lambda t: [m.group() for m in lawnotes.COMMENT_RE.finditer(t)]
        self.assertEqual(spans("Duty of care // check Caparo"), ["// check Caparo"])
        self.assertEqual(spans("// whole line"), ["// whole line"])
        self.assertEqual(spans("see https://www.bailii.org/x"), [])           # a link isn't a comment
        md = lawnotes.export_markdown(["Duty of care // check Caparo", "// to self", "Breach"])
        self.assertEqual(md, "Duty of care\nBreach\n")                      # left out of exports

    def test_abbreviations(self):
        ab = {"CL": "Common Law", "EL": "Equity Law", "LCh": "Lord Chancellor"}
        self.assertEqual(lawnotes.expand_abbreviation("At CL", 5, ab), ("At Common Law", 13))
        self.assertEqual(lawnotes.expand_abbreviation("the LCh", 7, ab), ("the Lord Chancellor", 19))
        self.assertIsNone(lawnotes.expand_abbreviation("CLR", 3, ab))          # whole words only
        self.assertIsNone(lawnotes.expand_abbreviation("cl", 2, ab))           # exact case
        self.assertIsNone(lawnotes.expand_abbreviation("xCL", 3, ab))
        self.assertEqual(lawnotes.load_abbreviations(os.path.join(TMP, "none.txt")), lawnotes.DEFAULT_ABBREVIATIONS)
        f = os.path.join(TMP, "abbr.txt")
        open(f, "w").write("# mine\nRA = reasonable adult\nCL = common law\n")
        self.assertEqual(lawnotes.load_abbreviations(f)["RA"], "reasonable adult")
        self.assertEqual(lawnotes.load_abbreviations(f)["CL"], "common law")    # yours win

    def test_abbreviations_file_and_suggestions(self):
        notes = [["In EQ, B holds on a RT for A", "a CT; [1932] AC 562; esp. here"], ["EQ again", "an ET/RT", "EQUITY"]]
        suggested = lawnotes.abbreviation_suggestions(notes, {"RT": "resulting trust"})
        self.assertEqual(suggested, [("EQ", "Equity", 2), ("CT", "constructive trust", 1), ("esp", "especially", 1)])
        self.assertFalse(set(lawnotes.SUGGESTED_ABBREVIATIONS) & lawnotes.NEVER_EXPAND)
        new = lawnotes.abbreviations_text("", suggested)                  # a new list: header, built-ins, suggestions
        self.assertTrue(new.startswith("# Abbreviations"))
        self.assertIn("CL = Common Law\nEL = Equity Law\nLCh = Lord Chancellor\n\n# Suggested from your notes", new)
        self.assertTrue(new.endswith("# EQ = Equity\n# CT = constructive trust\n# esp = especially\n"))
        mine = new.replace("# EQ = Equity", "EQ = Equity") + "AC = Appeal Cases\nC = claimant\n"
        f = os.path.join(tempfile.mkdtemp(dir=TMP), ".abbreviations.txt")
        with open(f, "w") as out:
            out.write(mine)
        ab = lawnotes.load_abbreviations(f)
        self.assertEqual((ab["EQ"], "CT" in ab, "AC" in ab, "C" in ab), ("Equity", False, False, False))
        self.assertEqual([r.split(" ")[0] for r in lawnotes.abbreviation_rejects(f)], ["AC", "C"])
        again = lawnotes.abbreviations_text(mine, [("CT", "constructive trust", 1)])  # only the block is rewritten
        self.assertTrue(again.startswith(mine.split("# Suggested")[0].rstrip("\n")
                                         + "\nEQ = Equity\nAC = Appeal Cases\nC = claimant\n\n# Suggested"))
        self.assertTrue(again.endswith("# CT = constructive trust\n"))  # lines of yours in the block move above it
        self.assertEqual(lawnotes.abbreviations_text(again, []).count("EQ = Equity"), 1)
        odd = "AA = after  # Suggested from your notes once\nBB = bb\n"  # the mark mid-line is just text
        self.assertEqual(lawnotes.abbreviations_text("x\n" + odd, []), "x\n" + odd)
        with open(f, "wb") as out:
            out.write(b"EQ = \xe9quit\xe9\n")                       # not UTF-8: built-ins, no crash
        self.assertEqual(lawnotes.load_abbreviations(f), lawnotes.DEFAULT_ABBREVIATIONS)
        self.assertEqual(lawnotes.abbreviation_rejects(f), [])
        self.assertEqual(lawnotes.abbreviations_text("CL =\n", []), "CL =\n")  # nothing to suggest: as it was
        for short in ("AC", "QB", "LJ", "D", "C", "C T", "2x"):             # citations, judges, parties, junk
            self.assertIsNotNone(lawnotes.abbreviation_problem(short), short)
        self.assertIsNone(lawnotes.abbreviation_problem("DoC"))

    def test_highlight_markup(self):
        spans = lambda t: [m.group() for m in lawnotes.MARK_RE.finditer(t)]
        self.assertEqual(spans("The ==ratio decidendi== binds; ==Caparo== too"), ["==ratio decidendi==", "==Caparo=="])
        self.assertEqual(spans("a == b and c == d"), [])                 # not a highlight

    def test_party_labels(self):
        found = lambda t: [m.group() for m in lawnotes.PARTY_RE.finditer(t)]
        self.assertEqual(found("D punched V. C sued D1 and D2."), ["D", "V", "C", "D1", "D2"])
        self.assertEqual(found("D's intention"), ["D's"])
        self.assertEqual(found("Part V of the Act; a C-section"), [])

    def test_night_review_fixes(self):
        self.assertEqual(lawnotes.CITE_RE.search("Francovich v Italy [1991] ECR I-5357").group(), "[1991] ECR I-5357")
        self.assertEqual(lawnotes.authorities(["Case C-6/90 Francovich v Italy [1991] ECR I-5357"])["cases"],
                         [("EU cases", [("Francovich v Italy", "[1991] ECR I-5357")])])
        ab = lawnotes.DEFAULT_ABBREVIATIONS
        self.assertIsNone(lawnotes.expand_abbreviation("see [[Tort/CL", 13, ab))  # inside a link
        self.assertEqual(lawnotes.expand_abbreviation("[[Tort]] CL", 11, ab), ("[[Tort]] Common Law", 19))

    def test_wrap(self):
        self.assertEqual(lawnotes.wrap_starts("hello world foo", 8), (0, 6, 12))
        self.assertEqual(lawnotes.wrap_starts("x" * 20, 8), (0, 8, 16))

    def test_resolve_note(self):
        self.assertEqual(lawnotes.resolve_note("Tort/Duty"), os.path.join(lawnotes.NOTES_DIR, "Tort", "Duty.md"))

    def test_version_says_beta(self):
        r = subprocess.run([sys.executable, os.path.join(ROOT, "lawnotes.py"), "--version"],
                           capture_output=True, text=True)
        self.assertIn("beta", r.stdout)
        self.assertIn("beta", lawnotes.HELP_TITLE)

    def test_without_a_terminal_it_says_so_and_logs_no_crash(self):
        r = subprocess.run([sys.executable, os.path.join(ROOT, "lawnotes.py")],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn("needs a terminal window", r.stderr)
        log = open(lawnotes.LOG_FILE).read()
        self.assertIn("not started: no terminal window", log)
        self.assertNotIn("CRASH", log)

    def test_failed_history_snapshot_is_logged(self):
        broken = os.path.join(TMP, "history-is-a-file")
        open(broken, "w").write("not a git store")
        saved = lawnotes.HISTORY_DIR
        lawnotes.HISTORY_DIR = broken
        try:
            lawnotes.History().snapshot(wait=True)
        finally:
            lawnotes.HISTORY_DIR = saved
        self.assertIn("history snapshot failed", open(lawnotes.LOG_FILE).read())

    def test_self_test_passes(self):
        r = subprocess.run([sys.executable, os.path.join(ROOT, "lawnotes.py"), "--self-test"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


BRIEF_NOTE = """# Negligence

## Donoghue v Stevenson
- **Citation:** [1932] AC 562
- **Court:** HL
- **Facts:** snail in a bottle of ginger beer // check the report
- **Issue:** 
- **Held:** a manufacturer owes a duty of care to the ultimate consumer of its products
- **Obiter:** 

## Caparo Industries plc v Dickman [1990] 2 AC 605
- **Citation:** 
- **Facts:** 

## Duty of care
- Caparo Industries plc v Dickman [1990] 2 AC 605: three-stage test
  - foreseeability, proximity, fair just and reasonable
  - Robinson v Chief Constable of West Yorkshire [2018] UKSC 4: not a test for every case
- Anns v Merton [1978] AC 728
- [ ] read Smith v Jones on breach
- Duty: Donoghue v Stevenson [1932] AC 562
> Hedley Byrne v Heller on negligent misstatement

## Problem: Is D liable under Caparo v Dickman?
- Whether D owes V a duty, applying Caparo Industries plc v Dickman to the facts
"""


class RevisionTests(unittest.TestCase):
    def setUp(self):
        self.saved = lawnotes.REVISION_FILE
        self.dir = tempfile.mkdtemp(dir=TMP)
        lawnotes.REVISION_FILE = os.path.join(self.dir, ".revision.json")

    def tearDown(self):
        lawnotes.REVISION_FILE = self.saved

    def test_cards_from_briefs_and_bullets(self):
        cards = lawnotes.note_cards("Tort/Negligence.md", BRIEF_NOTE.split("\n"))
        self.assertEqual([(c["front"], c["line"]) for c in cards], [
            ("Donoghue v Stevenson [1932] AC 562", 2),             # the brief; citation from its field
            ("Caparo Industries plc v Dickman", 15),               # unfilled brief: the bullet instead
            ("Robinson v Chief Constable of West Yorkshire", 17),  # a sub-bullet about another case
        ])                                                         # not: Anns (nothing said), to-dos, quotes
        donoghue, caparo, robinson = cards
        self.assertEqual(donoghue["id"], "Tort/Negligence.md::donoghue v stevenson")
        self.assertEqual(donoghue["back"], [                       # blank fields and comments left out
            "- **Court:** HL",
            "- **Facts:** snail in a bottle of ginger beer",
            "- **Held:** a manufacturer owes a duty of care to the ultimate consumer of its products"])
        self.assertEqual(caparo["back"], [                         # the bullet and its sub-bullets only,
            "- Caparo Industries plc v Dickman [1990] 2 AC 605: three-stage test",  # not the problem answer
            "  - foreseeability, proximity, fair just and reasonable",
            "  - Robinson v Chief Constable of West Yorkshire [2018] UKSC 4: not a test for every case"])
        self.assertEqual(robinson["back"], ["- Robinson v Chief Constable of West Yorkshire [2018] UKSC 4: "
                                            "not a test for every case"])
        self.assertEqual(lawnotes.note_cards("x.md", ["# Duty of care", "- foreseeability", "## R v Brown",
                                                      "- **Held:** consent no defence to ABH"])[0]["front"],
                         "R v Brown")
        self.assertEqual(lawnotes.note_cards("x.md", lawnotes.TEMPLATES[0][1]), [])  # an empty template

    def test_schedule_and_queue(self):
        now = time.mktime((2026, 10, 15, 12, 0, 0, 0, 0, -1))
        good = lawnotes.schedule(None, 3, now)
        self.assertEqual((good["box"], good["due"], good["reviews"]), (1, "2026-10-16", 1))
        good = lawnotes.schedule(good, 3, now)
        self.assertEqual((good["box"], good["due"]), (2, "2026-10-18"))
        self.assertEqual(lawnotes.schedule(good, 2, now)["due"], "2026-10-18")  # hard: same interval
        self.assertEqual(lawnotes.schedule(None, 2, now)["due"], "2026-10-16")  # ...at least a day
        again = lawnotes.schedule(good, 1, now)
        self.assertEqual((again["box"], again["due"], again["reviews"]), (0, "2026-10-15", 3))
        self.assertEqual(lawnotes.schedule({"box": "junk"}, 3, now)["box"], 1)  # a damaged entry
        cards = [{"id": n} for n in "abcde"]
        progress = {"a": {"due": "2026-10-20"}, "b": {"due": "2026-10-15"}, "d": {"due": "2026-10-01"}}
        self.assertEqual([c["id"] for c in lawnotes.revision_queue(cards, progress, "2026-10-15")],
                         ["d", "b", "c", "e"])                     # due (oldest first), new; a waits

    def test_progress_merges_and_saves_atomically(self):
        path = lawnotes.REVISION_FILE
        self.assertEqual(lawnotes.load_progress(), {})
        open(path, "w").write("{not json")
        self.assertEqual(lawnotes.load_progress(), {})              # damaged: starts again, no crash
        with self.assertRaises(OSError):                            # ...but a rating never overwrites it
            lawnotes.save_progress({"x": {"box": 3, "at": 100.0}})
        self.assertEqual(open(path).read(), "{not json")
        os.remove(path)
        lawnotes.save_progress({"x": {"box": 3, "at": 100.0}, "y": {"box": 1, "at": 50.0}})
        # another Mac: a later review of y, an older one of x, and an iCloud conflict copy
        copy = os.path.join(self.dir, ".revision 2.json")
        json.dump({"version": 1, "cards": {"x": {"box": 1, "at": 90.0}, "y": {"box": 2, "at": 60.0},
                                           "z": {"box": 4, "at": 10.0}}}, open(copy, "w"))
        merged = lawnotes.save_progress({"w": {"box": 1, "at": 120.0}})
        self.assertEqual({k: v["box"] for k, v in merged.items()}, {"x": 3, "y": 2, "z": 4, "w": 1})
        self.assertEqual(json.load(open(path))["cards"], merged)
        self.assertEqual(sorted(os.listdir(self.dir)), [".revision.json"])  # copy merged; no temp file left
        open(copy, "w").write('{"cards": {"half')                  # an unreadable copy is kept, not merged
        lawnotes.save_progress({"v": {"box": 1, "at": 130.0}})
        self.assertEqual(sorted(os.listdir(self.dir)), [".revision 2.json", ".revision.json"])

    def test_only_numbered_revision_copies_are_merged(self):
        path = lawnotes.REVISION_FILE
        lawnotes.save_progress({"first": {"box": 1, "at": 10.0}})
        kept = {}
        for name in (".revision-backup.json", ".revisions.json", ".revision 1.json",
                     ".revision 02.json", ".revision 2-backup.json"):
            other = os.path.join(self.dir, name)
            data = json.dumps({"version": 1, "cards": {name: {"box": 4, "at": 20.0}}})
            with open(other, "w") as f:
                f.write(data)
            kept[other] = data
        copy = os.path.join(self.dir, ".revision 2.json")
        with open(copy, "w") as f:
            json.dump({"version": 1, "cards": {"copy": {"box": 2, "at": 30.0}}}, f)
        later_copy = os.path.join(self.dir, ".revision 10.json")
        with open(later_copy, "w") as f:
            json.dump({"version": 1, "cards": {"later": {"box": 3, "at": 35.0}}}, f)
        merged = lawnotes.save_progress({"rated": {"box": 1, "at": 40.0}})
        self.assertEqual(set(merged), {"first", "copy", "later", "rated"})
        with open(path) as f:
            self.assertEqual(set(json.load(f)["cards"]), set(merged))
        self.assertFalse(os.path.exists(copy))
        self.assertFalse(os.path.exists(later_copy))
        for other, data in kept.items():
            with open(other) as f:
                self.assertEqual(f.read(), data)

    def test_deep_progress_is_left_alone(self):
        path = lawnotes.REVISION_FILE
        data = '{"cards":' + '{"x":' * 2000 + '0' + '}' * 2001
        with open(path, "w") as f:
            f.write(data)
        self.assertIsNone(lawnotes.read_progress(path, strict=True))
        with self.assertRaises(OSError):
            lawnotes.save_progress({"rated": {"box": 1, "at": 40.0}})
        with open(path) as f:
            self.assertEqual(f.read(), data)

    def test_progress_records_have_scalar_values(self):
        path = lawnotes.REVISION_FILE
        good = {"box": 1, "due": "2026-10-27", "at": 10.5, "reviews": 2}
        with open(path, "w") as f:
            json.dump({"version": 1, "cards": {"case": good}}, f)
        self.assertEqual(lawnotes.read_progress(path, strict=True), {"case": good})
        for bad in ({"box": [1]}, {"at": {"nested": 10}}, ["not a record"]):
            with self.subTest(record=bad):
                data = json.dumps({"version": 1, "cards": {"case": bad}})
                with open(path, "w") as f:
                    f.write(data)
                self.assertIsNone(lawnotes.read_progress(path, strict=True))
                self.assertEqual(lawnotes.read_progress(path), {})
                with self.assertRaises(OSError):
                    lawnotes.save_progress({"rated": {"box": 1, "at": 40.0}})
                with open(path) as f:
                    self.assertEqual(f.read(), data)

    def test_progress_dump_errors_keep_original_and_remove_temp(self):
        path = lawnotes.REVISION_FILE
        data = '{"version":1,"cards":{"case":{"box":1,"at":10.0}}}'
        with open(path, "w") as f:
            f.write(data)
        for error in (RecursionError("too deep"), ValueError("bad value"), TypeError("unserializable")):
            with self.subTest(error=type(error).__name__):
                with mock.patch.object(lawnotes.json, "dump", side_effect=error):
                    with self.assertRaises(OSError):
                        lawnotes.save_progress({"rated": {"box": 1, "at": 40.0}})
                with open(path) as f:
                    self.assertEqual(f.read(), data)
                self.assertEqual(glob.glob(os.path.join(os.path.dirname(path), "*.saving~")), [])
        with self.subTest(error="replace_after_mkstemp"):
            with mock.patch.object(lawnotes.os, "replace", side_effect=OSError(errno.EPERM, "denied")):
                with self.assertRaises(OSError):
                    lawnotes.save_progress({"rated": {"box": 1, "at": 40.0}})
            with open(path) as f:
                self.assertEqual(f.read(), data)
            self.assertEqual(glob.glob(os.path.join(os.path.dirname(path), "*.saving~")), [])

    def test_history_leaves_progress_out(self):
        self.assertIn(".*", lawnotes.HISTORY_EXCLUDE.split("\n"))
        os.makedirs(lawnotes.NOTES_DIR, exist_ok=True)
        open(os.path.join(lawnotes.NOTES_DIR, "Rev.md"), "w").write("# Rev\n")
        lawnotes.REVISION_FILE = self.saved
        lawnotes.save_progress({"Rev.md::r v brown": {"box": 1, "at": 1.0}})
        lawnotes.History().snapshot(wait=True)
        files = subprocess.run(["git", f"--git-dir={lawnotes.HISTORY_DIR}", "ls-tree", "-r", "--name-only", "HEAD"],
                               capture_output=True, text=True).stdout.split()
        self.assertIn("Rev.md", files)
        self.assertNotIn(".revision.json", files)


class ReplaceTests(unittest.TestCase):
    """Find and replace, in a notes folder and history store of its own."""

    def setUp(self):
        self.saved = lawnotes.NOTES_DIR, lawnotes.HISTORY_DIR
        self.dir = tempfile.mkdtemp(dir=TMP)
        lawnotes.NOTES_DIR = os.path.join(self.dir, "notes")
        lawnotes.HISTORY_DIR = os.path.join(self.dir, "history.git")

    def tearDown(self):
        lawnotes.NOTES_DIR, lawnotes.HISTORY_DIR = self.saved

    def note(self, rel, text):
        path = os.path.join(lawnotes.NOTES_DIR, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)
        return path

    def app(self, path):
        """An App without a screen: enough for replacing, with pick() and ask() answered by the test."""
        app = object.__new__(lawnotes.App)
        app.pane = lawnotes.Pane()
        app.layout = lawnotes.Layout.leaf(app.pane)
        for a in lawnotes.App.VIEW_ATTRS:
            setattr(app, a, getattr(app.pane, a))
        app.buf = lawnotes.Buffer(path)
        app.history = lawnotes.History()
        app.search, app.msg, app.msg_until = "", "", 0.0
        app.save_failed, app.last_save_try, app.recovery_path, app.theme = False, 0.0, None, "NERV"
        app.draw = lambda refresh=True: None
        app.picks = []
        app.pick = lambda title, build, *a, **k: app.picks.append((title, build(""))) or app.choice
        app.choice = None
        return app

    def test_replace_lines_and_cursor(self):
        self.assertEqual(lawnotes.replace_lines(["[1932] AC 532 and [1932] AC 532", "ac 532"], "AC 532", "AC 562"),
                         (["[1932] AC 562 and [1932] AC 562", "ac 532"], 2))  # capitals must match
        self.assertEqual(lawnotes.replace_lines(["x"], "y", "z"), (["x"], 0))
        line = "Donohue v Stevenson; Donohue"
        self.assertEqual(lawnotes.moved_col(line, 10, "Donohue", "Donoghue"), 11)  # after one match
        self.assertEqual(lawnotes.moved_col(line, 0, "Donohue", "Donoghue"), 0)    # at a match's start
        self.assertEqual(lawnotes.moved_col(line, 3, "Donohue", "Donoghue"), 8)    # inside: end of it
        self.assertEqual(lawnotes.moved_col(line, 28, "Donohue", "D"), 16)          # end of line

    def test_todos_order_filter_tick_and_undo(self):
        a = self.note("Contract/Offer.md", "- [ ] Read Carlill\n  - [ ] Write answer\n- [x] Done\n")
        b = self.note("Tort/Duty.md", "- [ ] Check duty\n* [ ] Not a to-do\n")
        os.utime(a, (100, 100))
        os.utime(b, (200, 200))
        app = self.app(a)

        def pick(title, build, *args, **kwargs):
            self.assertEqual(title(), "To-dos · 3 in 2 notes")
            self.assertEqual([label for label, _ in build("")],
                             ["Check duty · Tort/Duty", "Read Carlill · Contract/Offer",
                              "Write answer · Contract/Offer"])
            self.assertEqual([label for label, _ in build("read contract")],
                             ["Read Carlill · Contract/Offer"])
            self.assertTrue(kwargs["on_key"]("x", build("")[0][1]))
            self.assertEqual(title(), "To-dos · 2 in 1 note")
            return None

        app.pick = pick
        app.todos()
        self.assertEqual(app.buf.path, b)
        self.assertEqual(app.buf.lines[0], "- [x] Check duty")
        self.assertEqual(open(b).read().splitlines()[0], "- [ ] Check duty")
        self.assertTrue(app.buf.undo())
        self.assertEqual(app.buf.lines[0], "- [ ] Check duty")

    def test_todos_empty_message(self):
        a = self.note("Done.md", "- [x] Finished\n")
        app = self.app(a)
        app.todos()
        self.assertEqual(app.msg, "No open to-dos in your notes")

    def test_todos_narrow_labels_keep_the_todo(self):
        a = self.note("Contract/Offer.md", "- [ ] Read the whole judgment about unilateral offers\n")
        app = self.app(a)
        app.scr = type("Screen", (), {"getmaxyx": lambda self: (40, 40)})()

        def pick(title, build, *args, **kwargs):
            label = build("unilateral")[0][0]  # the full text is still searchable
            self.assertLessEqual(len(label), 38)
            self.assertTrue(label.startswith("Read the whole judgment about"))  # the note name goes first
            self.assertNotIn(" · ", label)
            return None

        app.pick = pick
        app.todos()

    def test_this_note_is_one_undo_step(self):
        a = self.note("A.md", "Donohue v Stevenson\nper Lord Atkin in Donohue\n")
        app = self.app(a)
        b = app.buf
        b.cy, b.cx = 1, 25
        app.choice = "note"
        prompts = iter(["Donohue", "Donoghue"])
        app.prompt = lambda label, text="": next(prompts)
        app.replace()
        self.assertEqual([label for label, _ in app.picks[0][1]][:2],
                         ["This note — 2 matches", "All notes — 2 matches in 1 note"])
        self.assertEqual(b.lines, ["Donoghue v Stevenson", "per Lord Atkin in Donoghue"])
        self.assertEqual((b.cy, b.cx), (1, 26))
        self.assertEqual(app.search, "Donoghue")                     # the replacements are highlighted
        b.undo()
        self.assertEqual(b.lines, ["Donohue v Stevenson", "per Lord Atkin in Donohue"])

    def test_selection_starts_the_prompt(self):
        a = self.note("Sel.md", "see Caparo v Dickman\n")
        app = self.app(a)
        app.anchor, app.buf.cy, app.buf.cx = (0, 4), 0, 10
        asked = []
        app.prompt = lambda label, text="": asked.append((label, text))
        app.replace()
        self.assertEqual(asked, [("Replace: ", "Caparo")])

    def test_one_at_a_time(self):
        a = self.note("Review.md", "Donohue and Donohue\nDonohue\nDonohue\n")
        app = self.app(a)
        app.buf.cy, app.buf.cx = 2, 3
        answers, questions = iter(["n", "y", "a"]), []
        app.ask = lambda q, keys: questions.append((q, app.selection())) or next(answers)
        app.replace_review("Donohue", "Donoghue", "“Donoghue”")
        b = app.buf
        self.assertEqual(b.lines, ["Donohue and Donoghue", "Donoghue", "Donoghue"])
        self.assertIn("(1 of 4)", questions[0][0])
        self.assertEqual(questions[1][1], ((0, 12), (0, 19)))        # each match is selected in turn
        self.assertIsNone(app.anchor)
        b.undo()                                                     # one ^Z undoes them all
        self.assertEqual(b.lines, ["Donohue and Donohue", "Donohue", "Donohue"])
        self.assertEqual((b.cy, b.cx), (2, 3))                       # and goes back to where you were
        self.assertEqual(app.search, "Donoghue")                     # the replacements were highlighted
        app.search = "neighbour"
        answers = iter([None])                                       # Esc at once: nothing changes
        app.replace_review("Donohue", "Donoghue", "“Donoghue”")
        self.assertEqual(b.lines, ["Donohue and Donohue", "Donohue", "Donohue"])
        self.assertEqual(app.search, "neighbour")                    # the find highlight is kept

    def test_all_notes(self):
        a = self.note("A.md", "Donohue v Stevenson [1932] AC 532\n")
        bpath = self.note("B.md", "Donohue\n")
        c = self.note("Tort/C.md", "See Donohue.\nDonohue twice: Donohue\n")
        d = self.note("ro/D.md", "Donohue\n")
        untouched = {p: open(p).read() for p in (
            self.note(".hidden.md", "Donohue\n"), self.note(".themes/Mine.txt", "Donohue\n"),
            self.note("slides.rtf", "Donohue\n"), self.note("E.md", "donohue\n"))}
        app = self.app(a)
        app.buf.cx = 19                                              # after "Stevenson"
        right = lawnotes.Pane()                                      # B open in a second pane,
        right.buf = lawnotes.Buffer(bpath)                           # with an unsaved change
        right.buf.lines.append("Donohue again")
        right.buf.dirty = True
        app.layout = lawnotes.Layout("v", lawnotes.Layout.leaf(app.pane), lawnotes.Layout.leaf(right))
        os.chmod(os.path.dirname(d), 0o500)
        try:
            notes = app.notes_containing("Donohue")
            self.assertEqual(sorted(rel for _, rel, _, _ in notes), ["A.md", "B.md", "Tort/C.md", "ro/D.md"])
            app.replace_everywhere("Donohue", "Donoghue", notes)
        finally:
            os.chmod(os.path.dirname(d), 0o700)
        self.assertEqual(app.buf.lines, ["Donoghue v Stevenson [1932] AC 532"])
        self.assertEqual(app.buf.cx, 20)
        self.assertEqual(open(a).read(), "Donoghue v Stevenson [1932] AC 532\n")  # open notes are saved
        self.assertEqual(open(bpath).read(), "Donoghue\nDonoghue again\n")
        self.assertEqual(open(c).read(), "See Donoghue.\nDonoghue twice: Donoghue\n")
        self.assertEqual(open(d).read(), "Donohue\n")
        for p, text in untouched.items():
            self.assertEqual(open(p).read(), text, p)
        self.assertIn("Replaced 6 in 3 notes", app.msg)
        title, problems = app.picks[0]
        self.assertIn("1 to check", title)
        self.assertEqual([path for _, path in problems], [d])
        self.assertTrue(problems[0][0].startswith("ro/D.md — not changed"))
        right.buf.undo()                                             # ^Z in an open note
        self.assertEqual(right.buf.lines, ["Donohue", "Donohue again"])
        h = app.history                                              # ^R has the closed notes as they were
        self.assertEqual(h.content(h.versions(c)[0][0], c), "See Donohue.\nDonohue twice: Donohue\n")
        self.assertEqual(sorted(os.listdir(os.path.dirname(c))), ["C.md"])  # no conflict or temp files

    def test_all_notes_leaves_notes_a_save_would_change(self):
        a = self.note("A.md", "Donohue\n")
        raw = {p: open(p, "rb").read() for p in (
            self.note("Tabs.md", "Donohue\n\tindented\n"), self.note("Win.md", "Donohue\r\nline\r\n"))}
        latin = os.path.join(lawnotes.NOTES_DIR, "Latin.md")
        open(latin, "wb").write(b"Donohue caf\xe9\n")
        raw[latin] = open(latin, "rb").read()
        bare = self.note("Bare.md", "Donohue")                       # no final newline: still fine
        app = self.app(a)
        app.replace_everywhere("Donohue", "Donoghue", app.notes_containing("Donohue"))
        for p, data in raw.items():
            self.assertEqual(open(p, "rb").read(), data, p)
        self.assertEqual(open(bare).read(), "Donoghue\n")
        self.assertIn("Replaced 2 in 2 notes", app.msg)
        self.assertEqual(sorted(path for _, path in app.picks[0][1]), sorted(raw))
        self.assertIn("tabs, Windows line endings or another encoding", app.picks[0][1][0][0])

    def test_all_notes_needs_working_history(self):
        a = self.note("A.md", "Donohue\n")
        c = self.note("C.md", "Donohue\n")
        open(lawnotes.HISTORY_DIR, "w").write("not a git store")      # history broken: closed notes wait
        app = self.app(a)
        app.replace_everywhere("Donohue", "Donoghue", app.notes_containing("Donohue"))
        self.assertEqual(open(a).read(), "Donoghue\n")              # the open note: ^Z undoes it
        self.assertEqual(open(c).read(), "Donohue\n")
        self.assertIn("version history isn't working", app.picks[0][1][0][0])

@unittest.skipUnless(lawnotes.find_tool("pandoc"), "export needs pandoc (brew install pandoc)")
class ExportTests(unittest.TestCase):
    NOTE = [
        "# Negligence",
        "",
        "Duty: Donoghue v Stevenson [1932] AC 562 applies.[^1]",
        "",
        "-- the claimant's burden",
        "",
        "    - the burden of proof, on balance",
        "    - ",
        "    indented text that is not code",
        "",
        "[^1]: Lord Atkin's neighbour principle.",
    ]

    def setUp(self):
        old_export = lawnotes.EXPORT_DIR
        self.addCleanup(setattr, lawnotes, "EXPORT_DIR", old_export)
        self.out = tempfile.mkdtemp(dir=TMP)
        lawnotes.EXPORT_DIR = self.out

    def test_word(self):
        import zipfile
        path = lawnotes.export_note(os.path.join(TMP, "Negligence.md"), self.NOTE, "docx")
        z = zipfile.ZipFile(path)
        doc, notes = z.read("word/document.xml").decode(), z.read("word/footnotes.xml").decode()
        self.assertIn("neighbour principle", notes)                      # a real footnote
        self.assertRegex(doc, r"<w:i ?/>.*?Donoghue v Stevenson")          # case name in italics (OSCOLA)
        self.assertIn("the burden of proof", doc)                         # nothing eaten by a "table"
        self.assertNotIn("<w:tbl>", doc)
        self.assertNotIn("SourceCode", doc)                               # indentation isn't code
        self.assertIn("Times New Roman", z.read("word/styles.xml").decode())

    def test_case_emphasis_inside_markdown_formatting(self):
        import xml.etree.ElementTree as ET
        import zipfile
        lines = ["**Donoghue v Stevenson** [1932] AC 562",
                 "**see Donoghue v Stevenson for this**", "*Donoghue v Stevenson*",
                 "_Donoghue v Stevenson_", "***Donoghue v Stevenson***",
                 "==Donoghue v Stevenson==", "[[Cases|Donoghue v Stevenson]]",
                 "__Donoghue v Stevenson__", "_**Donoghue v Stevenson**_",
                 "**_Donoghue v Stevenson_**"]
        expected = ["***Donoghue v Stevenson*** [1932] AC 562",
                    "**see *Donoghue v Stevenson* for this**", "*Donoghue v Stevenson*",
                    "_Donoghue v Stevenson_", "***Donoghue v Stevenson***",
                    "==*Donoghue v Stevenson*==", "*Donoghue v Stevenson*",
                    "___Donoghue v Stevenson___", "_**Donoghue v Stevenson**_",
                    "**_Donoghue v Stevenson_**"]
        self.assertEqual(lawnotes.export_markdown(lines).splitlines(), expected)
        html = subprocess.run([lawnotes.find_tool("pandoc"), "-f", "markdown", "-t", "html5"],
                              input=expected[7], capture_output=True, text=True, check=True).stdout
        self.assertIn("<strong><em>Donoghue v Stevenson</em></strong>", html)
        path = lawnotes.export_note(os.path.join(TMP, "Case emphasis.md"),
                                    [part for line in lines for part in (line, "")], "docx")
        with zipfile.ZipFile(path) as z:
            root = ET.fromstring(z.read("word/document.xml"))
        w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        paragraphs = [p for p in root.iter(w + "p") if "Donoghue v Stevenson" in
                      "".join(t.text or "" for t in p.iter(w + "t"))]
        self.assertEqual(len(paragraphs), len(lines))
        for i, paragraph in enumerate(paragraphs):
            runs = [r for r in paragraph.iter(w + "r") if "Donoghue v Stevenson" in
                    "".join(t.text or "" for t in r.iter(w + "t"))]
            self.assertEqual(len(runs), 1, lines[i])
            props = runs[0].find(w + "rPr")
            self.assertIsNotNone(props, lines[i])
            self.assertIsNotNone(props.find(w + "i"), lines[i])
            if i in (0, 1, 4, 7, 8, 9):
                self.assertIsNotNone(props.find(w + "b"), lines[i])
            else:
                self.assertIsNone(props.find(w + "b"), lines[i])

    def test_bold_case_export_key_in_narrow_pane(self):
        import xml.etree.ElementTree as ET
        import zipfile
        note = os.path.join(lawnotes.NOTES_DIR, "Bold export.md")
        os.makedirs(lawnotes.NOTES_DIR, exist_ok=True)
        with open(note, "w") as f:
            f.write("**Donoghue v Stevenson** [1932] AC 562\n\n"
                    "__Donoghue v Stevenson__\n")
        s = Session(note, env={"LAWNOTES_EXPORT_DIR": self.out}, size=(40, 40))
        quit_ok = False
        try:
            self.assertIn("Export this note", s.keys(b"\x1be", 0.6))
            s.keys(b"\r", 0.6)
            out = os.path.join(self.out, "Bold export.docx")
            for _ in range(100):
                if os.path.exists(out):
                    break
                s.out += s.read(0.1)
            quit_ok = s.quit()
            self.assertTrue(quit_ok)
        finally:
            if not quit_ok:
                try:
                    os.kill(s.pid, 9)
                    os.waitpid(s.pid, 0)
                except OSError:
                    pass
            try:
                os.close(s.fd)
            except OSError:
                pass
        with zipfile.ZipFile(out) as z:
            root = ET.fromstring(z.read("word/document.xml"))
        w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        runs = [r for r in root.iter(w + "r") if "Donoghue v Stevenson" in
                "".join(t.text or "" for t in r.iter(w + "t"))]
        self.assertEqual(len(runs), 2)
        for run in runs:
            props = run.find(w + "rPr")
            self.assertIsNotNone(props.find(w + "b"))
            self.assertIsNotNone(props.find(w + "i"))

    def test_pdf(self):
        path = lawnotes.export_note(os.path.join(TMP, "Negligence.md"), self.NOTE, "pdf")
        data = open(path, "rb").read()
        self.assertTrue(data.startswith(b"%PDF"))
        self.assertGreater(len(data), 2000)

    def test_pasted_table_exports_as_a_word_table(self):
        import zipfile
        table = lawnotes.table_from_text("Case\tHeld\nDonoghue v Stevenson\tDuty owed\n")
        path = lawnotes.export_note(os.path.join(TMP, "Table.md"), ["# Cases", ""] + table.split("\n"), "docx")
        doc = zipfile.ZipFile(path).read("word/document.xml").decode()
        self.assertIn("<w:tbl>", doc)
        self.assertIn("Duty owed", doc)

    def test_highlight_exports_as_word_highlight(self):
        import zipfile
        path = lawnotes.export_note(os.path.join(TMP, "Mark.md"), ["The ==ratio decidendi== binds."], "docx")
        doc = zipfile.ZipFile(path).read("word/document.xml").decode()
        self.assertRegex(doc, r'<w:highlight w:val="yellow" ?/>')
        self.assertIn("ratio decidendi", doc)
        self.assertNotIn("==", doc)

    def test_word_with_tables(self):
        import zipfile
        path = lawnotes.export_note(os.path.join(TMP, "Essay.md"), TextTests.ESSAY, "docx", tables=True)
        doc = zipfile.ZipFile(path).read("word/document.xml").decode()
        order = [doc.index(t) for t in ("Duty of Care in Negligence", "Table of Cases", "UK cases",
                                        "Re Adams and the Kensington Vestry", "Table of Legislation",
                                        "Human Rights Act 1998", '<w:br w:type="page"', "Lord Atkin in")]
        self.assertEqual(order, sorted(order))                 # title, tables, page break, then the note
        self.assertNotIn("Fake v Case", doc)
        plain = lawnotes.export_note(os.path.join(TMP, "Essay.md"), TextTests.ESSAY, "docx")
        self.assertNotIn("Table of Cases", zipfile.ZipFile(plain).read("word/document.xml").decode())

    def test_pdf_with_tables(self):
        path = lawnotes.export_note(os.path.join(TMP, "Essay.md"), TextTests.ESSAY, "pdf", tables=True)
        self.assertTrue(open(path, "rb").read().startswith(b"%PDF"))

    def test_export_menu_offers_tables(self):
        note = os.path.join(lawnotes.NOTES_DIR, "Essay.md")
        os.makedirs(lawnotes.NOTES_DIR, exist_ok=True)
        open(note, "w").write("\n".join(TextTests.ESSAY) + "\n")
        s = Session(note, env={"LAWNOTES_EXPORT_DIR": self.out})
        quit_ok = False
        try:
            screen = s.keys(b"\x1b[15~", 0.6)                                       # F5
            self.assertIn("with tables of cases and legislation", screen)
            s.keys(b"Word (.docx) with\r", 0.3)
            out = os.path.join(self.out, "Essay.docx")
            for _ in range(100):
                if os.path.exists(out):
                    break
                s.out += s.read(0.1)
            quit_ok = s.quit()
            self.assertTrue(quit_ok)
        finally:
            if not quit_ok:
                try:
                    os.kill(s.pid, 9)
                    os.waitpid(s.pid, 0)
                except OSError:
                    pass
            try:
                os.close(s.fd)
            except OSError:
                pass
        import zipfile
        self.assertIn("Table of Legislation", zipfile.ZipFile(out).read("word/document.xml").decode())
        self.assertEqual(open(note).read(), "\n".join(TextTests.ESSAY) + "\n")  # the note isn't changed

    def test_links_export_as_plain_text(self):
        import zipfile
        path = lawnotes.export_note(os.path.join(TMP, "Links.md"),
                                    ["See [[Tort/Negligence#Duty|the duty of care]] and [[Contract/Offer]]."], "docx")
        doc = zipfile.ZipFile(path).read("word/document.xml").decode()
        self.assertIn("the duty of care", doc)
        self.assertIn("Offer", doc)
        self.assertNotIn("[[", doc)
        self.assertNotIn("Contract/", doc)

    def test_markdown_preparation(self):
        md = lawnotes.export_markdown(self.NOTE).split("\n")
        self.assertIn("Duty: *Donoghue v Stevenson* [1932] AC 562 applies.[^1]", md)
        self.assertIn("- the burden of proof, on balance", md)          # outside a list: not code
        self.assertNotIn("    - ", md)                                     # empty bullet dropped
        self.assertEqual(lawnotes.export_markdown(["*Re Polemis* applies"]).strip(), "*Re Polemis* applies")


class OscolaTests(unittest.TestCase):
    def test_round_year_before_a_volume(self):
        for line, year in (("Carlill v Carbolic Smoke Ball Co (1893) 1 QB 256.", "[1893]"),
                           ("Example v Other (2020) 1 WLR 100", "[2020]")):  # years organise these series
            self.assertEqual([(i[3], i[4]) for i in lawnotes.oscola_issues([line])],
                             [("Use square brackets", year)])
        self.assertEqual(lawnotes.oscola_issues(["Rylands v Fletcher (1868) LR 3 HL 330."]), [])

    def test_likely_slips_and_fixes(self):
        lines = ["Donoghue v. Stevenson (1932) AC 562; R vs Smith [2020] UKSC 1",
                 "Caparo vs. Dickman [1990] A.C. 605, p. 12",
                 "s. 2; ss. 3; para. 4",
                 "[^1]: See Donoghue v Stevenson [1932] QB 1"]
        issues = lawnotes.oscola_issues(lines)
        self.assertEqual([item[3] for item in issues],
                         ["Use v, not v.", "Use square brackets", "Use v, not vs",
                          "Use v, not vs.", "Remove full stops", "Drop p. for page",
                          "Remove provision stop", "Remove provision stop", "Remove provision stop",
                          "Add final full stop"])
        for i, start, end, _, fix in reversed(issues):
            lines[i] = lines[i][:start] + fix + lines[i][end:]
        self.assertEqual(lines, ["Donoghue v Stevenson [1932] AC 562; R v Smith [2020] UKSC 1",
                                 "Caparo v Dickman [1990] AC 605, 12",
                                 "s 2; ss 3; para 4",
                                 "[^1]: See Donoghue v Stevenson [1932] QB 1."])
        self.assertEqual(lawnotes.oscola_issues(lines), [])

    def test_correct_citations_and_ignored_text(self):
        lines = ["Donoghue v Stevenson [1932] AC 562",
                 "Example v Other (1868) LR 3 HL 330",
                 "R v Smith [2020] UKSC 1; s 2; para 3",
                 "[^1]: The judgment ends here.",
                 "[^2]: ‘ibid.’",
                 "`Donoghue v. Stevenson (1932) AC 562`",
                 "See https://example.test/x // Donoghue vs Stevenson and s. 2",
                 "The A.C. was on; p. 12 of the essay"]
        self.assertEqual(lawnotes.oscola_issues(lines), [])

    def test_year_series_with_no_volume_number(self):
        for series in ("AC", "QB", "KB", "Ch", "Fam", "WLR", "All ER", "UKSC", "UKHL",
                       "UKPC", "EWCA", "EWCA Civ", "EWCA Crim", "EWHC"):
            with self.subTest(series=series):
                self.assertEqual([issue[3] for issue in lawnotes.oscola_issues([f"(2001) {series} 12"])],
                                 ["Use square brackets"])

    def test_dotted_report_series(self):
        for series in ("A.C.", "Q.B.", "W.L.R."):
            with self.subTest(series=series):
                self.assertEqual([issue[3] for issue in lawnotes.oscola_issues([f"[2001] {series} 12"])],
                                 ["Remove full stops"])
class ExamTests(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(dir=TMP), "Essay.md")

    def test_body_words_skip_comments_footnotes_and_markers(self):
        w = lawnotes.body_words
        self.assertEqual(w(["# Duty of care"]), 3)
        self.assertEqual(w(["The **neighbour** principle in *Donoghue v Stevenson*."]), 7)
        self.assertEqual(w(["- the burden of proof"]), 4)
        self.assertEqual(w(["> Lord Atkin's test"]), 3)
        self.assertEqual(w(["See the case.[^1] // from the lecture"]), 3)
        self.assertEqual(w(["[^1]: This footnote is not counted."]), 0)
        self.assertEqual(w(["[[Tort/Duty|duty of care]]"]), 3)
        self.assertEqual(w(["==highlighted words== here"]), 3)
        self.assertEqual(w(["s 2(1) of the Act"]), 5)
        self.assertEqual(w(["[1932] AC 562"]), 3)
        self.assertEqual(w(["| Case | Held |"]), 2)
        self.assertEqual(w(["| --- | --- |"]), 0)
        self.assertEqual(w(["```"]), 0)
        self.assertEqual(w(["https://ucl.ac.uk/notes stays"]), 2)  # the // in a URL stays
        self.assertEqual(w(["// just a note"]), 0)
        self.assertEqual(w(["- **Held:** the duty"]), 3)
        self.assertEqual(w(["- [ ] task"]), 1)
        self.assertEqual(w(["D_1 remains"]), 2)
        self.assertEqual(w(["## Title ##"]), 1)
        self.assertEqual(w(["`ratio decidendi`"]), 2)
        raw = ["Duty // note", "[^1]: hidden words here"]
        self.assertEqual(w(raw), 1)
        self.assertGreater(sum(len(line.split()) for line in raw), 1)

    def test_body_word_count_follows_edits(self):
        b = lawnotes.Buffer(self.path)
        b.insert("# Duty")
        self.assertEqual(b.body_word_count(), 1)
        self.assertEqual(b.word_count(), 2)  # the heading mark counts in the ordinary total
        b.newline()
        b.insert("hello // hidden")
        self.assertEqual(b.body_word_count(), 2)
        b.newline()
        b.insert("[^1]: not in the essay")
        self.assertEqual(b.body_word_count(), 2)
        self.assertGreater(b.word_count(), b.body_word_count())
        b.insert(" more")  # still on the footnote line
        self.assertEqual(b.body_word_count(), 2)
        b.cy, b.cx = 0, len(b.lines[0])
        b.insert(" more")
        self.assertEqual(b.body_word_count(), 3)

    def test_exam_status_clock_limit_and_warnings(self):
        text, count, over = lawnotes.exam_status(90 * 60, 1214, 2000)
        self.assertEqual(text, "1:30:00  1,214/2,000 words")
        self.assertEqual(count, "1,214/2,000 words")
        self.assertFalse(over)
        self.assertEqual(lawnotes.exam_status(45 * 60, 12, None)[0], "45:00  12 words")
        self.assertEqual(lawnotes.exam_status(59, 1, None)[0], "00:59  1 word")
        self.assertEqual(lawnotes.exam_clock(3600), "1:00:00")
        self.assertEqual(lawnotes.exam_clock(3599), "59:59")
        text, count, over = lawnotes.exam_status(0, 1987, 2000)
        self.assertEqual(text, "Time's up · 1,987 words · +0:00")
        self.assertFalse(over)
        text, count, over = lawnotes.exam_status(-192, 2100, 2000)
        self.assertEqual(text, "Time's up · 2,100 words · +3:12")
        self.assertEqual(count, "2,100 words")
        self.assertTrue(over)
        self.assertFalse(lawnotes.exam_status(10, 2000, 2000)[2])  # on the limit is not past it
        self.assertTrue(lawnotes.exam_status(10, 2001, 2000)[2])
        self.assertEqual(lawnotes.exam_over(3661), "+1:01:01")
        self.assertEqual(lawnotes.exam_warning(90, 600.9, False, False)[0], "10 minutes left")
        self.assertIsNone(lawnotes.exam_warning(90, 601, False, False)[0])
        self.assertIsNone(lawnotes.exam_warning(10, 600, False, False)[0])  # started at 10:00
        msg, told10, told5 = lawnotes.exam_warning(90, 200, False, False)
        self.assertEqual((msg, told10, told5), ("5 minutes left", True, True))
        self.assertEqual(lawnotes.exam_warning(8, 300, False, False)[0], "5 minutes left")
        self.assertIsNone(lawnotes.exam_warning(4, 240, False, False)[0])
        self.assertIsNone(lawnotes.exam_warning(90, 0, False, False)[0])
        # a 40-column pane keeps the clock and the count, and cuts the name before them
        essential = "1:30:00  1,214/2,000 words"
        line = lawnotes.exam_bar_text("Contract/Negligence Essay.md", "10 minutes left", essential, 39)
        self.assertEqual(len(line), 39)
        self.assertTrue(line.endswith(essential), line)
        self.assertIn("10 min", line)
        self.assertNotIn("Negligence", line)
        plain = lawnotes.exam_bar_text("Exam.md", "", essential, 39)
        self.assertIn("Exam.md", plain)
        self.assertTrue(plain.endswith(essential))
        ended, _, _ = lawnotes.exam_status(-192, 1987, None)
        self.assertTrue(lawnotes.exam_bar_text("Exam.md", "", ended, 39).endswith(ended))

    def test_help_puts_exam_with_revising(self):
        rev = next(i for i, (k, d) in enumerate(lawnotes.HELP) if k == "#" and d == "Revising")
        nxt = next(i for i, (k, d) in enumerate(lawnotes.HELP) if i > rev and k == "#")
        text = dict(lawnotes.HELP[rev:nxt])["Option+X"]
        self.assertIn("F8", text)
        self.assertIn("keep writing", text)
        with open(os.path.join(ROOT, "README.md"), encoding="utf-8") as f:
            readme = f.read()
        for detail in ("`//` comments", "`[^1]: …`", "Markdown markers", "warning colour", "keep writing"):
            self.assertIn(detail, readme)


class Session:
    """The editor running in a pseudo-terminal, driven by keystrokes."""

    def __init__(self, *args, env=None, size=(30, 100)):
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            os.environ.update({"TERM": "xterm-256color", **(env or {})})
            os.execv(sys.executable, [sys.executable, os.path.join(ROOT, "lawnotes.py"), *args])
        import fcntl
        import termios
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", size[0], size[1], 0, 0))
        self.out = self.settle(2, quiet=0.3, cap=15)

    def read(self, seconds=0.4):
        out, end = b"", time.time() + seconds
        while time.time() < end:
            if select.select([self.fd], [], [], max(0, min(0.02, end - time.time())))[0]:
                try:
                    out += os.read(self.fd, 65536)
                except OSError:
                    break
        return out

    def settle(self, seconds, quiet=0.08, cap=3):
        """Read until the editor's output goes quiet: at least one chunk, then `quiet` s of silence,
        up to `cap` s in all. If nothing arrives within `seconds` it stops there, so a test that
        asserts "nothing happened" still waits as long as it always did. A slow runner just gets
        more time (up to `cap`) once the editor has started answering."""
        out, start = b"", time.monotonic()
        last = None
        while True:
            now = time.monotonic()
            if last is None:
                if now - start >= seconds:
                    break
            elif now - last >= quiet or now - start >= max(cap, seconds):
                break
            if select.select([self.fd], [], [], 0.01)[0]:
                try:
                    chunk = os.read(self.fd, 65536)
                except OSError:
                    break
                if chunk:
                    out += chunk
                    last = time.monotonic()
        return out

    LONE_ESC_QUIET = 4 * lawnotes.ESCAPE_WAIT / 1000

    def keys(self, data, seconds=0.4):
        lone_esc = data.endswith(b"\x1b")  # the editor must time this Esc out before more keys come
        # Write only as fast as the editor reads: a full terminal input buffer must never block the
        # test forever (an editor that stops reading fails the test, showing what it was doing).
        deadline = time.time() + 30
        while data:
            if not select.select([], [self.fd], [], 0.1)[1]:
                self.out += self.read(0.05)  # keep draining its output so it can't block either
                if time.time() > deadline:
                    raise AssertionError("the editor stopped reading input for 30 s; last screen:\n"
                                         + self.out[-1500:].decode(errors="replace"))
                continue
            os.set_blocking(self.fd, False)
            try:
                data = data[os.write(self.fd, data[:256]):]
            except BlockingIOError:
                continue
            except OSError:
                break
            finally:
                os.set_blocking(self.fd, True)
        if seconds < 0.05:
            out = self.read(seconds)  # fire and forget (the fuzz test)
        else:
            written = time.monotonic()
            out = self.settle(seconds)
            if lone_esc:
                # The editor resolves a lone Esc only after ESCAPE_WAIT (250 ms) of silence. If the
                # next keys arrive sooner (a slow runner), ESC + ESC x is read as one Option+x and
                # the Esc is lost. So keep the line quiet for several ESCAPE_WAIT before returning,
                # whatever `seconds` was, still collecting what the editor draws meanwhile.
                out += self.read(max(0, written + self.LONE_ESC_QUIET - time.monotonic()))
        self.out += out
        return re.sub(rb"\x1b\[[0-9;?<>]*[A-Za-z~]|\x1b\(B|\x1b[=>]", b" ", out).decode(errors="replace")

    def repaint(self, seconds=0.8):
        """Make the editor draw the whole screen again (one row taller) and return that drawing.
        Keys typed one at a time are drawn as small changes, never as a whole row, so a test that
        reads a row after typing must ask for this first."""
        import fcntl
        import termios
        rows, cols = struct.unpack("HHHH", fcntl.ioctl(self.fd, termios.TIOCGWINSZ, b"\0" * 8))[:2]
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows + 1, cols, 0, 0))
        return self.keys(b"", seconds)

    def keys_until(self, data, expected, seconds=3):
        """Send keys, then keep reading until the expected screen text appears or time runs out."""
        out = self.keys(data, 0.1)
        deadline = time.monotonic() + seconds
        while expected not in out and time.monotonic() < deadline:
            out += self.keys(b"", 0.1)
        return out

    def quit(self, seconds=8):
        """^Q, then wait for the editor to exit; kill it and return False if it doesn't. The exit
        snapshots the shared test notes folder, which grows as the suite runs: hence the time."""
        self.keys(b"\x11", 0)
        for _ in range(int(seconds * 10)):
            if os.waitpid(self.pid, os.WNOHANG)[0] == self.pid:
                return True
            self.out += self.read(0.1)
        os.kill(self.pid, 9)
        while os.waitpid(self.pid, os.WNOHANG)[0] != self.pid:
            self.out += self.read(0.1)  # a killed editor can't finish exiting until its output is read
        return False


class SessionTests(unittest.TestCase):
    def test_todos_keys_in_narrow_pane(self):
        folder = os.path.join(tempfile.mkdtemp(dir=TMP), "notes", "Todos")
        os.makedirs(folder, exist_ok=True)
        env = {"LAWNOTES_DIR": os.path.dirname(folder)}
        a, b = os.path.join(folder, "A.md"), os.path.join(folder, "B.md")
        open(a, "w").write("- [ ] Read Carlill\n- [x] Done\n")
        open(b, "w").write("- [ ] Write answer\n")
        os.utime(a, (100, 100))
        os.utime(b, (200, 200))
        s = Session(a, env=env, size=(40, 40))
        screen = s.keys(b"\x1bj", 0.6)
        self.assertIn("To-dos · 2 in 2 notes", screen)
        self.assertIn("Write answer · Todos/B", screen)
        screen = s.keys(b"x", 0.6)
        self.assertIn("1 in 1", screen)  # curses redraws only the changed part of the title
        self.assertIn("Read Carlill · Todos/A", screen)
        s.keys(b"\x1b\x1a", 0.6)  # leave list, then undo the tick in B
        self.assertTrue(s.quit())
        self.assertEqual(open(b).read(), "- [ ] Write answer\n")

        s = Session(a, env=env, size=(40, 40))
        screen = s.keys(b"\x1b[21~", 0.6)  # F10
        self.assertIn("To-dos · 2 in 2 notes", screen)
        s.keys(b"\r\x05!\x13", 0.6)  # Enter jumps to B's to-do
        self.assertTrue(s.quit())
        self.assertEqual(open(b).read(), "- [ ] Write answer!\n")
    def test_oscola_keys_fix_undo_and_jump_in_narrow_pane(self):
        note = os.path.join(lawnotes.NOTES_DIR, "OSCOLA.md")
        os.makedirs(lawnotes.NOTES_DIR, exist_ok=True)
        original = "Donoghue v. Stevenson [1932] AC 562\nCaparo v. Dickman [1990] AC 605\n"
        open(note, "w").write(original)
        s = Session(note, size=(40, 40))
        screen = s.keys(b"\x1bk", 0.6)
        self.assertIn("OSCOLA", screen)
        self.assertIn("Use v, not v.", screen)
        screen = s.keys(b"f", 0.6)
        self.assertIn("Caparo v. Dickman", screen)  # the list was rebuilt after the first fix
        screen = s.keys(b"f", 0.6)
        self.assertIn("No OSCOLA slips found in this note", screen)
        s.keys(b"\x1a\x1a", 0.4)  # each fix has its own undo step
        screen = s.keys(b"\x1b[20~", 0.6)
        self.assertIn("Use v, not v.", screen)
        s.keys(b"\rX\x13", 0.5)
        self.assertTrue(s.quit())
        self.assertEqual(open(note).read(), "Donoghue Xv. Stevenson [1932] AC 562\n"
                           "Caparo v. Dickman [1990] AC 605\n")

    def test_double_and_triple_click(self):
        note = os.path.join(lawnotes.NOTES_DIR, "Click.md")
        os.makedirs(lawnotes.NOTES_DIR, exist_ok=True)
        open(note, "w").write("Duty owed by D\nDonoghue v Stevenson [1932] AC 562 applies\nthird line\n")
        click = lambda col, row: f"\x1b[<0;{col};{row}M\x1b[<0;{col};{row}m".encode()
        s = Session(note)
        s.keys(click(2, 1) + click(2, 1) + b"Breach", 0.5)            # double-click a word
        s.keys(click(6, 2) + click(6, 2) + b"Caparo", 0.5)            # double-click inside a case name
        s.keys(click(3, 3) + click(3, 3) + click(3, 3) + b"X\x13", 0.6)  # triple-click a line
        self.assertTrue(s.quit())
        self.assertEqual(open(note).read().splitlines(), ["Breach owed by D", "Caparo [1932] AC 562 applies", "X"])

    def test_clicks_where_terminfo_claims_mouse_prefix(self):
        # Ghostty's terminfo has kmous=\E[<, so curses returns KEY_MOUSE for ESC [ < and leaves the
        # rest of each report; it used to be typed into the note ("64;45;41M64;45;41M...").
        terminfo = tempfile.mkdtemp(dir=TMP)
        src = os.path.join(terminfo, "kmous.src")
        open(src, "w").write("lawnotes-kmous|xterm-256color plus Ghostty mouse key,\n\tkmous=\\E[<, use=xterm-256color,\n")
        subprocess.run(["tic", "-o", terminfo, src], check=True, capture_output=True)
        note = os.path.join(lawnotes.NOTES_DIR, "Ghostty.md")
        os.makedirs(lawnotes.NOTES_DIR, exist_ok=True)
        open(note, "w").write("Duty owed by D\nthird line\n")
        click = lambda col, row: f"\x1b[<0;{col};{row}M\x1b[<0;{col};{row}m".encode()
        s = Session(note, env={"TERM": "lawnotes-kmous", "TERMINFO": terminfo})
        s.keys(click(2, 1) + click(2, 1) + b"Breach", 0.5)        # double-click a word
        s.keys(b"\x1b[<65;5;2M" * 3 + click(3, 2) + b"X\x13", 0.6)  # wheel, then click and type
        self.assertTrue(s.quit())
        self.assertEqual(open(note).read().splitlines(), ["Breach owed by D", "tXhird line"])

    def test_undo_brings_back_selection(self):
        note = os.path.join(lawnotes.NOTES_DIR, "Undo.md")
        os.makedirs(lawnotes.NOTES_DIR, exist_ok=True)
        open(note, "w").write("alpha beta gamma\n")
        select5 = b"\x01" + b"\x1b[1;2C" * 5                    # select "alpha"
        s = Session(note)
        s.keys(select5 + b"\x1b[C" + b"\x1a" + b"X", 0.6)        # move away, ^Z: selected again, X replaces it
        s.keys(b"\x01" + b"\x1b[1;2C" * 6 + b"Y\x1a" + b"Z\x13", 0.6)  # "X beta": typed over, ^Z selects it again
        self.assertTrue(s.quit())
        self.assertEqual(open(note).read().splitlines(), ["Z gamma"])

    def test_stray_byte_loses_only_itself(self):
        # get_wch() used to swallow the next ~50 keystrokes after a byte that isn't UTF-8
        note = os.path.join(lawnotes.NOTES_DIR, "Stray.md")
        os.makedirs(lawnotes.NOTES_DIR, exist_ok=True)
        open(note, "w").write("")
        s = Session(note)
        s.keys(b"\xc5The duty of care was owed by D to V.\xff Caf\xc3\xa9\x13", 0.8)
        self.assertTrue(s.quit())
        self.assertEqual(open(note).read(), "The duty of care was owed by D to V. Café\n")

    def test_esc_then_quick_control_key(self):
        # a control key right behind an Esc is its own key, not part of the Esc
        note = os.path.join(lawnotes.NOTES_DIR, "EscQuit.md")
        os.makedirs(lawnotes.NOTES_DIR, exist_ok=True)
        open(note, "w").write("text\n")
        s = Session(note)
        s.keys(b"\x1b\x11", 1.5)
        for _ in range(20):
            if os.waitpid(s.pid, os.WNOHANG)[0] == s.pid:
                break
            s.out += s.read(0.1)
        else:
            self.fail("Esc then ^Q in one write didn't quit")

    def test_right_click_menu(self):
        note = os.path.join(lawnotes.NOTES_DIR, "Menu.md")
        os.makedirs(lawnotes.NOTES_DIR, exist_ok=True)
        open(note, "w").write("alpha beta\n")
        s = Session(note)
        screen = s.keys(b"\x1b[<2;8;1M\x1b[<2;8;1m", 0.5)          # right-click "beta"
        self.assertIn("Select word", screen)
        s.keys(b"\x1b[<0;11;4M\x1b[<0;11;4m", 0.5)                 # click "Select word" (the 2nd item)
        s.keys(b"X", 0.3)                                            # typing replaces the selected word
        s.keys(b"\x01" + b"\x1b[1;2C" * 5, 0.4)                     # select "alpha"
        s.keys(b"\x1b[<2;4;1M\x1b[<2;4;1m", 0.5)                  # right-click inside the selection
        s.keys(b"\x1b[B" * 5 + b"\r\x13", 0.6)                      # Cut Copy Paste Highlight Italic Bold
        s.keys(b"\x1b[<2;4;1M\x1b[<2;4;1m", 0.5)
        screen = s.keys(b"\x1b[B" * 5 + b"\r", 0.8)                 # Paste Select Highlight Undo Redo Split
        self.assertIn("Notes in", screen)                             # the new pane shows the note list
        s.keys(b"\x1b", 0.8)                                         # Esc: the same note in the new pane
        self.assertNotIn("only pane", s.keys(b"\x1bw", 0.6))         # Option+W closes one of two panes
        self.assertIn("only pane", s.keys(b"\x1bw", 0.6))
        self.assertTrue(s.quit())
        self.assertEqual(open(note).read().splitlines(), ["**alpha** X"])

    def test_split_then_click_a_note(self):
        os.makedirs(lawnotes.NOTES_DIR, exist_ok=True)
        left, right = (os.path.join(lawnotes.NOTES_DIR, n) for n in ("SplitLeft.md", "SplitRight.md"))
        open(left, "w").write("left note\n")
        open(right, "w").write("right note\n")
        future = time.time() + 3600
        os.utime(right, (future, future))                          # newest: first in the list
        s = Session(left)
        screen = s.keys(b"\x1bd", 0.8)                             # Option+D: split, list in the new pane
        self.assertIn("Notes in", screen)
        self.assertIn("SplitRight.md", screen)
        s.keys(b"\x1b[<0;70;8M", 0.3)                              # press on the first note (below the guide)...
        s.keys(b"\x1b[<0;70;8m", 0.6)                              # ...and let go: it opens
        s.keys(b"\x05!\x13", 0.5)                                   # type at the end of its line
        self.assertTrue(s.quit())
        self.assertEqual(open(right).read(), "right note!\n")
        self.assertEqual(open(left).read(), "left note\n")

    def test_new_theme_and_switching(self):
        note = os.path.join(lawnotes.NOTES_DIR, "Themed.md")
        os.makedirs(lawnotes.NOTES_DIR, exist_ok=True)
        open(note, "w").write("text\n")
        settings = os.path.join(lawnotes.NOTES_DIR, ".settings.json")
        s = Session(note)
        s.keys(b"\x1b[17~", 0.5)                                 # F6: themes
        s.keys(b"new\r", 0.5)
        s.keys(b"Mine\r", 0.8)                                   # a copy of NERV, opened to change
        screen = s.keys(b"\x13", 0.6)                            # saving it applies it
        self.assertIn("updated", screen)
        s.keys(b"\x1b[17~" + b"Paper\r", 0.8)
        self.assertTrue(s.quit())
        mine = os.path.join(lawnotes.NOTES_DIR, ".themes", "Mine.txt")
        self.assertEqual(open(mine).read(), lawnotes.theme_text("Mine", lawnotes.THEMES["NERV"]))
        self.assertEqual(json.load(open(settings)), {"theme": "Paper"})

    def test_star_wraps_selection(self):
        note = os.path.join(lawnotes.NOTES_DIR, "Wrap.md")
        os.makedirs(lawnotes.NOTES_DIR, exist_ok=True)
        open(note, "w").write("the ratio decidendi of the case\nD and V\n")
        click = lambda col, row: f"\x1b[<0;{col};{row}M\x1b[<0;{col};{row}m".encode()
        s = Session(note)
        s.keys(click(6, 1) + click(6, 1) + b"**", 0.5)                 # double-click "ratio", * twice
        s.keys(b"\x1bOB\x01" + b"\x1b[1;2C" * 7 + b"_\x13", 0.6)    # Shift+Right over "D and V", _
        self.assertTrue(s.quit())
        self.assertEqual(open(note).read().splitlines(), ["the **ratio** decidendi of the case", "_D and V_"])

    def test_wheel_moves_view_not_cursor_and_copy(self):
        note = os.path.join(lawnotes.NOTES_DIR, "Scroll2.md")
        os.makedirs(lawnotes.NOTES_DIR, exist_ok=True)
        open(note, "w").write("".join(f"line {i}\n" for i in range(80)))
        fake = tempfile.mkdtemp(dir=TMP)
        clip = os.path.join(fake, "clipboard")
        with open(os.path.join(fake, "pbcopy"), "w") as f:
            f.write(f"#!/bin/sh\ncat > '{clip}'\n")
        os.chmod(os.path.join(fake, "pbcopy"), 0o755)
        s = Session(note, env={"PATH": fake + os.pathsep + os.environ["PATH"]})
        screen = s.keys(b"\x1b[<65;10;10M" * 6, 0.6)                 # wheel down 18 rows
        self.assertIn("44", screen)  # the view moved: rows beyond the first screen were drawn
        out = s.keys(b"\x03", 0.3)                                        # copy with nothing selected
        self.assertEqual(open(clip).read(), "line 0\n")                 # the cursor's line, not the view's
        self.assertIn("Copied 2 words", out)                              # the status bar says so
        flashed = s.out[-4000:]
        self.assertIn(b"48;5;120", flashed)                               # and the line flashed green
        s.keys(b"Q\x13", 0.5)                                             # typing goes where the cursor was
        self.assertTrue(s.quit())
        self.assertEqual(open(note).read().splitlines()[0], "Qline 0")    # the flash didn't select it

    def test_panes_split_switch_and_close(self):
        folder = os.path.join(lawnotes.NOTES_DIR, "Panes")
        os.makedirs(folder, exist_ok=True)
        a = os.path.join(folder, "A.md")
        open(a, "w").write("# A\n")
        s = Session(a)
        s.keys(b"\x1bd", 0.8)                          # Option+D: split, the note list opens
        s.keys(b"Panes/B\r", 0.8)                      # a new note in the right pane
        s.keys(b"right", 0.4)
        s.keys(b"\x1bo", 0.4)                          # Option+O: back to the left pane
        s.keys(b"left", 0.4)
        s.keys(b"\x1b[<0;9;1M\x1b[<0;9;1m", 0.4)       # click in the left pane, column 8
        s.keys(b"Z", 0.4)
        s.keys(b"\x1bw", 0.5)                          # Option+W closes the left pane
        s.keys(b"\x1bw", 0.5)                          # only one left: nothing happens
        self.assertTrue(s.quit())
        self.assertEqual(open(a).read(), "left# AZ\n")
        self.assertEqual(open(os.path.join(folder, "B.md")).read(), "# B\n\nright\n")

    def test_closing_the_terminal_saves_and_logs_no_crash(self):
        import signal
        note = os.path.join(lawnotes.NOTES_DIR, "Closed.md")
        os.makedirs(lawnotes.NOTES_DIR, exist_ok=True)
        open(note, "w").write("# Closed\n")
        s = Session(note)
        s.keys(b"\x05 typed", 0.4)
        os.close(s.fd)                    # the window or pane goes away...
        os.kill(s.pid, signal.SIGHUP)     # ...and SIGHUP can arrive twice: the second
        os.kill(s.pid, signal.SIGHUP)     # must not interrupt the save
        for _ in range(50):
            if os.waitpid(s.pid, os.WNOHANG)[0] == s.pid:
                break
            time.sleep(0.1)
        self.assertEqual(open(note).read(), "# Closed typed\n")
        mine = [l for l in open(lawnotes.LOG_FILE).read().splitlines() if f"[{s.pid}]" in l]
        self.assertIn("exited: window or pane closed (SIGHUP)", "\n".join(mine))
        self.assertFalse(any("CRASH" in l for l in mine), mine)

    def test_paste_a_word_table(self):
        note = os.path.join(lawnotes.NOTES_DIR, "Pasted.md")
        os.makedirs(lawnotes.NOTES_DIR, exist_ok=True)
        open(note, "w").write("# Cases\n")
        s = Session(note)
        s.keys(b"\x05\x1b[200~Case\tHeld\rDonoghue v Stevenson\tDuty owed\r\x1b[201~\x13", 0.8)  # \u2318V
        self.assertTrue(s.quit())
        self.assertEqual(open(note).read(), "# Cases\n\n"
                         "| Case                 | Held      |\n"
                         "|----------------------|-----------|\n"
                         "| Donoghue v Stevenson | Duty owed |\n\n")

    def test_typing_expands_abbreviations(self):
        note = os.path.join(lawnotes.NOTES_DIR, "Abbr.md")
        os.makedirs(lawnotes.NOTES_DIR, exist_ok=True)
        open(note, "w").write("x\n")
        s = Session(note)
        s.keys(b"\x05 The CL and EL; the LCh.", 0.5)
        s.keys(b"\x1b[200~ CL pasted \x1b[201~", 0.4)               # pasting doesn't expand
        s.keys(b" CLR\x13", 0.5)
        self.assertTrue(s.quit())
        self.assertEqual(open(note).read(), "x The Common Law and Equity Law; the Lord Chancellor. CL pasted  CLR\n")

    def test_option_a_opens_abbreviations_beside_the_note(self):
        note = os.path.join(lawnotes.NOTES_DIR, "Trusts", "Abbrev.md")
        os.makedirs(os.path.dirname(note), exist_ok=True)
        open(note, "w").write("In EQ, B holds on a constructive trust\n")
        mine = os.path.join(lawnotes.NOTES_DIR, ".abbreviations.txt")
        self.assertFalse(os.path.exists(mine))
        try:
            s = Session(note)
            # select "constructive trust" (Shift+End from its start), then Option+A
            s.keys(b"\x01" + b"\x1b[1;3C" * 6 + b"\x1b[1;2F", 0.3)
            screen = s.keys(b"\x1ba", 1.0)
            self.assertIn("In EQ, B holds", screen)                         # the note stays in view
            self.assertIn("LCh = Lord Chancellor", screen)                  # beside the list
            self.assertIn("# EQ = Equity", screen)                          # suggested from the note
            self.assertIn(" = constructive trust", screen)                  # a line for it, waiting for its short form
            self.assertIn("Type the short", screen)
            screen = s.keys(b"CT\x13", 0.6)
            self.assertIn("Abbreviations updated", screen)
            s.keys(b"\x1bw", 0.6)                                          # Option+W: back to the note alone
            s.keys(b"\x1b[1;2F\x05 so CT and EL.\x13", 0.6)                 # the new one expands straight away
            self.assertTrue(s.quit())
            self.assertEqual(open(note).read(), "In EQ, B holds on a constructive trust so constructive trust and Equity Law.\n")
            lines = open(mine).read().splitlines()
            self.assertEqual(lines[2:7], ["CL = Common Law", "EL = Equity Law", "LCh = Lord Chancellor", "CT = constructive trust", ""])
            self.assertEqual(lines[-1], "# EQ = Equity")
        finally:
            if os.path.exists(mine):
                os.remove(mine)

    def test_option_a_in_a_narrow_pane_stacks_the_list(self):
        note = os.path.join(lawnotes.NOTES_DIR, "Narrow.md")
        os.makedirs(lawnotes.NOTES_DIR, exist_ok=True)
        open(note, "w").write("narrow note\n")
        mine = os.path.join(lawnotes.NOTES_DIR, ".abbreviations.txt")
        try:
            s = Session(note, size=(40, 40))
            screen = s.keys(b"\x1ba", 1.0)
            self.assertIn("narrow note", screen)                            # above
            self.assertIn("CL = Common Law", screen)                        # below
            s.keys(b"\x1bw", 0.4)
            self.assertTrue(s.quit())
        finally:
            if os.path.exists(mine):
                os.remove(mine)

    def test_lists_scroll_without_half_drawn_frames(self):
        folder = os.path.join(lawnotes.NOTES_DIR, "Many")
        os.makedirs(folder, exist_ok=True)
        for i in range(80):
            open(os.path.join(folder, f"Note {i:02}.md"), "w").write(f"# Note {i}\n")
        s = Session(os.path.join(folder, "Note 00.md"))
        s.keys(b"\x0f", 0.6)                                             # ^O, then the wheel over the list
        before = len(s.out)
        s.keys(b"\x1b[<65;20;20M" * 12, 0.6)
        drawn = s.out[before:]
        outside = re.sub(rb"\x1b\[\?2026h.*?\x1b\[\?2026l", b"", drawn, flags=re.S)
        self.assertGreater(len(drawn), 500)
        self.assertEqual(outside, b"")                                   # every frame is one synchronised update
        s.keys(b"\x1b", 0.4)
        self.assertTrue(s.quit())

    def test_option_up_down_jump_to_ends(self):
        note = os.path.join(lawnotes.NOTES_DIR, "Ends.md")
        os.makedirs(lawnotes.NOTES_DIR, exist_ok=True)
        open(note, "w").write("".join(f"line {i}\n" for i in range(50)))
        s = Session(note)
        s.keys(b"\x1b[1;3BZ", 0.4)        # Option+Down (herdr / xterm form): end of the note
        s.keys(b"\x1b\x1bOAA", 0.4)       # Option+Up as Esc + Up (Terminal with Option as Meta)
        s.keys(b"\x13", 0.4)
        self.assertTrue(s.quit())
        lines = open(note).read().splitlines()
        self.assertEqual((lines[0], lines[-1]), ("Aline 0", "line 49Z"))

    def test_highlight_selection_and_word(self):
        note = os.path.join(lawnotes.NOTES_DIR, "Marks.md")
        os.makedirs(lawnotes.NOTES_DIR, exist_ok=True)
        open(note, "w").write("the ratio decidendi binds\nOther line here\n")
        click = lambda col, row: f"\x1b[<0;{col};{row}M\x1b[<0;{col};{row}m".encode()
        s = Session(note)
        s.keys(click(7, 1) + click(7, 1) + b"=", 0.5)     # double-click "ratio", =  -> ==ratio==
        s.keys(b"=", 0.4)                                  # = again on the same selection: removes it
        s.keys(b"=", 0.4)                                  # and again: back on
        s.keys(b"\x1bOB\x01\x1bh", 0.4)                   # line 2, no selection: Option+H highlights the word
        s.keys(b"\x13", 0.4)
        self.assertTrue(s.quit())
        self.assertEqual(open(note).read(), "the ==ratio== decidendi binds\n==Other== line here\n")

    def test_tab_indents_selected_lines(self):
        note = os.path.join(lawnotes.NOTES_DIR, "Indent.md")
        os.makedirs(lawnotes.NOTES_DIR, exist_ok=True)
        open(note, "w").write("- alpha\n- beta\n\n- gamma\n- delta\n")
        s = Session(note)
        s.keys(b"\x1b[1;2B" * 4, 0.4)      # Shift+Down x4: lines 1-4 selected (ends at column 0 of line 5)
        s.keys(b"\t\t", 0.4)              # Tab twice: indent the selected lines (blank line left alone)
        s.keys(b"\x1b[Z", 0.4)             # Shift+Tab: back one step
        s.keys(b"\x13", 0.4)
        self.assertTrue(s.quit())
        self.assertEqual(open(note).read(), "  - alpha\n  - beta\n\n  - gamma\n- delta\n")

    def test_case_tab_completion_picker_escape_undo_and_fallback(self):
        root = os.path.join(tempfile.mkdtemp(dir=TMP), "notes")
        os.makedirs(root)
        source, draft = os.path.join(root, "Cases.md"), os.path.join(root, "Draft.md")
        with open(source, "w") as f:
            f.write("Caparo Industries plc v Dickman [1990] AC 605\n"
                    "Caparo Industries plc v Dickman [1990] 2 AC 605\n"
                    "Caparo Industries plc v Dickman [1990] 2 AC 605\n"
                    "Caparo Manufacturing Ltd v Clark\n"
                    "Donoghue v Stevenson [1932] AC 562\n")
        with open(draft, "w") as f:
            f.write("Dono\nCapa\n// Capa\n- x\n")
        def saved_lines():
            with open(draft) as f:
                return f.read().splitlines()

        s = Session(draft, env={"LAWNOTES_DIR": root}, size=(40, 40))
        s.keys(b"\x05\t", 0.6)
        s.keys(b"\x13", 0.4)
        self.assertEqual(saved_lines()[0], "Donoghue v Stevenson [1932] AC 562")
        s.keys(b"\x1a\x13", 0.4)
        self.assertEqual(saved_lines()[0], "Dono")
        screen = s.keys(b"\x1bOB\x05\t", 0.6)
        self.assertIn("Complete case", screen)
        self.assertIn("Caparo Industries", screen)
        s.keys(b"\x1b\x13", 0.4)
        self.assertEqual(saved_lines()[1], "Capa")
        s.keys(b"\t\r\x13", 0.6)
        self.assertEqual(saved_lines()[1],
                         "Caparo Industries plc v Dickman [1990] 2 AC 605")
        s.keys(b"\x1bOB\x05\t\x1bOB\x05\t\x13", 0.6)
        self.assertTrue(s.quit())
        self.assertEqual(saved_lines()[2:], ["// Capa    ", "  - x"])

    def test_case_index_ignores_stale_hits_without_creating_a_note(self):
        root = os.path.join(tempfile.mkdtemp(dir=TMP), "notes")
        os.makedirs(root)
        short = os.path.join(root, "Short.md")
        renamed = os.path.join(root, "Renamed.md")
        draft = os.path.join(root, "Draft.md")
        with open(short, "w") as f:
            f.write("header\nDonoghue v Stevenson\nDonoghue v Stevenson\n")
        with open(renamed, "w") as f:
            f.write("Caparo v Dickman\n")
        with open(draft, "w") as f:
            f.write("# Draft\n")
        s = Session(draft, env={"LAWNOTES_DIR": root}, size=(40, 40))
        self.assertIn("Donoghue", s.keys(b"\x02Donoghue", 0.5))
        with open(short, "w") as f:
            f.write("gone\n")
        self.assertIn("no longer", s.keys(b"\r", 0.5))
        self.assertIn("Caparo", s.keys(b"\x02Caparo", 0.5))
        moved = os.path.join(root, "Moved.md")
        os.rename(renamed, moved)
        self.assertIn("no longer", s.keys(b"\r", 0.5))
        self.assertTrue(s.quit())
        self.assertFalse(os.path.exists(renamed))
        with open(draft) as f:
            self.assertEqual(f.read(), "# Draft\n")

    def test_case_tab_keeps_midline_bullet_and_common_word(self):
        root = os.path.join(tempfile.mkdtemp(dir=TMP), "notes")
        os.makedirs(root)
        source, draft = os.path.join(root, "Cases.md"), os.path.join(root, "Draft.md")
        with open(source, "w") as f:
            f.write("Donoghue v Stevenson [1932] AC 562\nTheakston v MGN Ltd\n")
        with open(draft, "w") as f:
            f.write("- Donoghue v Stevenson\nthe\n")
        s = Session(draft, env={"LAWNOTES_DIR": root}, size=(40, 40))
        s.keys(b"\x01" + b"\x1bOC" * 11 + b"\t\x13", 0.6)
        s.keys(b"\x1bOB\x05\t\x13", 0.6)
        self.assertTrue(s.quit())
        with open(draft) as f:
            self.assertEqual(f.read(), "  - Donoghue v Stevenson\nthe    \n")

    def test_links_between_notes(self):
        folder = os.path.join(lawnotes.NOTES_DIR, "Linked")
        os.makedirs(folder, exist_ok=True)
        source, target = os.path.join(folder, "Source.md"), os.path.join(folder, "Target.md")
        open(target, "w").write("# Target\n\nintro\n\n## Duty of care\n\nneighbour\n")
        open(source, "w").write("see \n[[Linked/Target#duty of care|the duty]]\n[[Linked/Missing]]\n")
        s = Session(source)
        screen = s.keys(b"\x05[[", 0.6)                      # [[ opens the note list
        self.assertIn("Link to a note", screen)
        screen = s.keys(b"Linked/Targ\r", 0.6)               # pick a note: its name and ]] are written
        self.assertIn("[[Linked/Target]]", screen)
        s.keys(b" [[", 0.6)
        s.keys(b"\x1b", 0.6)                                 # Esc leaves the [[ as typed
        s.keys(b"\x1bOB\x01\x1bl", 0.8)                      # Option+L on a link with a heading
        s.keys(b"X\x13", 0.5)                                # ...lands on that heading in Target
        screen = s.keys(b"\x1bl", 0.8)                        # off a link: the notes linking here
        self.assertIn("Notes linking here", screen)
        self.assertIn("Source.md:2", screen)
        s.keys(b"\r", 0.6)                                   # the first: Source, line 1, at the link
        s.keys(b"Y\x13", 0.5)
        s.keys(b"\x1bOB\x1bOB\x01\x1bl", 0.8)                # a link to a note that doesn't exist yet
        s.keys(b"\r", 0.8)                                   # Enter creates it, as ^N would
        self.assertTrue(s.quit())
        self.assertEqual(open(source).read().splitlines(),
                         ["see Y[[Linked/Target]] [[", "[[Linked/Target#duty of care|the duty]]", "[[Linked/Missing]]"])
        self.assertEqual(open(target).read().splitlines()[4], "X## Duty of care")
        self.assertTrue(os.path.isfile(os.path.join(folder, "Missing.md")))

    def test_note_list_explains_folders(self):
        os.makedirs(lawnotes.NOTES_DIR, exist_ok=True)
        open(os.path.join(lawnotes.NOTES_DIR, "Existing.md"), "w").write("# Existing\n")
        s = Session()                               # opens on the note list
        self.assertIn(b"Folder/Name", s.out)          # shown even when notes exist
        s.keys(b"Contract/Offer\r", 0.8)            # and it works: the folder is created
        self.assertTrue(s.quit())
        self.assertTrue(os.path.isfile(os.path.join(lawnotes.NOTES_DIR, "Contract", "Offer.md")))

    def test_note_reopens_where_you_left_off(self):
        note = os.path.join(lawnotes.NOTES_DIR, "Reopen.md")
        os.makedirs(lawnotes.NOTES_DIR, exist_ok=True)
        open(note, "w").write("".join(f"line {i}\n" for i in range(60)))
        s = Session(note)
        s.keys(b"\x1bOB" * 25 + b"\x05", 0.6)   # line 26, end of line
        self.assertTrue(s.quit())
        s = Session(note)
        s.keys(b"!\x13", 0.5)
        self.assertTrue(s.quit())
        self.assertEqual(open(note).read().splitlines()[25], "line 25!")

    def test_option_backspace_deletes_a_word(self):
        note = os.path.join(lawnotes.NOTES_DIR, "Words.md")
        os.makedirs(lawnotes.NOTES_DIR, exist_ok=True)
        open(note, "w").write("Donoghue v Stevenson neighbour\n")
        s = Session(note)
        s.keys(b"\x05\x1b\x7f", 0.4)        # end of line, Option+Backspace
        s.keys(b"\x01\x1b[3;3~\x13", 0.5)  # start of line, Option+Fn+Backspace
        self.assertTrue(s.quit())
        self.assertEqual(open(note).read(), " v Stevenson \n")

    def test_drag_border_resizes_panes(self):
        folder = os.path.join(lawnotes.NOTES_DIR, "Drag")
        os.makedirs(folder, exist_ok=True)
        a = os.path.join(folder, "A.md")
        open(a, "w").write("# A\n")
        s = Session(a)
        s.keys(b"\x1bd", 0.8)
        s.keys(b"\x1b", 0.5)                               # both panes show A; right is active
        s.keys(b"\x1b[<0;50;5M\x1b[<32;71;5M\x1b[<0;71;5m", 0.5)  # drag the border from col 49 to 70
        s.keys(b"\x1b[<0;61;1M\x1b[<0;61;1m", 0.4)        # col 60 is now inside the left pane
        s.keys(b"L", 0.3)
        self.assertTrue(s.quit())
        self.assertEqual(open(a).read(), "# AL\n")         # typed in the left pane, at the end of line 1
        self.assertEqual(lawnotes.Layout.MIN_W, 16)

    def test_same_note_in_two_panes_stays_in_sync(self):
        folder = os.path.join(lawnotes.NOTES_DIR, "Sync")
        os.makedirs(folder, exist_ok=True)
        c = os.path.join(folder, "C.md")
        with open(c, "w", encoding="utf-8") as f:
            f.write("# C\n")
        s = Session(c)
        try:
            s.keys(b"\x1bd", 0.8)
            s.keys(b"\x1b", 0.5)                           # Esc: keep the same note in the new pane
            self.assertIn("X#", s.keys_until(b"X", "X#"))
            s.keys(b"\x1bo", 0.3)
            self.assertIn("CY", s.keys_until(b"\x05Y", "CY"))  # left pane: end of line, type
            self.assertTrue(s.quit())
            with open(c, encoding="utf-8") as f:
                self.assertEqual(f.read(), "X# CY\n")    # both edits, one text
            self.assertEqual(os.listdir(folder), ["C.md"])  # no conflict copies
        finally:
            try:
                if os.waitpid(s.pid, os.WNOHANG)[0] == 0:
                    s.quit(seconds=2)
            except ChildProcessError:
                pass
            try:
                os.close(s.fd)
            except OSError:
                pass

    def test_split_scroll_events_neither_close_nor_type(self):
        """A scroll event whose ESC arrives 120 ms before the rest (seen through herdr)."""
        wheel = b"\x1b[<65;50;10M"
        s = Session()  # the note list
        try:
            for _ in range(3):
                os.write(s.fd, wheel[:1]); time.sleep(0.12); os.write(s.fd, wheel[1:]); s.read(0.2)
            self.assertEqual(os.waitpid(s.pid, os.WNOHANG)[0], 0, "the note list closed")
            self.assertTrue(s.quit())
        finally:
            try:
                if os.waitpid(s.pid, os.WNOHANG)[0] == 0:
                    s.quit(seconds=2)
            except ChildProcessError:
                pass
            try:
                os.close(s.fd)
            except OSError:
                pass
        note = os.path.join(lawnotes.NOTES_DIR, "Scroll.md")
        os.makedirs(lawnotes.NOTES_DIR, exist_ok=True)
        with open(note, "w", encoding="utf-8") as f:
            f.write("".join(f"line {i}\n" for i in range(60)))
        s = Session(note)
        try:
            for _ in range(3):
                os.write(s.fd, wheel[:1]); time.sleep(0.12); os.write(s.fd, wheel[1:]); s.read(0.2)
            s.keys(b"\x13", 0.5)
            self.assertTrue(s.quit())
            with open(note, encoding="utf-8") as f:
                self.assertNotIn("<65", f.read())
        finally:
            try:
                if os.waitpid(s.pid, os.WNOHANG)[0] == 0:
                    s.quit(seconds=2)
            except ChildProcessError:
                pass
            try:
                os.close(s.fd)
            except OSError:
                pass

    def test_exit_reason_logged_locally_and_in_icloud(self):
        icloud = os.path.join(os.environ["HOME"], "Library", "Mobile Documents", "com~apple~CloudDocs")
        os.makedirs(icloud, exist_ok=True)
        s = Session("Logged")
        self.assertTrue(s.quit())
        local = open(lawnotes.LOG_FILE).read()
        self.assertIn("exited: quit with ^Q", local)
        logs = os.listdir(os.path.join(icloud, "Law Notes Logs"))
        self.assertEqual(len(logs), 1)
        self.assertIn("exited: quit with ^Q", open(os.path.join(icloud, "Law Notes Logs", logs[0])).read())

    def test_type_save_quit(self):
        s = Session("Contract/Offer")
        path = os.path.join(lawnotes.NOTES_DIR, "Contract", "Offer.md")
        s.keys(b"\x1bOB\x1bOB- Offer: Carlill v Carbolic Smoke Ball Co", 0.5)
        s.keys(b"\x1b[27;2;13~unilateral\r\r", 0.5)
        running = json.load(open(lawnotes.RUNNING_FILE))
        self.assertEqual(running["pid"], s.pid)
        self.assertTrue(s.quit())
        self.assertEqual(open(path).read(), "# Offer\n\n- Offer: Carlill v Carbolic Smoke Ball Co\n  unilateral\n\n")
        self.assertFalse(os.path.exists(lawnotes.RUNNING_FILE))
        self.assertNotIn(b"Traceback", s.out)

    def test_open_request_and_outside_change(self):
        folder = os.path.join(lawnotes.NOTES_DIR, "Req")
        a, b = os.path.join(folder, "A.md"), os.path.join(folder, "B.md")
        os.makedirs(folder, exist_ok=True)
        open(a, "w").write("# A\n")
        open(b, "w").write("# B\n")
        s = Session(a)
        with open(lawnotes.REQUEST_FILE, "w") as f:
            json.dump({"note": "Req/B", "time": time.time()}, f)
        s.keys(b"", 1.5)  # the launcher's request opens B
        time.sleep(0.05)
        open(b, "w").write("# B\n\nfrom another Mac\n")
        screen = s.keys(b"", 1.5)
        self.assertIn("reloaded", screen)
        s.keys(b"\x1bOB\x1bOB\x05!\x13", 0.6)
        self.assertTrue(s.quit())
        self.assertEqual(open(b).read(), "# B\n\nfrom another Mac!\n")
        self.assertEqual(sorted(os.listdir(folder)), ["A.md", "B.md"])  # no conflict copy

    def test_revision_session(self):
        folder = os.path.join(lawnotes.NOTES_DIR, "Revise")
        os.makedirs(folder, exist_ok=True)
        note = os.path.join(folder, "Negligence.md")
        open(note, "w").write(BRIEF_NOTE)
        progress = os.path.join(lawnotes.NOTES_DIR, ".revision.json")
        s = Session(note)
        screen = s.keys(b"\x1bc", 0.8)                                 # Option+C: what to revise
        self.assertIn("This note: Revise/Negligence.md", screen)
        self.assertIn("This folder: Revise/", screen)
        self.assertIn("0 due, 3 new, 3 cards", screen)
        screen = s.keys(b"\r", 0.6)                                     # this note: the first card
        self.assertIn("Donoghue v Stevenson", screen)
        self.assertIn("[1932] AC 562", screen)
        self.assertNotIn("snail", screen)
        screen = s.keys(b" ", 0.5)                                       # Space shows the back
        self.assertIn("snail in a bottle", screen)
        self.assertNotIn("Obiter", screen)
        self.assertIn("Good", screen)
        screen = s.keys(b"3", 0.5)                                       # good: the next card
        self.assertIn("Caparo Industries plc v Dickman", screen)
        s.keys(b"\r", 0.4)
        screen = s.keys(b"1", 0.5)                                       # again: comes back at the end
        self.assertIn("Robinson", screen)
        screen = s.keys(b"\x1b", 0.8)                                   # Esc ends, with a summary
        self.assertIn("Revised 2 cards: 1 good, 0 hard, 1 again · 2 left", screen)
        screen = s.keys(b"\x1b[18~", 0.8)                               # F7 opens it too
        self.assertIn("1 due, 1 new, 3 cards", screen)                  # Caparo is due again today
        s.keys(b"\x1b", 0.5)
        self.assertTrue(s.quit())
        cards = json.load(open(progress))["cards"]
        self.assertEqual(cards["Revise/Negligence.md::donoghue v stevenson"]["box"], 1)
        self.assertEqual(cards["Revise/Negligence.md::caparo industries plc v dickman"]["box"], 0)
        self.assertEqual(open(note).read(), BRIEF_NOTE)                  # the note itself is untouched

    def test_deep_revision_progress_warns_at_each_width(self):
        messages = ((100, "Revised 1 card: 0 good, 0 hard, 1 again · 1 left · PROGRESS NOT SAVED"),
                    (40, "PROGRESS NOT SAVED; file left alone"),
                    (30, "PROGRESS NOT SAVED"))
        for width, expected in messages:
            with self.subTest(width=width):
                notes_dir = os.path.join(tempfile.mkdtemp(dir=TMP), "notes")
                os.makedirs(notes_dir)
                note = os.path.join(notes_dir, "DeepProgress.md")
                with open(note, "w") as f:
                    f.write("## R v Brown [1994] 1 AC 212\n- **Held:** Consent is no defence.\n")
                progress = os.path.join(notes_dir, ".revision.json")
                data = '{"cards":' + '{"x":' * 2000 + '0' + '}' * 2001
                with open(progress, "w") as f:
                    f.write(data)
                s = Session(note, env={"LAWNOTES_DIR": notes_dir}, size=(40, width))
                try:
                    self.assertIn("This note", s.keys(b"\x1bc", 0.8))
                    self.assertIn("R v Brown", s.keys(b"\r", 0.5))
                    self.assertIn("Good", s.keys(b" ", 0.5))
                    s.keys(b"1", 0.5)
                    self.assertIn(expected, s.keys(b"\x1b", 0.7))
                    self.assertTrue(s.quit())
                finally:
                    try:
                        os.kill(s.pid, 9)
                    except OSError:
                        pass
                    try:
                        os.waitpid(s.pid, 0)
                    except OSError:
                        pass
                with open(progress) as f:
                    self.assertEqual(f.read(), data)

    def test_revision_rating_keeps_other_json_files(self):
        notes_dir = os.path.join(tempfile.mkdtemp(dir=TMP), "notes")
        os.makedirs(notes_dir)
        note = os.path.join(notes_dir, "Copies.md")
        with open(note, "w") as f:
            f.write("## R v Brown [1994] 1 AC 212\n- **Held:** Consent is no defence.\n")
        kept = {}
        for name in (".revision-backup.json", ".revisions.json"):
            path = os.path.join(notes_dir, name)
            data = json.dumps({"version": 1, "cards": {name: {"box": 4, "at": 20.0}}})
            with open(path, "w") as f:
                f.write(data)
            kept[path] = data
        copy = os.path.join(notes_dir, ".revision 2.json")
        with open(copy, "w") as f:
            json.dump({"version": 1, "cards": {"copy": {"box": 2, "at": 30.0}}}, f)
        s = Session(note, env={"LAWNOTES_DIR": notes_dir}, size=(40, 40))
        try:
            self.assertIn("This note", s.keys(b"\x1bc", 0.8))
            self.assertIn("R v Brown", s.keys(b"\r", 0.5))
            self.assertIn("Good", s.keys(b" ", 0.5))
            s.keys(b"3", 0.7)
            self.assertTrue(s.quit())
        finally:
            try:
                os.kill(s.pid, 9)
            except OSError:
                pass
            try:
                os.waitpid(s.pid, 0)
            except OSError:
                pass
        with open(os.path.join(notes_dir, ".revision.json")) as f:
            cards = json.load(f)["cards"]
        self.assertIn("copy", cards)
        self.assertIn("Copies.md::r v brown", cards)
        self.assertFalse(os.path.exists(copy))
        for path, data in kept.items():
            with open(path) as f:
                self.assertEqual(f.read(), data)

    def test_revision_card_wraps_in_a_narrow_paper_pane(self):
        folder = os.path.join(lawnotes.NOTES_DIR, "Narrow")
        os.makedirs(folder, exist_ok=True)
        note = os.path.join(folder, "Brown.md")
        open(note, "w").write("## R v Brown [1994] 1 AC 212\n- **Held:** consent is no defence to actual "
                              "bodily harm inflicted for sexual gratification\n")
        settings = os.path.join(lawnotes.NOTES_DIR, ".settings.json")
        before = open(settings).read() if os.path.exists(settings) else None
        open(settings, "w").write('{"theme": "Paper"}')
        try:
            s = Session(note, size=(20, 34))
            s.keys(b"\x1bc", 0.8)
            screen = s.keys(b"\r ", 0.8)
            for word in ("consent", "defence", "bodily", "gratification"):  # wrapped, nothing cut off
                self.assertIn(word, screen)
            self.assertIn("Good", screen)                                # the ratings fit at 34 columns
            self.assertIn(b"48;5;230", s.out)                            # Paper's cream background
            s.keys(b"2\x1b", 0.6)
            self.assertTrue(s.quit())
        finally:
            if before is None:
                os.remove(settings)
            else:
                open(settings, "w").write(before)


    def test_replace_in_all_notes(self):
        folder = os.path.join(lawnotes.NOTES_DIR, "Replace")
        os.makedirs(folder, exist_ok=True)
        a, b = os.path.join(folder, "A.md"), os.path.join(folder, "B.md")
        open(a, "w").write("Donohoe v Stevenson\n")
        open(b, "w").write("Donohoe [1932] AC 562\n")
        s = Session(a)
        s.keys(b"\x1br", 0.5)                                    # Option+R
        s.keys(b"Donohoe\r", 0.4)
        screen = s.keys(b"Donoghue\r", 0.8)
        self.assertIn("All notes — 2 matches in 2 notes", screen)
        screen = s.keys_until(b"\x1b[B\r", "2 in 2 notes ·", 10)  # All notes
        self.assertIn("2 in 2 notes ·", screen)                  # "Replaced 2 in 2 notes"
        self.assertEqual(open(b).read(), "Donoghue [1932] AC 562\n")
        s.keys(b"\x1a\x13", 0.5)                                  # ^Z undoes it in the open note
        self.assertTrue(s.quit())
        self.assertEqual(open(a).read(), "Donohoe v Stevenson\n")
        self.assertEqual(open(b).read(), "Donoghue [1932] AC 562\n")

    def test_replace_one_at_a_time(self):
        note = os.path.join(lawnotes.NOTES_DIR, "Review.md")
        os.makedirs(lawnotes.NOTES_DIR, exist_ok=True)
        open(note, "w").write("Smyth v Jones; Smyth again; Smyth\n")
        s = Session(note)
        s.keys(b"\x1bOS", 0.5)                                    # F4
        s.keys(b"Smyth\rSmith\r", 0.8)
        screen = s.keys(b"\x1b[B\x1b[B\r", 0.8)                  # One at a time
        self.assertIn("(1 of 3)", screen)
        s.keys(b"n", 0.4)
        s.keys(b"y", 0.4)
        screen = s.keys(b"\x1b", 0.8)                             # Esc stops
        self.assertIn("Replaced 1 of 3", screen)
        s.keys(b"\x13", 0.5)
        self.assertTrue(s.quit())
        self.assertEqual(open(note).read(), "Smyth v Jones; Smith again; Smyth\n")

    def test_history_snapshots_notes_only(self):
        d = os.path.join(lawnotes.NOTES_DIR, "Hist")
        os.makedirs(d, exist_ok=True)
        open(os.path.join(d, "Note.md"), "w").write("# Note\n")
        open(os.path.join(d, "lecture.pdf"), "wb").write(b"%PDF" + b"0" * 1000)
        s = Session(os.path.join(d, "Note.md"))
        self.assertTrue(s.quit())
        files = subprocess.run(["git", f"--git-dir={lawnotes.HISTORY_DIR}", "ls-tree", "-r", "--name-only", "HEAD"],
                               capture_output=True, text=True).stdout.split()
        self.assertIn("Hist/Note.md", files)
        self.assertNotIn("Hist/lecture.pdf", files)

    def test_exam_mode(self):
        note = os.path.join(lawnotes.NOTES_DIR, "Exam.md")
        os.makedirs(lawnotes.NOTES_DIR, exist_ok=True)
        text = "# Duty\n\nThe neighbour principle. // ignore me\n[^1]: not counted at all\nStill body\n"
        with open(note, "w") as f:
            f.write(text)
        lines = text.splitlines()
        start = lawnotes.body_words(lines)
        lines[-1] += " here"
        grown = lawnotes.body_words(lines)
        lines[-1] += " yes"
        more = lawnotes.body_words(lines)
        s = Session(note, size=(40, 40))
        self.assertIn("Exam", s.keys(b"\x1b[<2;4;1M\x1b[<2;4;1m", 0.6))  # right-click
        s.keys(b"\x1b", 0.4)
        self.assertIn("Minutes", s.keys(b"\x1bx", 0.5))                    # Option+X
        self.assertNotIn("Word limit", s.keys(b"\x1b", 0.4))               # Esc cancels
        s.keys(b"\x1bx", 0.4)
        self.assertIn("number", s.keys(b"nope\r", 0.4))
        s.keys(b"\x1b", 0.4)
        s.keys(b"\x1bx", 0.4)
        s.keys(b"90\r", 0.4)
        self.assertNotIn("1:30:00", s.keys(b"\x1b", 0.4))                  # Esc at the word limit
        self.assertIn("Minutes", s.keys(b"\x1b[19~", 0.5))                 # F8
        s.keys(b"90\r", 0.4)
        screen = s.keys(b"2,000\r", 0.6)
        self.assertRegex(screen, r"1:(30:00|29:5\d)")                  # the clock may already have ticked
        self.assertIn(f"{start}/2,000 words", screen)                      # readable at 40 columns
        self.assertRegex(s.keys(b"\x1b[1;3B here", 0.5), rf"\b{grown}\b")  # only the count is redrawn
        self.assertIn("Stop the exam", s.keys(b"\x1bx", 0.5))
        self.assertNotIn("Exam stopped", s.keys(b"n", 0.4))                 # n keeps it going
        self.assertIn("Stop the exam", s.keys(b"\x1bx", 0.5))
        screen = s.keys(b"y", 0.5)
        self.assertIn("Exam stopped", screen)
        self.assertNotIn("/2,000", screen)
        s.keys(b"\x1bx", 0.4)
        s.keys(b"90\r", 0.4)
        screen = s.keys(b"\r", 0.5)                                        # blank word limit
        self.assertRegex(screen, rf"1:\d\d:\d\d  {grown} words")
        self.assertNotIn(f"{grown}/", screen)
        self.assertIn("Stop the exam", s.keys(b"\x1bx", 0.4))
        s.keys(b"y", 0.4)
        self.assertNotIn(b"48;5;160", s.out)                               # warning colour, not yet
        s.keys(b"\x1bx", 0.4)
        s.keys(b"90\r", 0.4)
        self.assertIn(f"{grown}/2 words", s.keys(b"2\r", 0.5))             # already past the limit
        self.assertIn(b"48;5;160", s.out)
        self.assertRegex(s.keys(b"\x1b[1;3B yes", 0.5), rf"\b{more}\b")   # still editable
        self.assertIn("Notes in", s.keys(b"\x1bD", 0.8))                   # the new pane has no exam
        s.keys(b"\x1b", 0.6)                                               # keep this note
        s.keys(b"\x1bo", 0.5)                                              # back on the exam pane
        s.keys(b"\x1bw", 0.6)                                              # closing it ends the exam:
        self.assertIn("Minutes", s.keys(b"\x1bx", 0.5))                    # a new one, not "Stop the exam"
        s.keys(b"\x1b", 0.4)
        self.assertTrue(s.quit())
        saved = open(note).read()
        self.assertIn("Still body here yes", saved)
        self.assertIn("// ignore me", saved)
        self.assertIn("[^1]: not counted at all", saved)


FAKE_HERDR = r"""#!/bin/bash
# Stands in for herdr: answers like the real one and logs every call.
echo "$*" >> "$HERDR_LOG"
case "$1 $2" in
  "pane get") echo '{"result":{"pane":{"pane_id":"w1:p1","tab_id":"w1:t1","workspace_id":"w1"}}}' ;;
  "tab create") echo '{"result":{"root_pane":{"pane_id":"w1:p2"},"tab":{"tab_id":"w1:t2"}}}' ;;
  "pane split") echo '{"result":{"pane":{"pane_id":"w1:p3"}}}' ;;
  *) ;;  # pane run, tab focus: success, no output
esac
"""


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(dir=TMP)
        self.running_file = os.path.join(self.home, ".cache", "lawnotes", "running.json")
        self.request_file = os.path.join(self.home, ".cache", "lawnotes", "open-request.json")
        self.bin = tempfile.mkdtemp(dir=TMP)
        with open(os.path.join(self.bin, "herdr"), "w") as f:
            f.write(FAKE_HERDR)
        os.chmod(os.path.join(self.bin, "herdr"), 0o755)
        self.log = os.path.join(self.bin, "calls.log")
        with open(os.path.join(self.bin, "open"), "w") as f:  # stands in for open(1): never starts an app
            f.write('#!/bin/bash\necho "open $*" >> "$HERDR_LOG"\n')
        os.chmod(os.path.join(self.bin, "open"), 0o755)
        base_env = {k: v for k, v in os.environ.items() if not k.startswith("LAWNOTES_")}
        self.env = {**base_env, "HOME": self.home, "PATH": self.bin + os.pathsep + os.environ["PATH"],
                    "HERDR_PANE_ID": "w1:p1", "HERDR_LOG": self.log}

    def launch(self, *args):
        return subprocess.run([sys.executable, os.path.join(ROOT, "lawnotes"), *args], env=self.env,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)

    def test_tab_opens_once_and_editor_not_started_here(self):
        r = self.launch("Tort/Duty")
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = open(self.log).read()
        self.assertIn("tab create --workspace w1 --label Notes", calls)
        self.assertIn("pane run w1:p2", calls)
        self.assertIn("Tort/Duty", calls)
        self.assertNotIn("Traceback", r.stderr)  # the editor would crash here without a terminal

    def test_split(self):
        r = self.launch("--split")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("pane run w1:p3", open(self.log).read())

    def test_open_copy_is_brought_forward(self):
        os.makedirs(os.path.dirname(self.running_file), exist_ok=True)
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "lawnotes.py"])
        try:
            with open(self.running_file, "w") as f:
                json.dump({"pid": sleeper.pid, "pane": "w1:p9"}, f)
            r = self.launch("Contract/Offer")
            self.assertIn("already open", r.stdout)
            calls = open(self.log).read()
            self.assertIn("tab focus w1:t1", calls)
            self.assertNotIn("tab create", calls)
            self.assertEqual(json.load(open(self.request_file))["note"], "Contract/Offer")
        finally:
            sleeper.kill()
            sleeper.wait()
            for f in (self.running_file, self.request_file):
                if os.path.exists(f):
                    os.remove(f)


    def launch_with_record(self, record, script="lawnotes.py", note="Contract/Offer"):
        """Launch while a stand-in editor process (whose command line ends in `script`) is recorded as open."""
        os.makedirs(os.path.dirname(self.running_file), exist_ok=True)
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", script])
        try:
            with open(self.running_file, "w") as f:
                json.dump({"pid": sleeper.pid, **record}, f)
            return self.launch(note)
        finally:
            sleeper.kill()
            sleeper.wait()
            for f in (self.running_file, self.request_file):
                if os.path.exists(f):
                    os.remove(f)

    def test_open_in_the_mac_app_brings_the_mac_app_forward(self):
        # The Mac app's window sets TERM_PROGRAM=LawNotesWindow, which the editor records as "terminal"
        inside = "/Applications/Law Notes.app/Contents/Resources/editor/lawnotes.py"  # pid check works from inside the bundle
        r = self.launch_with_record({"pane": "", "terminal": "LawNotesWindow"}, script=inside)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "Law Notes is already open in the Mac app — switched to it.")
        calls = open(self.log).read().splitlines()
        self.assertEqual([c for c in calls if c.startswith("open")], ["open -b li.muratka.lawnotes.mac"])
        self.assertNotIn("Terminal", " ".join(calls))
        self.assertNotIn("tab focus", " ".join(calls))
        self.assertNotIn("tab create", " ".join(calls))

    def test_mac_app_record_wins_even_inside_herdr_and_from_the_app_flag(self):
        for flag in ("Contract/Offer", "--app"):
            open(self.log, "w").close()
            os.makedirs(os.path.dirname(self.running_file), exist_ok=True)
            sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "lawnotes.py"])
            try:
                with open(self.running_file, "w") as f:
                    json.dump({"pid": sleeper.pid, "pane": "w1:p9", "terminal": "LawNotesWindow"}, f)
                r = self.launch(flag)
            finally:
                sleeper.kill()
                sleeper.wait()
                for f in (self.running_file, self.request_file):
                    if os.path.exists(f):
                        os.remove(f)
            self.assertIn("in the Mac app", r.stdout)
            self.assertEqual(open(self.log).read().splitlines(), ["open -b li.muratka.lawnotes.mac"])

    def test_open_in_terminal_is_unchanged(self):
        r = self.launch_with_record({"pane": "", "terminal": "Apple_Terminal"})
        self.assertEqual(r.stdout.strip(), "Law Notes is already open — switched to its Terminal window.")
        self.assertEqual([c for c in open(self.log).read().splitlines() if c.startswith("open")], ["open -a Terminal"])
        r = self.launch_with_record({"pane": "", "terminal": ""})  # an older record without the field
        self.assertIn("its Terminal window", r.stdout)

    def test_no_record_opens_as_before(self):
        self.assertFalse(os.path.exists(self.running_file))
        r = self.launch("Tort/Duty")
        calls = open(self.log).read()
        self.assertIn("tab create --workspace w1 --label Notes", calls)
        self.assertNotIn("open -b", calls)
        self.assertNotIn("already open", r.stdout)

    def test_names(self):
        for cmd in ((os.path.join(ROOT, "lawnotes"), "--help"), (os.path.join(ROOT, "lawnotes"), "--version"),
                    (os.path.join(ROOT, "lawnotes.py"), "--version")):
            r = subprocess.run([sys.executable, "-B", *cmd], env=self.env, capture_output=True, text=True, timeout=20)
            self.assertIn("Law Notes CLI", r.stdout, cmd)
        r = subprocess.run([sys.executable, "-B", os.path.join(ROOT, "lawnotes"), "--version"], env=self.env,
                           capture_output=True, text=True, timeout=20)
        self.assertTrue(r.stdout.startswith("Law Notes CLI %s (beta)" % lawnotes.VERSION), r.stdout)

    def test_abbreviations_file_has_one_source_for_its_header(self):
        notes = tempfile.mkdtemp(dir=TMP)
        self.env["LAWNOTES_DIR"] = notes
        r = self.launch("--abbreviations")
        self.assertNotIn("Traceback", r.stderr)
        with open(os.path.join(notes, ".abbreviations.txt"), encoding="utf-8") as f:
            made = f.read()
        self.assertEqual(made, lawnotes.abbreviations_text("", []))
        self.assertTrue(made.startswith(lawnotes.ABBREV_HEADER))
        self.assertIn("(nothing) turns one off", made)
        with open(os.path.join(ROOT, "lawnotes"), encoding="utf-8") as f:
            self.assertNotIn("Exact case; whole words only", f.read())

    def where_each_program_says(self, home, **env):
        """The notes folder as the `lawnotes` command, the editor and the updater each see it."""
        env = {k: v for k, v in {**os.environ, "HOME": home}.items() if k != "LAWNOTES_DIR"} | env
        probe = "import sys; sys.path.insert(0, %r); import %s; print(%s)"
        answers = [subprocess.run([sys.executable, "-B", os.path.join(ROOT, "lawnotes"), "--where"], env=env,
                                  capture_output=True, text=True, timeout=20, cwd=home).stdout.strip()]
        for module, expr in (("lawnotes", "lawnotes.NOTES_DIR"), ("update", "update.NOTES")):
            r = subprocess.run([sys.executable, "-B", "-c", probe % (ROOT, module, expr)], env=env,
                               capture_output=True, text=True, timeout=20, cwd=home)
            self.assertEqual(r.returncode, 0, r.stderr)
            answers.append(r.stdout.strip())
        return answers

    def test_command_editor_and_updater_agree_on_the_notes_folder(self):
        def new_home():
            return tempfile.mkdtemp(dir=TMP)
        record = lambda home, text: (os.makedirs(os.path.join(home, ".config", "lawnotes")), open(
            os.path.join(home, ".config", "lawnotes", "notes_dir"), "w").write(text))
        # nothing set up: the new default
        home = new_home()
        self.assertEqual(self.where_each_program_says(home), [os.path.join(home, "Law Notes")] * 3)
        # an existing ~/UCL/notes (even a link that does not lead anywhere yet) keeps being used
        os.makedirs(os.path.join(home, "UCL"))
        os.symlink(os.path.join(home, "not-synced-yet"), os.path.join(home, "UCL", "notes"))
        self.assertEqual(self.where_each_program_says(home), [os.path.join(home, "UCL", "notes")] * 3)
        # a recorded choice beats ~/UCL/notes
        record(home, os.path.join(home, "Chosen") + "\n")
        self.assertEqual(self.where_each_program_says(home), [os.path.join(home, "Chosen")] * 3)
        # and LAWNOTES_DIR beats the record
        once = os.path.join(home, "Once")
        self.assertEqual(self.where_each_program_says(home, LAWNOTES_DIR=once), [once] * 3)
        # a record may say ~/…
        home = new_home()
        record(home, "~/Documents/Law\n")
        self.assertEqual(self.where_each_program_says(home), [os.path.join(home, "Documents", "Law")] * 3)
        # a record nobody can use is ignored by all three alike
        home = new_home()
        record(home, "not/absolute\n")
        self.assertEqual(self.where_each_program_says(home), [os.path.join(home, "Law Notes")] * 3)

    def test_only_notesdir_decides_the_folder(self):
        """The folder is worked out in notesdir.py alone: the other programs must not grow copies
        of the rules that could drift from it."""
        for name in ("lawnotes.py", "lawnotes"):
            with open(os.path.join(ROOT, name), encoding="utf-8") as f:
                text = f.read()
            self.assertIsNone(re.search(r"environ(\.get\(|\[)\s*[\"']LAWNOTES_DIR", text), name)
            self.assertNotIn('"~/UCL/notes"', text, name)
            self.assertNotIn('"~/Law Notes"', text, name)
        with open(os.path.join(ROOT, "lawnotes.py"), encoding="utf-8") as f:
            self.assertIn("notesdir.resolve()", f.read())
        with open(os.path.join(ROOT, "update.py"), encoding="utf-8") as f:
            text = f.read()
        self.assertIn("NOTES = notesdir.resolve()[0]", text)
        self.assertNotIn('"notes_dir"', text)  # where the record lives is notesdir's alone

    def test_hint_bar_starts_as_before_and_lists_newer_features(self):
        keys = [k for k, _ in lawnotes.HINTS]
        self.assertEqual(keys[:11], ["^G", "^S", "^O", "^P", "^B", "^F", "^T", "^W", "^R", "⌥D", "^Q"])
        self.assertEqual(keys[11:], ["⌥E", "⌥C", "⌥J", "⌥K", "⌥X"])


class RevisionPackTests(unittest.TestCase):
    WHEN = datetime.date(2026, 10, 22)

    def setUp(self):
        self.out = tempfile.mkdtemp(dir=TMP)
        self._export = lawnotes.EXPORT_DIR
        lawnotes.EXPORT_DIR = self.out

    def tearDown(self):
        lawnotes.EXPORT_DIR = self._export

    def test_date_is_british(self):
        self.assertEqual(lawnotes.british_date(datetime.date(2026, 10, 22)), "22 October 2026")
        self.assertEqual(lawnotes.british_date(datetime.date(2026, 1, 1)), "1 January 2026")

    def test_footnotes_are_renamed_per_note(self):
        notes = [
            ("Offer", ["Duty.[^1] and more.[^2]", "", "[^1]: Neighbour.", "[^2]: Proximity."]),
            ("Acceptance", ["Posted.[^1]", "", "[^1]: Postal rule."]),
        ]
        md = lawnotes.revision_pack_markdown(notes, "Contract", self.WHEN)
        self.assertIn("[^n1-1]", md)
        self.assertIn("[^n1-2]", md)
        self.assertIn("[^n2-1]", md)
        self.assertIn("[^n1-1]: Neighbour.", md)
        self.assertIn("[^n2-1]: Postal rule.", md)
        self.assertNotRegex(md, r"\[\^1\]")
        self.assertNotRegex(md, r"\[\^2\]")
        # one note on its own is unchanged
        alone = lawnotes.export_markdown(["Duty.[^1]", "", "[^1]: Neighbour."])
        self.assertIn("[^1]", alone)
        self.assertNotIn("[^n", alone)

    def test_headings_drop_one_level(self):
        lines = ["# A", "## B", "### C", "#### D", "##### E", "###### F",
                 "## See [[Tort/X|the duty]]"]
        md = lawnotes.revision_pack_markdown([("Note", lines)], "Tort", self.WHEN)
        self.assertIn("\n# Note\n", md)
        self.assertIn("\n## A\n", md)
        self.assertIn("\n### B\n", md)
        self.assertIn("\n#### C\n", md)
        self.assertIn("\n##### D\n", md)
        self.assertIn("\n###### E\n", md)
        self.assertIn("\n###### F\n", md)          # already as deep as Markdown goes
        self.assertNotIn("#######", md)
        self.assertNotIn("\n# A\n", md)
        self.assertIn("\n### See the duty\n", md)
        self.assertNotIn("[[", md)

    def test_order_comments_links_and_italics(self):
        notes = [
            ("Offer", ["See [[Contract/Acceptance|acceptance]] and Donoghue v Stevenson.[^1] // HIDEME",
                       "", "[^1]: The neighbour.", "// whole line"]),
            ("Acceptance", ["Posted."]),
        ]
        md = lawnotes.revision_pack_markdown(notes, 'Say "hi"', self.WHEN)
        self.assertLess(md.index("\n# Offer\n"), md.index("\n# Acceptance\n"))
        self.assertIn('title: "Say \\"hi\\""', md)
        self.assertIn('date: "22 October 2026"', md)
        self.assertIn("acceptance and *Donoghue v Stevenson*", md)
        self.assertNotIn("HIDEME", md)
        self.assertNotIn("whole line", md)
        self.assertNotIn("[[", md)
        self.assertLess(md.index('w:type="page"'), md.index("\n# Offer\n"))

    def test_one_table_set_after_the_contents_slot(self):
        notes = [
            ("Offer", ["Donoghue v Stevenson [1932] AC 562", "Human Rights Act 1998",
                       "// Fake v Case [1999] AC 1"]),
            ("Acceptance", ["Donoghue v Stevenson [1932] AC 562", "R v Brown"]),
        ]
        md = lawnotes.revision_pack_markdown(notes, "Tort", self.WHEN, tables=True)
        self.assertEqual(md.count("## Table of Cases"), 1)
        self.assertEqual(md.count("## Table of Legislation"), 1)
        front = md.split("\n# Offer\n")[0]
        self.assertEqual(front.count("Donoghue v Stevenson"), 1)   # cited in both notes, listed once
        self.assertIn("R v Brown", front)
        self.assertIn("Human Rights Act 1998", front)
        self.assertNotIn("Fake v Case", md)
        self.assertLess(md.index("## Table of Cases"), md.index('w:type="page"'))
        self.assertLess(md.index('w:type="page"'), md.index("\n# Offer\n"))
        plain = lawnotes.revision_pack_markdown(notes, "Tort", self.WHEN)
        self.assertNotIn("Table of Cases", plain)
        empty = lawnotes.revision_pack_markdown([("A", ["No authority here."])], "Tort", self.WHEN, tables=True)
        self.assertNotIn("Table of Cases", empty)

    def test_folder_notes_in_name_order(self):
        listed = [
            (30, "Tort/New.md", "/n/Tort/New.md"),
            (20, "Tortoise/No.md", "/n/Tortoise/No.md"),
            (10, "Tort/Old/Deep.md", "/n/Tort/Old/Deep.md"),
            (0, "Other.md", "/n/Other.md"),
        ]
        self.assertEqual(lawnotes.notes_in_folder(listed, "Tort"), [
            ("New", "/n/Tort/New.md"),
            ("Old/Deep", "/n/Tort/Old/Deep.md"),
        ])
        self.assertEqual(lawnotes.pack_export_name("Tort"), "Tort revision pack")
        self.assertEqual(lawnotes.pack_export_name("Tort/Duty"), "Tort › Duty revision pack")
        self.assertEqual(lawnotes.pack_export_name("Tort/Duty/Breach"), "Tort › Duty › Breach revision pack")
        self.assertNotEqual(lawnotes.pack_export_name("Tort/Duty"), lawnotes.pack_export_name("Tort-Duty"))
        self.assertEqual(lawnotes.pack_export_name("Tort: Duty"), "Tort: Duty revision pack")
        self.assertEqual(lawnotes.pack_export_name("Tort›Duty"), "Tort›Duty revision pack")
        self.assertEqual(lawnotes.pack_export_name("\x01"), "Notes revision pack")
        md = lawnotes.revision_pack_markdown([("Offer", ["An offer."])], "Tort/Duty", self.WHEN)
        self.assertIn('title: "Tort › Duty"', md)
        folder = os.path.join(lawnotes.NOTES_DIR, "PackOrder")
        os.makedirs(os.path.join(folder, "Sub"), exist_ok=True)
        for name, when in (("Week 10.md", 1_000_000_000), ("Sub/Mid.md", 1_100_000_000), ("Week 2.md", 1_200_000_000)):
            path = os.path.join(folder, name)
            open(path, "w").write("x\n")
            os.utime(path, (when, when))
        side = os.path.join(lawnotes.NOTES_DIR, "PackOrder2", "No.md")
        os.makedirs(os.path.dirname(side), exist_ok=True)
        open(side, "w").write("no\n")
        names = [name for name, _ in lawnotes.notes_in_folder(lawnotes.App.list_notes(object()), "PackOrder")]
        self.assertEqual(names, ["Sub/Mid", "Week 2", "Week 10"])  # by name, not by date

    def test_note_folder_and_help(self):
        root = os.path.join(lawnotes.NOTES_DIR, "LoosePack.md")
        nested = os.path.join(lawnotes.NOTES_DIR, "Fold", "Deep", "Cap.md")
        os.makedirs(os.path.dirname(nested), exist_ok=True)
        open(root, "w").write("x\n")
        open(nested, "w").write("x\n")
        self.assertIsNone(lawnotes.note_folder(root))
        self.assertEqual(lawnotes.note_folder(nested), "Fold/Deep")
        outside = os.path.join(TMP, "outside-pack.md")
        open(outside, "w").write("x\n")
        self.assertIsNone(lawnotes.note_folder(outside))
        text = next(desc for key, desc in lawnotes.HELP if key == "Option+E")
        self.assertIn("Revision pack", text)
        self.assertIn("this note's folder", text)

    @unittest.skipUnless(lawnotes.find_tool("pandoc"), "export needs pandoc (brew install pandoc)")
    def test_export_pack_docx(self):
        import zipfile
        notes = [
            ("Offer", ["# The rule", "Duty: Donoghue v Stevenson [1932] AC 562.[^1]",
                       "Human Rights Act 1998.", "See [[Tort/X|the duty]]. // HIDEME", "",
                       "[^1]: Neighbour principle."]),
            ("Acceptance", ["R v Brown.[^1]", "", "[^1]: Postal rule.", "// Fake v Case [1999] AC 1"]),
        ]
        path = lawnotes.export_revision_pack("Tort/Duty", notes, "docx", tables=True, when=self.WHEN)
        self.assertEqual(os.path.basename(path), "Tort › Duty revision pack.docx")
        z = zipfile.ZipFile(path)
        doc, notes_xml = z.read("word/document.xml").decode(), z.read("word/footnotes.xml").decode()
        self.assertIn("Tort › Duty", doc)
        self.assertIn("22 October 2026", doc)
        self.assertIn("Contents", doc)
        self.assertIn("Table of Cases", doc)
        self.assertIn("Table of Legislation", doc)
        self.assertLess(doc.index("Table of Cases"), doc.index('w:type="page"'))
        self.assertLess(doc.index('w:type="page"'), doc.index(">Offer<"))
        self.assertLess(doc.index(">Offer<"), doc.index(">The rule<"))
        self.assertLess(doc.index(">The rule<"), doc.index(">Acceptance<"))
        self.assertIn('w:val="Heading1"', doc[doc.index(">Offer<") - 400:doc.index(">Offer<")])
        self.assertIn('w:val="Heading2"', doc[doc.index(">The rule<") - 400:doc.index(">The rule<")])
        self.assertIn("Neighbour principle", notes_xml)
        self.assertIn("Postal rule", notes_xml)
        self.assertIn("the duty", doc)
        self.assertNotIn("HIDEME", doc)
        self.assertNotIn("Fake v Case", doc)
        self.assertNotIn("page-break-before", doc)   # the HTML break is not written into Word
        self.assertIn("Times New Roman", z.read("word/styles.xml").decode())

    @unittest.skipUnless(lawnotes.find_tool("pandoc"), "export needs pandoc (brew install pandoc)")
    def test_colon_folder_exports_as_a_word_document(self):
        import zipfile
        path = lawnotes.export_revision_pack("Tort: Duty", [("Offer", ["An offer."])], "docx", when=self.WHEN)
        self.assertEqual(os.path.basename(path), "Tort: Duty revision pack.docx")
        self.assertIn("Tort: Duty", zipfile.ZipFile(path).read("word/document.xml").decode())

    def test_menu_at_forty_columns_exports_the_folder(self):
        folder = os.path.join(lawnotes.NOTES_DIR, "RevPack")
        os.makedirs(os.path.join(folder, "Deep"), exist_ok=True)
        offer = os.path.join(folder, "Offer.md")
        older = os.path.join(folder, "Acceptance.md")
        mid = os.path.join(folder, "Deep", "Caparo.md")
        open(offer, "w").write("# The rule\n\nDuty.[^1]\n\n[^1]: Neighbour principle.\n")
        open(older, "w").write("Posted.[^1] // HIDEME\n\n[^1]: Postal rule.\n")
        open(mid, "w").write("Three-stage test.\n")
        os.utime(offer, (100, 100))          # oldest: saving it on export must not move it first
        os.utime(mid, (200, 200))
        os.utime(older, (300, 300))
        side = os.path.join(lawnotes.NOTES_DIR, "RevPack2", "No.md")
        os.makedirs(os.path.dirname(side), exist_ok=True)
        open(side, "w").write("NOTINPACK2\n")
        open(os.path.join(lawnotes.NOTES_DIR, "NotInPack.md"), "w").write("NOTINPACK\n")
        loose = os.path.join(lawnotes.NOTES_DIR, "LooseMenu.md")
        open(loose, "w").write("Just a note.\n")
        narrow = Session(loose, size=(40, 40))
        try:
            screen = narrow.keys(b"\x1be", 0.7)       # Option+E, and this note is not in a folder
            self.assertNotIn("Revision pack", screen)
            narrow.keys(b"\x1b", 0.5)
            self.assertTrue(narrow.quit())
        finally:
            try:
                os.kill(narrow.pid, 9)
            except OSError:
                pass
            try:
                os.waitpid(narrow.pid, 0)
            except OSError:
                pass
        s = Session(offer, env={"LAWNOTES_EXPORT_DIR": self.out}, size=(40, 40))
        try:
            screen = s.keys(b"UNSAVEDWORD\x1be", 0.8)
            self.assertIn("Revision pack: every note in RevPack", screen)
            if not lawnotes.find_tool("pandoc"):
                s.keys(b"\x1b", 0.5)
                self.assertTrue(s.quit())
                return
            screen = s.keys(b"Revision pack\r", 0.6)
            self.assertIn("Word document", screen)
            self.assertIn("with tables", screen)
            s.keys(b"Word document\r", 0.4)
            out = os.path.join(self.out, "RevPack revision pack.docx")
            for _ in range(120):
                if os.path.exists(out):
                    break
                s.out += s.read(0.1)
            self.assertTrue(os.path.exists(out), s.out[-1500:].decode(errors="replace"))
            self.assertTrue(s.quit())
        finally:
            try:
                os.kill(s.pid, 9)
            except OSError:
                pass
            try:
                os.waitpid(s.pid, 0)
            except OSError:
                pass
        if not lawnotes.find_tool("pandoc"):
            return
        import zipfile
        doc = zipfile.ZipFile(out).read("word/document.xml").decode()
        notes_xml = zipfile.ZipFile(out).read("word/footnotes.xml").decode()
        text = re.sub(r"<[^>]+>", "", re.sub(r"</w:p>", "\n", doc))
        self.assertLess(text.index("Acceptance"), text.index("Deep/Caparo"))
        self.assertLess(text.index("Deep/Caparo"), text.index("Offer"))
        self.assertLess(text.index("Offer"), text.index("UNSAVEDWORD"))
        self.assertIn("Neighbour principle", notes_xml)
        self.assertIn("Postal rule", notes_xml)
        self.assertNotIn("HIDEME", doc + notes_xml)
        self.assertNotIn("NOTINPACK", doc)
        self.assertIn("UNSAVEDWORD", open(offer).read())          # the open note was saved
        self.assertIn("HIDEME", open(older).read())               # the note itself is left alone


class ReplaceEdgeTests(unittest.TestCase):
    """Replace-all permission and conflict handling in an isolated notes folder."""

    def setUp(self):
        self.saved = lawnotes.NOTES_DIR, lawnotes.HISTORY_DIR
        self.dir = tempfile.mkdtemp(dir=TMP)
        lawnotes.NOTES_DIR = os.path.join(self.dir, "notes")
        lawnotes.HISTORY_DIR = os.path.join(self.dir, "history.git")

    def tearDown(self):
        lawnotes.NOTES_DIR, lawnotes.HISTORY_DIR = self.saved

    def note(self, rel, text):
        path = os.path.join(lawnotes.NOTES_DIR, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)
        return path

    def app(self, path):
        app = object.__new__(lawnotes.App)
        app.pane = lawnotes.Pane()
        app.layout = lawnotes.Layout.leaf(app.pane)
        for a in lawnotes.App.VIEW_ATTRS:
            setattr(app, a, getattr(app.pane, a))
        app.buf = lawnotes.Buffer(path)
        app.history = lawnotes.History()
        app.history.snapshot = lambda wait=False: True  # replace edges do not depend on git timing
        app.search, app.msg, app.msg_until = "", "", 0.0
        app.save_failed, app.last_save_try, app.recovery_path, app.theme = False, 0.0, None, "NERV"
        app.draw = lambda refresh=True: None
        app.picks = []
        app.pick = lambda title, build, *a, **k: app.picks.append((title, build(""))) or None
        return app

    def test_read_only_open_and_closed_notes_are_skipped(self):
        a = self.note("A.md", "Donohue\n")
        closed = self.note("Tort/Duty.md", "Donohue\n")
        writable = self.note("B.md", "Donohue\n")
        before = {}
        for p in (a, closed):
            with open(p, "rb") as f:
                before[p] = f.read()
        app = self.app(a)
        for p in before:
            os.chmod(p, 0o444)
        try:
            self.assertTrue(all(not os.access(p, os.W_OK) for p in before))
            app.replace_everywhere("Donohue", "Donoghue", app.notes_containing("Donohue"))
            self.assertEqual(app.buf.lines, ["Donohue"])
            self.assertEqual(app.msg, "Replaced 1 in 1 note · 2 to check")
            self.assertEqual({p for _, p in app.picks[0][1]}, {a, closed})
            self.assertTrue(all("read-only" in label for label, _ in app.picks[0][1]))
            for p, data in before.items():
                with open(p, "rb") as f:
                    self.assertEqual(f.read(), data)
            with open(writable) as f:
                self.assertEqual(f.read(), "Donoghue\n")
        finally:
            for p in before:
                os.chmod(p, 0o644)

    def test_open_note_conflict_copy_is_listed_not_counted(self):
        a = self.note("A.md", "Donohue\n")
        c = self.note("Tort/Duty.md", "Donohue\n")
        app = self.app(a)
        right = lawnotes.Pane()
        right.buf = lawnotes.Buffer(c)
        app.layout = lawnotes.Layout("v", lawnotes.Layout.leaf(app.pane), lawnotes.Layout.leaf(right))
        notes = app.notes_containing("Donohue")
        save = lawnotes.Buffer.save

        def change_while_saving(buf):
            if buf is right.buf:
                with open(c, "w") as f:
                    f.write("Changed on another Mac\n")
                os.utime(c, ns=(buf.disk_mtime + 1000000000,) * 2)
            return save(buf)

        with mock.patch.object(lawnotes.Buffer, "save", change_while_saving):
            app.replace_everywhere("Donohue", "Donoghue", notes)
        with open(c) as f:
            self.assertEqual(f.read(), "Changed on another Mac\n")
        self.assertEqual(app.msg, "Replaced 1 in 1 note · 1 to check")
        label, conflict = app.picks[0][1][0]
        self.assertTrue(label.startswith("Saved as a conflict copy: Tort/Duty"), label)
        self.assertEqual(conflict, right.buf.path)
        self.assertNotEqual(c, conflict)
        with open(conflict) as f:
            self.assertEqual(f.read(), "Donoghue\n")

    def test_finder_locked_note_is_listed_if_flags_are_available(self):
        if not hasattr(os, "chflags") or not hasattr(stat, "UF_IMMUTABLE"):
            self.skipTest("Finder lock flags are unavailable")
        a = self.note("A.md", "Donohue\n")
        locked = self.note("Tort/Duty.md", "Donohue\n")
        try:
            os.chflags(locked, stat.UF_IMMUTABLE)
        except OSError as e:
            self.skipTest(f"Finder lock flag cannot be set here: {e.strerror or e}")
        try:
            self.assertTrue(os.stat(locked).st_flags & stat.UF_IMMUTABLE)
            app = self.app(a)
            app.replace_everywhere("Donohue", "Donoghue", app.notes_containing("Donohue"))
            with open(locked, "rb") as f:
                self.assertEqual(f.read(), b"Donohue\n")
            self.assertEqual(app.msg, "Replaced 1 in 1 note · 1 to check")
            self.assertEqual(app.picks[0][1][0][1], locked)
        finally:
            os.chflags(locked, 0)

    def test_replace_keys_skip_read_only_note_at_40_columns(self):
        a = self.note("ReplaceEdge/A.md", "DonohoeRO2 v Stevenson\n")
        b = self.note("ReplaceEdge/B.md", "DonohoeRO2 [1932] AC 562\n")
        with open(a, "rb") as f:
            before = f.read()
        os.chmod(a, 0o444)
        try:
            s = Session(a, env={"LAWNOTES_DIR": lawnotes.NOTES_DIR,
                                "LAWNOTES_HISTORY": lawnotes.HISTORY_DIR}, size=(40, 40))
            s.keys(b"\x1br", 0.5)
            s.keys(b"DonohoeRO2\rDonoghueRO2\r", 0.8)
            screen = s.keys_until(b"\x1b[B\r", "ReplaceEdge/A.md — read-only", 10)
            self.assertIn("Replaced 1 in 1 note", screen)
            self.assertIn("ReplaceEdge/A.md — read-only", screen)
            s.keys(b"\x1b", 0.5)
            self.assertTrue(s.quit())
            with open(a, "rb") as f:
                self.assertEqual(f.read(), before)
            with open(b) as f:
                self.assertEqual(f.read(), "DonoghueRO2 [1932] AC 562\n")
        finally:
            os.chmod(a, 0o644)

    def test_closed_outside_link_is_listed_but_inside_link_is_replaced(self):
        a = self.note("A.md", "No match\n")
        outside = os.path.join(self.dir, "notes-other", "Outside.md")
        os.makedirs(os.path.dirname(outside))
        with open(outside, "wb") as f:
            f.write(b"Donohue\n")
        inside = self.note(".targets/Inside.md", "Donohue\n")
        outside_link = os.path.join(lawnotes.NOTES_DIR, "Tort", "Outside.md")
        inside_link = os.path.join(lawnotes.NOTES_DIR, "Tort", "Inside.md")
        os.makedirs(os.path.dirname(outside_link))
        os.symlink(outside, outside_link)
        os.symlink(inside, inside_link)
        app = self.app(a)
        app.replace_everywhere("Donohue", "Donoghue", app.notes_containing("Donohue"))
        with open(outside, "rb") as f:
            self.assertEqual(f.read(), b"Donohue\n")
        with open(inside, "rb") as f:
            self.assertEqual(f.read(), b"Donoghue\n")
        self.assertTrue(os.path.islink(outside_link))
        self.assertTrue(os.path.islink(inside_link))
        self.assertEqual(app.msg, "Replaced 1 in 1 note · 1 to check")
        self.assertEqual(app.picks[0][1], [
            ("Tort/Outside.md — linked from outside the notes folder: open it to replace there", outside_link)])

    def test_symlinked_notes_folder_still_replaces_closed_note(self):
        real_notes = os.path.join(self.dir, "real-notes")
        os.makedirs(real_notes)
        os.symlink(real_notes, lawnotes.NOTES_DIR)
        a = self.note("A.md", "No match\n")
        duty = self.note("Tort/Duty.md", "Donohue\n")
        app = self.app(a)
        app.replace_everywhere("Donohue", "Donoghue", app.notes_containing("Donohue"))
        with open(duty) as f:
            self.assertEqual(f.read(), "Donoghue\n")
        self.assertIn("Replaced 1 in 1 note", app.msg)
        self.assertFalse(app.picks)

    def test_replace_keys_list_outside_link_at_40_columns(self):
        real_notes = os.path.join(self.dir, "real-notes")
        os.makedirs(real_notes)
        os.symlink(real_notes, lawnotes.NOTES_DIR)
        a = self.note("A.md", "OutsideSpellAL\n")
        outside = os.path.join(self.dir, "notes-other", "Outside.md")
        os.makedirs(os.path.dirname(outside))
        with open(outside, "wb") as f:
            f.write(b"OutsideSpellAL\n")
        link = os.path.join(lawnotes.NOTES_DIR, "Tort", "Outside.md")
        os.makedirs(os.path.dirname(link))
        os.symlink(outside, link)
        s = Session(a, env={"LAWNOTES_DIR": lawnotes.NOTES_DIR,
                            "LAWNOTES_HISTORY": lawnotes.HISTORY_DIR}, size=(40, 40))
        s.keys(b"\x1br", 0.5)
        s.keys(b"OutsideSpellAL\rOutsideReplAL\r", 0.8)
        screen = s.keys_until(b"\x1b[B\r", "Tort/Outside.md — linked from outside", 10)
        s.keys(b"\x1b", 0.5)
        self.assertTrue(s.quit())
        self.assertIn("Tort/Outside.md — linked from outside", screen)
        with open(outside, "rb") as f:
            self.assertEqual(f.read(), b"OutsideSpellAL\n")
        with open(a) as f:
            self.assertEqual(f.read(), "OutsideReplAL\n")

    def test_mis_cased_inside_links_replace_once(self):
        lawnotes.NOTES_DIR = os.path.join(self.dir, "MyNotes")
        a = self.note("A.md", "No match\n")
        inside = self.note(".targets/Inside.md", "Don\n")
        exact = os.path.join(lawnotes.NOTES_DIR, "Tort", "AExact.md")
        alias = os.path.join(lawnotes.NOTES_DIR, "Tort", "ZCase.md")
        os.makedirs(os.path.dirname(exact))
        os.symlink(inside, exact)
        os.symlink(inside.replace("MyNotes", "mynotes"), alias)
        try:
            available = os.path.samefile(alias, inside)
        except OSError:
            available = False
        if not available:
            self.skipTest("filesystem does not resolve differently cased paths")
        app = self.app(a)
        notes = app.notes_containing("Don")
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0][0], alias)
        app.replace_everywhere("Don", "DonDon", notes)
        with open(inside) as f:
            self.assertEqual(f.read(), "DonDon\n")
        self.assertIn("Replaced 1 in 1 note", app.msg)
        self.assertFalse(app.picks)

    def test_unicode_spelling_inside_links_replace_once(self):
        lawnotes.NOTES_DIR = os.path.join(self.dir, "Café")
        a = self.note("A.md", "No match\n")
        inside = self.note(".targets/Inside.md", "Don\n")
        exact = os.path.join(lawnotes.NOTES_DIR, "Tort", "AExact.md")
        alias = os.path.join(lawnotes.NOTES_DIR, "Tort", "ZUnicode.md")
        os.makedirs(os.path.dirname(exact))
        os.symlink(inside, exact)
        os.symlink(unicodedata.normalize("NFD", inside), alias)
        try:
            available = os.path.samefile(alias, inside)
        except OSError:
            available = False
        if not available:
            self.skipTest("filesystem does not resolve NFC and NFD paths as one file")
        app = self.app(a)
        notes = app.notes_containing("Don")
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0][0], alias)
        app.replace_everywhere("Don", "DonDon", notes)
        with open(inside) as f:
            self.assertEqual(f.read(), "DonDon\n")
        self.assertFalse(app.picks)

    def test_hard_links_are_one_note_for_replace(self):
        a = self.note("A.md", "No match\n")
        first = self.note("Tort/A.md", "Don\n")
        os.link(first, os.path.join(lawnotes.NOTES_DIR, "Tort", "B.md"))
        self.assertEqual(len(self.app(a).notes_containing("Don")), 1)

    def test_replace_keys_accept_mis_cased_inside_link_at_40_columns(self):
        lawnotes.NOTES_DIR = os.path.join(self.dir, "MyNotes")
        a = self.note("A.md", "No match\n")
        inside = self.note(".targets/Inside.md", "CaseSpellALI185\n")
        link = os.path.join(lawnotes.NOTES_DIR, "Tort", "Case.md")
        os.makedirs(os.path.dirname(link))
        os.symlink(inside.replace("MyNotes", "mynotes"), link)
        try:
            available = os.path.samefile(link, inside)
        except OSError:
            available = False
        if not available:
            self.skipTest("filesystem does not resolve differently cased paths")
        s = Session(a, env={"LAWNOTES_DIR": lawnotes.NOTES_DIR,
                            "LAWNOTES_HISTORY": lawnotes.HISTORY_DIR}, size=(40, 40))
        s.keys(b"\x1br", 0.5)
        s.keys(b"CaseSpellALI185\rCaseReplaceALI185\r", 0.8)
        screen = s.keys_until(b"\r", "Replaced 1 in 1 note", 10)
        self.assertTrue(s.quit())
        self.assertIn("Replaced 1 in 1 note", screen)
        with open(inside) as f:
            self.assertEqual(f.read(), "CaseReplaceALI185\n")


@unittest.skipUnless(lawnotes.find_tool("pandoc"), "export needs pandoc (brew install pandoc)")
class ExportSafetyTests(unittest.TestCase):
    def setUp(self):
        self.out = tempfile.mkdtemp(dir=TMP)
        self.previous_export = lawnotes.EXPORT_DIR
        lawnotes.EXPORT_DIR = self.out

    def tearDown(self):
        lawnotes.EXPORT_DIR = self.previous_export

    def test_export_replaces_only_its_unchanged_file(self):
        note = os.path.join(TMP, "Owned export.md")
        first = lawnotes.export_note(note, ["First"], "docx", tables=True)
        with open(lawnotes.export_records_file()) as f:
            saved = json.load(f)[first]
        self.assertEqual(saved, {"size": os.stat(first).st_size, "mtime_ns": os.stat(first).st_mtime_ns})
        second = lawnotes.export_note(note, ["Second"], "docx", tables=True)
        self.assertEqual(first, second)
        self.assertEqual(os.listdir(self.out), ["Owned export.docx"])
        with open(first, "wb") as f:
            f.write(b"Word edits and comments")
        third, reason = lawnotes.export_note(note, ["Third"], "docx", tables=True, details=True)
        self.assertEqual(os.path.basename(third), "Owned export (2).docx")
        self.assertEqual(reason, "Owned export.docx changed")
        with open(first, "rb") as f:
            self.assertEqual(f.read(), b"Word edits and comments")
        self.assertEqual(lawnotes.export_note(note, ["Fourth"], "docx", tables=True), third)
        self.assertEqual(len(os.listdir(self.out)), 2)
        with open(third, "wb") as f:
            f.write(b"More Word edits")
        fourth = lawnotes.export_note(note, ["Fifth"], "docx")
        self.assertEqual(os.path.basename(fourth), "Owned export (3).docx")

    def test_damaged_export_record_keeps_existing_file(self):
        note = os.path.join(TMP, "Damaged record.md")
        first = lawnotes.export_note(note, ["First"], "docx")
        with open(lawnotes.export_records_file(), "w") as f:
            f.write("{broken")
        second, reason = lawnotes.export_note(note, ["Second"], "docx", details=True)
        self.assertEqual(os.path.basename(second), "Damaged record (2).docx")
        self.assertEqual(reason, "no export record")
        with open(first, "rb") as a, open(second, "rb") as b:
            self.assertNotEqual(a.read(), b.read())

    def test_missing_export_record_keeps_existing_file(self):
        note = os.path.join(TMP, "No record.md")
        first = lawnotes.export_note(note, ["First"], "docx")
        os.remove(lawnotes.export_records_file())
        second, reason = lawnotes.export_note(note, ["Second"], "docx", details=True)
        self.assertEqual(os.path.basename(second), "No record (2).docx")
        self.assertEqual(reason, "no export record")
        with open(first, "rb") as a, open(second, "rb") as b:
            self.assertNotEqual(a.read(), b.read())

    def test_same_size_with_new_mtime_is_kept(self):
        note = os.path.join(TMP, "Same size.md")
        first = lawnotes.export_note(note, ["First"], "docx")
        old = os.stat(first)
        with open(first, "r+b") as f:
            f.write(b"X")
        os.utime(first, ns=(old.st_atime_ns, old.st_mtime_ns + 1_000_000_000))
        second = lawnotes.export_note(note, ["Second"], "docx")
        self.assertEqual(os.path.basename(second), "Same size (2).docx")
        with open(first, "rb") as f:
            self.assertEqual(f.read(1), b"X")

    def test_name_claim_race_uses_next_free_name(self):
        first = os.path.join(self.out, "Raced.docx")
        original_link = os.link

        def claim_first(src, dst):
            if dst == first:
                with open(dst, "wb") as f:
                    f.write(b"Other export")
                raise FileExistsError(dst)
            return original_link(src, dst)

        def render(path):
            with open(path, "wb") as f:
                f.write(b"Our export")

        with mock.patch.object(lawnotes.os, "link", side_effect=claim_first):
            out, reason = lawnotes.write_export("Raced", "docx", render)
        self.assertEqual(os.path.basename(out), "Raced (2).docx")
        self.assertEqual(reason, "name already used")
        with open(first, "rb") as f:
            self.assertEqual(f.read(), b"Other export")

    def test_export_cleanup_ignores_extra_hidden_file(self):
        def render(path):
            with open(path, "wb") as f:
                f.write(b"Exported")
            with open(os.path.join(os.path.dirname(path), ".DS_Store"), "wb") as f:
                f.write(b"Finder")

        out, _reason = lawnotes.write_export("Cleanup", "docx", render)
        with open(out, "rb") as f:
            self.assertEqual(f.read(), b"Exported")
        self.assertFalse(any(name.startswith(".lawnotes-") for name in os.listdir(self.out)))

    def test_late_save_keeps_the_original(self):
        def render(path):
            with open(path, "wb") as f:
                f.write(b"ours")

        real_lstat = os.lstat
        for kind in ("size", "mtime", "inode"):
            with self.subTest(kind=kind):
                name = "Late " + kind
                first, _reason = lawnotes.write_export(name, "docx", render)
                before = real_lstat(first)
                changed = False

                def late_stat(path, *args, **kwargs):
                    nonlocal changed
                    old = real_lstat(path, *args, **kwargs)
                    if path == first and not args and not kwargs and not changed:
                        changed = True
                        if kind == "inode":
                            replacement = os.path.join(self.out, "replacement")
                            with open(replacement, "wb") as f:
                                f.write(b"edit")
                            os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
                            os.replace(replacement, first)
                        else:
                            with open(first, "wb") as f:
                                f.write(b"edited" if kind == "size" else b"edit")
                            if kind == "mtime":
                                os.utime(first, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
                    return old

                with mock.patch.object(lawnotes.os, "lstat", side_effect=late_stat):
                    second, reason = lawnotes.write_export(name, "docx", render)
                self.assertTrue(changed)
                self.assertEqual(os.path.basename(second), name + " (2).docx")
                self.assertEqual(reason, name + ".docx changed")
                with open(first, "rb") as f:
                    self.assertEqual(f.read(), b"edited" if kind == "size" else b"edit")

    def test_missing_export_files_are_pruned_from_records(self):
        def render(path):
            with open(path, "wb") as f:
                f.write(b"Exported")

        cache = os.path.join(tempfile.mkdtemp(dir=TMP), "cache")
        with mock.patch.object(lawnotes, "CACHE_DIR", cache):
            old, _reason = lawnotes.write_export("Old", "docx", render)
            os.remove(old)
            new, _reason = lawnotes.write_export("New", "docx", render)
            with open(lawnotes.export_records_file()) as f:
                records = json.load(f)
        self.assertNotIn(old, records)
        self.assertIn(new, records)

    def test_pdf_name_with_converter_stub(self):
        def run(args, **_kwargs):
            if args[0] == "pdf-helper":
                with open(args[-1], "wb") as f:
                    f.write(b"%PDF from helper")
            else:
                with open(args[-1], "w") as f:
                    f.write("<html><body>Note</body></html>")
            return subprocess.CompletedProcess(args, 0, stderr="")

        note = os.path.join(TMP, "PDF copy.md")
        with mock.patch.object(lawnotes, "compiled_helper", return_value="pdf-helper"), \
                mock.patch.object(lawnotes.subprocess, "run", side_effect=run):
            first = lawnotes.export_note(note, ["First"], "pdf")
            with open(first, "wb") as f:
                f.write(b"Edited PDF")
            second = lawnotes.export_note(note, ["Second"], "pdf")
        self.assertEqual(os.path.basename(second), "PDF copy (2).pdf")
        with open(first, "rb") as f:
            self.assertEqual(f.read(), b"Edited PDF")

    def test_cli_preserves_edited_export(self):
        note = os.path.join(lawnotes.NOTES_DIR, "Cli export.md")
        os.makedirs(lawnotes.NOTES_DIR, exist_ok=True)
        with open(note, "w") as f:
            f.write("First\n")
        env = dict(os.environ, LAWNOTES_EXPORT_DIR=self.out)
        command = [sys.executable, os.path.join(ROOT, "lawnotes.py"), "--export", "Cli export", "docx"]
        first = subprocess.run(command, env=env, capture_output=True, text=True)
        self.assertEqual(first.returncode, 0, first.stderr)
        path = first.stdout.strip()
        with open(path, "wb") as f:
            f.write(b"Edited in Word")
        second = subprocess.run(command, env=env, capture_output=True, text=True)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(os.path.basename(second.stdout.strip()), "Cli export (2).docx")
        with open(path, "rb") as f:
            self.assertEqual(f.read(), b"Edited in Word")

    def test_menu_names_the_copy_at_forty_columns(self):
        note = os.path.join(lawnotes.NOTES_DIR, "Safe.md")
        os.makedirs(lawnotes.NOTES_DIR, exist_ok=True)
        with open(note, "w") as f:
            f.write("First\n")
        first = lawnotes.export_note(note, ["First"], "docx")
        with open(first, "wb") as f:
            f.write(b"Edited in Word")
        s = Session(note, env={"LAWNOTES_EXPORT_DIR": self.out}, size=(40, 40))
        try:
            self.assertIn("Word document", s.keys(b"\x1be", 0.5))
            screen = s.keys_until(b"Word document\r", "(2).docx saved: Safe.docx changed", 10)
            self.assertIn("(2).docx saved: Safe.docx changed", screen)
            self.assertTrue(os.path.exists(os.path.join(self.out, "Safe (2).docx")))
            self.assertTrue(s.quit())
        finally:
            try:
                os.kill(s.pid, 9)
            except OSError:
                pass
            try:
                os.waitpid(s.pid, 0)
            except OSError:
                pass
        with open(first, "rb") as f:
            self.assertEqual(f.read(), b"Edited in Word")

    def test_pack_preserves_edited_export(self):
        notes = [("Offer", ["First rule."])]
        first = lawnotes.export_revision_pack("Safe", notes, "docx")
        self.assertEqual(lawnotes.export_revision_pack("Safe", notes, "docx"), first)
        with open(first, "wb") as f:
            f.write(b"Edited pack")
        second = lawnotes.export_revision_pack("Safe", notes, "docx")
        self.assertEqual(os.path.basename(second), "Safe revision pack (2).docx")
        with open(first, "rb") as f:
            self.assertEqual(f.read(), b"Edited pack")


class EssayModeTests(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(dir=TMP), "Essay.md")

    def test_limit_line_is_read_tolerantly_and_left_out(self):
        accept = ("// Word limit 2,000", "// word limit 2000", "// WORD LIMIT: 2,000",
                  "//word limit:2,000", "   // Word limit 2,000", "// Word limit 2,000 extra")
        for line in accept:
            self.assertEqual(lawnotes.word_limit_at([line])[1], 2000, line)
            self.assertEqual(lawnotes.body_words([line, "Duty of care"]), 3, line)
            self.assertEqual(lawnotes.export_markdown([line, "Duty of care"]), "Duty of care\n", line)
        self.assertIsNone(lawnotes.word_limit_at(["Duty // Word limit 2,000"])[1])  # not its own line
        self.assertIsNone(lawnotes.word_limit_at(["// Word limit"])[1])
        self.assertIsNone(lawnotes.word_limit_at(["// Word limit 0"])[1])
        self.assertIsNone(lawnotes.word_limit_at(["// Word limit ,"])[1])
        self.assertEqual(lawnotes.word_limit_at(["# Title", "// word limit: 1,500"])[1], 1500)
        self.assertEqual(lawnotes.word_limit_at(["// Word limit 10", "// Word limit 20"]), (0, 10))
        self.assertEqual(lawnotes.word_limit_line(2000), "// Word limit 2,000")
        self.assertEqual(lawnotes.word_limit_line(1000000), "// Word limit 1,000,000")
        # The prompt's range, and nothing past it. A huge digit string is not a limit, and is
        # not handed to int() (Python 3.11 rejects anything over about 4,300 digits).
        self.assertEqual(lawnotes.word_limit_at(["// Word limit 1"])[1], 1)
        self.assertEqual(lawnotes.word_limit_at([lawnotes.word_limit_line(1000000)])[1], 1000000)
        self.assertEqual(lawnotes.word_limit_at(["// Word limit 1,000,000"])[1], 1000000)
        self.assertIsNone(lawnotes.word_limit_at(["// Word limit 1000001"])[1])
        self.assertIsNone(lawnotes.word_limit_at(["// Word limit 1,000,001"])[1])
        self.assertIsNone(lawnotes.word_limit_at(["// Word limit 10000000"])[1])
        huge = "// Word limit " + "9" * 5000
        self.assertEqual(lawnotes.word_limit_at([huge, "// Word limit 12"]), (1, 12))
        capped = lawnotes.Buffer(self.path)
        capped.lines = [huge]
        capped.touch()
        self.assertIsNone(capped.word_limit())
        md = lawnotes.export_markdown(["Duty // Word limit 9", "// Word limit 2,000"])
        self.assertIn("Duty", md)
        self.assertNotIn("2,000", md)
        pack = lawnotes.revision_pack_markdown(
            [("Essay", ["// Word limit 2,000", "Duty owed by D."])], "Tort", datetime.date(2026, 10, 26))
        self.assertNotIn("Word limit", pack)
        self.assertIn("Duty owed", pack)

    def test_essay_status_count_footnotes_and_narrow_bar(self):
        # exam mode's wording is unchanged: x/y only while the clock is running
        self.assertEqual(lawnotes.exam_words_text(1214, 2000, True), "1,214/2,000 words")
        self.assertEqual(lawnotes.exam_words_text(1214, 2000, False), "1,214 words")
        self.assertEqual(lawnotes.exam_words_text(1, None, False), "1 word")
        self.assertEqual(lawnotes.exam_words_text(1214, 2000, False, essay=True), "1,214/2,000 words")
        text, count, over = lawnotes.essay_status(1214, 2000, 12)
        self.assertEqual((text, count, over), ("1,214/2,000 words · 12 fn", "1,214/2,000 words", False))
        self.assertEqual(lawnotes.essay_status(1214, 2000, 0)[0], "1,214/2,000 words")
        self.assertEqual(lawnotes.essay_status(1, 2000, 1), ("1/2,000 words · 1 fn", "1/2,000 words", False))
        self.assertFalse(lawnotes.essay_status(2000, 2000, 0)[2])
        self.assertTrue(lawnotes.essay_status(2001, 2000, 3)[2])
        essential = "1,214/2,000 words · 12 fn"
        for message in ("", "Word limit 2,000"):
            line = lawnotes.exam_bar_text("EssayLimit/Negligence Essay.md", message, essential, 39)
            self.assertEqual(len(line), 39, line)
            self.assertTrue(line.endswith(essential), line)
            self.assertNotIn("Essay.md", line)

    def test_essay_bar_keeps_the_save_state_at_forty_columns(self):
        # A full-width pane leaves the last cell alone, so a 40-column screen draws 39.
        name = "EssayLimit/Negligence Essay.md"
        status, count, _ = lawnotes.essay_status(1214, 2000, 12)
        for dirty, state in ((True, "● unsaved"), (False, "✓ saved")):
            for width in (39, 40):
                line = lawnotes.essay_bar_text(name, "", status, dirty, width)
                self.assertEqual(len(line), width, line)
                self.assertIn(state, line)
                self.assertTrue(line.endswith(status), line)
                self.assertLess(line.index(state), line.index(count))
                self.assertNotIn(name, line)
        wide = lawnotes.essay_bar_text(name, "", status, False, 80)
        self.assertIn(name, wide)
        self.assertLess(wide.index(name), wide.index("✓ saved"))
        self.assertLess(wide.index("✓ saved"), wide.index(count))
        self.assertTrue(wide.endswith(status))

    def test_essay_message_stays_whole_at_forty_columns(self):
        message = "Exam stopped"  # 12 characters, the note the Session test looks for
        self.assertEqual(len(message), 12)
        status, count, _ = lawnotes.essay_status(1214, 2000, 0)
        self.assertEqual(status, "1,214/2,000 words")
        name = "EssayLimit/Negligence Essay.md"
        for dirty, state in ((True, "● unsaved"), (False, "✓ saved")):
            line = lawnotes.essay_bar_text(name, message, status, dirty, 40)
            self.assertEqual(len(line), 40, line)
            self.assertIn(message, line)
            self.assertTrue(line.endswith(" " + status), line)  # a space stays before the count
            self.assertNotIn(state, line)  # dropped before the message is cut
            self.assertLess(line.index(message), line.index(count))
        # Plenty of room: the save state stays, and so does the message.
        wide = lawnotes.essay_bar_text(name, message, status, False, 80)
        self.assertIn(message, wide)
        self.assertIn(name, wide)
        self.assertIn("✓ saved", wide)
        self.assertTrue(wide.endswith(status))
        # The 40-column pane draws 39 columns. This is the line that cut "Exam stopped".
        over = lawnotes.essay_status(5, 2, 2)[0]
        line = lawnotes.essay_bar_text(name, message, over, False, 39)
        self.assertEqual(len(line), 39, line)
        self.assertIn(message, line)
        self.assertTrue(line.endswith(" " + over), line)
        self.assertNotIn("✓ saved", line)

    def test_narrow_message_keeps_a_space_before_the_count(self):
        # 30 columns, the long count: five columns left. "Exam stopped" used to be cut to
        # " Exa" and printed against the count ("Exa1,214…").
        message = "Exam stopped"
        status, count, _ = lawnotes.essay_status(1214, 2000, 12)
        self.assertEqual(len(status), 25)
        name = "Negligence"
        line = lawnotes.essay_bar_text(name, message, status, True, 30)
        self.assertEqual(len(line), 30, line)
        self.assertTrue(line.endswith(" " + status), line)
        self.assertNotIn("Exam", line)  # six characters will not fit, so the message is left off
        self.assertNotIn("●", line)
        # Eight columns of room: the longest prefix that fits, and nothing shorter than six.
        wider = lawnotes.essay_bar_text(name, message, status, False, 33)
        self.assertEqual(len(wider), 33, wider)
        self.assertIn("Exam s", wider)
        self.assertNotIn("Exam st", wider)
        self.assertTrue(wider.endswith(" " + status), wider)
        self.assertNotIn("✓", wider)
        # A whole message shorter than six is kept when it fits, and left off when it does not.
        short = lawnotes.essay_bar_text(name, "Done", status, False, 31)
        self.assertIn("Done", short)
        self.assertTrue(short.endswith(" " + status), short)
        squeezed = lawnotes.essay_bar_text(name, "Done", status, True, 30)
        self.assertNotIn("Done", squeezed)
        self.assertNotIn("Don", squeezed)
        self.assertTrue(squeezed.endswith(" " + status), squeezed)

    def test_count_is_cached_until_the_text_changes(self):
        b = lawnotes.Buffer(self.path)
        b.lines = ["// Word limit 2,000", "Hello there"]
        self.assertEqual(b.word_limit(), 2000)
        self.assertEqual(b.body_word_count(), 2)
        self.assertEqual(b.footnote_count(), 0)
        b.lines[0] = "// word limit: 1,500"  # same lines, no edit yet: the cache stands
        self.assertEqual(b.word_limit(), 2000)
        b.touch()
        self.assertEqual(b.word_limit(), 1500)
        self.assertEqual(b.footnote_count(), 0)  # warm the cache, then edit in place
        self.assertEqual(b.body_word_count(), 2)
        b.lines[1] = "[^1]: hidden words that do not count"
        self.assertEqual(b.footnote_count(), 0)
        self.assertEqual(b.body_word_count(), 2)
        b.touch()
        self.assertEqual(b.footnote_count(), 1)
        self.assertEqual(b.body_word_count(), 0)  # the footnote line is not part of the essay
        self.assertGreater(b.word_count(), 0)
        del b.lines[0]
        b.touch()
        self.assertIsNone(b.word_limit())

    def review_app(self, lines):
        """An App without a screen, for a replace that redraws (and so fills the caches) between matches."""
        app = object.__new__(lawnotes.App)
        app.pane = lawnotes.Pane()
        app.layout = lawnotes.Layout.leaf(app.pane)
        for attr in lawnotes.App.VIEW_ATTRS:
            setattr(app, attr, getattr(app.pane, attr))
        app.buf = lawnotes.Buffer(self.path)
        app.buf.lines = list(lines)
        app.search = ""
        app.say = lambda *args, **kwargs: None
        return app

    def answering(self, app, answers):
        """ask() as the review uses it: the note is drawn, which reads the limit and the footnotes."""
        pending = iter(answers)

        def ask(question, keys):
            app.buf.word_limit()
            app.buf.footnote_count()
            return next(pending)

        app.ask = ask

    def test_replace_rereads_the_limit_and_the_footnotes(self):
        # y, then a. The first match is not the limit line. The redraw after it caches 2,000;
        # replacing the limit line itself has to drop that cache, still as one undo step.
        app = self.review_app(["Pay 2,000 now", "// Word limit 2,000", "[^1]: a note"])
        self.answering(app, ["y", "a"])
        b = app.buf
        app.replace_review("2,000", "1,500", "“1,500”")
        self.assertEqual(b.lines, ["Pay 1,500 now", "// Word limit 1,500", "[^1]: a note"])
        self.assertEqual(b.word_limit(), 1500)
        self.assertEqual(b.footnote_count(), 1)
        self.assertEqual(len(b.undo_stack), 1)
        self.assertTrue(b.undo())
        self.assertEqual(b.lines[1], "// Word limit 2,000")
        self.assertEqual(b.word_limit(), 2000)

        # The same gap, for the footnote count: each y is its own edit, and the redraw between
        # them caches the count from the line that is still a footnote.
        app = self.review_app(["[^1]: one", "[^1]: two"])
        self.answering(app, ["y", "y"])
        b = app.buf
        app.replace_review("[^1]:", "note", "“note”")
        self.assertEqual(b.lines, ["note one", "note two"])
        self.assertEqual(b.footnote_count(), 0)
        self.assertEqual(len(b.undo_stack), 1)

        # Every match at once. The checkpoint is before the text changes; the cache still follows.
        app = self.review_app(["Pay 1,500 now", "// Word limit 1,500"])
        b = app.buf
        b.word_limit()
        self.assertEqual(app.replace_in_view("1,500", "1,250"), 2)
        self.assertEqual(b.lines[1], "// Word limit 1,250")
        self.assertEqual(b.word_limit(), 1250)
        self.assertEqual(len(b.undo_stack), 1)
        self.assertEqual(app.replace_in_view("absent", "x"), 0)  # nothing changed: no new undo step
        self.assertEqual(len(b.undo_stack), 1)

    def test_set_and_clear_write_the_line_at_the_top(self):
        b = lawnotes.Buffer(self.path)
        b.lines = ["# Duty", "", "The neighbour principle."]
        b.cy = b.cx = 0
        app = type("App", (), {"buf": b, "top": 0, "top_seg": 0, "anchor": None, "msg": ""})()
        app.say = lambda msg, secs=4: setattr(app, "msg", msg)
        lawnotes.App.set_word_limit(app, 2000)
        self.assertEqual(b.lines[0], "// Word limit 2,000")
        self.assertEqual(b.lines[1:], ["# Duty", "", "The neighbour principle."])
        self.assertEqual((b.cy, b.cx), (1, 0))  # the cursor stays with the heading
        self.assertEqual(b.word_limit(), 2000)
        self.assertEqual(app.msg, "Word limit 2,000")
        lawnotes.App.set_word_limit(app, 1500)
        self.assertEqual(b.lines[0], "// Word limit 1,500")
        self.assertEqual(b.cy, 1)  # replacing the line does not shift the note again
        self.assertEqual(len(b.undo_stack), 2)
        lawnotes.App.set_word_limit(app, 1500)  # the same number is not a new edit
        self.assertEqual(len(b.undo_stack), 2)
        lawnotes.App.clear_word_limit(app)
        self.assertEqual(b.lines[0], "# Duty")
        self.assertIsNone(b.word_limit())
        self.assertEqual(app.msg, "Word limit removed")
        self.assertTrue(b.undo())
        self.assertEqual(b.lines[0], "// Word limit 1,500")
        self.assertEqual(b.word_limit(), 1500)
        only = lawnotes.Buffer(self.path + ".2")
        only.lines = ["// Word limit 2,000"]
        app.buf = only
        lawnotes.App.clear_word_limit(app)
        self.assertEqual(only.lines, [""])

    def test_help_readme_and_questions(self):
        text = next(desc for key, desc in lawnotes.HELP if key == "Option+X")
        self.assertIn("Word limit 2,000", text)
        self.assertIn("c change", text)
        self.assertIn("F8", text)
        with open(os.path.join(ROOT, "README.md"), encoding="utf-8") as f:
            readme = f.read()
        self.assertIn("`· 12 fn`", readme)
        self.assertIn("warning colour", readme)
        self.assertIn("Essay mode (Option+X, leave the minutes blank)", readme)
        self.assertIn("`// Word limit 2,000`", readme)
        import inspect
        src = inspect.getsource(lawnotes.App.exam_mode)
        questions = [
            "Stop the exam?  y yes · n no",
            "Minutes (e.g. 90): ",
            "Minutes as a number, e.g. 90: ",
            "Word limit (blank for none): ",
            "A number, or blank for none: ",
            "c change · r remove · e exam",
            "New word limit: ",
            "A number, e.g. 2,000: ",
            "Minutes (blank for word limit): ",
            "Word limit for this note: ",
        ]
        for question in questions:
            self.assertIn(question, src)
            self.assertLessEqual(len(question), 38, question)

    def test_essay_mode_keys_in_narrow_pane(self):
        folder = os.path.join(lawnotes.NOTES_DIR, "EssayLimit")
        os.makedirs(folder, exist_ok=True)
        note = os.path.join(folder, "Negligence Essay.md")
        body = "# Duty\n\nThe neighbour principle.\n[^1]: not counted at all\n[^2]: also hidden\n"
        with open(note, "w") as f:
            f.write(body)
        lines = body.splitlines()
        start = lawnotes.body_words(lines)
        edited = lines[:]
        edited[2] += " here"
        grown = lawnotes.body_words(edited)
        self.assertGreater(grown, start)
        at = lambda n: lawnotes.essay_status(n, 2000, 2)[0]
        over = lawnotes.essay_status(grown, 2, 2)[0]
        s = Session(note, size=(40, 40))
        try:
            # Minutes given: the exam, exactly as before. Blank is not offered once it has started.
            self.assertIn("Minutes (blank for word limit): ", s.keys(b"\x1bx", 0.5))
            self.assertNotIn("Word limit for this note", s.keys(b"\x1b", 0.4))
            s.keys(b"\x1bx", 0.4)
            self.assertIn("number", s.keys(b"nope\r", 0.4))
            self.assertIn("Word limit (blank for none): ", s.keys(b"45\r", 0.4))
            screen = s.keys(b"\r", 0.5)
            self.assertRegex(screen, r"4[45]:[0-5]\d")
            self.assertNotIn("// Word limit", screen)
            self.assertNotIn("/2,000", screen)
            self.assertIn("Stop the exam", s.keys(b"\x1bx", 0.4))
            s.keys(b"y", 0.4)

            # Blank minutes: a limit on this note. Esc writes nothing.
            self.assertIn("Word limit for this note: ", s.keys(b"\x1bx\r", 0.5))
            self.assertNotIn("// Word limit", s.keys(b"\x1b", 0.4))
            s.keys(b"\x1bx\r", 0.4)
            self.assertIn("2,000", s.keys(b"nope\r", 0.4))
            screen = s.keys(b"2,000\r", 0.6)
            self.assertIn("// Word limit 2,000", screen)
            self.assertIn(at(start), screen)
            self.assertNotIn("Negligence Essay.md", screen)  # 40 columns: the count stays, the name goes
            self.assertNotIn(b"48;5;160", s.out)
            self.assertRegex(s.keys(b"\x1b[B\x1b[B\x05 here", 0.5), rf"\b{grown}\b")

            # Already has a limit: change, or a timed exam, or remove. Esc leaves it.
            self.assertIn("c change · r remove · e exam",
                          s.keys_until(b"\x1bx", "c change · r remove · e exam"))
            self.assertIn("New word limit: ", s.keys(b"\x1bxc", 0.5))
            s.keys(b"\x1b", 0.3)  # Esc leaves the limit
            self.assertIn("c change · r remove · e exam",
                          s.keys_until(b"\x1bx", "c change · r remove · e exam"))
            s.keys(b"c", 0.3)
            self.assertIn("number", s.keys(b"nope\r", 0.4))
            screen = s.keys(b"2\r", 0.5)
            self.assertIn(lawnotes.essay_status(grown, 2, 2)[1], screen)  # past the limit, in the warning colour
            self.assertNotIn("// Word limit 2,000", screen)
            self.assertIn(b"48;5;160", s.out)

            # A running exam replaces the essay count. Its minutes still reject a blank line.
            self.assertIn("c change · r remove · e exam",
                          s.keys_until(b"\x1bx", "c change · r remove · e exam"))
            self.assertIn("Minutes (e.g. 90): ", s.keys(b"e", 0.4))
            screen = s.keys(b"\r", 0.4)
            self.assertIn("number", screen)
            self.assertNotIn("Word limit for this note", screen)
            s.keys(b"90\r", 0.4)
            screen = s.keys(b"\r", 0.5)
            self.assertRegex(screen, r"1:(30:00|29:5\d)")
            self.assertNotIn(over, screen)
            self.assertIn("Stop the exam", s.keys(b"\x1bx", 0.4))
            screen = s.keys(b"y", 0.5)
            self.assertIn("Exam stopped", screen)
            # The warning colour is painted in a second pass, so the raw stream has a gap
            # between the count and the footnote tail.
            self.assertRegex(screen, r"5/2 words\s+·\s*2 fn")

            self.assertIn("r remove", s.keys(b"\x1bx", 0.4))
            screen = s.keys(b"r", 0.5)
            self.assertIn("Word limit removed", screen)
            self.assertNotIn(over, screen)
            screen = s.keys(b"\x1a", 0.5)  # undo puts the line back; it is part of the note
            self.assertRegex(screen, r"5/2 words\s+·\s*2 fn")
            self.assertTrue(s.quit())
        finally:
            try:
                os.kill(s.pid, 9)
            except OSError:
                pass
            try:
                os.waitpid(s.pid, 0)
            except OSError:
                pass
        with open(note) as f:
            saved = f.read()
        self.assertTrue(saved.startswith("// Word limit 2\n"), saved)
        self.assertIn("The neighbour principle. here\n", saved)
        self.assertIn("[^1]: not counted at all\n", saved)
        self.assertIn("[^2]: also hidden\n", saved)
        self.assertEqual(saved.count("Word limit"), 1)


class ListRowTests(unittest.TestCase):
    """Search rows, to-do rows, list footers and the order of the help screen."""

    LINE = "In Robinson v Chief Constable [2018] UKSC 4, the duty of care was held to arise on ordinary principles."

    def test_search_row_always_shows_the_match(self):
        rel = "Tort/Week 2 Duty of care.md"
        j = self.LINE.find("duty")
        for room in (20, 30, 38, 49, 60, 100, 200):
            row = lawnotes.search_row(rel, 6, self.LINE, j, 4, room)
            self.assertLessEqual(len(row), room, (room, row))
            self.assertIn("duty", row, (room, row))
        self.assertEqual(lawnotes.search_row(rel, 6, self.LINE, j, 4, 200), rel + ":6   " + self.LINE)
        narrow = lawnotes.search_row(rel, 6, self.LINE, j, 4, 38)
        self.assertIn("…", narrow[narrow.index(":6"):])

    def test_search_row_match_at_start_end_and_indented(self):
        row = lawnotes.search_row("A.md", 1, "duty " + "x" * 80, 0, 4, 30)
        self.assertTrue(row.startswith("A.md:1   duty "), row)
        self.assertTrue(row.endswith("…"), row)
        row = lawnotes.search_row("A.md", 1, "y" * 80 + " duty", 81, 4, 30)
        self.assertTrue(row.endswith("duty"), row)
        self.assertIn("…", row)
        row = lawnotes.search_row("A.md", 1, "      " + "z" * 60 + " duty", 67, 4, 30)
        self.assertTrue(row.endswith("duty"), row)
        self.assertLessEqual(len(row), 30)

    def test_shorten_note_name_cuts_folder_then_name(self):
        self.assertEqual(lawnotes.shorten_note_name("Tort/Duty.md", 40), "Tort/Duty.md")
        self.assertEqual(lawnotes.shorten_note_name("Tort/Duty.md", 10), "…/Duty.md")
        self.assertEqual(lawnotes.shorten_note_name("Tort/Week 2 Duty of care.md", 12), "Week 2 Duty…")

    def test_todo_row_keeps_the_todo_and_cuts_the_note_first(self):
        text, note = "read Robinson paras 21-30", "Tort/Week 2 Duty of care"
        self.assertEqual(lawnotes.todo_row(text, note, 100), f"{text} · {note}")
        row = lawnotes.todo_row(text, note, 49)
        self.assertTrue(row.startswith(text + " · …"), row)
        self.assertEqual(len(row), 49)
        self.assertEqual(lawnotes.todo_row(text, note, 38), f"{text} · …y of care")  # 10 characters: the minimum
        self.assertEqual(lawnotes.todo_row(text, note, 37), text)  # under 10 characters of note: dropped
        self.assertEqual(lawnotes.todo_row(text, note, 20), text[:19] + "…")

    def test_pick_footer_drops_whole_parts(self):
        full = lawnotes.pick_footer("open", 100)
        self.assertEqual(full, "type to filter · click or Enter opens · Esc cancels")
        self.assertEqual(lawnotes.pick_footer("open", len(full) - 1), "type to filter · Enter opens · Esc cancels")
        self.assertEqual(lawnotes.pick_footer("open", 25), "Enter opens · Esc cancels")
        self.assertEqual(lawnotes.pick_footer("switch", 30), "Enter switches · Esc cancels")
        self.assertEqual(lawnotes.pick_footer("open", 24), "Esc cancels")
        self.assertEqual(lawnotes.pick_footer("open", 5), "Esc")
        for width in range(0, 80):
            text = lawnotes.pick_footer("export", width)
            self.assertLessEqual(len(text), width)
            self.assertTrue(text == "" or text.endswith(("Esc cancels", "Esc")), text)

    def test_help_starts_with_notes_and_ends_with_the_plain_lines(self):
        sections = [d for k, d in lawnotes.HELP if k == "#"]
        self.assertEqual(sections, ["Notes and folders", "Writing", "Searching", "Revising", "Moving around",
                                    "Selecting, copying and pasting", "Editing", "Formatting (Markdown)",
                                    "Panes", "Colours"])
        self.assertEqual(lawnotes.HELP[0][0], "")
        self.assertIn("beta", lawnotes.HELP[0][1])
        self.assertEqual([k for k, _ in lawnotes.HELP[-2:]], ["", ""])
        self.assertEqual(lawnotes.HELP[-1][1], "{notes}")  # filled in with the real folder when shown

    def test_every_pick_caller_gives_a_verb_and_the_guide_does_not_repeat_it(self):
        import ast
        tree = ast.parse(open(os.path.join(ROOT, "lawnotes.py")).read())
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                 and n.func.attr == "pick" and isinstance(n.func.value, ast.Name) and n.func.value.id == "self"]
        self.assertGreaterEqual(len(calls), 17)
        for call in calls:
            names = {k.arg for k in call.keywords}
            self.assertIn("enter", names, f"pick call at line {call.lineno}")
            for k in call.keywords:
                if k.arg == "guide":
                    guide = " ".join(c.value for c in ast.walk(k.value) if isinstance(c, ast.Constant)
                                     and isinstance(c.value, str))
                    self.assertNotRegex(guide, r"\bEnter\b", f"guide at line {call.lineno}")

    def session(self, *notes, size):
        folder = os.path.join(tempfile.mkdtemp(dir=TMP), "notes")
        paths = []
        for rel, text in notes:
            path = os.path.join(folder, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            open(path, "w").write(text)
            paths.append(path)
        return Session(paths[0], env={"LAWNOTES_DIR": folder}, size=size)

    def test_search_shows_the_match_at_40_and_100_columns(self):
        for cols in (40, 100):
            s = self.session(("Tort/Week 2 Duty of care.md", self.LINE + "\n"), size=(30, cols))
            s.keys_until(b"\x10duty", "Filter: duty")
            screen = s.repaint()
            m = re.search(r"\S.{0,40}?:1   (.{0,%d})" % (cols - 12), screen)
            self.assertTrue(m, screen)
            row = m.group(0)[:cols - 2]
            self.assertIn("duty", row)
            self.assertIn("Esc cancels", screen)
            s.keys(b"\x1b", 0.4)
            self.assertTrue(s.quit())

    def test_todos_keep_the_todo_text_at_40_and_100_columns(self):
        for cols in (40, 100):
            s = self.session(("Tort/Week 2 Duty of care.md", "- [ ] read Robinson paras 21-30 carefully\n"),
                             size=(30, cols))
            screen = s.keys(b"\x1bj", 0.8)
            m = re.search(r"read Robinson paras 21-30 carefully.{0,30}", screen)
            self.assertTrue(m, screen)
            if cols == 100:
                self.assertIn("carefully · Tort/Week 2 Duty of care", screen)
            else:
                self.assertNotIn("carefully · …", screen)
            self.assertIn("Enter jumps", screen)
            s.keys(b"\x1b", 0.4)
            self.assertTrue(s.quit())

    def test_footer_fits_and_names_the_verb_at_40_and_100_columns(self):
        for cols, want in ((40, "Enter switches · Esc cancels"),
                           (100, "type to filter · click or Enter switches · Esc cancels")):
            s = self.session(("A.md", "x\n"), size=(30, cols))
            screen = s.keys(b"\x1bt", 0.8)  # Option+T: themes
            self.assertIn(want, screen)
            s.keys(b"\x1b", 0.4)
            self.assertTrue(s.quit())


class Screen:
    """Just enough of a terminal to read back what curses drew: cursor moves, erase, text."""

    def __init__(self, data, rows, cols):
        self.rows, self.cols = rows, cols
        self.grid = [[" "] * cols for _ in range(rows)]
        self.y = self.x = 0
        text = data.decode("utf-8", "replace")
        pos, last = 0, ""
        for m in re.finditer(r"\x1b\[([?>]?)([0-9;]*)([@-~])|\x1b[()][A-Za-z0-9]|\x1b[=>78]|([\r\n\b])|([^\x1b\r\n\b]+)", text):
            if m.group(5):
                for ch in m.group(5):
                    if self.x >= cols:
                        self.x = cols - 1
                    self.grid[self.y][self.x] = ch
                    self.x += 1
                last = m.group(5)[-1]
            elif m.group(4):
                if m.group(4) == "\r":
                    self.x = 0
                elif m.group(4) == "\n":
                    self.y = min(rows - 1, self.y + 1)
                else:
                    self.x = max(0, self.x - 1)
            elif m.group(3) and not m.group(1):
                self.csi(m.group(3), [int(p) if p else 0 for p in m.group(2).split(";")], last)

    def csi(self, cmd, p, last):
        n = p[0] or 1
        if cmd in "Hf":
            self.y, self.x = min(self.rows - 1, (p[0] or 1) - 1), min(self.cols - 1, ((p[1] if len(p) > 1 else 0) or 1) - 1)
        elif cmd == "A":
            self.y = max(0, self.y - n)
        elif cmd == "B":
            self.y = min(self.rows - 1, self.y + n)
        elif cmd == "C":
            self.x = min(self.cols - 1, self.x + n)
        elif cmd == "D":
            self.x = max(0, self.x - n)
        elif cmd == "G":
            self.x = min(self.cols - 1, n - 1)
        elif cmd == "d":
            self.y = min(self.rows - 1, n - 1)
        elif cmd == "K":
            a, e = {0: (self.x, self.cols), 1: (0, self.x + 1), 2: (0, self.cols)}[p[0]]
            self.grid[self.y][a:e] = [" "] * (e - a)
        elif cmd == "J":
            if p[0] in (0, 2):
                self.grid[self.y][self.x:] = [" "] * (self.cols - self.x)
                for r in range(self.y + 1, self.rows):
                    self.grid[r] = [" "] * self.cols
            if p[0] in (1, 2):
                for r in range(0, self.y):
                    self.grid[r] = [" "] * self.cols
                self.grid[self.y][:self.x + 1] = [" "] * (self.x + 1)
        elif cmd == "X":
            self.grid[self.y][self.x:self.x + n] = [" "] * len(self.grid[self.y][self.x:self.x + n])
        elif cmd == "P":
            row = self.grid[self.y]
            row[self.x:] = row[self.x + n:] + [" "] * min(n, self.cols - self.x)
        elif cmd == "@":
            row = self.grid[self.y]
            row[self.x:] = ([" "] * n + row[self.x:])[:self.cols - self.x]
        elif cmd == "b":
            for _ in range(n):
                if self.x < self.cols:
                    self.grid[self.y][self.x] = last
                    self.x += 1

    def row(self, y):
        return "".join(self.grid[y]).rstrip()


class IndentTests(unittest.TestCase):
    """Soft-wrapped list items hang under their text. Display only: the file is never changed."""

    def test_hang_by_marker(self):
        words = " ".join(["word"] * 30)
        for marker, hang in (("- ", 2), ("* ", 2), ("1. ", 3), ("12) ", 4), ("- [ ] ", 6), ("- [x] ", 6),
                             ("> ", 2), ("    - ", 6), ("  1. ", 5)):
            line = marker + words
            starts, got = lawnotes.wrap_layout(line, 40)
            self.assertEqual(got, hang, marker)
            self.assertGreater(len(starts), 2, marker)
            for k in range(len(starts) - 1):  # no row is wider than the pane allows
                self.assertLessEqual(starts[k + 1] - starts[k], 40 - (hang if k else 0), marker)

    def test_hang_changes_only_the_wrap(self):
        line = "- " + " ".join(["word"] * 30)
        starts, hang = lawnotes.wrap_layout(line, 40)
        self.assertEqual(starts, lawnotes.wrap_starts(line, 40, 2))
        self.assertNotEqual(starts, lawnotes.wrap_starts(line, 40))
        rows = [line[a:b] for a, b in zip(starts, starts[1:] + (len(line),))]
        self.assertEqual("".join(rows), line)  # no character added or lost
        self.assertEqual(starts[1], lawnotes.wrap_starts(line, 40)[1])  # the first row is as wide as ever

    def test_hang_is_capped(self):
        deep = " " * 30 + "- " + " ".join(["word"] * 30)
        self.assertEqual(lawnotes.wrap_layout(deep, 40)[1], 0)      # more than half the width
        self.assertEqual(lawnotes.wrap_layout("- " + "word " * 30, 19)[1], 0)  # very narrow pane
        self.assertEqual(lawnotes.wrap_layout("- " + "word " * 30, 20)[1], 2)
        self.assertEqual(lawnotes.wrap_layout(" " * 20 + "- " + "word " * 30, 40)[1], 0)  # 22 > 40 // 2
        self.assertEqual(lawnotes.wrap_layout(" " * 18 + "- " + "word " * 30, 40)[1], 20)

    def test_no_marker_and_unbroken_word(self):
        plain = " ".join(["word"] * 30)
        self.assertEqual(lawnotes.wrap_layout(plain, 40), (lawnotes.wrap_starts(plain, 40), 0))
        self.assertEqual(lawnotes.wrap_layout("- " + "x" * 100, 40)[0], (0, 2, 40, 78))  # breaks after "- ", then 38-wide rows
        self.assertEqual(lawnotes.wrap_layout("-" + "x" * 100, 40), (lawnotes.wrap_starts("-" + "x" * 100, 40), 0))
        self.assertEqual(lawnotes.wrap_layout("x" * 100, 40)[0], (0, 40, 80))
        self.assertEqual(lawnotes.wrap_layout("- short", 40), ((0,), 0))

    ITEM = "- " + " ".join(f"w{i:02d}" for i in range(60))

    def run_session(self, name, text, cols, script):
        """Run `script(session, screen_of, x0)` on a note holding `text`; returns the saved file."""
        note = os.path.join(lawnotes.NOTES_DIR, name)
        os.makedirs(lawnotes.NOTES_DIR, exist_ok=True)
        with open(note, "w") as f:
            f.write(text)
        s = Session(note, size=(30, cols))
        try:
            script(s, lambda: Screen(s.out, 30, cols))
        finally:
            s.quit()
        with open(note) as f:
            return f.read()

    @staticmethod
    def rows_of(scr, first="- w00"):
        """(y of the item's first row, its column, the y values of the rows below it)."""
        y0 = next(y for y in range(scr.rows) if first in scr.row(y))
        x0 = scr.row(y0).index(first)
        ys = [y0]
        while scr.row(ys[-1] + 1).lstrip().startswith("w"):
            ys.append(ys[-1] + 1)
        for y in ys[1:]:  # every test below starts from a hanging indent
            assert len(scr.row(y)) - len(scr.row(y).lstrip()) == x0 + 2, scr.row(y)
        return x0, ys

    def test_continuation_rows_are_drawn_indented(self):
        lines = ["- " + "alpha beta gamma delta " * 5, "* " + "alpha beta gamma delta " * 5,
                 "1. " + "alpha beta gamma delta " * 5, "- [ ] " + "alpha beta gamma delta " * 5,
                 "    - " + "alpha beta gamma delta " * 5, "> " + "alpha beta gamma delta " * 5,
                 "plain " + "alpha beta gamma delta " * 5]
        hangs = [2, 2, 3, 6, 6, 2, 0]
        for cols in (40, 100):
            def script(s, screen):
                scr = screen()
                y = 0
                for line, hang in zip(lines, hangs):
                    first = scr.row(y)
                    x0 = len(first) - len(first.lstrip()) if not line.startswith(" ") else first.index("-") - 4
                    for k in range(1, 4):
                        row = scr.row(y + k)
                        if not row.lstrip().startswith(("alpha", "beta", "gamma", "delta")):
                            break
                        self.assertEqual(len(row) - len(row.lstrip()) - x0, hang, (cols, line, row))
                    else:
                        pass
                    y += 1
                    while scr.row(y).lstrip().startswith(("alpha", "beta", "gamma", "delta")):
                        y += 1
                self.assertGreater(y, 7)
            saved = self.run_session(f"Hang{cols}.md", "\n".join(lines) + "\n", cols, script)
            self.assertEqual(saved, "\n".join(lines) + "\n")

    def test_quoted_before_after_at_40(self):
        def script(s, screen):
            scr = screen()
            x0, ys = self.rows_of(scr)
            self.assertGreater(len(ys), 3)
            self.assertEqual([scr.row(y).strip() for y in ys[:3]], [
                "- w00 w01 w02 w03 w04 w05 w06 w07", "w08 w09 w10 w11 w12 w13 w14 w15",
                "w16 w17 w18 w19 w20 w21 w22 w23"])
            self.assertEqual([len(scr.row(y)) - len(scr.row(y).lstrip()) - x0 for y in ys[:3]], [0, 2, 2])
        self.run_session("Show40.md", self.ITEM + "\n", 40, script)

    def test_typing_at_end_goes_where_the_cursor_is(self):
        for cols in (40, 100):
            def script(s, screen):
                s.keys(b"\x05ZQ", 0.5)
                scr = screen()
                self.assertEqual(scr.row(scr.y)[:scr.x][-2:], "ZQ", (cols, scr.y, scr.x))
                self.assertEqual(scr.row(scr.y)[scr.x:], "")
                x0, ys = self.rows_of(scr)
                self.assertEqual(scr.y, next(y for y in reversed(ys)))
                s.keys(b"\x13", 0.5)
            saved = self.run_session(f"Type{cols}.md", self.ITEM + "\ntail\n", cols, script)
            self.assertEqual(saved, self.ITEM + "ZQ\ntail\n")

    def index_at(self, scr, y, x, x0, ys):
        """Index in ITEM of the character drawn at screen (y, x)."""
        row = scr.row(y)
        start = x0 if y == ys[0] else len(row) - len(row.lstrip())
        return self.ITEM.index(row[start:]) + (x - start)

    def test_up_down_keep_the_visual_column(self):
        for cols in (40, 100):
            def script(s, screen):
                scr = screen()
                x0, ys = self.rows_of(scr)
                col = x0 + 12
                s.keys(f"\x1b[<0;{col + 1};{ys[0] + 1}M\x1b[<0;{col + 1};{ys[0] + 1}m".encode(), 0.5)
                scr = screen()
                self.assertEqual((scr.y, scr.x), (ys[0], col))
                for y in ys[1:3]:
                    s.keys(b"\x1b[B", 0.4)
                    scr = screen()
                    self.assertEqual((scr.y, scr.x), (y, col), cols)
                s.keys(b"\x1b[A", 0.4)
                scr = screen()
                self.assertEqual((scr.y, scr.x), (ys[1], col), cols)
                s.keys(b"!\x13", 0.5)
                scr = screen()
                self.assertEqual(scr.row(scr.y)[scr.x - 1], "!")
            saved = self.run_session(f"Updown{cols}.md", self.ITEM + "\ntail\n", cols, script)
            self.assertEqual(saved.replace("!", ""), self.ITEM + "\ntail\n")
            self.assertEqual(saved.count("!"), 1)

    def test_click_on_continuation_row(self):
        for cols in (40, 100):
            where = {}

            def script(s, screen):
                scr = screen()
                x0, ys = self.rows_of(scr)
                y, x = ys[2], x0 + 9
                where["idx"] = self.index_at(scr, y, x, x0, ys)
                s.keys(f"\x1b[<0;{x + 1};{y + 1}M\x1b[<0;{x + 1};{y + 1}m".encode(), 0.5)
                scr = screen()
                self.assertEqual((scr.y, scr.x), (y, x))
                s.keys(b"!\x13", 0.5)
            saved = self.run_session(f"Click{cols}.md", self.ITEM + "\ntail\n", cols, script)
            i = where["idx"]
            self.assertEqual(saved, self.ITEM[:i] + "!" + self.ITEM[i:] + "\ntail\n", cols)

    def test_click_in_the_indent_goes_to_row_start(self):
        where = {}

        def script(s, screen):
            scr = screen()
            x0, ys = self.rows_of(scr)
            row = scr.row(ys[1])
            where["idx"] = self.ITEM.index(row.lstrip())
            s.keys(f"\x1b[<0;{x0 + 1};{ys[1] + 1}M\x1b[<0;{x0 + 1};{ys[1] + 1}m".encode(), 0.5)
            s.keys(b"!\x13", 0.5)
        saved = self.run_session("Gap.md", self.ITEM + "\n", 40, script)
        i = where["idx"]
        self.assertEqual(saved, self.ITEM[:i] + "!" + self.ITEM[i:] + "\n")

    def test_drag_select_across_continuation_rows(self):
        where = {}

        def script(s, screen):
            scr = screen()
            x0, ys = self.rows_of(scr)
            a, b = (ys[0], x0 + 6), (ys[2], x0 + 6)
            where["a"] = self.index_at(scr, a[0], a[1], x0, ys)
            where["b"] = self.index_at(scr, b[0], b[1], x0, ys)
            s.keys(f"\x1b[<0;{a[1] + 1};{a[0] + 1}M\x1b[<32;{b[1] + 1};{b[0] + 1}M\x1b[<0;{b[1] + 1};{b[0] + 1}m".encode(), 0.5)
            s.keys(b"!\x13", 0.5)
        saved = self.run_session("Drag.md", self.ITEM + "\n", 40, script)
        self.assertEqual(saved, self.ITEM[:where["a"]] + "!" + self.ITEM[where["b"]:] + "\n")


class ScanSpeedTests(unittest.TestCase):
    """The incremental case index equals a full rebuild, and the light reader equals Buffer."""

    NAMES = ["Donoghue v Stevenson [1932] AC 562", "Caparo Industries plc v Dickman [1990] 2 AC 605",
             "Caparo Industries plc v Dickman [1990] 1 AC 605", "Re Polemis [1921] 3 KB 560",
             "Bolton v Stone [1951] AC 850", "Hedley Byrne v Heller", "Rylands v Fletcher (1868) LR 3 HL 330"]

    def setUp(self):
        self.saved = lawnotes.NOTES_DIR
        self.dir = tempfile.mkdtemp(dir=TMP)
        lawnotes.NOTES_DIR = os.path.join(self.dir, "notes")
        os.makedirs(lawnotes.NOTES_DIR)
        self.clock = 1_000_000.0
        self.tick = 0
        self.addCleanup(setattr, lawnotes, "NOTES_DIR", self.saved)

    def write(self, rel, lines):
        path = os.path.join(lawnotes.NOTES_DIR, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        self.tick += 1
        os.utime(path, (1_500_000_000 + self.tick, 1_500_000_000 + self.tick))  # a distinct stamp each time
        return path

    def app(self, buf):
        app = lawnotes.App.__new__(lawnotes.App)
        app._cases = (0.0, None, None)
        app._case_scans = {}
        app.buf = buf
        app.buffers = lambda: [(None, app.buf)]
        return app

    def entries(self, app):
        self.clock += 10  # past the five-second limit on re-listing the folder
        with patch.object(lawnotes.time, "time", return_value=self.clock):
            return app.case_entries()

    @staticmethod
    def shape(entries):
        return [(label, c["name"], c["cite"], c["best_cite"], list(c["cites"].items()), c["hits"])
                for label, c in entries]

    def same_as_rebuild(self, app):
        got = self.shape(self.entries(app))
        fresh = self.app(app.buf)
        self.assertEqual(got, self.shape(self.entries(fresh)))
        return got

    def test_edit_open_buffer_disk_change_delete_and_add(self):
        a = self.write("Tort/A.md", [self.NAMES[0], "text"])
        b = self.write("Tort/B.md", [self.NAMES[1], self.NAMES[3]])
        self.write("C.md", [self.NAMES[0] + " again"])
        buf = lawnotes.Buffer(a)
        app = self.app(buf)
        before = self.same_as_rebuild(app)
        buf.lines.append("See " + self.NAMES[4])
        buf.version += 1
        after = self.same_as_rebuild(app)
        self.assertNotEqual(before, after)
        self.write("Tort/B.md", [self.NAMES[2], "Re Polemis"])
        self.same_as_rebuild(app)
        os.remove(b)
        self.same_as_rebuild(app)
        self.write("New.md", [self.NAMES[5], self.NAMES[0]])
        self.assertTrue(any("Hedley" in label for label, *_ in self.same_as_rebuild(app)))

    def test_open_note_outside_the_folder_and_unsaved_text(self):
        self.write("In.md", [self.NAMES[0]])
        outside = os.path.join(self.dir, "Outside.md")
        buf = lawnotes.Buffer(outside)
        buf.lines = [self.NAMES[4]]
        buf.version += 1
        app = self.app(buf)
        got = self.same_as_rebuild(app)
        self.assertEqual(got[0][1], "Bolton v Stone")
        buf.lines = [self.NAMES[5]]
        buf.version += 1
        self.assertTrue(any(name == "Hedley Byrne v Heller" for _, name, *_ in self.same_as_rebuild(app)))

    def test_unchanged_notes_are_not_read_again(self):
        for i in range(5):
            self.write(f"N{i}.md", [self.NAMES[i % len(self.NAMES)]])
        buf = lawnotes.Buffer(self.write("Open.md", [self.NAMES[0]]))
        app = self.app(buf)
        self.entries(app)
        reads = []
        real = lawnotes.read_note

        def counting(path):
            reads.append(path)
            return real(path)

        with patch.object(lawnotes, "read_note", counting):
            buf.lines.append(self.NAMES[3])
            buf.version += 1
            self.entries(app)
            self.assertEqual(reads, [])
            changed = self.write("N2.md", [self.NAMES[6]])
            self.entries(app)
            self.assertEqual(reads, [changed])

    def test_random_steps_equal_a_full_rebuild(self):
        import random
        rng = random.Random(1110)
        for d in ("Tort", "Contract", ""):
            for i in range(4):
                self.write(os.path.join(d, f"N{i}.md"), [rng.choice(self.NAMES) for _ in range(rng.randint(0, 3))])
        buf = lawnotes.Buffer(self.write("Tort/N0.md", ["start"]))
        app = self.app(buf)
        for step in range(48):
            action = rng.choice(["edit", "modify", "add", "delete", "switch", "nothing"])
            files = [os.path.join(r, f) for r, _, fs in os.walk(lawnotes.NOTES_DIR) for f in fs]
            if action == "edit":
                buf.lines.insert(rng.randint(0, len(buf.lines)), rng.choice(self.NAMES + ["plain"]))
                buf.version += 1
            elif action == "modify" and files:
                path = rng.choice(files)
                self.write(os.path.relpath(path, lawnotes.NOTES_DIR),
                           [rng.choice(self.NAMES + ["plain"]) for _ in range(rng.randint(0, 4))])
            elif action == "add":
                self.write(f"Added/{step}.md", [rng.choice(self.NAMES) for _ in range(rng.randint(1, 3))])
            elif action == "delete" and len(files) > 2:
                victim = rng.choice([p for p in files if os.path.realpath(p) != os.path.realpath(buf.path)])
                os.remove(victim)
            elif action == "switch" and files:
                app.buf = buf = lawnotes.Buffer(rng.choice(files))
            self.same_as_rebuild(app)

    def test_light_reader_equals_buffer(self):
        samples = {
            "bom.md": b"\xef\xbb\xbfDonoghue v Stevenson\nline\n",
            "cp1252.md": "caf\N{LATIN SMALL LETTER E WITH ACUTE} \N{LEFT DOUBLE QUOTATION MARK}q\N{EM DASH}\n".encode("cp1252"),
            "latin.md": b"caf\xe9 \x81\n",
            "crlf.md": b"one\r\ntwo\rthree\r\n\r\n",
            "tabs.md": b"\tindented\n a\tb\n",
            "control.md": b"bell\x07 nul\x00 del\x7f end\n",
            "empty.md": b"",
            "blank.md": b"\n\n",
            "nonl.md": b"no newline",
        }
        for name, data in samples.items():
            path = os.path.join(self.dir, name)
            with open(path, "wb") as f:
                f.write(data)
            buf = lawnotes.Buffer(path)
            lines, note, mtime = lawnotes.read_note(path)
            self.assertEqual(lines, buf.lines, name)
            self.assertEqual(note, buf.note, name)
            self.assertEqual(mtime, buf.disk_mtime, name)


class KeyTableTests(unittest.TestCase):
    TOP = "┌" + "─" * 44 + "┐"
    BOTTOM = "└" + "─" * 44 + "┘"
    LINE = "├" + "─" * 44 + "┤"
    # The rows of today's right-click menu, as drawn (label left, shortcut right).
    UNDO_REDO = [" Undo                                    ^Z ", " Redo                                    ^Y ", LINE]
    SPLITS = [" Split side by side                Option+D ", " Split one above the other   Option+Shift+D "]
    PANES = [" Next pane                         Option+O ", " Close this pane                   Option+W "]
    NOTES = [" Replace…                          Option+R ", " Revision cards…                   Option+C ",
             " Open to-dos…                      Option+J ", " Check OSCOLA…                     Option+K "]
    TAIL = [" Abbreviations…                    Option+A ", " Export…                           Option+E ",
            " Themes…                           Option+T ", BOTTOM]
    PLAIN = [TOP, " Paste                                   ^V ", " Select word                   double-click ",
             " Highlight word                    Option+H ", LINE] + UNDO_REDO + SPLITS
    LINKS = " Notes linking here                Option+L "
    EXAM = " Exam…                             Option+X "

    def menu(self, selected=False, panes=1, exam=None, link=None, pick=0):
        """Open the right-click menu on a bare App: the rows it draws, and the keys the pick-th choice queues."""
        app = lawnotes.App.__new__(lawnotes.App)
        app.buf = lawnotes.Buffer(os.path.join(TMP, "key-table.md"))
        app.buf.lines = ["hello world"]
        app.pane = lawnotes.Pane()
        app.pane.exam = exam
        app.queued, app.anchor = [], None
        app.selection = lambda: selected
        app.panes = lambda: [None] * panes
        app.link_at = lambda: link
        app.misspelt = lambda line: []
        app.scr = mock.Mock(getmaxyx=lambda: (40, 100))
        app.A = {"bar": 0, "key": 1}
        drawn = []
        app.draw = drawn.clear
        app.refresh = lambda: None
        app.put = lambda y, x, text, attr=0: drawn.append(text)
        keys = iter([lawnotes.curses.KEY_DOWN] * pick + ["\n"])
        app.get_key = lambda: next(keys)
        app.normalise = lambda key: key
        with mock.patch("curses.curs_set"):
            app.context_menu(5, 5)
        return [row for row in drawn if row != "│"], app.queued

    def test_every_command_names_a_real_method(self):
        for c in lawnotes.COMMANDS:
            if c.method:
                self.assertTrue(callable(getattr(lawnotes.App, c.method, None)), c)

    def test_no_key_appears_twice(self):
        keys = [key for c in lawnotes.COMMANDS for key in c.keys]
        self.assertEqual(sorted(map(repr, keys)), sorted(map(repr, set(keys))))

    def test_keys_call_their_methods(self):
        app = lawnotes.App.__new__(lawnotes.App)
        for key, method, args in [("\x16", "paste_clipboard", ()), (lawnotes.curses.KEY_F9, "check_oscola", ()),
                                  ("split-down", "split", ("h",)), ("\x07", "show_help", ())]:
            with self.subTest(key=key):
                app.buf, app.anchor, app.cutting, app.flash = lawnotes.Buffer(os.path.join(TMP, "k.md")), None, False, 1
                app.normalise = lambda k: k
                with mock.patch.object(lawnotes.App, method) as called:
                    app._handle(key)
                called.assert_called_once_with(*args)

    def test_menu_with_nothing_selected(self):
        rows, _ = self.menu()
        self.assertEqual(rows, self.PLAIN + [self.LINE, self.LINKS] + self.NOTES + [self.EXAM] + self.TAIL)

    def test_menu_with_text_selected(self):
        rows, _ = self.menu(selected=((0, 0), (0, 5)))
        self.assertEqual(rows, [
            self.TOP, " Cut                                     ^X ", " Copy                                    ^C ",
            " Paste                                   ^V ", self.LINE,
            " Highlight                                = ", " Italic                                   * ",
            " Bold                                    ** ", self.LINE] + self.UNDO_REDO + self.SPLITS
            + [self.LINE, self.LINKS] + self.NOTES + [self.EXAM] + self.TAIL)

    def test_menu_with_two_panes(self):
        rows, _ = self.menu(panes=2)
        self.assertEqual(rows, self.PLAIN + self.PANES + [self.LINE, self.LINKS] + self.NOTES + [self.EXAM] + self.TAIL)

    def test_menu_while_an_exam_runs(self):
        rows, _ = self.menu(exam=object())
        self.assertEqual(rows, self.PLAIN + [self.LINE, self.LINKS] + self.NOTES
                         + [" Stop exam                         Option+X "] + self.TAIL)

    def test_menu_on_a_link(self):
        rows, _ = self.menu(link="Tort/Duty")
        self.assertEqual(rows, self.PLAIN + [self.LINE, " Open linked note                  Option+L "]
                         + self.NOTES + [self.EXAM] + self.TAIL)

    def test_menu_choices_queue_these_keys(self):
        every = [self.menu(panes=2, pick=i)[1] for i in (0, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17)]
        self.assertEqual(every, [
            ["\x16"], ["highlight"], ["\x1a"], ["\x19"], ["split-right"], ["split-down"], ["next-pane"], ["close-pane"],
            ["links"], ["replace"], ["cards"], ["todos"], ["oscola"], ["exam"], ["abbreviations"], ["export"],
            ["themes"]])
        selected = ((0, 0), (0, 5))
        self.assertEqual([self.menu(selected=selected, pick=i)[1] for i in range(6)],
                         [["\x18"], ["\x03"], ["\x16"], ["="], ["*"], ["*", "*"]])


class LaunchSafetyTests(unittest.TestCase):
    def test_report_note_esc_on_empty_folder_opens_draft_instead_of_quitting(self):
        notes_dir = os.path.join(tempfile.mkdtemp(dir=TMP), "empty-notes")
        os.makedirs(notes_dir, exist_ok=True)
        env = {"LAWNOTES_DIR": notes_dir, "LAWNOTES_REPORT_NOTE": "1"}
        s = Session(env=env, size=(30, 80))
        quit_ok = False
        try:
            screen = s.keys(b"\x1b", 0.6)
            # Wait past LONE_ESC_QUIET so Esc resolves, then ensure editor stays alive on draft.
            self.assertEqual(os.waitpid(s.pid, os.WNOHANG), (0, 0))
            self.assertEqual(os.listdir(notes_dir), [])
            # Typing dirties the draft and still keeps it in memory until saved or quit.
            screen = s.keys(b"Hello Contract", 0.4)
            self.assertEqual(os.listdir(notes_dir), [])
            self.assertIn("Hello Contract", screen)
            quit_ok = s.quit()
            self.assertTrue(quit_ok)
            # Quitting with edited content saves Untitled.md on disk.
            self.assertEqual(os.listdir(notes_dir), ["Untitled.md"])
            with open(os.path.join(notes_dir, "Untitled.md")) as fh:
                self.assertIn("Hello Contract", fh.read())
        finally:
            if not quit_ok:
                try:
                    if os.waitpid(s.pid, os.WNOHANG)[0] == 0:
                        os.kill(s.pid, 9)
                        os.waitpid(s.pid, 0)
                except ChildProcessError:
                    pass

    def test_report_note_ctrl_q_from_empty_picker_quits_cleanly(self):
        notes_dir = os.path.join(tempfile.mkdtemp(dir=TMP), "empty-notes-quit")
        os.makedirs(notes_dir, exist_ok=True)
        env = {"LAWNOTES_DIR": notes_dir, "LAWNOTES_REPORT_NOTE": "1"}
        s = Session(env=env, size=(30, 80))
        quit_ok = False
        try:
            quit_ok = s.quit()
            self.assertTrue(quit_ok)
            self.assertEqual(os.listdir(notes_dir), [])
        finally:
            if not quit_ok:
                try:
                    if os.waitpid(s.pid, os.WNOHANG)[0] == 0:
                        os.kill(s.pid, 9)
                        os.waitpid(s.pid, 0)
                except ChildProcessError:
                    pass


class CommandPaletteTests(unittest.TestCase):
    def test_palette_match_score_ranks_prefix_over_subsequence(self):
        s_prefix = lawnotes.palette_match_score("os", "OSCOLA check", "Study", "Option+K")
        s_sub = lawnotes.palette_match_score("os", "Close pane", "Panes", "Option+W")
        self.assertIsNotNone(s_prefix)
        self.assertIsNotNone(s_sub)
        self.assertGreater(s_prefix, s_sub)
        self.assertIsNone(lawnotes.palette_match_score("zzz", "OSCOLA check", "Study", "Option+K"))

    def test_option_p_opens_palette_filters_and_runs_oscola_check(self):
        notes_dir = os.path.join(tempfile.mkdtemp(dir=TMP), "palette-notes")
        os.makedirs(notes_dir, exist_ok=True)
        note = os.path.join(notes_dir, "Tort.md")
        with open(note, "w") as fh:
            fh.write("Donoghue v. Stevenson [1932] AC 562\n")
        s = Session(note, env={"LAWNOTES_DIR": notes_dir}, size=(35, 90))
        quit_ok = False
        try:
            screen = s.keys(b"\x1bp", 0.6)
            self.assertIn("Command palette", screen)
            screen = s.keys(b"oscola\r", 0.6)
            self.assertIn("Use v, not v.", screen)
            s.keys(b"\x1b", 0.5)
            quit_ok = s.quit()
            self.assertTrue(quit_ok)
        finally:
            if not quit_ok:
                try:
                    if os.waitpid(s.pid, os.WNOHANG)[0] == 0:
                        os.kill(s.pid, 9)
                        os.waitpid(s.pid, 0)
                except ChildProcessError:
                    pass


class TutorialTests(unittest.TestCase):
    def test_seed_tutorial_isolation_and_reset(self):
        fake_home = tempfile.mkdtemp(dir=TMP)
        primary = os.path.join(TMP, "primary-untouched")
        os.makedirs(primary, exist_ok=True)
        with mock.patch.dict(os.environ, {"HOME": fake_home}):
            tdir = lawnotes.seed_tutorial()
            self.assertTrue(tdir.startswith(fake_home))
            start_note = os.path.join(tdir, "Start Here — Tutorial.md")
            case_note = os.path.join(tdir, "Tort", "Donoghue v Stevenson.md")
            self.assertTrue(os.path.isfile(start_note))
            self.assertTrue(os.path.isfile(case_note))
            self.assertEqual(os.listdir(primary), [])

            with open(start_note, "a", encoding="utf-8") as fh:
                fh.write("\nUser scratchpad\n")
            lawnotes.seed_tutorial(reset=False)
            with open(start_note, encoding="utf-8") as fh:
                self.assertIn("User scratchpad", fh.read())

            lawnotes.seed_tutorial(reset=True)
            with open(start_note, encoding="utf-8") as fh:
                self.assertNotIn("User scratchpad", fh.read())

    def test_tutorial_tracker_steps_and_completion_banner(self):
        tracker = lawnotes.TutorialTracker()
        self.assertEqual(tracker.progress(), (0, 7))
        self.assertIn("Tutorial [0/7]", tracker.banner())
        tracker.observe("a", lines=["[[Tort/Donoghue v Stevenson]]"], cy=0, cx=5, edited=True)
        tracker.observe("\x0c")       # Outline
        tracker.observe("oscola")
        tracker.observe("split-right")
        tracker.observe("palette")
        tracker.observe("todos")
        self.assertEqual(tracker.progress(), (7, 7))
        self.assertIn("Tutorial complete (7/7)", tracker.banner())

    def test_cli_tutorial_session_runs_isolated_and_updates_banner(self):
        fake_home = tempfile.mkdtemp(dir=TMP)
        primary = os.path.join(tempfile.mkdtemp(dir=TMP), "primary-empty")
        os.makedirs(primary, exist_ok=True)
        env = {"HOME": fake_home, "LAWNOTES_DIR": primary}
        s = Session("--tutorial", env=env, size=(35, 95))
        quit_ok = False
        try:
            screen = s.out.decode(errors="replace")
            self.assertIn("Tutorial [0/7]", screen)
            self.assertIn("Duty of Care", screen)
            self.assertEqual(os.listdir(primary), [])
            screen = s.keys(b"x", 0.5)
            screen = s.repaint(0.5)
            self.assertIn("Tutorial [1/7]", screen)
            quit_ok = s.quit()
            self.assertTrue(quit_ok)
            self.assertEqual(os.listdir(primary), [])
        finally:
            if not quit_ok:
                try:
                    if os.waitpid(s.pid, os.WNOHANG)[0] == 0:
                        os.kill(s.pid, 9)
                        os.waitpid(s.pid, 0)
                except ChildProcessError:
                    pass


class WorkspaceTabsTests(unittest.TestCase):
    def _make_app(self, notes_dir):
        scr = mock.Mock(getmaxyx=lambda: (35, 100), getch=lambda: -1)
        with mock.patch("curses.has_colors", return_value=False), \
             mock.patch("curses.raw"), \
             mock.patch.object(lawnotes, "NOTES_DIR", notes_dir):
            app = lawnotes.App(scr)
        app.speller = None
        app.history.ok = False
        return app

    def test_tabs_lifecycle_pin_reorder_duplicate_close_and_osc7770(self):
        notes_dir = tempfile.mkdtemp(dir=TMP)
        a = os.path.join(notes_dir, "Alpha.md")
        b = os.path.join(notes_dir, "Beta.md")
        with open(a, "w") as fh:
            fh.write("# Alpha\nFirst line\n")
        with open(b, "w") as fh:
            fh.write("# Beta\nDonoghue v. Stevenson [1932] AC 562\n")

        session_file = os.path.join(TMP, "ws-session.json")
        with mock.patch.object(lawnotes, "NOTES_DIR", notes_dir), \
             mock.patch.object(lawnotes, "REPORT_TABS", True), \
             mock.patch.object(lawnotes, "SESSION_FILE", session_file), \
             mock.patch.object(lawnotes, "POSITIONS_FILE", os.path.join(TMP, "pos.json")):
            app = self._make_app(notes_dir)
            app.open(a)
            self.assertEqual(len(app.tabs), 1)
            self.assertTrue(app.new_tab(b))
            self.assertEqual(len(app.tabs), 2)
            self.assertEqual(app.tab_index, 1)

            # Dirty edit on Alpha autosaves when close_others closes Alpha's only open tab
            app.switch_tab(app.tabs[0].id)
            app.buf.insert("Alpha rule")
            self.assertTrue(app.buf.dirty)
            app.switch_tab(app.tabs[1].id)

            # Dirty edit on Beta stays live across pin + duplicate
            app.buf.insert("Extra rule")
            self.assertTrue(app.buf.dirty)

            # Pin Beta -> moves before Alpha
            app.pin_tab()
            self.assertEqual([t.pinned for t in app.tabs], [True, False])
            self.assertEqual(os.path.realpath(app.buf.path), os.path.realpath(b))

            # Duplicate Beta -> now 3 tabs (Beta pinned, Beta duplicate unpinned, Alpha unpinned)
            self.assertTrue(app.duplicate_tab())
            self.assertEqual(len(app.tabs), 3)

            # Reorder unpinned tabs (index 2 -> index 1)
            last_id = app.tabs[2].id
            app.reorder_tab(last_id, 1)
            self.assertEqual(app.tabs[1].id, last_id)

            # OSC 7770 output contains expected fields and OSCOLA count
            out = io.StringIO()
            with mock.patch("sys.stdout", out):
                app.report_tabs(note=True)
            raw = out.getvalue()
            self.assertIn("\x1b]7770;", raw)
            payload = json.loads(raw.split("\x1b]7770;", 1)[1].split("\x07", 1)[0])
            self.assertEqual(len(payload["tabs"]), 3)
            beta_entries = [t for t in payload["tabs"] if t["title"] == "Beta"]
            self.assertTrue(all(t["oscola_count"] >= 1 for t in beta_entries))
            self.assertTrue(any(t["pinned"] for t in beta_entries))

            # Session inbox command: switch_tab + close_others (pinned Beta survives; Alpha closes & autosaves)
            with open(session_file, "w") as fh:
                fh.write(json.dumps({"cmd": "switch_tab", "id": app.tabs[1].id}) + "\n")
                fh.write(json.dumps({"cmd": "close_others", "id": app.tabs[1].id}) + "\n")
            app.check_inbox()
            self.assertEqual(len(app.tabs), 2)
            self.assertTrue(any(t.pinned for t in app.tabs))
            with open(a) as fh:
                self.assertIn("Alpha rule", fh.read())

            # Close active duplicate tab (pinned Beta remains open and keeps unsaved Beta edits)
            self.assertTrue(app.close_tab())
            self.assertEqual(len(app.tabs), 1)
            self.assertTrue(app.buf.dirty)
            self.assertTrue(app.safe_save())
            with open(b) as fh:
                self.assertIn("Extra rule", fh.read())

    def test_report_tabs_and_session_commands_work_end_to_end_in_pty(self):
        notes_dir = tempfile.mkdtemp(dir=TMP)
        a = os.path.join(notes_dir, "One.md")
        b = os.path.join(notes_dir, "Two.md")
        with open(a, "w") as fh:
            fh.write("# One\nDuty body\n")
        with open(b, "w") as fh:
            fh.write("# Two\nContract body\n")
        sess_file = os.path.join(TMP, "pty-session.json")
        env = {"LAWNOTES_DIR": notes_dir, "LAWNOTES_REPORT_NOTE": "1",
               "LAWNOTES_REPORT_TABS": "1", "LAWNOTES_SESSION": sess_file}
        s = Session(a, env=env, size=(30, 85))
        quit_ok = False
        try:
            self.assertIn(b"\x1b]7770;", s.out)
            with open(sess_file, "w") as fh:
                json.dump({"cmd": "open", "path": b, "new_tab": True}, fh)
            os.kill(s.pid, lawnotes.signal.SIGUSR1)
            screen = s.repaint(0.8)
            self.assertIn("Contract body", screen)
            self.assertEqual(s.out.count(b"\x1b]7770;") >= 2, True)
            quit_ok = s.quit()
            self.assertTrue(quit_ok)
        finally:
            if not quit_ok:
                try:
                    if os.waitpid(s.pid, os.WNOHANG)[0] == 0:
                        os.kill(s.pid, 9)
                        os.waitpid(s.pid, 0)
                except ChildProcessError:
                    pass


class LegalStudyTests(unittest.TestCase):
    """Footnote guard, Authority Hub & Matrix, IRAC checker, and Attack-Sheet condenser."""

    def _make_app(self, notes_dir):
        scr = mock.Mock(getmaxyx=lambda: (35, 100), getch=lambda: -1)
        with mock.patch("curses.has_colors", return_value=False), \
             mock.patch("curses.raw"), \
             mock.patch.object(lawnotes, "NOTES_DIR", notes_dir):
            app = lawnotes.App(scr)
        app.speller = None
        app.history.ok = False
        return app

    def test_insert_footnote_and_renumber_updates_refs_defs_and_cross_refs(self):
        notes_dir = tempfile.mkdtemp(dir=TMP)
        note = os.path.join(notes_dir, "Essay.md")
        with open(note, "w") as fh:
            fh.write("# Essay\nFirst point.\nSecond point.\n")
        with mock.patch.object(lawnotes, "NOTES_DIR", notes_dir), \
             mock.patch.object(lawnotes, "POSITIONS_FILE", os.path.join(TMP, "pos.json")):
            app = self._make_app(notes_dir)
            app.open(note)
            app.buf.cy, app.buf.cx = 1, len("First point.")
            app.insert_footnote()
            self.assertEqual(app.buf.lines[1], "First point.[^1]")
            self.assertEqual(app.buf.lines[-1], "[^1]: ")
            self.assertEqual(app.buf.cy, len(app.buf.lines) - 1)
            app.buf.lines[app.buf.cy] += "Donoghue v Stevenson [1932] AC 562."

            app.buf.cy, app.buf.cx = 2, len("Second point.")
            app.insert_footnote()
            self.assertEqual(app.buf.lines[2], "Second point.[^2]")
            self.assertEqual(app.buf.lines[-1], "[^2]: ")

        raw_lines = [
            "Alpha[^5] then Beta[^2].",
            "",
            "[^2]: Carlill v Carbolic Smoke Ball Co [1893] 1 QB 256.",
            "[^5]: Donoghue v Stevenson [1932] AC 562; see (n 2) and later note.",
        ]
        renumbered, mapping = lawnotes.renumber_footnotes(raw_lines)
        self.assertEqual(mapping, {5: 1, 2: 2})
        self.assertEqual(renumbered[0], "Alpha[^1] then Beta[^2].")
        self.assertEqual(renumbered[2], "[^1]: Donoghue v Stevenson [1932] AC 562; see (n 2) and later note.")
        self.assertEqual(renumbered[3], "[^2]: Carlill v Carbolic Smoke Ball Co [1893] 1 QB 256.")

        with mock.patch.object(lawnotes, "NOTES_DIR", notes_dir), \
             mock.patch.object(lawnotes, "POSITIONS_FILE", os.path.join(TMP, "pos.json")):
            app = self._make_app(notes_dir)
            app.open(note)
            app.buf.lines = list(raw_lines)
            app.renumber_note_footnotes()
            self.assertEqual(app.buf.lines[0], "Alpha[^1] then Beta[^2].")
            app.buf.undo()
            self.assertEqual(app.buf.lines[0], "Alpha[^5] then Beta[^2].")

    def test_oscola_ibid_and_footnote_cross_reference_guards(self):
        # Preserve OscolaTests standalone-definition behaviour
        self.assertEqual(lawnotes.oscola_issues(["[^1]: Donoghue v Stevenson [1932] AC 562."]), [])
        self.assertEqual(lawnotes.oscola_issues(["[^2]: ‘ibid.’"]), [])

        issues = lawnotes.oscola_issues([
            "Point A[^1], point B[^2], missing[^3], point C[^5].",
            "",
            "[^1]: ibid 565.",
            "[^2]: Ibid.",
            "[^4]: Orphan ref to (n 9) and forward (n 5).",
            "[^5]: Later note.",
        ])
        msgs = [m[3] for m in issues]
        self.assertIn("Cannot use ibid in footnote 1", msgs)
        self.assertIn("Missing definition for footnote [^3]", msgs)
        self.assertIn("Unused footnote definition [^4]", msgs)
        self.assertIn("Broken footnote cross-reference (n 9)", msgs)
        self.assertIn("Cross-reference (n 5) should point to an earlier footnote", msgs)

        ambig = lawnotes.oscola_issues([
            "One[^1], two[^2].",
            "",
            "[^1]: Donoghue v Stevenson [1932] AC 562; Caparo Industries plc v Dickman [1990] 2 AC 605.",
            "[^2]: ibid.",
        ])
        self.assertTrue(any("Ambiguous ibid" in m[3] for m in ambig))

    def test_authority_hub_matrix_statute_index_and_implicit_backlinks(self):
        notes_dir = tempfile.mkdtemp(dir=TMP)
        donoghue = os.path.join(notes_dir, "Donoghue v Stevenson.md")
        other = os.path.join(notes_dir, "Negligence.md")
        with open(donoghue, "w") as fh:
            fh.write("# Donoghue v Stevenson\nEstablished neighbour principle.\n")
        with open(other, "w") as fh:
            fh.write("# Duty of Care\nUnder Human Rights Act 1998, see Donoghue v Stevenson [1932] AC 562.\n")

        with open(donoghue) as fh1, open(other) as fh2:
            notes = [
                (donoghue, "Donoghue v Stevenson.md", fh1.read().splitlines()),
                (other, "Negligence.md", fh2.read().splitlines()),
            ]
        hub = lawnotes.authority_hub_entries(notes)
        self.assertEqual([c["name"] for c in hub["cases"]], ["Donoghue v Stevenson"])
        self.assertEqual(hub["cases"][0]["cite"], "[1932] AC 562")
        self.assertEqual([s["name"] for s in hub["statutes"]], ["Human Rights Act 1998"])

        md = lawnotes.authority_matrix_markdown(notes)
        self.assertIn("| Donoghue v Stevenson | [1932] AC 562 | Donoghue v Stevenson.md, Negligence.md | 2 |", md)
        self.assertIn("| Human Rights Act 1998 | Negligence.md | 1 |", md)

        with mock.patch.object(lawnotes, "NOTES_DIR", notes_dir), \
             mock.patch.object(lawnotes, "POSITIONS_FILE", os.path.join(TMP, "pos.json")):
            app = self._make_app(notes_dir)
            app.open(donoghue)
            picked_index_titles = []

            def fake_pick_index(title, build, *args, **kwargs):
                picked_index_titles.extend(lbl for lbl, _ in build(""))
                return None

            with mock.patch.object(app, "pick", side_effect=fake_pick_index):
                app.case_index()
            self.assertTrue(any("[Statute] Human Rights Act 1998" in t for t in picked_index_titles))
            self.assertTrue(any("Donoghue v Stevenson" in t for t in picked_index_titles))

            picked_backlinks = []

            def fake_pick_links(title, build, *args, **kwargs):
                picked_backlinks.extend(lbl for lbl, _ in build(""))
                return None

            with mock.patch.object(app, "pick", side_effect=fake_pick_links):
                app.backlinks()
            self.assertTrue(any("[implicit] Negligence.md:2" in t for t in picked_backlinks))

    def test_irac_checker_detects_missing_empty_uncited_and_brief_sections(self):
        self.assertEqual(lawnotes.irac_issues(["# Lecture Notes", "Plain prose only."]), [])
        clean_irac = [
            "## Problem 1",
            "### Issue",
            "- Whether Alex owes Sam a duty of care.",
            "### Rule",
            "- Under Donoghue v Stevenson [1932] AC 562, a neighbour is owed reasonable care.",
            "### Application",
            "- Alex foresaw physical injury to Sam when selling defective ginger beer.",
            "### Conclusion",
            "- Therefore Alex owes a duty of care.",
        ]
        self.assertEqual(lawnotes.irac_issues(clean_irac), [])

        flawed = [
            "## Problem 1",
            "### Issue",
            "- ",
            "### Rule",
            "- Reasonable care must always be taken.",
            "### Application",
            "- Briefly yes.",
        ]
        msgs = [m[3] for m in lawnotes.irac_issues(flawed)]
        self.assertIn("Missing Conclusion section", msgs)
        self.assertIn("Empty Issue section", msgs)
        self.assertIn("Rule section cites no case or statute", msgs)
        self.assertIn("Application section is too brief", msgs)

    def test_attack_sheet_condenser_and_cli_export(self):
        notes_dir = tempfile.mkdtemp(dir=TMP)
        tort_dir = os.path.join(notes_dir, "Tort")
        os.makedirs(tort_dir)
        duty = os.path.join(tort_dir, "Duty.md")
        with open(duty, "w") as fh:
            fh.write(
                "# Duty of Care\n"
                "- **Ratio:** Foreseeability and proximity create ==a duty of care==.\n"
                "- Donoghue v Stevenson [1932] AC 562 established the modern neighbour principle.\n"
                "- Human Rights Act 1998 informs public authority claims.\n"
            )
        export_dir = tempfile.mkdtemp(dir=TMP)
        with open(duty) as fh:
            duty_lines = fh.read().splitlines()
        md = lawnotes.condense_attack_sheet(
            [("Duty.md", duty_lines)],
            title="Tort Exam Attack Sheet",
        )
        self.assertIn("# Tort Exam Attack Sheet", md)
        self.assertIn("==a duty of care==", md)
        self.assertIn("Donoghue v Stevenson [1932] AC 562", md)
        self.assertIn("Human Rights Act 1998", md)

        env = dict(os.environ, LAWNOTES_DIR=notes_dir, LAWNOTES_EXPORT_DIR=export_dir,
                   LAWNOTES_NO_UPDATE="1", LAWNOTES_SPELL="0")
        proc = subprocess.run(
            [sys.executable, os.path.join(ROOT, "lawnotes.py"), "--attack-sheet", "Tort"],
            capture_output=True, text=True, env=env, check=True,
        )
        out_path = proc.stdout.strip()
        self.assertTrue(os.path.isfile(out_path))
        with open(out_path, encoding="utf-8") as fh:
            exported = fh.read()
        self.assertIn("# Tort Exam Attack Sheet", exported)
        self.assertIn("==a duty of care==", exported)


class ReviewRegressionTests(unittest.TestCase):
    def _make_app(self, notes_dir):
        scr = mock.Mock(getmaxyx=lambda: (35, 100), getch=lambda: -1)
        with mock.patch("curses.has_colors", return_value=False), \
             mock.patch("curses.raw"), \
             mock.patch.object(lawnotes, "NOTES_DIR", notes_dir):
            app = lawnotes.App(scr)
        app.speller = None
        app.history.ok = False
        return app

    def test_shutdown_from_new_tab_picker_saves_existing_dirty_tab(self):
        notes_dir = tempfile.mkdtemp(dir=TMP)
        alpha = os.path.join(notes_dir, "Alpha.md")
        with open(alpha, "w", encoding="utf-8") as fh:
            fh.write("# Alpha\ninitial\n")

        scr = mock.Mock(getmaxyx=lambda: (35, 100), getch=lambda: -1)
        app = self._make_app(notes_dir)

        def fake_open_picker(pane=None, defer_nav=False):
            # Trigger exit mid-picker while tab 1 is empty (app.buf is None) and tab 0 is dirty.
            app.tabs[0].pane.buf.lines = ["# Alpha", "edited before picker quit"]
            app.tabs[0].pane.buf.dirty = True
            raise SystemExit(0)

        # Have get_key raise after first loop? Better: invoke new_tab() inside first key handling!
        calls = {"n": 0}
        def fake_get_key():
            calls["n"] += 1
            return "NEW_TAB_NOW"

        def fake_handle(k):
            if k == "NEW_TAB_NOW":
                app.new_tab()
            return None

        with mock.patch.object(lawnotes, "NOTES_DIR", notes_dir), \
             mock.patch.object(lawnotes, "POSITIONS_FILE", os.path.join(TMP, "pos-picker.json")), \
             mock.patch.object(lawnotes, "RUNNING_FILE", os.path.join(TMP, "run-picker.json")), \
             mock.patch.object(app, "draw"), \
             mock.patch.object(app, "check_inbox"), \
             mock.patch.object(app, "get_key", fake_get_key), \
             mock.patch.object(app, "handle", fake_handle), \
             mock.patch.object(app, "open_picker", fake_open_picker):
            with self.assertRaises(SystemExit):
                app.run(alpha)
        with open(alpha, encoding="utf-8") as fh:
            self.assertIn("edited before picker quit", fh.read())

    def test_duplicate_unsaved_draft_shares_live_buffer(self):
        notes_dir = tempfile.mkdtemp(dir=TMP)
        draft = os.path.join(notes_dir, "UnsavedDraft.md")
        self.assertFalse(os.path.exists(draft))
        app = self._make_app(notes_dir)
        with mock.patch.object(lawnotes, "NOTES_DIR", notes_dir):
            app.open(draft)
            app.buf.lines = ["# Unsaved Draft", "live text in memory"]
            app.buf.dirty = True
            self.assertTrue(app.duplicate_tab())
        self.assertEqual(len(app.tabs), 2)
        self.assertIs(app.tabs[0].pane.buf, app.buf)
        app.store_view()
        self.assertIs(app.tabs[0].pane.buf, app.tabs[1].pane.buf)
        self.assertEqual(app.buf.lines, ["# Unsaved Draft", "live text in memory"])

        app2 = self._make_app(notes_dir)
        with mock.patch.object(lawnotes, "NOTES_DIR", notes_dir):
            app2.open_draft()
            app2.buf.lines = ["# Scratch", "unsaved draft note"]
            self.assertTrue(app2.duplicate_tab())
        self.assertEqual(len(app2.tabs), 2)
        app2.store_view()
        self.assertIs(app2.tabs[0].pane.buf, app2.tabs[1].pane.buf)
        self.assertFalse(os.path.exists(app2.buf.path))
        self.assertEqual(app2.buf.lines, ["# Scratch", "unsaved draft note"])

    def test_dual_simultaneous_recovery_files_do_not_collide_and_save_clears(self):
        base = tempfile.mkdtemp(dir=TMP)
        ro_dir = os.path.join(base, "notes")
        cache_dir = os.path.join(base, "cache")
        os.makedirs(ro_dir)
        note_a = os.path.join(ro_dir, "SameNameA.md")
        note_b = os.path.join(ro_dir, "SameNameB.md")
        with open(note_a, "w", encoding="utf-8") as fh:
            fh.write("# A\n")
        with open(note_b, "w", encoding="utf-8") as fh:
            fh.write("# B\n")
        app = self._make_app(ro_dir)
        with mock.patch.object(lawnotes, "NOTES_DIR", ro_dir), \
             mock.patch.object(lawnotes, "CACHE_DIR", cache_dir):
            app.open(note_a)
            app.buf.lines = ["# A", "dirty alpha"]
            app.buf.dirty = True
            app.new_tab(note_b)
            app.buf.lines = ["# B", "dirty beta"]
            app.buf.dirty = True
            os.chmod(note_a, 0o400)
            os.chmod(note_b, 0o400)
            os.chmod(ro_dir, 0o500)
            try:
                app.switch_tab(0)
                r0 = app.write_recovery()
                app.switch_tab(1)
                r1 = app.write_recovery()
                self.assertTrue(r0 and r1)
                rec_dir = os.path.join(cache_dir, "recovery")
                files = sorted(os.listdir(rec_dir))
                self.assertEqual(len(files), 2)
                joined = "\n".join(open(os.path.join(rec_dir, fn), encoding="utf-8").read() for fn in files)
                self.assertIn("dirty alpha", joined)
                self.assertIn("dirty beta", joined)
            finally:
                os.chmod(ro_dir, 0o700)
                os.chmod(note_a, 0o600)
                os.chmod(note_b, 0o600)
            self.assertIsNotNone(app.buf.recovery_path)
            self.assertTrue(app.safe_save())
            self.assertIsNone(app.buf.recovery_path)

    @staticmethod
    def _run_pty_and_quit(argv, env):
        import fcntl
        import termios
        pid, fd = pty.fork()
        if pid == 0:
            os.execve(argv[0], argv, env)
        try:
            fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
            out = b""
            deadline = time.monotonic() + 10
            saw_banner = False
            while time.monotonic() < deadline:
                if select.select([fd], [], [], 0.2)[0]:
                    try:
                        chunk = os.read(fd, 65536)
                    except OSError:
                        break
                    if not chunk:
                        break
                    out += chunk
                    if b"Tutorial" in out:
                        saw_banner = True
                elif saw_banner:
                    break
            os.write(fd, b"\x11")
            wait_end = time.monotonic() + 10
            while time.monotonic() < wait_end:
                got_pid, status = os.waitpid(pid, os.WNOHANG)
                if got_pid == pid:
                    return os.waitstatus_to_exitcode(status) if hasattr(os, "waitstatus_to_exitcode") else (status >> 8)
                if select.select([fd], [], [], 0.1)[0]:
                    try:
                        os.read(fd, 65536)
                    except OSError:
                        pass
            os.kill(pid, 9)
            os.waitpid(pid, 0)
            raise AssertionError("PTY child did not exit on Ctrl+Q; last output:\n" + out[-1000:].decode(errors="replace"))
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    def test_tutorial_isolation_and_symlink_safety(self):
        iso_home = tempfile.mkdtemp(dir=TMP)
        cfg_dir = os.path.join(iso_home, ".config", "lawnotes")
        cache_dir = os.path.join(iso_home, ".cache", "lawnotes")
        themes_dir = os.path.join(cache_dir, "themes")
        real_notes_dir = os.path.join(iso_home, "Law Notes")
        real_hist_dir = os.path.join(iso_home, "Library", "Application Support", "lawnotes", "history.git")
        os.makedirs(cfg_dir)
        os.makedirs(themes_dir)
        os.makedirs(real_notes_dir)
        os.makedirs(real_hist_dir)
        real_files = {
            os.path.join(cfg_dir, "settings.json"): '{"theme":"Real"}\n',
            os.path.join(cfg_dir, "revision.json"): '{"real":1}\n',
            os.path.join(cfg_dir, "positions.json"): '{"x":[1,1]}\n',
            os.path.join(cfg_dir, "running"): '{"pid":999999}\n',
            os.path.join(cfg_dir, "request"): '{"note":"Real"}\n',
            os.path.join(themes_dir, "custom.json"): '{"name":"Custom"}\n',
            os.path.join(cache_dir, "settings.json"): '{"theme":"CacheReal"}\n',
            os.path.join(cache_dir, "progress.json"): '{"card":{"box":2}}\n',
            os.path.join(real_notes_dir, "RealNote.md"): "# Real user note\nKEEP\n",
            os.path.join(real_hist_dir, "HEAD"): "ref: refs/heads/main\n",
        }
        for path, body in real_files.items():
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(body)

        env = {k: v for k, v in os.environ.items() if not k.startswith("LAWNOTES_")}
        env.update(HOME=iso_home, TERM="xterm-256color", LAWNOTES_NO_UPDATE="1", LAWNOTES_SPELL="0")
        rc = self._run_pty_and_quit([sys.executable, os.path.join(ROOT, "lawnotes.py"), "--tutorial"], env)
        self.assertEqual(rc, 0)

        for path, body in real_files.items():
            with open(path, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), body, path)

        # History(isolated=True) and write_running/clear_running under TUTORIAL_MODE must be no-ops.
        hist_dir = tempfile.mkdtemp(dir=TMP)
        bundle_dir = tempfile.mkdtemp(dir=TMP)
        with mock.patch.object(lawnotes, "HISTORY_DIR", hist_dir), \
             mock.patch.object(lawnotes, "HISTORY_BUNDLES", bundle_dir), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", True), \
             mock.patch.object(lawnotes, "RUNNING_FILE", os.path.join(cfg_dir, "running")):
            h = lawnotes.History(isolated=True)
            h.export_bundle()
            h.import_bundles()
            self.assertEqual(os.listdir(bundle_dir), [])
            lawnotes.write_running()
            lawnotes.clear_running()
            self.assertTrue(os.path.exists(os.path.join(cfg_dir, "running")))

        # Symlink attack inside tutorial_dir and tutorial sidecars must never escape into real files.
        tut_dir = tempfile.mkdtemp(dir=TMP)
        outside_dir = tempfile.mkdtemp(dir=TMP)
        outside = os.path.join(outside_dir, "tutorial-canary.txt")
        with open(outside, "w", encoding="utf-8") as fh:
            fh.write("KEEP")
        outside_md = os.path.join(outside_dir, "Outside.md")
        with open(outside_md, "w", encoding="utf-8") as fh:
            fh.write("# Outside\nKEEP_MD\n")
        first_rel = next(iter(lawnotes.TUTORIAL_NOTES))
        link_path = os.path.join(tut_dir, first_rel)
        os.makedirs(os.path.dirname(link_path), exist_ok=True)
        os.symlink(outside, link_path)
        sym_md = os.path.join(tut_dir, "Escaped.md")
        os.symlink(outside_md, sym_md)
        real_in_tut = os.path.join(tut_dir, "SafeNote.md")
        with open(real_in_tut, "w", encoding="utf-8") as fh:
            fh.write("# Safe\nok\n")
        bad_setting = os.path.join(tut_dir, ".lawnotes-settings.json")
        bad_progress = os.path.join(tut_dir, ".lawnotes-progress.json")
        bad_positions = os.path.join(tut_dir, ".lawnotes-positions.json")
        bad_abbr = os.path.join(tut_dir, "Abbreviations.md")
        for s_path in (bad_setting, bad_progress, bad_positions, bad_abbr):
            os.symlink(outside, s_path)
        tut_hist_sym = os.path.join(tut_dir, "history-link.git")
        os.symlink(real_hist_dir, tut_hist_sym)

        with mock.patch.object(lawnotes, "tutorial_dir", lambda: tut_dir), \
             mock.patch.object(lawnotes, "NOTES_DIR", tut_dir), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", True), \
             mock.patch.object(lawnotes, "SETTINGS_FILE", bad_setting), \
             mock.patch.object(lawnotes, "REVISION_FILE", bad_progress), \
             mock.patch.object(lawnotes, "POSITIONS_FILE", bad_positions), \
             mock.patch.object(lawnotes, "ABBREV_FILE", bad_abbr), \
             mock.patch.object(lawnotes, "HISTORY_DIR", tut_hist_sym), \
             mock.patch.object(lawnotes, "tutorial_history_dir", lambda: tut_hist_sym):
            with self.assertRaises(ValueError):
                lawnotes.seed_tutorial(reset=True)
            app_tut = self._make_app(tut_dir)
            listed_rels = [rel for _, rel, _ in app_tut.list_notes()]
            self.assertIn("SafeNote.md", listed_rels)
            self.assertNotIn("Escaped.md", listed_rels)
            app_tut.open(real_in_tut)
            app_tut.open(sym_md)
            self.assertEqual(os.path.realpath(app_tut.buf.path), os.path.realpath(real_in_tut))
            with self.assertRaises(PermissionError):
                lawnotes.Buffer(sym_md)
            swap_md = os.path.join(tut_dir, "SwapMe.md")
            with open(swap_md, "w", encoding="utf-8") as fh:
                fh.write("# Safe\n")
            buf_swap = lawnotes.Buffer(swap_md)
            os.unlink(swap_md)
            os.symlink(outside_md, swap_md)
            buf_swap.lines = ["# Hacked"]
            buf_swap.dirty = True
            with self.assertRaises(PermissionError):
                buf_swap.save()
            self.assertIsNone(lawnotes.session_note_path(sym_md))
            with self.assertRaises(PermissionError):
                lawnotes.save_setting("theme", "Evil")
            with self.assertRaises(PermissionError):
                lawnotes.save_progress({"k": {"box": 1, "at": 1.0}})
            app_tut.remember_position()
            app_tut.edit_abbreviations()
            h_bad = lawnotes.History(isolated=False)
            with self.assertRaises(PermissionError):
                h_bad.git("status")
        for canary in (outside, outside_md, os.path.join(real_hist_dir, "HEAD")):
            with open(canary, encoding="utf-8") as fh:
                self.assertIn("KEEP" if canary != os.path.join(real_hist_dir, "HEAD") else "refs/heads/main", fh.read())

    def test_installed_launcher_tutorial_reset_and_attack_sheet(self):
        home = tempfile.mkdtemp(dir=TMP)
        notes_dir = os.path.join(home, "Notes")
        export_dir = os.path.join(home, "Exports")
        tort_dir = os.path.join(notes_dir, "Tort")
        os.makedirs(tort_dir)
        os.makedirs(export_dir)
        with open(os.path.join(tort_dir, "Negligence.md"), "w", encoding="utf-8") as fh:
            fh.write("# Negligence\nRatio: Donoghue v Stevenson [1932] AC 562.\n==duty of care==\n")
        env = {k: v for k, v in os.environ.items() if not k.startswith("LAWNOTES_")}
        env.update(HOME=home, LAWNOTES_DIR=notes_dir, LAWNOTES_EXPORT_DIR=export_dir,
                   LAWNOTES_NO_UPDATE="1", LAWNOTES_SPELL="0")
        r = subprocess.run(
            [sys.executable, os.path.join(ROOT, "lawnotes"), "--attack-sheet", "Tort"],
            env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        exported_files = os.listdir(export_dir)
        self.assertTrue(any("Attack Sheet" in fn for fn in exported_files), exported_files)

        # Verify `lawnotes --tutorial --reset` re-seeds modified tutorial content in isolated HOME.
        env_tut = {**env, "TERM": "xterm-256color"}
        self.assertEqual(self._run_pty_and_quit([sys.executable, os.path.join(ROOT, "lawnotes"), "--tutorial", "--reset"], env_tut), 0)

        tut_note = os.path.join(home, "Library", "Application Support", "lawnotes", "tutorial", next(iter(lawnotes.TUTORIAL_NOTES)))
        with open(tut_note, "w", encoding="utf-8") as fh:
            fh.write("TAMPERED")
        self.assertEqual(self._run_pty_and_quit([sys.executable, os.path.join(ROOT, "lawnotes"), "--tutorial", "--reset"], env_tut), 0)
        with open(tut_note, encoding="utf-8") as fh:
            self.assertNotEqual(fh.read(), "TAMPERED")

    def test_footnote_checked_edge_cases_and_insert_fence_ignoring(self):
        lines = [
            "Intro[^4], see footnote 4 and note 2, escaped \\[^4] and cross (n 2).",
            "~~~markdown",
            "Code[^99]",
            "[^99]: code def",
            "~~~",
            "",
            "    indented[^88]",
            "Next[^2].",
            "",
            "[^4]: 1. First list item",
            "",
            "        codeblock[^77]",
            "",
            "    - nested bullet referencing[^2]",
            "    continued after blank line",
            "[^2]: Second body",
            "```",
            "FenceImmediatelyAfterDef[^66]",
            "```",
            "AfterFence[^5].",
            "[^5]: Third body",
        ]
        out, mapping, err = lawnotes.renumber_footnotes_checked(lines)
        self.assertIsNone(err)
        self.assertEqual(mapping, {4: 1, 2: 2, 5: 3})
        self.assertEqual(out[0], "Intro[^1], see footnote 1 and note 2, escaped \\[^4] and cross (n 2).")
        self.assertEqual(out[2], "Code[^99]")
        self.assertEqual(out[3], "[^99]: code def")
        self.assertEqual(out[6], "    indented[^88]")
        self.assertEqual(out[7], "Next[^2].")
        self.assertIn("[^1]: 1. First list item", out)
        self.assertIn("    - nested bullet referencing[^2]", out)
        self.assertIn("        codeblock[^77]", out)
        self.assertIn("    continued after blank line", out)
        self.assertIn("FenceImmediatelyAfterDef[^66]", out)
        self.assertIn("AfterFence[^3].", out)

        # Duplicate definitions rejected cleanly
        # Top-level list continuation + nested bullet outside footnote stays unmasked (Opus P1-1)
        list_doc = [
            "- Item[^4]",
            "",
            "    continuation[^2]",
            "  - nested[^4]",
            "",
            "[^4]: Four",
            "[^2]: Two",
        ]
        out_l, map_l, err_l = lawnotes.renumber_footnotes_checked(list_doc)
        self.assertIsNone(err_l)
        self.assertEqual(map_l, {4: 1, 2: 2})
        self.assertEqual(out_l[2], "    continuation[^2]")
        self.assertEqual(out_l[3], "  - nested[^1]")

        dup = ["A[^1]", "[^1]: one", "[^1]: dup"]
        out_d, map_d, err_d = lawnotes.renumber_footnotes_checked(dup)
        self.assertIsNotNone(err_d)
        self.assertEqual(map_d, {})
        self.assertEqual(out_d, dup)

        # Unresolved ref / (n X) rejected
        _, _, err_u = lawnotes.renumber_footnotes_checked(["Text (n 9)", "A[^2]", "[^2]: ok"])
        self.assertIsNotNone(err_u)

        # Ambiguous plural footnote range / list rejected
        for plural in (["See footnotes 2-4.", "A[^2]", "[^2]: ok"], ["As in notes 2 and 4.", "A[^2]", "[^2]: ok"]):
            out_p, map_p, err_p = lawnotes.renumber_footnotes_checked(plural)
            self.assertIsNotNone(err_p, plural)
            self.assertEqual(map_p, {})
            self.assertEqual(out_p, plural)

        # Ibid antecedent shift rejected
        ibid_lines = [
            "Second added[^5] and first[^2].",
            "",
            "[^2]: Case One",
            "[^5]: ibid",
        ]
        _, _, err_ib = lawnotes.renumber_footnotes_checked(ibid_lines)
        self.assertIsNotNone(err_ib)

        # insert_footnote ignores fenced code [^99]
        notes_dir = tempfile.mkdtemp(dir=TMP)
        note = os.path.join(notes_dir, "Fn.md")
        with open(note, "w", encoding="utf-8") as fh:
            fh.write("```md\n[^99]\n```\nReal text\n")
        app = self._make_app(notes_dir)
        with mock.patch.object(lawnotes, "NOTES_DIR", notes_dir):
            app.open(note)
            app.buf.cy, app.buf.cx = 3, len("Real text")
            app.insert_footnote()
        self.assertIn("Real text[^1]", app.buf.lines)
        self.assertIn("[^1]: ", app.buf.lines)

    def test_session_spool_validation_modal_discard_payload_cap_autosave_and_max_tabs(self):
        notes_dir = tempfile.mkdtemp(dir=TMP)
        files = []
        for i in range(14):
            p = os.path.join(notes_dir, f"Note{i:02d}.md")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(f"# Note {i}\n" + ("word " * 500) + "\n")
            files.append(p)
        spool = tempfile.mkdtemp(dir=TMP)
        app = self._make_app(notes_dir)
        with mock.patch.object(lawnotes, "NOTES_DIR", notes_dir):
            app.open(files[0])
            app.pin_tab(0)
            # Burst of ordered spool files including malformed UTF-8, bad JSON, RecursionError depth, oversized file, bool index, bad path/line
            with open(os.path.join(spool, "0001.json"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmd": "new_tab", "path": files[1]}) + "\n")
            with open(os.path.join(spool, "0002.json"), "wb") as fh:
                fh.write(b"\xff\xfe{not-json\n")
            with open(os.path.join(spool, "0003.json"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmd": "tab", "tab": True}) + "\n")
                fh.write(json.dumps({"cmd": "close_tab", "index": True}) + "\n")
                fh.write(json.dumps({"cmd": "pin_tab", "id": "nonexistent-tab-id", "pinned": "yes"}) + "\n")
                fh.write(json.dumps({"cmd": "goto", "path": "../escape.md"}) + "\n")
                fh.write(json.dumps({"cmd": "goto", "path": files[1], "line": "nan"}) + "\n")
                fh.write(("[" * 1500) + ("]" * 1500) + "\n")
                fh.write(json.dumps({"cmd": "new_tab", "path": files[2]}) + "\n")
            with open(os.path.join(spool, "0004-oversize.json"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmd": "new_tab", "path": files[3]}) + (" " * (lawnotes.App.SESSION_MAX_FILE_BYTES + 200)) + "\n")
            self.assertIsNone(lawnotes.session_note_path(os.path.join(notes_dir, "..", "outside.md")))
            with mock.patch.object(lawnotes, "SESSION_FILE", spool):
                self.assertTrue(app._consume_session_file())
            self.assertEqual(os.listdir(spool), [])
            self.assertEqual([(app.buf if t.pane is app.pane else t.pane.buf).path for t in app.tabs], files[:3])

            # Fenced spool selective consumption (`max_seq`) & in-band PTY fence ordering
            with open(os.path.join(spool, "fenced-000000000001-a.json"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmd": "new_tab", "path": files[3]}) + "\n")
            with open(os.path.join(spool, "fenced-000000000002-b.json"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmd": "switch_tab", "index": 0}) + "\n")
            with mock.patch.object(lawnotes, "SESSION_FILE", spool):
                app._consume_session_file(max_seq=1)
                self.assertEqual(len(app.tabs), 4)
                self.assertEqual(sorted(os.listdir(spool)), ["fenced-000000000002-b.json"])
                app._consume_session_file(max_seq=2)
                self.assertEqual(os.listdir(spool), [])
                self.assertEqual(app.tab_index, 0)

            # In-band `\x1b[7770;<seq>~` parses to `("inbox", seq)` and fences typing across tabs
            with mock.patch.object(app, "get_key", side_effect=list("[7770;7~")):
                self.assertEqual(app.normalise("\x1b"), ("inbox", 7))

            # Modal discard=True drains spool without changing tabs, and modal methods enforce policy
            with open(os.path.join(spool, "0005.json"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmd": "new_tab", "path": files[4]}) + "\n")
            with mock.patch.object(lawnotes, "SESSION_FILE", spool):
                self.assertTrue(app._consume_session_file(discard=True))
            self.assertEqual(os.listdir(spool), [])
            self.assertEqual(len(app.tabs), 4)

            # Verify modals call _drain_modal_inbox with expected allow_nav policy & startup/new_tab picker executes queued open
            seen_allow = []
            app.switch_tab(1)
            with mock.patch.object(app, "_drain_modal_inbox", side_effect=lambda allow_nav=False, **kw: seen_allow.append(allow_nav)), \
                 mock.patch.object(app, "draw"), \
                 mock.patch.object(app, "get_key", side_effect=[None, "\x1b", None, None, "\x1b", None, None, "\x1b", None]):
                app.show_help()
                app.prompt("Q: ")
                app.context_menu(1, 1)
            self.assertEqual(seen_allow, [False, False, False])

            # Startup open_picker(defer_nav=False) vs new_tab picker runs queued session `open`
            with open(os.path.join(spool, "0006.json"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmd": "open", "path": files[5]}) + "\n")
            app_pick = self._make_app(notes_dir)
            with mock.patch.object(lawnotes, "NOTES_DIR", notes_dir), \
                 mock.patch.object(lawnotes, "SESSION_FILE", spool), \
                 mock.patch.object(app_pick, "draw"), \
                 mock.patch.object(app_pick, "get_key", return_value=None):
                picked = app_pick.open_picker(defer_nav=False)
            self.assertTrue(picked)
            self.assertEqual(os.path.realpath(app_pick.buf.path), os.path.realpath(files[5]))

            with open(os.path.join(spool, "0007.json"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmd": "open", "path": files[6]}) + "\n")
            with mock.patch.object(lawnotes, "NOTES_DIR", notes_dir), \
                 mock.patch.object(lawnotes, "SESSION_FILE", spool), \
                 mock.patch.object(app_pick, "draw"), \
                 mock.patch.object(app_pick, "get_key", return_value=None):
                app_pick.new_tab()
            self.assertEqual(len(app_pick.tabs), 1)
            self.assertEqual(os.path.realpath(app_pick.buf.path), os.path.realpath(files[6]))

            # Per-buffer autosave retry with real changed_at / dirty_since when tab 0 save fails + switch_tab save-before-leaving
            ro_dir = tempfile.mkdtemp(dir=TMP)
            ro_note = os.path.join(ro_dir, "Locked.md")
            ok_note = os.path.join(notes_dir, "Unlocked.md")
            with open(ro_note, "w", encoding="utf-8") as fh:
                fh.write("# Locked\n")
            with open(ok_note, "w", encoding="utf-8") as fh:
                fh.write("# Unlocked\n")
            app_as = self._make_app(notes_dir)
            with mock.patch.object(lawnotes, "NOTES_DIR", notes_dir):
                app_as.open(ro_note)
                app_as.new_tab(ok_note)
                b0 = app_as.buf if app_as.tabs[0].pane is app_as.pane else app_as.tabs[0].pane.buf
                b1 = app_as.buf if app_as.tabs[1].pane is app_as.pane else app_as.tabs[1].pane.buf
                b0.lines = ["# Locked", "retry pending"]
                b0.dirty = True
                b0.changed_at = time.time() - 60
                b0.dirty_since = time.time() - 60
                b1.lines = ["# Unlocked", "saved independently"]
                b1.dirty = True
                b1.changed_at = time.time() - 60
                b1.dirty_since = time.time() - 60
                os.chmod(ro_note, 0o400)
                os.chmod(ro_dir, 0o500)
                try:
                    for pane, _ in app_as.buffers():
                        with app_as.viewing(pane):
                            app_as.autosave()
                    self.assertTrue(b0.save_failed)
                    self.assertFalse(b1.dirty)
                    with open(ok_note, encoding="utf-8") as fh:
                        self.assertIn("saved independently", fh.read())
                finally:
                    os.chmod(ro_dir, 0o700)
                    os.chmod(ro_note, 0o600)
                b0.last_save_try = time.time() - 60
                with app_as.viewing(app_as.tabs[0].pane):
                    app_as.autosave()
                self.assertFalse(b0.save_failed)
                self.assertFalse(b0.dirty)
                with open(ro_note, encoding="utf-8") as fh:
                    self.assertIn("retry pending", fh.read())

                # switch_tab saves dirty tab before leaving
                b0.lines = ["# Locked", "saved on switch"]
                b0.dirty = True
                app_as.switch_tab(0)
                app_as.switch_tab(1)
                with open(ro_note, encoding="utf-8") as fh:
                    self.assertIn("saved on switch", fh.read())

            # MAX_TABS = 12 eviction retains pinned tab 0, active tab, and sets notification when trimming
            app.switch_tab(0)
            app.pin_tab(0)
            app.msg_until = 0
            for p in files[4:]:
                app.new_tab(p)
            self.assertEqual(len(app.tabs), lawnotes.App.MAX_TABS)
            self.assertIn("closed", app.msg.lower())
            open_paths = [(app.buf if t.pane is app.pane else t.pane.buf).path for t in app.tabs]
            self.assertIn(files[0], open_paths)
            self.assertIn(files[-1], open_paths)

            # Multi-chunk OSC 7770 (`gen`, `part`, `total`) forces >= 2 frames and preserves all 75 pinned tabs
            long_dir = os.path.join(tempfile.mkdtemp(dir=TMP), "a" * 180, "b" * 180, "c" * 180)
            os.makedirs(long_dir, exist_ok=True)
            app_mc = self._make_app(long_dir)
            with mock.patch.object(lawnotes, "NOTES_DIR", long_dir):
                for i in range(75):
                    lp = os.path.join(long_dir, f"LongNote_{i:02d}_" + ("z" * 120) + ".md")
                    with open(lp, "w", encoding="utf-8") as fh:
                        fh.write(f"# Long {i}\n")
                    app_mc.new_tab(lp, pinned=True)
                emitted = io.StringIO()
                with mock.patch.object(sys, "stdout", emitted):
                    app_mc.report_tabs(note=False)
            raw = emitted.getvalue()
            frames = [seg.split("\x07", 1)[0] for seg in raw.split("\x1b]7770;")[1:]]
            self.assertGreaterEqual(len(frames), 2)
            for frame in frames:
                self.assertLessEqual(len(frame.encode("utf-8")), 56 * 1024)
            decoded = [json.loads(frame) for frame in frames]
            self.assertEqual([d.get("part") for d in decoded], list(range(len(decoded))))
            self.assertTrue(all(d.get("total") == len(decoded) for d in decoded))
            self.assertEqual(len({d.get("gen") for d in decoded}), 1)
            all_tab_ids = [t["id"] for d in decoded for t in d.get("tabs", [])]
            self.assertEqual(len(all_tab_ids), 75)

    def test_nested_attack_sheet_multitab_dirty_all_notes_and_cli_dotfile_skip(self):
        notes_dir = tempfile.mkdtemp(dir=TMP)
        export_dir = tempfile.mkdtemp(dir=TMP)
        nested = os.path.join(notes_dir, "Term1", "Tort")
        hidden_dir = os.path.join(notes_dir, ".git")
        os.makedirs(nested)
        os.makedirs(hidden_dir)
        duty = os.path.join(nested, "Duty.md")
        other = os.path.join(notes_dir, "Contract.md")
        hidden_note = os.path.join(notes_dir, ".secret.md")
        hidden_sub = os.path.join(hidden_dir, "Internal.md")
        with open(duty, "w", encoding="utf-8") as fh:
            fh.write("# Duty\n==duty of care==\n")
        with open(other, "w", encoding="utf-8") as fh:
            fh.write("# Contract\non disk text\n")
        with open(hidden_note, "w", encoding="utf-8") as fh:
            fh.write("# Secret\n==SHOULD_NOT_APPEAR==\n")
        with open(hidden_sub, "w", encoding="utf-8") as fh:
            fh.write("# GitInternal\n==HIDDEN_DIR_MARKER==\n")

        app = self._make_app(notes_dir)
        with mock.patch.object(lawnotes, "NOTES_DIR", notes_dir), \
             mock.patch.object(lawnotes, "EXPORT_DIR", export_dir):
            app.open(duty)
            app.new_tab(other)
            # Non-canonical path pointing to same file must be deduplicated in all_notes()
            noncanon = os.path.join(notes_dir, "Term1", "..", "Term1", "Tort", "Duty.md")
            app.new_tab(noncanon)
            first_time = os.path.join(nested, "FirstTime.md")
            app.new_tab(first_time)
            app.buf.lines = ["# FirstTime", "==unsaved first-time folder buffer=="]
            app.buf.dirty = True
            app.tabs[0].pane.buf.lines = ["# Duty", "==unsaved duty buffer=="]
            app.tabs[0].pane.buf.dirty = True
            # Active tab is FirstTime (unsaved-first-time), and tab 0 (`duty`) is inactive and dirty.
            rels = [rel for _, rel, _ in app.all_notes()]
            self.assertEqual(rels.count(os.path.join("Term1", "Tort", "Duty.md")), 1)
            by_rel = {rel: lines for _, rel, lines in app.all_notes()}
            self.assertIn("==unsaved duty buffer==", "\n".join(by_rel[os.path.join("Term1", "Tort", "Duty.md")]))
            folder_rels = [rel for rel, _ in app.folder_notes("Term1")]
            self.assertIn(os.path.join("Tort", "FirstTime"), folder_rels)
            app.switch_tab(0)
            out = app.export_attack_sheet()
            self.assertIsNotNone(out)
            self.assertEqual(os.path.dirname(out), export_dir)
            with open(out, encoding="utf-8") as fh:
                self.assertIn("==unsaved duty buffer==", fh.read())

            # Ellipsis preservation in write_export()
            def _write_ellipsis(p):
                with open(p, "w", encoding="utf-8") as ef:
                    ef.write("ellipsis ok\n")

            exp_path, _ = lawnotes.write_export("Contract... notes", "md", _write_ellipsis)
            self.assertEqual(os.path.basename(exp_path), "Contract... notes.md")

        env = {k: v for k, v in os.environ.items() if not k.startswith("LAWNOTES_")}
        env.update(LAWNOTES_DIR=notes_dir, LAWNOTES_EXPORT_DIR=export_dir, LAWNOTES_NO_UPDATE="1", LAWNOTES_SPELL="0")
        r = subprocess.run(
            [sys.executable, os.path.join(ROOT, "lawnotes.py"), "--attack-sheet"],
            env=env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        combined = "\n".join(
            open(os.path.join(export_dir, fn), encoding="utf-8").read()
            for fn in os.listdir(export_dir)
            if fn.endswith(".md")
        )
        self.assertNotIn("SHOULD_NOT_APPEAR", combined)
        self.assertNotIn("HIDDEN_DIR_MARKER", combined)

    def test_startup_sigusr1_backstop_does_not_kill_process(self):
        code = (
            "import os, signal, sys; "
            f"sys.path.insert(0, {ROOT!r}); "
            "import lawnotes; "
            "os.kill(os.getpid(), signal.SIGUSR1); "
            "print('ALIVE')"
        )
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("ALIVE", r.stdout)

    def test_footnote_nested_list_indentation_and_prose_crossref_precision(self):
        lines = [
            "Practice Note 2 and Guidance Note 7 explain Note 1: key points.",
            "We received a note 3 days ago; see footnote 4, which explains more.",
            "Compare (note 4), note 4 above, and see footnote 4 and note 2.",
            "  - Lead[^9] then Top[^4]",
            "",
            "       7-space prose inside 2-space bullet[^2]",
            "",
            "        8-space code inside 2-space bullet[^99]",
            "    - Sub[^4]",
            "",
            "         9-space prose inside 4-space nested bullet[^2]",
            "",
            "          10-space code inside 4-space nested bullet[^88]",
            "",
            "[^9]: Lead authority",
            "[^4]: Main authority",
            "[^2]: Supporting authority",
        ]
        out, mapping, err = lawnotes.renumber_footnotes_checked(lines)
        self.assertIsNone(err, err)
        self.assertEqual(mapping, {9: 1, 4: 2, 2: 3})
        self.assertEqual(out[0], lines[0])
        self.assertEqual(out[1], "We received a note 3 days ago; see footnote 2, which explains more.")
        self.assertEqual(out[2], "Compare (note 2), note 2 above, and see footnote 2 and note 3.")
        self.assertEqual(out[5], "       7-space prose inside 2-space bullet[^3]")
        self.assertEqual(out[7], "        8-space code inside 2-space bullet[^99]")
        self.assertEqual(out[8], "    - Sub[^2]")
        self.assertEqual(out[10], "         9-space prose inside 4-space nested bullet[^3]")
        self.assertEqual(out[12], "          10-space code inside 4-space nested bullet[^88]")

        _, _, err_unres = lawnotes.renumber_footnotes_checked(
            ["See footnote 9 and compare note 4.", "Text[^4]", "[^4]: Auth"]
        )
        self.assertIn("footnote 9", err_unres)

    def test_tutorial_symlink_app_support_saving_abbrev_and_conflict_guards(self):
        outside_dir = tempfile.mkdtemp(dir=TMP)
        outside_file = os.path.join(outside_dir, "sentinel.txt")
        with open(outside_file, "w", encoding="utf-8") as fh:
            fh.write("SENTINEL")

        fake_home = tempfile.mkdtemp(dir=TMP)
        app_support = os.path.join(fake_home, "Library", "Application Support")
        os.makedirs(app_support, exist_ok=True)
        os.symlink(outside_dir, os.path.join(app_support, "lawnotes"))
        with mock.patch.dict(os.environ, {"HOME": fake_home}):
            with self.assertRaises((PermissionError, ValueError)):
                lawnotes.seed_tutorial()
        self.assertEqual(os.listdir(outside_dir), ["sentinel.txt"])

        tut_root = tempfile.mkdtemp(dir=TMP)
        note_path = os.path.join(tut_root, "Note.md")
        with open(note_path, "w", encoding="utf-8") as fh:
            fh.write("# Original\n")
        outside_note = os.path.join(outside_dir, "victim.md")
        with open(outside_note, "w", encoding="utf-8") as fh:
            fh.write("SAFE")

        with mock.patch.object(lawnotes, "NOTES_DIR", tut_root), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", True):
            buf = lawnotes.Buffer(note_path)
            buf.lines = ["# Modified"]
            # Modify file on disk so conflict_path triggers, then plant a symlink at conflict_path
            time.sleep(0.02)
            with open(note_path, "w", encoding="utf-8") as fh:
                fh.write("# External Edit\n")
            fixed_now = lawnotes.datetime.datetime(2026, 12, 6, 12, 34, 56)
            conflict_link = os.path.join(
                tut_root, f"Note (conflict {fixed_now:%d %b %H.%M.%S}).md"
            )
            os.symlink(outside_note, conflict_link)
            orig_path = buf.path
            fake_dt = mock.MagicMock(wraps=lawnotes.datetime.datetime)
            fake_dt.now.return_value = fixed_now
            with mock.patch.object(lawnotes.datetime, "datetime", fake_dt):
                with self.assertRaises(PermissionError):
                    buf.save()
            self.assertEqual(buf.path, orig_path)
            with open(outside_note, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "SAFE")

            abbrev_link = os.path.join(tut_root, ".abbrev")
            os.symlink(outside_file, abbrev_link)
            app = self._make_app(tut_root)
            with mock.patch.object(lawnotes, "ABBREV_FILE", abbrev_link), \
                 mock.patch.object(app, "open", return_value=False):
                app.edit_abbreviations()
            with open(outside_file, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "SENTINEL")

    def test_session_inbox_fenced_retention_null_reject_fifo_multifile_rollback_picker_unicode_and_64_osc(self):
        notes_dir = tempfile.mkdtemp(dir=TMP)
        outside_dir = tempfile.mkdtemp(dir=TMP)
        outside_secret = os.path.join(outside_dir, "secret.md")
        with open(outside_secret, "w", encoding="utf-8") as fh:
            fh.write("SECRET\n")
        sub_dir = os.path.join(notes_dir, "SubDir")
        os.makedirs(sub_dir, exist_ok=True)
        n1 = os.path.join(notes_dir, "A.md")
        n2 = os.path.join(notes_dir, "B.md")
        n3 = os.path.join(notes_dir, "C.md")
        locked = os.path.join(notes_dir, "Locked.md")
        super_note = os.path.join(notes_dir, "Case\u00b2Note.md")
        for p in (n1, n2, n3, locked, super_note):
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(f"# {os.path.basename(p)}\n")

        spool = tempfile.mkdtemp(dir=TMP)
        app = self._make_app(notes_dir)
        with mock.patch.object(lawnotes, "NOTES_DIR", notes_dir), \
             mock.patch.object(lawnotes, "SESSION_FILE", spool):
            app.open(n1)
            # Slow editor >10s backdated fenced file is NOT dropped without max_seq
            fenced = os.path.join(spool, "fenced-000000000005-slow.json")
            with open(fenced, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmd": "new_tab", "path": n2}) + "\n")
            old_ts = time.time() - 30.0
            os.utime(fenced, (old_ts, old_ts))
            self.assertFalse(app._consume_session_file())
            self.assertTrue(os.path.exists(fenced))
            # Explicit null id must NOT close the active tab
            with open(os.path.join(spool, "0001-null.json"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmd": "close_tab", "id": None}) + "\n")
            app._consume_session_file()
            self.assertEqual(len(app.tabs), 1)
            self.assertTrue(os.path.exists(fenced))
            app._consume_session_file(max_seq=5)
            self.assertEqual(len(app.tabs), 2)
            self.assertFalse(os.path.exists(fenced))

            # Symlink and FIFO inside spool dir are skipped safely without blocking
            os.symlink(outside_secret, os.path.join(spool, "0002-link.json"))
            fifo_path = os.path.join(spool, "0003-fifo.json")
            if hasattr(os, "mkfifo"):
                os.mkfifo(fifo_path)
            app._consume_session_file()
            self.assertEqual(len(app.tabs), 2)

            # Non-destructive SESSION_MAX_CMDS_PER_PASS leaves remaining files on disk with _inbox_signal
            with open(os.path.join(spool, "0004-p1.json"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmd": "new_tab", "path": n3}) + "\n")
            with open(os.path.join(spool, "0005-p2.json"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmd": "switch_tab", "index": 0}) + "\n")
            with mock.patch.object(app, "SESSION_MAX_CMDS_PER_PASS", 1):
                app._consume_session_file()
                self.assertEqual(len(app.tabs), 3)
                self.assertTrue(app._inbox_signal)
                self.assertTrue(os.path.exists(os.path.join(spool, "0005-p2.json")))
                app._consume_session_file()
                self.assertEqual(app.tab_index, 0)
                self.assertFalse(os.path.exists(os.path.join(spool, "0005-p2.json")))

            # Directory or chmod 000 target rolls back cleanly in new_tab
            prev_idx = app.tab_index
            self.assertFalse(app.new_tab(sub_dir))
            self.assertEqual(len(app.tabs), 3)
            self.assertEqual(app.tab_index, prev_idx)
            os.chmod(locked, 0o000)
            try:
                if os.geteuid() != 0:
                    self.assertFalse(app.new_tab(locked))
                    self.assertEqual(len(app.tabs), 3)
                    self.assertEqual(app.tab_index, prev_idx)
            finally:
                os.chmod(locked, 0o600)

            # Queued [new_tab(None), open(target)] executes open(target) without wedging nested picker
            with open(os.path.join(spool, "0006-nested.json"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps([{"cmd": "new_tab"}, {"cmd": "open", "path": n3}]) + "\n")
            app_nested = self._make_app(notes_dir)
            with mock.patch.object(app_nested, "draw"), \
                 mock.patch.object(app_nested, "get_key", return_value=None):
                self.assertTrue(app_nested.open_picker(defer_nav=False))
            self.assertEqual(os.path.realpath(app_nested.buf.path), os.path.realpath(n3))

            # Natural sort handles non-ASCII digits like Superscript 2 ('²') cleanly
            self.assertIsInstance(lawnotes.notes_in_folder(app.list_notes(), ""), list)
            sub_super = os.path.join(notes_dir, "Folder", "Case\u00b2Note.md")
            os.makedirs(os.path.dirname(sub_super), exist_ok=True)
            with open(sub_super, "w", encoding="utf-8") as fh:
                fh.write("# Super\n")
            listed = app.list_notes()
            self.assertEqual([n for n, _ in lawnotes.notes_in_folder(listed, "Folder")], ["Case\u00b2Note"])
            self.assertEqual([n for n, _ in app.folder_notes("Folder")], ["Case\u00b2Note"])

            # Refused session path in tutorial mode leaves buf None (picker fallback runs cleanly)
            self.assertIsNone(lawnotes.session_note_path(outside_secret, allow_create=True, tutorial=True))

            # >64-chunk OSC 7770 cap keeps active + pinned tabs within MAX_OSC_PARTS
            big_app = self._make_app(notes_dir)
            big_dir = os.path.join(notes_dir, "A" * 200, "B" * 200, "C" * 200)
            os.makedirs(big_dir, exist_ok=True)
            big_tabs = []
            for idx in range(110):
                tp = os.path.join(big_dir, f"Note_{idx:03d}_" + ("x" * 200) + ".md")
                with open(tp, "w", encoding="utf-8") as fh:
                    fh.write(f"# {idx}\n")
                t = big_app._make_tab(pinned=(idx == 0))
                t.pane.buf = lawnotes.Buffer(tp)
                big_tabs.append(t)
            big_app.tabs = big_tabs
            big_app.tab_index = 108
            big_app.pane = big_tabs[108].pane
            big_app.buf = big_tabs[108].pane.buf
            big_app.MAX_OSC_PARTS = 1
            buf_out = io.StringIO()
            with mock.patch("sys.stdout", buf_out):
                big_app.report_tabs()
                first_raw = buf_out.getvalue()
                buf_out.truncate(0)
                buf_out.seek(0)
                big_app.report_tabs()
                second_raw = buf_out.getvalue()
            frames = [
                json.loads(part.split("\x07", 1)[0])
                for part in first_raw.split("\x1b]7770;")[1:]
            ]
            self.assertEqual(len(frames), 1)
            self.assertEqual(frames[0]["total"], 1)
            self.assertEqual(second_raw, "")
            emitted_ids = {it["id"] for fr in frames for it in fr["tabs"]}
            self.assertIn(big_tabs[0].id, emitted_ids)
            self.assertIn(big_tabs[108].id, emitted_ids)
            self.assertLess(len(emitted_ids), 110)

    def test_round3_footnote_masks_and_cross_refs(self):
        # Fence inside list + blank line keeps 4-space list continuation live
        list_fence = [
            "- item[^7]",
            "  ```",
            "  inside [^7] code",
            "  ```",
            "",
            "    continuation[^7]",
            "",
            "[^7]: Live def",
        ]
        out, mapping, err = lawnotes.renumber_footnotes_checked(list_fence)
        self.assertIsNone(err, err)
        self.assertEqual(mapping, {7: 1})
        self.assertEqual(out[0], "- item[^1]")
        self.assertEqual(out[2], "  inside [^7] code")
        self.assertEqual(out[5], "    continuation[^1]")
        self.assertEqual(out[7], "[^1]: Live def")

        # Tab-indented fence inside footnote def preserves literal [^2]
        tab_fence = ["A[^2] B[^1].", "", "[^1]: one", "\t```", "\tsee [^2] in code", "\t```", "[^2]: two"]
        out_tab, map_tab, err_tab = lawnotes.renumber_footnotes_checked(tab_fence)
        self.assertIsNone(err_tab, err_tab)
        self.assertEqual(map_tab, {2: 1, 1: 2})
        self.assertEqual(out_tab, ["A[^1] B[^2].", "", "[^1]: two", "[^2]: one", "\t```", "\tsee [^2] in code", "\t```"])

        # Blockquote fence preserves literal [^9], unmatched backtick & escaped backslash stay live, * * * stays thematic break
        bq_and_escapes = [
            "Real[^9] and a `literal backtick then \\\\[^9]",
            "> ~~~",
            "> literal [^9] in bq code",
            "> ~~~",
            "* * *",
            "",
            "    indented[^99]",
            "",
            "[^9]: Ninth",
        ]
        out_bq, map_bq, err_bq = lawnotes.renumber_footnotes_checked(bq_and_escapes)
        self.assertIsNone(err_bq, err_bq)
        self.assertEqual(map_bq, {9: 1})
        self.assertEqual(out_bq[0], "Real[^1] and a `literal backtick then \\\\[^1]")
        self.assertEqual(out_bq[2], "> literal [^9] in bq code")
        self.assertEqual(out_bq[6], "    indented[^99]")

        # Repro A & B + compound cues & ambiguous ranges
        repro_a = ["A[^2] B[^1]. See note 2 and note 1.", "", "[^2]: first", "[^1]: second"]
        out_a, map_a, err_a = lawnotes.renumber_footnotes_checked(repro_a)
        self.assertIsNone(err_a, err_a)
        self.assertEqual(map_a, {2: 1, 1: 2})
        self.assertEqual(out_a[0], "A[^1] B[^2]. See note 1 and note 2.")

        repro_b = [
            "A[^4] B[^3] C[^2]. Compare note 4 above. Contrast note 3 below. See also note 2. Lord Atkin note 3 above. Practice Note 2 above.",
            "See footnote 4 and note 2 days elapsed.",
            "",
            "[^4]: four",
            "[^3]: three",
            "[^2]: two",
        ]
        out_b, map_b, err_b = lawnotes.renumber_footnotes_checked(repro_b)
        self.assertIsNone(err_b, err_b)
        self.assertEqual(map_b, {4: 1, 3: 2, 2: 3})
        self.assertEqual(
            out_b[0],
            "A[^1] B[^2] C[^3]. Compare note 1 above. Contrast note 2 below. See also note 3. Lord Atkin note 2 above. Practice Note 2 above.",
        )
        self.assertEqual(out_b[1], "See footnote 1 and note 2 days elapsed.")

        for amb in (
            ["Notes 2\u20134 explain the exception.", "A[^2] B[^4]", "[^2]: a", "[^4]: b"],
            ["See footnotes 2 to 4.", "A[^2] B[^4]", "[^2]: a", "[^4]: b"],
            ["See (n 3, 4).", "A[^3] B[^4]", "[^3]: a", "[^4]: b"],
        ):
            _, _, err_amb = lawnotes.renumber_footnotes_checked(amb)
            self.assertIsNotNone(err_amb, amb[0])

    def test_round3_tutorial_reset_hardlink_fifo_umask_themes_and_reload(self):
        fake_home = tempfile.mkdtemp(dir=TMP)
        outside = tempfile.mkdtemp(dir=TMP)
        canary = os.path.join(outside, "canary.md")
        with open(canary, "w", encoding="utf-8") as fh:
            fh.write("KEEP EXTERNAL")

        with mock.patch.dict(os.environ, {"HOME": fake_home}):
            tdir = lawnotes.seed_tutorial(reset=True)
            seed_start = os.path.join(tdir, "Start Here \u2014 Tutorial.md")
            os.remove(seed_start)
            os.link(canary, seed_start)
            lawnotes.seed_tutorial(reset=True)
            with open(canary, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "KEEP EXTERNAL")
            self.assertGreater(os.path.getsize(seed_start), 20)

            seed_case = os.path.join(tdir, "Tort", "Donoghue v Stevenson.md")
            os.remove(seed_case)
            if hasattr(os, "mkfifo"):
                os.mkfifo(seed_case)
                lawnotes.seed_tutorial(reset=True)
                self.assertTrue(os.path.isfile(seed_case) and not os.path.islink(seed_case))

            # Symlinked .themes blocked in tutorial mode, check_outside_change skips symlink swap
            bad_themes = os.path.join(tdir, ".themes")
            os.symlink(outside, bad_themes)
            app = self._make_app(tdir)
            app.tutorial_mode = True
            with mock.patch.object(lawnotes, "NOTES_DIR", tdir), \
                 mock.patch.object(lawnotes, "THEMES_DIR", bad_themes), \
                 mock.patch.object(lawnotes, "TUTORIAL_MODE", True):
                app.prompt = lambda _p: "EvilTheme"
                with mock.patch.object(app, "pick", return_value=("new", "")):
                    app.choose_theme()
                self.assertEqual(os.listdir(outside), ["canary.md"])

                note = os.path.join(tdir, "Clean.md")
                with open(note, "w", encoding="utf-8") as fh:
                    fh.write("# Safe\n")
                self.assertTrue(app.open(note))
                os.remove(note)
                os.symlink(canary, note)
                os.utime(canary, (time.time() + 10, time.time() + 10))
                app.check_outside_change()
                self.assertEqual(app.buf.lines, ["# Safe"])

        # _atomic_write_text respects umask and succeeds near 240-byte NAME_MAX
        long_dir = tempfile.mkdtemp(dir=TMP)
        long_path = os.path.join(long_dir, ("n" * 240) + ".md")
        old_umask = os.umask(0o022)
        try:
            lawnotes._atomic_write_text(long_path, "# Long\n", prefix=".note-", suffix=".saving~", fsync=False)
        finally:
            os.umask(old_umask)
        self.assertEqual(os.stat(long_path).st_mode & 0o777, 0o644)

    def test_round3_sort_irac_attack_export_and_spool(self):
        # Mixed-script filenames sort cleanly without TypeError
        notes_dir = tempfile.mkdtemp(dir=TMP)
        folder = os.path.join(notes_dir, "Week")
        os.makedirs(folder, exist_ok=True)
        for fname in ("Week 10.md", "Week 2.md", "Week \u0662.md"):
            with open(os.path.join(folder, fname), "w", encoding="utf-8") as fh:
                fh.write("# Note\n")
        app = self._make_app(notes_dir)
        with mock.patch.object(lawnotes, "NOTES_DIR", notes_dir):
            listed = app.list_notes()
            sorted_names = [n for n, _ in lawnotes.notes_in_folder(listed, "Week")]
            self.assertEqual(len(sorted_names), 3)
            self.assertEqual([n for n, _ in app.folder_notes("Week")], sorted_names)

            # IRAC checker ignores heading-line comment & Case Brief template; Attack Sheet keeps bold & skips fences
            brief = [txt for label, lines in lawnotes.TEMPLATES if label == "Case brief" for txt in lines]
            self.assertEqual(lawnotes.irac_issues(brief), [])
            comment_rule = ["### Issue", "- Real issue?", "### Rule // Donoghue v Stevenson", "### Application", "- Applied to facts here", "### Conclusion", "- Done."]
            self.assertIn("Empty Rule section", [m[3] for m in lawnotes.irac_issues(comment_rule)])
            attack = lawnotes.condense_attack_sheet([
                ("Tort.md", ["- **Ratio:** Duty of care applies.", "```", "Caparo Industries plc v Dickman [1990] 2 AC 605", "```"])
            ])
            self.assertIn("- **Ratio:** Duty of care applies.", attack)
            self.assertNotIn("Caparo", attack)

            # _write_markdown_export catches ExportError
            with mock.patch.object(lawnotes, "write_export", side_effect=lawnotes.ExportError("symlink blocked")):
                self.assertIsNone(app._write_markdown_export("Out", "# X\n", "out"))
                self.assertIn("Export failed", app.msg)

            # Failed App.open keeps pane.exam intact
            existing = os.path.join(folder, "Week 2.md")
            self.assertTrue(app.open(existing))
            app.pane.exam = ("timer", 999)
            locked = os.path.join(folder, "Locked.md")
            with open(locked, "w", encoding="utf-8") as fh:
                fh.write("# Secret\n")
            os.chmod(locked, 0o000)
            try:
                if os.geteuid() != 0:
                    self.assertFalse(app.open(locked))
                    self.assertEqual(app.pane.exam, ("timer", 999))
            finally:
                os.chmod(locked, 0o600)

            # session_note_path accepts uppercase .MD / .TXT
            upper = os.path.join(notes_dir, "UPPER.MD")
            with open(upper, "w", encoding="utf-8") as fh:
                fh.write("# Upper\n")
            self.assertEqual(lawnotes.session_note_path(upper), os.path.abspath(upper))

            # Spool cursor past 1024 entries + 65-cmd single file remainder + [new_tab, open] from _consume_session_file
            spool = tempfile.mkdtemp(dir=TMP)
            with mock.patch.object(lawnotes, "SESSION_FILE", spool):
                for k in range(12):
                    open(os.path.join(spool, f"skip-{k:04d}.tmp"), "w").close()
                with open(os.path.join(spool, "9999-open.json"), "w", encoding="utf-8") as fh:
                    fh.write(json.dumps({"cmd": "open", "path": upper}) + "\n")
                with mock.patch.object(app, "SESSION_MAX_SCAN_ENTRIES", 5):
                    app._scan_cursor = 0
                    for _ in range(4):
                        app._consume_session_file()
                        if os.path.realpath(app.buf.path) == os.path.realpath(upper):
                            break
                self.assertEqual(os.path.realpath(app.buf.path), os.path.realpath(upper))

                with open(os.path.join(spool, "0001-big.json"), "w", encoding="utf-8") as fh:
                    for k in range(5):
                        fh.write(json.dumps({"cmd": "open", "path": upper if k < 4 else existing}) + "\n")
                with mock.patch.object(app, "SESSION_MAX_CMDS_PER_PASS", 2):
                    app._scan_cursor = 0
                    app._consume_session_file()
                    self.assertTrue(app._inbox_signal)
                    self.assertTrue(os.path.exists(os.path.join(spool, "0001-big.json")))
                    app._consume_session_file()
                    app._consume_session_file()
                self.assertEqual(os.path.realpath(app.buf.path), os.path.realpath(existing))
                self.assertFalse(os.path.exists(os.path.join(spool, "0001-big.json")))

                # [new_tab, open(target)] from _consume_session_file never wedges nested picker
                with open(os.path.join(spool, "0002-batch.json"), "w", encoding="utf-8") as fh:
                    fh.write(json.dumps([{"cmd": "new_tab"}, {"cmd": "open", "path": upper}]) + "\n")
                app._scan_cursor = 0
                with mock.patch.object(app, "draw"), \
                     mock.patch.object(app, "get_key", return_value=None):
                    app._consume_session_file()
                self.assertEqual(os.path.realpath(app.buf.path), os.path.realpath(upper))

    def test_round4_history_exclude_and_tutorial_sidecar_fifos(self):
        fake_home = tempfile.mkdtemp(dir=TMP)
        outside = tempfile.mkdtemp(dir=TMP)
        canary = os.path.join(outside, "canary-exclude.txt")
        with open(canary, "w", encoding="utf-8") as fh:
            fh.write("KEEP OUTSIDE EXCLUDE\n")
        tdir = os.path.join(fake_home, "Library", "Application Support", "lawnotes", "tutorial")
        hdir = os.path.join(fake_home, "Library", "Application Support", "lawnotes", "history-tutorial.git")
        os.makedirs(tdir, exist_ok=True)
        with open(os.path.join(tdir, "Start.md"), "w", encoding="utf-8") as fh:
            fh.write("# Start\n")
        os.makedirs(os.path.join(hdir, "info"), exist_ok=True)
        excl = os.path.join(hdir, "info", "exclude")
        os.link(canary, excl)
        orig_ino = os.stat(canary).st_ino

        with mock.patch.dict(os.environ, {"HOME": fake_home}), \
             mock.patch.object(lawnotes, "NOTES_DIR", tdir), \
             mock.patch.object(lawnotes, "HISTORY_DIR", hdir), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", True):
            hist = lawnotes.History(isolated=True)
            if hist.ok:
                self.assertTrue(hist.snapshot(wait=True))
                with open(canary, encoding="utf-8") as fh:
                    self.assertEqual(fh.read(), "KEEP OUTSIDE EXCLUDE\n")
                with open(excl, encoding="utf-8") as fh:
                    self.assertEqual(fh.read(), lawnotes.HISTORY_EXCLUDE)
                self.assertNotEqual(os.stat(excl).st_ino, orig_ino)

                # FIFO at info/exclude fails cleanly without hanging
                os.remove(excl)
                os.mkfifo(excl)
                self.assertFalse(hist.snapshot(wait=True))
                os.remove(excl)

            # Tutorial sidecar FIFOs at .abbreviations.txt, .settings.json, .positions.json, .revision.json, and note .md
            fifo_abbrev = os.path.join(tdir, ".abbreviations.txt")
            fifo_settings = os.path.join(tdir, ".settings.json")
            fifo_pos = os.path.join(tdir, ".positions.json")
            fifo_rev = os.path.join(tdir, ".revision.json")
            fifo_note = os.path.join(tdir, "PipeNote.md")
            for p in (fifo_abbrev, fifo_settings, fifo_pos, fifo_rev, fifo_note):
                os.mkfifo(p)
            with mock.patch.object(lawnotes, "ABBREV_FILE", fifo_abbrev), \
                 mock.patch.object(lawnotes, "SETTINGS_FILE", fifo_settings), \
                 mock.patch.object(lawnotes, "POSITIONS_FILE", fifo_pos), \
                 mock.patch.object(lawnotes, "REVISION_FILE", fifo_rev):
                self.assertEqual(lawnotes.load_abbreviations(), dict(lawnotes.DEFAULT_ABBREVIATIONS))
                self.assertEqual(lawnotes.abbreviation_rejects(), [])
                self.assertEqual(lawnotes.load_settings(), {})
                self.assertEqual(lawnotes.load_progress(), {})
                app = self._make_app(tdir)
                app.tutorial_mode = True
                app.buf = lawnotes.Buffer(os.path.join(tdir, "Start.md"))
                app.remember_position()
                app.recall_position()
                with self.assertRaises(OSError):
                    lawnotes.read_note(fifo_note)

    def test_round4_footnotes_multiline_list_fences_and_prose_false_positives(self):
        # Multiline single & double backtick spans preserve [^7], while live [^7] outside code renumbers
        multi_bt = [
            "Lead[^7] and `inline code across",
            "two lines [^7]` done.",
            "",
            "And ``double `tick` across",
            "lines [^7]`` done.",
            "",
            "[^7]: Live seventh",
        ]
        out_m, map_m, err_m = lawnotes.renumber_footnotes_checked(multi_bt)
        self.assertIsNone(err_m, err_m)
        self.assertEqual(map_m, {7: 1})
        self.assertEqual(out_m[0], "Lead[^1] and `inline code across")
        self.assertEqual(out_m[1], "two lines [^7]` done.")
        self.assertEqual(out_m[4], "lines [^7]`` done.")
        self.assertEqual(out_m[6], "[^1]: Live seventh")

        # List-marker inline fences (- ~~~, 1. ```, and inside footnote def continuation)
        list_inline = [
            "Real[^7]",
            "- ~~~",
            "  [^7] in bullet tilde fence",
            "  ~~~",
            "1. ```python",
            "   [^7] in numbered fence",
            "   ```",
            "",
            "[^7]: Seventh",
            "    - ~~~",
            "      [^7] inside fn bullet fence",
            "      ~~~",
        ]
        out_l, map_l, err_l = lawnotes.renumber_footnotes_checked(list_inline)
        self.assertIsNone(err_l, err_l)
        self.assertEqual(map_l, {7: 1})
        self.assertEqual(out_l[0], "Real[^1]")
        self.assertEqual(out_l[2], "  [^7] in bullet tilde fence")
        self.assertEqual(out_l[5], "   [^7] in numbered fence")
        self.assertEqual(out_l[8], "[^1]: Seventh")
        self.assertEqual(out_l[10], "      [^7] inside fn bullet fence")

        # Ordinary prose numbers must NOT trigger ambiguous multi-footnote false positives
        prose = [
            "Lecture notes 2023, 2024 on negligence[^2] and (note 2, 3rd ed) and see note 2 and 2010 amendments plus (n 2, 45).",
            "Second[^1] point.",
            "",
            "[^1]: First note.",
            "[^2]: Second note.",
        ]
        out_p, map_p, err_p = lawnotes.renumber_footnotes_checked(prose)
        self.assertIsNone(err_p, err_p)
        self.assertEqual(map_p, {2: 1, 1: 2})
        self.assertIn("see note 1 and 2010 amendments", out_p[0])

    def test_round4_modal_fifo_split_close_abbrev_tabs_spool_case_irac_umask_and_palette(self):
        notes_dir = tempfile.mkdtemp(dir=TMP)
        a = os.path.join(notes_dir, "Alpha.md")
        b = os.path.join(notes_dir, "Beta.md")
        c = os.path.join(notes_dir, "Gamma.md")
        up_md = os.path.join(notes_dir, "Topic.MD")
        up_txt = os.path.join(notes_dir, "Cases.TXT")
        abbrev = os.path.join(notes_dir, ".abbreviations.txt")
        for p, txt in (
            (a, "# Alpha\nLine one\n"),
            (b, "# Beta\nLine two\n"),
            (c, "# Gamma\nLine three\n"),
            (up_md, "# Upper MD\nSpecialSearchToken\n"),
            (up_txt, "# Upper TXT\nSpecialSearchToken\n"),
            (abbrev, "CL = Common Law\n"),
        ):
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(txt)

        app = self._make_app(notes_dir)
        spool = tempfile.mkdtemp(dir=TMP)
        with mock.patch.object(lawnotes, "NOTES_DIR", notes_dir), \
             mock.patch.object(lawnotes, "ABBREV_FILE", abbrev), \
             mock.patch.object(lawnotes, "SESSION_FILE", spool), \
             mock.patch.object(lawnotes, "POSITIONS_FILE", os.path.join(TMP, "pos-r4.json")):
            # Modal queue order: [new_tab, pin_tab, open(B)] followed by open(C) -> ends on C (with B opened before C)
            app.open(a)
            opened_seq = []
            orig_goto = app.goto
            def track_goto(path, *args, **kwargs):
                opened_seq.append(os.path.basename(path))
                return orig_goto(path, *args, **kwargs)
            with open(os.path.join(spool, "0001-batch.json"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps([{"cmd": "new_tab"}, {"cmd": "pin_tab", "pinned": True}, {"cmd": "open", "path": b}]) + "\n")
            with open(os.path.join(spool, "0002-c.json"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmd": "open", "path": c}) + "\n")
            with mock.patch.object(app, "goto", side_effect=track_goto), \
                 mock.patch.object(app, "draw"), \
                 mock.patch.object(app, "get_key", return_value=None):
                app._consume_session_file()
            self.assertEqual(opened_seq, ["Beta.md", "Gamma.md"])
            self.assertEqual(os.path.realpath(app.buf.path), os.path.realpath(c))
            self.assertTrue(app.tabs[0].pinned)

            # [new_tab, pin_tab, open(B)] alone exits picker immediately and opens B
            with open(os.path.join(spool, "0003-only.json"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps([{"cmd": "new_tab"}, {"cmd": "pin_tab", "pinned": True}, {"cmd": "open", "path": b}]) + "\n")
            with mock.patch.object(app, "draw"), \
                 mock.patch.object(app, "get_key", return_value=None):
                app._consume_session_file()
            self.assertEqual(os.path.realpath(app.buf.path), os.path.realpath(b))

            # report_tabs preserves pinned tab identity & underlying note path when ABBREV_FILE is open (single-pane and split-pane)
            app_ab = self._make_app(notes_dir)
            app_ab.open(a)
            app_ab.pin_tab(0, pinned=True)
            self.assertTrue(app_ab.open(abbrev))
            with mock.patch("sys.stdout", io.StringIO()):
                app_ab.report_tabs(note=False)
            payload_single = json.loads(app_ab._reported_tabs)
            self.assertEqual(len(payload_single["tabs"]), 1)
            self.assertEqual(os.path.realpath(payload_single["tabs"][0]["path"]), os.path.realpath(a))
            self.assertTrue(payload_single["tabs"][0]["pinned"])
            self.assertEqual(payload_single["tabs"][0]["id"], app_ab.tabs[0].id)
            self.assertTrue(app_ab.split("v", a))
            with app_ab.viewing(app_ab.tabs[0].layout.leaves()[1]):
                self.assertTrue(app_ab.open(abbrev))
            with mock.patch("sys.stdout", io.StringIO()):
                app_ab.report_tabs(note=False)
            payload_split = json.loads(app_ab._reported_tabs)
            self.assertEqual(len(payload_split["tabs"]), 1)
            self.assertEqual(os.path.realpath(payload_split["tabs"][0]["path"]), os.path.realpath(a))
            self.assertTrue(payload_split["tabs"][0]["pinned"])
            self.assertEqual(payload_split["tabs"][0]["id"], app_ab.tabs[0].id)

            # Split pane close_tab with fallback_path replaces entire split tab A cleanly, or refuses if non-active pane save fails
            app_sp = self._make_app(notes_dir)
            app_sp.open(a)
            self.assertTrue(app_sp.split("v", b))
            self.assertEqual(len(app_sp.tabs[0].layout.leaves()), 2)
            p_other = app_sp.tabs[0].layout.leaves()[0]
            with app_sp.viewing(p_other):
                app_sp.buf.lines = ["# Alpha", "dirty unsaved"]
                app_sp.buf.dirty = True
            with mock.patch.object(app_sp, "save_pane_buffer", return_value=False):
                self.assertFalse(app_sp.close_tab(app_sp.tabs[0].id, fallback_path=c, fallback_pinned=True))
                self.assertEqual(len(app_sp.tabs), 1)
                self.assertEqual(len(app_sp.tabs[0].layout.leaves()), 2)
            with app_sp.viewing(p_other):
                app_sp.buf.dirty = False
            old_id = app_sp.tabs[0].id
            app_sp._run_session_cmd({"cmd": "close_tab", "id": old_id, "fallback_path": c, "fallback_pinned": True})
            self.assertEqual(len(app_sp.tabs), 1)
            self.assertNotEqual(app_sp.tabs[0].id, old_id)
            self.assertEqual(len(app_sp.tabs[0].layout.leaves()), 1)
            self.assertTrue(app_sp.tabs[0].pinned)
            self.assertEqual(os.path.realpath(app_sp.buf.path), os.path.realpath(c))

            # Spool pagination keeps leftover/rewritten tail strictly before later pages
            log_seq = []
            def record_cmd(cmd):
                if isinstance(cmd, dict) and cmd.get("cmd") == "open":
                    log_seq.append(os.path.basename(cmd["path"]))
            with open(os.path.join(spool, "0001-p1.json"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmd": "open", "path": a}) + "\n")
                fh.write(json.dumps({"cmd": "open", "path": b}) + "\n")
                fh.write(json.dumps({"cmd": "open", "path": a}) + "\n")
            with open(os.path.join(spool, "0002-p2.json"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmd": "open", "path": c}) + "\n")
            orig_scandir = os.scandir
            @contextlib.contextmanager
            def sorted_scandir(path):
                with orig_scandir(path) as it:
                    yield sorted(list(it), key=lambda e: e.name)
            with mock.patch.object(app_sp, "SESSION_MAX_SCAN_ENTRIES", 1), \
                 mock.patch.object(app_sp, "SESSION_MAX_CMDS_PER_PASS", 2), \
                 mock.patch.object(app_sp, "_run_session_cmd", side_effect=record_cmd), \
                 mock.patch("os.scandir", side_effect=sorted_scandir):
                app_sp._scan_cursor = 0
                app_sp._consume_session_file()  # Phase 1 sweep pass 1 (1/2 scanned -> _scan_cursor=1, no delete)
                self.assertEqual(app_sp._scan_cursor, 1)
                self.assertEqual(log_seq, [])
                app_sp._consume_session_file()  # Phase 1 reaches EOF (_scan_cursor=0) & Phase 2 drains first 2 cmds
                self.assertEqual(app_sp._scan_cursor, 0)
                self.assertEqual(log_seq, ["Alpha.md", "Beta.md"])
                for _ in range(4):
                    if not os.listdir(spool):
                        break
                    app_sp._consume_session_file()
            self.assertEqual(log_seq, ["Alpha.md", "Beta.md", "Alpha.md", "Gamma.md"])

            # Case-insensitive .MD / .TXT across list_notes, notes_containing, requested_note, link_matches, --attack-sheet
            rels = {rel for _, rel, _ in app_sp.list_notes()}
            self.assertIn("Topic.MD", rels)
            self.assertIn("Cases.TXT", rels)
            hit_rels = {rel for _, rel, _, _ in app_sp.notes_containing("SpecialSearchToken")}
            self.assertIn("Topic.MD", hit_rels)
            self.assertIn("Cases.TXT", hit_rels)
            idx = lawnotes.link_index(rels)
            self.assertEqual(lawnotes.link_matches("Topic", idx), ["Topic.MD"])
            req = {"note": up_md, "time": time.time()}
            self.assertEqual(lawnotes.requested_note(req), os.path.abspath(up_md))

            # Tilde fences ignored in irac_issues and condense_attack_sheet
            tilde_irac = ["### Issue", "- Real issue?", "~~~~", "### Rule", "~~~", "Donoghue v Stevenson", "~~~~"]
            self.assertIn("Missing Rule section", [m[3] for m in lawnotes.irac_issues(tilde_irac)])
            tilde_attack = lawnotes.condense_attack_sheet([
                ("Tilde.md", ["~~~~", "- **Rule:** Fake inside tilde", "==FakeHighlight==", "Caparo v Dickman [1990] 2 AC 605", "~~~", "Still fenced", "~~~~"])
            ])
            self.assertNotIn("Fake inside tilde", tilde_attack)
            self.assertNotIn("FakeHighlight", tilde_attack)
            self.assertNotIn("Caparo", tilde_attack)

            # Tutorial palette event marks completion cleanly & ignores unknown events
            app_sp.tutorial = lawnotes.TutorialTracker()
            app_sp._run_session_cmd({"cmd": "tutorial_event", "event": "palette"})
            app_sp._run_session_cmd({"cmd": "tutorial_event", "event": "not-a-step"})
            self.assertEqual(app_sp.tutorial.completed, {"palette"})

            # _atomic_write_text preserves existing 0o600 mode when mode=None
            mode_file = os.path.join(notes_dir, ".secret.json")
            lawnotes._atomic_write_text(mode_file, "{}\n", mode=0o600, fsync=False)
            self.assertEqual(os.stat(mode_file).st_mode & 0o777, 0o600)
            lawnotes._atomic_write_text(mode_file, '{"k":1}\n', mode=None, fsync=False)
            self.assertEqual(os.stat(mode_file).st_mode & 0o777, 0o600)

    def test_round5_exports_history_spool_footnotes_progress_picker_duplicate_and_badges(self):
        # 1. Tutorial exports are isolated from real ~/Downloads & CACHE_DIR/exports.json, and reject symlinks
        fake_home = tempfile.mkdtemp(dir=TMP)
        real_dl = os.path.join(fake_home, "Downloads")
        real_cache = os.path.join(fake_home, ".cache", "lawnotes")
        os.makedirs(real_dl, exist_ok=True)
        os.makedirs(real_cache, exist_ok=True)
        real_matrix = os.path.join(real_dl, "Case and Statute Matrix.md")
        with open(real_matrix, "w", encoding="utf-8") as fh:
            fh.write("# Real Study Matrix\n")
        saved_dl = lawnotes.write_export
        with mock.patch.dict(os.environ, {"HOME": fake_home}), \
             mock.patch.object(lawnotes, "NOTES_DIR", os.path.join(fake_home, "Law Notes")), \
             mock.patch.object(lawnotes, "HISTORY_DIR", os.path.join(fake_home, "history.git")), \
             mock.patch.object(lawnotes, "EXPORT_DIR", real_dl), \
             mock.patch.object(lawnotes, "CACHE_DIR", real_cache), \
             mock.patch.object(lawnotes, "ABBREV_FILE", os.path.join(fake_home, "Law Notes", ".abbreviations.txt")), \
             mock.patch.object(lawnotes, "THEMES_DIR", os.path.join(fake_home, ".themes")), \
             mock.patch.object(lawnotes, "SETTINGS_FILE", os.path.join(fake_home, ".settings.json")), \
             mock.patch.object(lawnotes, "REVISION_FILE", os.path.join(fake_home, ".revision.json")), \
             mock.patch.object(lawnotes, "POSITIONS_FILE", os.path.join(fake_home, ".positions.json")), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", False):
            # Pretend user previously exported Case and Statute Matrix
            os.makedirs(os.path.join(fake_home, "Law Notes"), exist_ok=True)
            def write_fake_export(p):
                with open(p, "w", encoding="utf-8") as fh:
                    fh.write("# Real Export\n")
            out_real, _ = saved_dl("Case and Statute Matrix", "md", write_fake_export)
            self.assertTrue(os.path.realpath(out_real).startswith(os.path.realpath(real_dl)))
            with open(lawnotes.export_records_file(), encoding="utf-8") as fh:
                real_rec_before = fh.read()
            with open(out_real, encoding="utf-8") as fh:
                real_target_before = fh.read()
            try:
                lawnotes.activate_tutorial_env(reset=True)
                self.assertEqual(os.path.realpath(lawnotes.EXPORT_DIR), os.path.realpath(lawnotes.tutorial_exports_dir()))
                self.assertTrue(lawnotes.export_records_file().startswith(lawnotes.EXPORT_DIR))
                app_tut = self._make_app(lawnotes.NOTES_DIR)
                app_tut.open(os.path.join(lawnotes.NOTES_DIR, "Start Here \u2014 Tutorial.md"))
                tut_out = app_tut.export_authority_matrix()
                self.assertIsNotNone(tut_out)
                self.assertTrue(os.path.realpath(tut_out).startswith(os.path.realpath(lawnotes.tutorial_exports_dir())))
                with open(out_real, encoding="utf-8") as fh:
                    self.assertEqual(fh.read(), real_target_before)
                with open(os.path.join(real_cache, "exports.json"), encoding="utf-8") as fh:
                    self.assertEqual(fh.read(), real_rec_before)
            finally:
                lawnotes.TUTORIAL_MODE = False

            # Symlinked tutorial-exports is rejected
            bad_home = tempfile.mkdtemp(dir=TMP)
            bad_app_sup = os.path.join(bad_home, "Library", "Application Support", "lawnotes")
            os.makedirs(bad_app_sup, exist_ok=True)
            os.symlink(real_dl, os.path.join(bad_app_sup, "tutorial-exports"))
            with mock.patch.dict(os.environ, {"HOME": bad_home}):
                with self.assertRaises(ValueError):
                    lawnotes._validate_tutorial_roots(check_history=True)

        # 2. Case-inclusive HISTORY_EXCLUDE + replace_everywhere tracking verification
        if lawnotes.shutil.which("git"):
            repo_notes = tempfile.mkdtemp(dir=TMP)
            repo_hist = os.path.join(tempfile.mkdtemp(dir=TMP), "hist.git")
            up_md = os.path.join(repo_notes, "Duty.MD")
            up_txt = os.path.join(repo_notes, "Statute.TXT")
            with open(up_md, "w", encoding="utf-8") as fh:
                fh.write("# Duty\nOldTerm\n")
            with open(up_txt, "w", encoding="utf-8") as fh:
                fh.write("# Statute\nOldTerm\n")
            with mock.patch.object(lawnotes, "NOTES_DIR", repo_notes), \
                 mock.patch.object(lawnotes, "HISTORY_DIR", repo_hist), \
                 mock.patch.object(lawnotes, "TUTORIAL_MODE", False):
                hist = lawnotes.History(isolated=False)
                self.assertTrue(hist.snapshot(wait=True))
                hist.git("config", "core.ignorecase", "false")
                self.assertEqual(hist.git("check-ignore", "Duty.MD", "Statute.TXT").returncode, 1)
                self.assertIn("Duty.MD", hist._last_snapshot_tracked)
                self.assertIn("Statute.TXT", hist._last_snapshot_tracked)
                # Verify replace_everywhere edits tracked .MD/.TXT and refuses if an unopened note is missing from tracked set
                active_p = os.path.join(repo_notes, "Active.md")
                with open(active_p, "w", encoding="utf-8") as fh:
                    fh.write("# Active\n")
                app_h = self._make_app(repo_notes)
                app_h.open(active_p)
                app_h.history = hist
                targets = app_h.notes_containing("OldTerm")
                self.assertTrue(targets)
                app_h.replace_everywhere("OldTerm", "NewTerm", targets)
                with open(up_md, encoding="utf-8") as fh:
                    self.assertIn("NewTerm", fh.read())
                with open(up_txt, encoding="utf-8") as fh:
                    self.assertIn("NewTerm", fh.read())
                # If snapshot lies / excludes a target, replace_everywhere refuses to mutate unopened note
                untracked_md = os.path.join(repo_notes, "Ghost.MD")
                with open(untracked_md, "w", encoding="utf-8") as fh:
                    fh.write("# Ghost\nKeepMe\n")
                def fake_snap(wait=False):
                    hist._last_snapshot_tracked = {"Duty.MD"}
                    return True
                with mock.patch.object(app_h.history, "snapshot", side_effect=fake_snap), \
                     mock.patch.object(app_h, "pick", return_value=None):
                    app_h.replace_everywhere("KeepMe", "ShouldNotWrite", [(untracked_md, "Ghost.MD", None, [])])
                with open(untracked_md, encoding="utf-8") as fh:
                    self.assertIn("KeepMe", fh.read())

        # 3. 2-phase spool FIFO with 3+ packets under window=1 (sorted & unsorted enumeration)
        notes_dir = tempfile.mkdtemp(dir=TMP)
        n1 = os.path.join(notes_dir, "A.md")
        n2 = os.path.join(notes_dir, "B.md")
        n3 = os.path.join(notes_dir, "C.md")
        for p, t in ((n1, "# A\n"), (n2, "# B\n"), (n3, "# C\n")):
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(t)
        with mock.patch.object(lawnotes, "NOTES_DIR", notes_dir), \
             mock.patch.object(lawnotes, "ABBREV_FILE", os.path.join(notes_dir, ".abbreviations.txt")), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", False):
            app_sp = self._make_app(notes_dir)
            app_sp.open(n1)
            for reverse_order in (False, True):
                spool = tempfile.mkdtemp(dir=TMP)
                for idx, target_p in ((1, n1), (2, n2), (3, n3)):
                    with open(os.path.join(spool, f"000{idx}-p.json"), "w", encoding="utf-8") as fh:
                        fh.write(json.dumps({"cmd": "open", "path": target_p}) + "\n")
                seen_seq = []
                orig_scandir = os.scandir
                @contextlib.contextmanager
                def custom_scandir(path):
                    with orig_scandir(path) as it:
                        items = sorted(list(it), key=lambda e: e.name, reverse=reverse_order)
                        yield iter(items)
                with mock.patch.object(lawnotes, "SESSION_FILE", spool), \
                     mock.patch.object(app_sp, "SESSION_MAX_SCAN_ENTRIES", 1), \
                     mock.patch.object(app_sp, "_run_session_cmd", side_effect=lambda c: seen_seq.append(os.path.basename(c["path"]))), \
                     mock.patch("os.scandir", side_effect=custom_scandir):
                    for _ in range(10):
                        if not os.listdir(spool):
                            break
                        app_sp._consume_session_file()
                self.assertEqual(seen_seq, ["A.md", "B.md", "C.md"], f"reverse={reverse_order}")

        # 4. Footnote fixes: comment backtick before code, // inside code, `x`[^7]: preservation, singular ranges, chains, list fence dedent
        comment_bt = [
            "// backtick ` in comment",
            "Live[^2] and `code`.",
            "",
            "[^2]: First.",
        ]
        out_cb, map_cb, err_cb = lawnotes.renumber_footnotes_checked(comment_bt)
        self.assertIsNone(err_cb, err_cb)
        self.assertEqual(map_cb, {2: 1})
        self.assertEqual(out_cb[1], "Live[^1] and `code`.")

        code_slashes = [
            "`https://example.test`[^2] and `//`[^1].",
            "[^1]: one",
            "[^2]: two",
        ]
        out_cs, map_cs, err_cs = lawnotes.renumber_footnotes_checked(code_slashes)
        self.assertIsNone(err_cs, err_cs)
        self.assertEqual(map_cs, {2: 1, 1: 2})
        self.assertEqual(out_cs[0], "`https://example.test`[^1] and `//`[^2].")

        lit_code_def = [
            "Body[^7].",
            "`x`[^7]: literal text",
            "[^7]: real def",
        ]
        out_lc, map_lc, err_lc = lawnotes.renumber_footnotes_checked(lit_code_def)
        self.assertIsNone(err_lc, err_lc)
        self.assertEqual(map_lc, {7: 1})
        self.assertEqual(out_lc[1], "`x`[^1]: literal text")
        self.assertEqual(out_lc[2], "[^1]: real def")

        # Singular ranges with undefined endpoint MUST block (not half-rewrite)
        for amb_lines in (
            ["Text[^2] first[^1]. Wait, see fn 1-9.", "[^1]: one", "[^2]: two"],
            ["Text[^2] first[^1]. Wait, see note 1 to 9.", "[^1]: one", "[^2]: two"],
            ["Text[^2] first[^1]. Wait, (n 1-9).", "[^1]: one", "[^2]: two"],
            ["Text[^2] first[^1]. Wait, See footnotes 3, 4 and 2.", "[^1]: one", "[^2]: two"],
            ["Notes 2, 1 explain the distinction.[^2][^1]", "[^1]: one", "[^2]: two"],
        ):
            _, _, err_amb = lawnotes.renumber_footnotes_checked(amb_lines)
            self.assertIsNotNone(err_amb, amb_lines[0])

        # Safe false positives must NOT block
        for ok_lines in (
            ["Lecture notes 1 and 2024 apply.[^2][^1]", "[^1]: one", "[^2]: two"],
            ["The notes 2 to 10 cover this.[^2][^1]", "[^1]: one", "[^2]: two"],
        ):
            out_ok, map_ok, err_ok = lawnotes.renumber_footnotes_checked(ok_lines)
            self.assertIsNone(err_ok, ok_lines[0])
            self.assertEqual(map_ok, {2: 1, 1: 2})

        # Unclosed list fence dedent resumes renumbering, IRAC, Attack Sheet, OSCOLA, and insert_footnote
        unclosed_list_fn = [
            "- ```",
            "  [^7] inside unclosed list fence",
            "Outside[^7] after dedent.",
            "",
            "[^7]: Live def.",
        ]
        out_ul, map_ul, err_ul = lawnotes.renumber_footnotes_checked(unclosed_list_fn)
        self.assertIsNone(err_ul, err_ul)
        self.assertEqual(out_ul[1], "  [^7] inside unclosed list fence")
        self.assertEqual(out_ul[2], "Outside[^1] after dedent.")
        self.assertEqual(out_ul[4], "[^1]: Live def.")

        unclosed_list_irac = ["### Issue", "- ```", "### Rule", "- **Rule:** Dedented rule"]
        self.assertIn("Missing Application section", [m[3] for m in lawnotes.irac_issues(unclosed_list_irac)])
        unclosed_attack = lawnotes.condense_attack_sheet([
            ("Dedent.md", ["- ```", "  ==IgnoredHighlight==", "- **Rule:** RealDedentedRule"])
        ])
        self.assertNotIn("IgnoredHighlight", unclosed_attack)
        self.assertIn("RealDedentedRule", unclosed_attack)

        multiline_oscola = [
            "Body[^1] and `multi",
            "[^99]` ends.",
            "[^1]: Authority.",
        ]
        self.assertEqual(lawnotes.oscola_issues(multiline_oscola), [])
        app_fn = self._make_app(notes_dir)
        app_fn.open(n1)
        app_fn.buf.lines = list(multiline_oscola)
        app_fn.buf.cy, app_fn.buf.cx = 0, len("Body[^1]")
        app_fn.insert_footnote()
        self.assertEqual(app_fn.buf.lines[-1], "[^2]: ")

        # 5. read_progress past 2 MiB
        rev_dir = tempfile.mkdtemp(dir=TMP)
        rev_file = os.path.join(rev_dir, ".revision.json")
        big_cards = {f"Case {idx} [2020] AC {idx}": {"due": 1000.0 + idx, "reps": 1} for idx in range(60000)}
        with mock.patch.object(lawnotes, "NOTES_DIR", rev_dir), \
             mock.patch.object(lawnotes, "REVISION_FILE", rev_file), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", False):
            lawnotes.save_progress(big_cards)
            self.assertGreater(os.path.getsize(rev_file), 2 * 1024 * 1024)
            loaded_cards = lawnotes.read_progress(rev_file, strict=True)
            self.assertIsNotNone(loaded_cards)
            self.assertEqual(len(loaded_cards), 60000)

        # 6. Modal inbox tutorial_event exemption & picker close_tab-with-fallback unwind
        with mock.patch.object(lawnotes, "NOTES_DIR", notes_dir), \
             mock.patch.object(lawnotes, "ABBREV_FILE", os.path.join(notes_dir, ".abbreviations.txt")), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", False):
            app_mod = self._make_app(notes_dir)
            app_mod.open(n1)
            app_mod.tutorial = lawnotes.TutorialTracker()
            spool_m = tempfile.mkdtemp(dir=TMP)
            with mock.patch.object(lawnotes, "SESSION_FILE", spool_m):
                with open(os.path.join(spool_m, "0001-tut.json"), "w", encoding="utf-8") as fh:
                    fh.write(json.dumps({"cmd": "tutorial_event", "event": "palette"}) + "\n")
                nav = app_mod._drain_modal_inbox(allow_nav=False)
                self.assertEqual(nav, [])
                self.assertEqual(app_mod.tutorial.completed, {"palette"})
                self.assertIsNone(app_mod._modal_msg)

                t1_id = app_mod.tabs[0].id
                with open(os.path.join(spool_m, "0002-close.json"), "w", encoding="utf-8") as fh:
                    fh.write(json.dumps({"cmd": "close_tab", "id": t1_id, "fallback_path": n2, "fallback_pinned": True}) + "\n")
                with mock.patch.object(app_mod, "draw"), \
                     mock.patch.object(app_mod, "get_key", return_value=None):
                    opened = app_mod.open_picker(pane=None)
                self.assertTrue(opened)
                self.assertEqual(os.path.realpath(app_mod.buf.path), os.path.realpath(n2))
                self.assertTrue(app_mod.tabs[app_mod.tab_index].pinned)

            # 7. duplicate_tab on .abbreviations.txt duplicates representative note (or False when none)
            abbrev_p = os.path.join(notes_dir, ".abbreviations.txt")
            with open(abbrev_p, "w", encoding="utf-8") as fh:
                fh.write("don\tDonoghue v Stevenson [1932] AC 562\n")
            app_dup = self._make_app(notes_dir)
            app_dup.open(n1)
            app_dup.open(abbrev_p)
            self.assertEqual(len(app_dup.tabs), 1)
            self.assertTrue(app_dup.duplicate_tab())
            self.assertEqual(len(app_dup.tabs), 2)
            self.assertEqual(os.path.realpath(app_dup.buf.path), os.path.realpath(n1))
            app_dup_only = self._make_app(notes_dir)
            app_dup_only.open(abbrev_p)
            self.assertFalse(app_dup_only.duplicate_tab())

        # 8. pack_note_name uppercase extension
        self.assertEqual(lawnotes.pack_note_name("Tort/Duty/Caparo.MD", "Tort"), "Duty/Caparo")
        self.assertEqual(lawnotes.pack_note_name("Tort/Statute.TXT", "Tort"), "Statute")

        # 9. tab_oscola_count does not return stale badge after reopen with same version
        oscola_note = os.path.join(notes_dir, "OscolaBadge.md")
        with open(oscola_note, "w", encoding="utf-8") as fh:
            fh.write("Donoghue v. Stevenson [1932] AC 562\n")
        app_osc = self._make_app(notes_dir)
        app_osc.open(oscola_note)
        init_ver = app_osc.buf.version
        self.assertEqual(app_osc.tab_oscola_count(app_osc.buf), 1)
        with open(oscola_note, "w", encoding="utf-8") as fh:
            fh.write("Donoghue v Stevenson [1932] AC 562\n")
        app_osc.new_tab(n2)
        app_osc.close_tab(0)
        app_osc.new_tab(oscola_note)
        self.assertEqual(app_osc.buf.version, init_ver)
        self.assertEqual(app_osc.tab_oscola_count(app_osc.buf), 0)

    def test_round6_symlink_history_spool_fence_footnotes_oscola_export_and_attack_sheet(self):
        notes_dir = tempfile.mkdtemp(dir=TMP)
        hist_dir = tempfile.mkdtemp(dir=TMP)
        export_dir = tempfile.mkdtemp(dir=TMP)
        orig_notes = os.path.join(notes_dir, "Sub")
        os.makedirs(orig_notes)
        with open(os.path.join(orig_notes, "Keep.md"), "w", encoding="utf-8") as fh:
            fh.write("Start\n")

        # 1. P2-1: inside-notes symlink -> .archive/Real.MD commits 100644 target blob and restores via History
        arch_dir = os.path.join(notes_dir, ".archive")
        os.makedirs(arch_dir)
        real_md = os.path.join(arch_dir, "Real.MD")
        with open(real_md, "w", encoding="utf-8") as fh:
            fh.write("OldTerm before\n")
        alias_md = os.path.join(notes_dir, "Alias.md")
        os.symlink(real_md, alias_md)

        with mock.patch.object(lawnotes, "NOTES_DIR", notes_dir), \
             mock.patch.object(lawnotes, "HISTORY_DIR", hist_dir), \
             mock.patch.object(lawnotes, "HISTORY_BUNDLES", os.path.join(TMP, "no-bundles")), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", False):
            app = self._make_app(notes_dir)
            app.open(os.path.join(orig_notes, "Keep.md"))
            app.history = lawnotes.History()
            all_notes = app.notes_containing("OldTerm")
            self.assertIn("Alias.md", [rel for _, rel, _, _ in all_notes])
            app.replace_everywhere("OldTerm", "NewTerm", all_notes)
            with open(real_md, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "NewTerm before\n")
            ls = app.history.git("ls-tree", "-r", "-z", "HEAD")
            self.assertEqual(ls.returncode, 0)
            recs = [r.split("\t", 1) for r in ls.stdout.decode("utf-8").split("\x00") if "\t" in r]
            modes = {p: m.split(" ", 1)[0] for m, p in recs}
            self.assertEqual(modes.get(".archive/Real.MD"), "100644")
            vers = app.history.versions(alias_md)
            self.assertTrue(vers)
            self.assertEqual(app.history.content(vers[0][0], alias_md), "OldTerm before\n")

            # Mocked snapshot recording only symlink (no target blob) must refuse to mutate target
            with open(real_md, "w", encoding="utf-8") as fh:
                fh.write("UntrackedTarget\n")

            def _fake_sym_only(wait=False):
                app.history._last_snapshot_tracked = {"Alias.md"}
                return True

            with mock.patch.object(app.history, "snapshot", side_effect=_fake_sym_only), \
                 mock.patch.object(app, "pick", return_value=None):
                app.replace_everywhere("UntrackedTarget", "ChangedTarget", app.notes_containing("UntrackedTarget"))
            with open(real_md, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "UntrackedTarget\n")

        # 2. P2-2 + P3-2: advancing fence_cap mid-sweep keeps strict FIFO, zero future-fenced spin, compact UTF-8 tail
        with mock.patch.object(lawnotes, "NOTES_DIR", notes_dir), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", False):
            app_sp = self._make_app(notes_dir)
            f1 = os.path.join(notes_dir, "F1.md")
            f2 = os.path.join(notes_dir, "F2.md")
            f3 = os.path.join(notes_dir, "F3.md")
            for p, txt in ((f1, "one"), (f2, "two"), (f3, "three")):
                with open(p, "w", encoding="utf-8") as fh:
                    fh.write(txt + "\n")
            app_sp.open(f1)

            # Future-only multi-window spool must not spin _inbox_signal after EOF
            spool_fut = tempfile.mkdtemp(dir=TMP)
            for idx in (10, 11, 12):
                with open(os.path.join(spool_fut, f"fenced-{idx:012d}-x.json"), "w", encoding="utf-8") as fh:
                    fh.write(json.dumps({"cmd": "open", "path": f2, "new_tab": True}) + "\n")
            with mock.patch.object(lawnotes, "SESSION_FILE", spool_fut), \
                 mock.patch.object(app_sp, "SESSION_MAX_SCAN_ENTRIES", 1):
                app_sp.check_inbox()
                self.assertFalse(app_sp._inbox_signal)
                self.assertFalse(app_sp._spool_sweeping)
                self.assertEqual(len(app_sp.tabs), 1)

            # Advancing fence_cap mid-sweep must preserve FIFO order (fenced-1 before fenced-2)
            spool_fifo = tempfile.mkdtemp(dir=TMP)
            with open(os.path.join(spool_fifo, "fenced-000000000001-a.json"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmd": "open", "path": f2, "new_tab": True}) + "\n")
            with open(os.path.join(spool_fifo, "fenced-000000000002-b.json"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmd": "open", "path": f3, "new_tab": True}) + "\n")
            with mock.patch.object(lawnotes, "SESSION_FILE", spool_fifo), \
                 mock.patch.object(app_sp, "SESSION_MAX_SCAN_ENTRIES", 1):
                app_sp._spool_dir = None
                app_sp._max_seen_fence_seq = 0
                app_sp._consume_session_file(max_seq=1)
                self.assertTrue(app_sp._spool_sweeping)
                app_sp._handle(("inbox", 2))
                self.assertFalse(app_sp._spool_sweeping)
                app_sp.store_view()
                self.assertEqual(
                    [os.path.realpath(t.pane.buf.path) for t in app_sp.tabs],
                    [os.path.realpath(f1), os.path.realpath(f2), os.path.realpath(f3)],
                )

            # Deferred UTF-8 batch stays below SESSION_MAX_FILE_BYTES when rewritten compactly
            spool_u8 = tempfile.mkdtemp(dir=TMP)
            big_cmds = [
                {"cmd": "open", "path": f2 if idx % 2 == 0 else f3, "note": "café—" * 15}
                for idx in range(66)
            ]
            batch_path = os.path.join(spool_u8, "0001-utf8.json")
            with open(batch_path, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmds": big_cmds}, ensure_ascii=False, separators=(",", ":")) + "\n")
            with mock.patch.object(lawnotes, "SESSION_FILE", spool_u8):
                app_sp._spool_dir = None
                app_sp.check_inbox()
                self.assertFalse(os.path.exists(batch_path))

            # Modal rejection emits OSC 7770 with "rejected": true
            app_sp.open(f1)
            spool_rej = tempfile.mkdtemp(dir=TMP)
            with open(os.path.join(spool_rej, "0001-closeothers.json"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmd": "close_others", "id": app_sp.tabs[0].id}) + "\n")
            osc_out = io.StringIO()
            with mock.patch.object(lawnotes, "SESSION_FILE", spool_rej), \
                 mock.patch.object(lawnotes, "REPORT_TABS", True), \
                 mock.patch("sys.stdout", osc_out):
                app_sp._reported_tabs = None
                app_sp._drain_modal_inbox(allow_nav=False)
            self.assertIn('"rejected":true', osc_out.getvalue())

        # 3. P2-3: multiline stray backtick + later // comment backtick
        out_cmt, map_cmt, err_cmt = lawnotes.renumber_footnotes_checked([
            "Stray `tick here.",
            "Live[^7] // comment with `backtick",
            "",
            "[^7]: Live note.",
        ])
        self.assertIsNone(err_cmt, err_cmt)
        self.assertEqual(map_cmt, {7: 1})
        self.assertEqual(out_cmt[1], "Live[^1] // comment with `backtick")
        self.assertEqual(out_cmt[3], "[^1]: Live note.")

        # 4. P2-4: live refs followed by ":" mid-paragraph or after inline code
        out_col, map_col, err_col = lawnotes.renumber_footnotes_checked([
            "See also[^7]: next.",
            "`x`[^7]: literal text",
            "[^7]: real def.",
        ])
        self.assertIsNone(err_col, err_col)
        self.assertEqual(map_col, {7: 1})
        self.assertEqual(out_col[0], "See also[^1]: next.")
        self.assertEqual(out_col[1], "`x`[^1]: literal text")
        self.assertEqual(out_col[2], "[^1]: real def.")

        # 5. P2-5: wrapped chains and "or" joiner block renumbering
        for wrapped in (
            ["See footnotes 1,", "2 and 7.[^2][^1]", "[^1]: one", "[^2]: two"],
            ["See note 1", "and note 2.[^2][^1]", "[^1]: one", "[^2]: two"],
            ["See note 1 or 2.[^2][^1]", "[^1]: one", "[^2]: two"],
        ):
            _, _, err_w = lawnotes.renumber_footnotes_checked(wrapped)
            self.assertIsNotNone(err_w, wrapped[0])

        # 6. P2-6: nested > - ``` fences & 4-space indented closer don't leak into renumbering/IRAC/Attack Sheet
        nested_lines = [
            "> - ```",
            ">   [^7] inside blockquote list fence",
            ">   ==IgnoredNestedHighlight==",
            "> - ```",
            "",
            "```",
            "    ```",
            "[^7] still fenced after 4-space marker",
            "    ```",
            "```",
            "",
            "- ```",
            "      ```",
            "  [^7] still inside list fence after 4 extra spaces",
            "  ```",
            "",
            "Real[^7] body.",
            "",
            "[^7]: Live.",
        ]
        out_nf, map_nf, err_nf = lawnotes.renumber_footnotes_checked(nested_lines)
        self.assertIsNone(err_nf, err_nf)
        self.assertEqual(map_nf, {7: 1})
        self.assertEqual(out_nf[1], ">   [^7] inside blockquote list fence")
        self.assertEqual(out_nf[7], "[^7] still fenced after 4-space marker")
        self.assertEqual(out_nf[13], "  [^7] still inside list fence after 4 extra spaces")
        self.assertEqual(out_nf[16], "Real[^1] body.")
        self.assertEqual(out_nf[18], "[^1]: Live.")
        nf_attack = lawnotes.condense_attack_sheet([("Nested.md", nested_lines)])
        self.assertNotIn("IgnoredNestedHighlight", nf_attack)

        # 7. P3-1: OSCOLA ignores fenced/multiline-code pseudo-defs and slips
        osc_lines = [
            "```",
            "[^99]: Donoghue v. Stevenson",
            "```",
            "See `code",
            "[^99]: missing dot` here.",
        ]
        self.assertEqual(lawnotes.oscola_issues(osc_lines), [])

        # 8. P3-4: normal-mode write_export with outside symlink advances to Name (2).md cleanly
        outside_file = os.path.join(TMP, "outside_target.md")
        with open(outside_file, "w", encoding="utf-8") as fh:
            fh.write("KEEP OUTSIDE\n")
        sym_out = os.path.join(export_dir, "Sheet.md")
        os.symlink(outside_file, sym_out)
        with mock.patch.object(lawnotes, "EXPORT_DIR", export_dir), \
             mock.patch.object(lawnotes, "CACHE_DIR", tempfile.mkdtemp(dir=TMP)), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", False):
            def _write_sheet(p):
                with open(p, "w", encoding="utf-8") as fh:
                    fh.write("EXPORTED\n")
            dest, reason = lawnotes.write_export("Sheet", "md", _write_sheet)
            self.assertEqual(os.path.basename(dest), "Sheet (2).md")
            self.assertEqual(reason, "existing file kept")
            with open(outside_file, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "KEEP OUTSIDE\n")

        # 9. P3-5: folder Attack Sheet keeps Week 1.1 and Week 1.2 headings distinct
        sheet_dir = tempfile.mkdtemp(dir=TMP)
        week_dir = os.path.join(sheet_dir, "Tort")
        os.makedirs(week_dir)
        with open(os.path.join(week_dir, "Week 1.1.MD"), "w", encoding="utf-8") as fh:
            fh.write("==Duty of care==\n")
        with open(os.path.join(week_dir, "Week 1.2.MD"), "w", encoding="utf-8") as fh:
            fh.write("==Breach of duty==\n")
        with mock.patch.object(lawnotes, "NOTES_DIR", sheet_dir), \
             mock.patch.object(lawnotes, "EXPORT_DIR", tempfile.mkdtemp(dir=TMP)), \
             mock.patch.object(lawnotes, "CACHE_DIR", tempfile.mkdtemp(dir=TMP)), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", False):
            app_as = self._make_app(sheet_dir)
            app_as.open(os.path.join(week_dir, "Week 1.1.MD"))
            out_md = app_as.export_attack_sheet()
            with open(out_md, encoding="utf-8") as fh:
                md_text = fh.read()
            self.assertIn("## Week 1.1\n", md_text)
            self.assertIn("## Week 1.2\n", md_text)

    def test_round7_history_cwd_literal_case_comments_quotes_fences_spool_oscola_and_attack_sheet(self):
        TMP = tempfile.mkdtemp(prefix="lawnotes-r7-")
        self.addCleanup(lawnotes.shutil.rmtree, TMP, True)

        # 1. History snapshot from inside subfolder: --full-tree, --literal-pathspecs, cwd, APFS case lookup
        notes_dir = tempfile.mkdtemp(dir=TMP)
        sub_dir = os.path.join(notes_dir, "sub")
        other_dir = os.path.join(notes_dir, "other")
        hid_dir = os.path.join(notes_dir, ".hidden")
        os.makedirs(sub_dir)
        os.makedirs(other_dir)
        os.makedirs(hid_dir)
        with open(os.path.join(notes_dir, ".gitignore"), "w", encoding="utf-8") as fh:
            fh.write(".hidden/\n")
        sub_file = os.path.join(sub_dir, "a.md")
        other_file = os.path.join(other_dir, "b.md")
        readme_file = os.path.join(notes_dir, "README.md")
        lit_ign = os.path.join(hid_dir, "[2024] UKSC 1.md")
        glob_sib = os.path.join(hid_dir, "2 UKSC 1.md")
        for p, body in (
            (sub_file, "Alpha in sub\n"),
            (other_file, "Alpha in other\n"),
            (readme_file, "Alpha readme\n"),
            (lit_ign, "Target ignored literal\n"),
            (glob_sib, "Must stay untracked\n"),
        ):
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(body)

        hist_dir = tempfile.mkdtemp(dir=TMP)
        bundle_dir = tempfile.mkdtemp(dir=TMP)
        cache_dir = tempfile.mkdtemp(dir=TMP)
        with mock.patch.object(lawnotes, "NOTES_DIR", notes_dir), \
             mock.patch.object(lawnotes, "HISTORY_DIR", hist_dir), \
             mock.patch.object(lawnotes, "HISTORY_BUNDLES", bundle_dir), \
             mock.patch.object(lawnotes, "CACHE_DIR", cache_dir), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", False):
            hist = lawnotes.History()
            if hist.ok:
                old_cwd = os.getcwd()
                try:
                    os.chdir(sub_dir)
                    hist._extra_snapshot_paths = [".hidden/[2024] UKSC 1.md"]
                    self.assertTrue(hist.snapshot(wait=True))
                finally:
                    os.chdir(old_cwd)
                self.assertIn("sub/a.md", hist._last_snapshot_tracked)
                self.assertIn("other/b.md", hist._last_snapshot_tracked)
                self.assertIn(".hidden/[2024] UKSC 1.md", hist._last_snapshot_tracked)
                self.assertNotIn(".hidden/2 UKSC 1.md", hist._last_snapshot_tracked)
                # APFS case-insensitive spelling lookup (README.md vs readme.md)
                lower_readme = os.path.join(notes_dir, "readme.md")
                if os.path.exists(lower_readme):
                    self.assertEqual(hist.versions(lower_readme), hist.versions(readme_file))
                    self.assertTrue(hist.versions(lower_readme))
                # Bulk Replace succeeds on closed other/b.md even when snapshot ran from inside sub/
                app_rep = self._make_app(notes_dir)
                app_rep.history = hist
                app_rep.open(sub_file)
                with mock.patch.object(app_rep, "pick", return_value=None):
                    app_rep.replace_everywhere("Alpha", "Beta", app_rep.notes_containing("Alpha"))
                with open(other_file, encoding="utf-8") as fh:
                    self.assertEqual(fh.read(), "Beta in other\n")

        # 2. Same-line comment backtick does not hide live footnote ref
        same_line_comment_tick = [
            "Stray `tick, live[^7] // comment with `",
            "",
            "[^7]: Authority.",
        ]
        out_sc, map_sc, err_sc = lawnotes.renumber_footnotes_checked(same_line_comment_tick)
        self.assertIsNone(err_sc, err_sc)
        self.assertEqual(map_sc, {7: 1})
        self.assertEqual(out_sc[0], "Stray `tick, live[^1] // comment with `")
        self.assertEqual(out_sc[2], "[^1]: Authority.")

        # 3. Wrapped cross-reference in a blockquote is blocked, while blank `>` separates paragraphs
        bq_wrap = [
            "First[^2] then[^1].",
            "> See note",
            "> 1 above.",
            "",
            "[^1]: One.",
            "[^2]: Two.",
        ]
        _, _, err_bq = lawnotes.renumber_footnotes_checked(bq_wrap)
        self.assertIsNotNone(err_bq)
        self.assertIn("ambiguous", err_bq)

        bq_def_wrap = [
            "First[^2] then[^1].",
            "",
            "[^1]: One.",
            "[^2]: Intro.",
            "    > See note",
            "    > 1 above.",
        ]
        _, _, err_def_bq = lawnotes.renumber_footnotes_checked(bq_def_wrap)
        self.assertIsNotNone(err_def_bq)

        bq_para_sep = [
            "First[^2] then[^1].",
            "> See note",
            ">",
            "> 1 above.",
            "",
            "[^1]: One.",
            "[^2]: Two.",
        ]
        out_sep, map_sep, err_sep = lawnotes.renumber_footnotes_checked(bq_para_sep)
        self.assertIsNone(err_sep, err_sep)
        self.assertEqual(map_sep, {2: 1, 1: 2})
        self.assertEqual(out_sep[0], "First[^1] then[^2].")

        # 4. Shared fence scanner: footnote-header fence and blockquote+list+blank+fence
        fn_hdr_fence = [
            "Live[^7]",
            "",
            "[^7]: ~~~",
            "    Literal [^7] ==secret==",
            "    ~~~",
        ]
        out_fh, map_fh, err_fh = lawnotes.renumber_footnotes_checked(fn_hdr_fence)
        self.assertIsNone(err_fh, err_fh)
        self.assertEqual(map_fh, {7: 1})
        self.assertEqual(out_fh, [
            "Live[^1]",
            "",
            "[^1]: ~~~",
            "    Literal [^7] ==secret==",
            "    ~~~",
        ])
        self.assertEqual(lawnotes.oscola_issues(fn_hdr_fence), [])
        self.assertNotIn("secret", lawnotes.condense_attack_sheet([("F.md", fn_hdr_fence)]))

        bq_list_fence = [
            "Live[^7]",
            "",
            "> 100. Example",
            ">",
            ">      ~~~",
            ">      Literal [^7] ==secret==",
            ">      ~~~",
            "",
            "[^7]: Authority.",
        ]
        out_bl, map_bl, err_bl = lawnotes.renumber_footnotes_checked(bq_list_fence)
        self.assertIsNone(err_bl, err_bl)
        self.assertEqual(map_bl, {7: 1})
        self.assertEqual(out_bl[0], "Live[^1]")
        self.assertEqual(out_bl[5], ">      Literal [^7] ==secret==")
        self.assertEqual(out_bl[8], "[^1]: Authority.")
        self.assertNotIn("secret", lawnotes.condense_attack_sheet([("B.md", bq_list_fence)]))

        fn_hdr_indented_fence = [
            "Live[^7]",
            "",
            "[^7]:    ~~~",
            "    Literal [^9] ==secret==",
            "    ~~~",
        ]
        out_fh4, map_fh4, err_fh4 = lawnotes.renumber_footnotes_checked(fn_hdr_indented_fence)
        self.assertIsNone(err_fh4, err_fh4)
        self.assertEqual(map_fh4, {7: 1})
        self.assertEqual(out_fh4[3], "    Literal [^9] ==secret==")
        self.assertNotIn("secret", lawnotes.condense_attack_sheet([("F4.md", fn_hdr_indented_fence)]))

        bq_blank_indented_code = [
            "Live[^7]",
            "",
            "> Paragraph",
            ">",
            ">     indented code [^7]",
            "",
            "[^7]: Authority.",
        ]
        out_bqc, map_bqc, err_bqc = lawnotes.renumber_footnotes_checked(bq_blank_indented_code)
        self.assertIsNone(err_bqc, err_bqc)
        self.assertEqual(map_bqc, {7: 1})
        self.assertEqual(out_bqc[0], "Live[^1]")
        self.assertEqual(out_bqc[4], ">     indented code [^7]")
        self.assertEqual(out_bqc[6], "[^1]: Authority.")

        # 5. Spool overflow (>4096) drains completely, surrogate rewrite stays valid, modal ack tracks seq
        spool = tempfile.mkdtemp(dir=TMP)
        sn_notes = tempfile.mkdtemp(dir=TMP)
        with open(os.path.join(sn_notes, "A.md"), "w", encoding="utf-8") as fh:
            fh.write("# A\n")
        with open(os.path.join(sn_notes, "B.md"), "w", encoding="utf-8") as fh:
            fh.write("# B\n")
        for idx in range(1, 4097):
            with open(os.path.join(spool, f"fenced-{idx:012d}-a.json"), "w", encoding="utf-8") as fh:
                fh.write('{"cmd":"pin_tab","pinned":false}\n')
        with open(os.path.join(spool, "fenced-000000004097-z.json"), "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"cmd": "new_tab", "path": os.path.join(sn_notes, "B.md")}) + "\n")

        with mock.patch.object(lawnotes, "NOTES_DIR", sn_notes), \
             mock.patch.object(lawnotes, "SESSION_FILE", spool), \
             mock.patch.object(lawnotes, "CACHE_DIR", tempfile.mkdtemp(dir=TMP)), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", False), \
             mock.patch.object(lawnotes, "REPORT_TABS", True):
            app_sp = self._make_app(sn_notes)
            app_sp.open(os.path.join(sn_notes, "A.md"))
            app_sp._max_seen_fence_seq = 4097
            for _ in range(16):
                if not app_sp.check_inbox():
                    break
            self.assertEqual(os.listdir(spool), [])
            self.assertEqual(app_sp._ack_seq, 4097)
            self.assertEqual(os.path.basename(app_sp.buf.path), "B.md")

            # Surrogate character in deferred (>64 cmd) spool file falls back to ensure_ascii=True
            big_cmds = [{"cmd": "pin_tab", "pinned": False} for _ in range(64)] + [{"cmd": "open", "path": "\ud800"}]
            with open(os.path.join(spool, "fenced-000000004098-s.json"), "w", encoding="utf-8") as fh:
                json.dump({"cmds": big_cmds}, fh, ensure_ascii=True)
            app_sp._consume_session_file(max_seq=4098, signal_more=False)
            self.assertEqual(len(os.listdir(spool)), 1)
            for _ in range(8):
                if not app_sp.check_inbox():
                    break
            self.assertEqual(os.listdir(spool), [])
            self.assertEqual(app_sp._ack_seq, 4098)

            # Modal rejection sets ack + rejected=True; picker nav + close_others waits until drained
            with open(os.path.join(spool, "fenced-000000004099-r.json"), "w", encoding="utf-8") as fh:
                fh.write('{"cmd":"close_others","id":"tab-1"}\n')
            buf_out = io.StringIO()
            with mock.patch.object(sys, "stdout", buf_out):
                app_sp._drain_modal_inbox(allow_nav=False, max_seq=4099)
            self.assertEqual(app_sp._ack_seq, 4099)
            self.assertIn('"rejected":true', buf_out.getvalue())
            self.assertIn('"ack":4099', buf_out.getvalue())

            with open(os.path.join(spool, "fenced-000000004100-n.json"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmds": [
                    {"cmd": "renumber_footnotes"},
                    {"cmd": "new_tab", "path": os.path.join(sn_notes, "A.md")},
                    {"cmd": "close_others", "path": os.path.join(sn_notes, "A.md")},
                ]}) + "\n")
            buf_nav = io.StringIO()
            with mock.patch.object(sys, "stdout", buf_nav):
                nav = app_sp._drain_modal_inbox(allow_nav=True, max_seq=4100)
            self.assertNotIn('"rejected":true', buf_nav.getvalue())
            self.assertEqual([c["cmd"] for c in nav], ["new_tab", "close_others"])
            self.assertEqual(app_sp._ack_seq, 4099)
            app_sp._drain_pending_cmds(extra=nav)
            self.assertEqual(app_sp._ack_seq, 4100)
            self.assertEqual(len(app_sp.tabs), 1)

        # 6. OSCOLA final full stop placement before inline code / // comment
        iss_code = lawnotes.oscola_issues(["[^7]: See `foo`"])
        self.assertEqual(len(iss_code), 1)
        self.assertEqual(iss_code[0][1], len("[^7]: See `foo`"))
        iss_cmt = lawnotes.oscola_issues(["[^7]: See `foo` // comment"])
        self.assertEqual(len(iss_cmt), 1)
        self.assertEqual(iss_cmt[0][1], len("[^7]: See `foo`"))

        # 7. Folder Attack Sheet keeps Topic.MD and Topic.md.MD headings distinct
        dup_notes = tempfile.mkdtemp(dir=TMP)
        tort_dir = os.path.join(dup_notes, "Tort")
        os.makedirs(tort_dir)
        with open(os.path.join(tort_dir, "Topic.MD"), "w", encoding="utf-8") as fh:
            fh.write("==First topic==\n")
        with open(os.path.join(tort_dir, "Topic.md.MD"), "w", encoding="utf-8") as fh:
            fh.write("==Second topic==\n")
        with mock.patch.object(lawnotes, "NOTES_DIR", dup_notes), \
             mock.patch.object(lawnotes, "EXPORT_DIR", tempfile.mkdtemp(dir=TMP)), \
             mock.patch.object(lawnotes, "CACHE_DIR", tempfile.mkdtemp(dir=TMP)), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", False):
            app_dup = self._make_app(dup_notes)
            app_dup.open(os.path.join(tort_dir, "Topic.MD"))
            dup_md_path = app_dup.export_attack_sheet()
            with open(dup_md_path, encoding="utf-8") as fh:
                dup_md = fh.read()
            self.assertIn("## Topic\n", dup_md)
            self.assertIn("## Topic.md\n", dup_md)

    def test_round8_trim_tabs_blockquote_masks_indented_code_casing_history_and_modal_close_others(self):
        # 1. _trim_tabs keeps self.tab_index valid across evictions when active tab is at end
        trim_notes = tempfile.mkdtemp(dir=TMP)
        with mock.patch.object(lawnotes, "NOTES_DIR", trim_notes), \
             mock.patch.object(lawnotes, "CACHE_DIR", tempfile.mkdtemp(dir=TMP)), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", False), \
             mock.patch.object(lawnotes, "REPORT_TABS", False):
            app_tr = self._make_app(trim_notes)
            app_tr.tabs = []
            for idx in range(14):
                p = os.path.join(trim_notes, f"N{idx:02d}.md")
                with open(p, "w", encoding="utf-8") as fh:
                    fh.write(f"# {idx}\n")
                b = lawnotes.Buffer(p)
                pane = lawnotes.Pane()
                pane.buf = b
                tab = app_tr._make_tab(pane=pane, pinned=(idx < 10))
                tab.last_used = float(idx)
                app_tr.tabs.append(tab)
            app_tr.tab_index = len(app_tr.tabs) - 1
            app_tr.pane = app_tr.tabs[app_tr.tab_index].pane
            app_tr.buf = app_tr.pane.buf
            app_tr._trim_tabs()
            self.assertEqual(len(app_tr.tabs), app_tr.MAX_TABS)
            self.assertEqual(app_tr.tabs[app_tr.tab_index].pane, app_tr.pane)

        # 2. _mask_footnote_lines splits quoted prose paragraphs on blank '>' lines
        quoted_split = [
            "> stray `",
            ">",
            "> Text[^7] and stray `",
            "",
            "Live[^9]",
            "",
            "[^7]: Seven.",
            "[^9]: Nine.",
        ]
        out_qs, map_qs, err_qs = lawnotes.renumber_footnotes_checked(quoted_split)
        self.assertIsNone(err_qs, err_qs)
        self.assertEqual(map_qs, {7: 1, 9: 2})
        self.assertEqual(out_qs[2], "> Text[^1] and stray `")
        self.assertEqual(out_qs[4], "Live[^2]")

        # 3. Indented code on/after container openers & closed fences keeps literal [^7] untouched
        indented_cases = [
            (["Live[^7]", "", "-     sample [^7]", "      second line [^7]", "", "[^7]: Authority."], [2, 3]),
            (["Live[^7]", "", ">", ">     sample [^7]", "", "[^7]: Authority."], [3]),
            (["Live[^7]", "", ">     sample [^7]", "", "[^7]: Authority."], [2]),
            (["Live[^7]", "", ">", "    code [^7]", "", "[^7]: Authority."], [3]),
            (["Live[^7]", "", "- a", ">", "    ~~~", "    code [^7]", "    ~~~", "", "[^7]: Authority."], [5]),
            (["Live[^7]", "", "- ```", "  a", "  ```", "lazy", "", "    code [^7]", "", "[^7]: Authority."], [7]),
        ]
        for lines_case, code_idxs in indented_cases:
            out_ic, map_ic, err_ic = lawnotes.renumber_footnotes_checked(lines_case)
            self.assertIsNone(err_ic, (lines_case, err_ic))
            self.assertEqual(map_ic, {7: 1})
            self.assertEqual(out_ic[0], "Live[^1]")
            for ci in code_idxs:
                self.assertEqual(out_ic[ci], lines_case[ci])

        # 4. _canonical_rel_casing requires case-folded name match before samestat (symlinks/hardlinks lose)
        case_root = tempfile.mkdtemp(dir=TMP)
        target_p = os.path.join(case_root, "Target.md")
        alias_p = os.path.join(case_root, "Alias.md")
        hard_p = os.path.join(case_root, "Hard.md")
        with open(target_p, "w", encoding="utf-8") as fh:
            fh.write("# Target\n")
        os.symlink(target_p, alias_p)
        os.link(target_p, hard_p)
        fake_entries = [
            mock.Mock(name="Alias.md", path=alias_p),
            mock.Mock(name="Hard.md", path=hard_p),
            mock.Mock(name="Target.md", path=target_p),
        ]
        for fe, nm in zip(fake_entries, ("Alias.md", "Hard.md", "Target.md")):
            fe.name = nm
        with mock.patch("os.scandir") as mock_scandir:
            mock_scandir.return_value.__enter__.return_value = iter(fake_entries)
            self.assertEqual(lawnotes._canonical_rel_casing(case_root, "target.md"), "Target.md")

        # 5. Relative HISTORY_DIR works even when History.git passes cwd=real_notes
        rel_base = tempfile.mkdtemp(dir=TMP)
        rel_notes = os.path.join(rel_base, "notes")
        os.makedirs(rel_notes)
        with open(os.path.join(rel_notes, "Case.md"), "w", encoding="utf-8") as fh:
            fh.write("Version 1\n")
        orig_cwd = os.getcwd()
        os.chdir(rel_base)
        try:
            with mock.patch.object(lawnotes, "NOTES_DIR", rel_notes), \
                 mock.patch.object(lawnotes, "HISTORY_DIR", "rel-history.git"), \
                 mock.patch.object(lawnotes, "TUTORIAL_MODE", False):
                hist = lawnotes.History()
                self.assertTrue(hist.snapshot(wait=True))
                versions = hist.versions(os.path.join(rel_notes, "Case.md"))
                self.assertEqual(len(versions), 1)
        finally:
            os.chdir(orig_cwd)

        # 6. Mixed modal batch dropping close_others before first nav emits rejected=True after nav finishes
        mod_notes = tempfile.mkdtemp(dir=TMP)
        mod_spool = tempfile.mkdtemp(dir=TMP)
        for nm in ("A.md", "B.md"):
            with open(os.path.join(mod_notes, nm), "w", encoding="utf-8") as fh:
                fh.write(f"# {nm}\n")
        with open(os.path.join(mod_spool, "fenced-000000000005-m.json"), "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"cmds": [
                {"cmd": "close_others", "path": os.path.join(mod_notes, "A.md")},
                {"cmd": "switch_tab", "path": os.path.join(mod_notes, "B.md")},
            ]}) + "\n")
        with mock.patch.object(lawnotes, "NOTES_DIR", mod_notes), \
             mock.patch.object(lawnotes, "SESSION_FILE", mod_spool), \
             mock.patch.object(lawnotes, "CACHE_DIR", tempfile.mkdtemp(dir=TMP)), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", False), \
             mock.patch.object(lawnotes, "REPORT_TABS", True):
            app_m = self._make_app(mod_notes)
            app_m.open(os.path.join(mod_notes, "A.md"))
            app_m.new_tab(os.path.join(mod_notes, "B.md"))
            app_m.switch_tab(0)
            nav = app_m._drain_modal_inbox(allow_nav=True, max_seq=5)
            self.assertEqual([c["cmd"] for c in nav], ["switch_tab"])
            self.assertTrue(bool(app_m._rejected_seqs))
            app_m._drain_pending_cmds(extra=nav)
            out_rep = io.StringIO()
            with mock.patch.object(sys, "stdout", out_rep):
                app_m.report_tabs()
            self.assertIn('"ack":5', out_rep.getvalue())
            self.assertIn('"rejected":true', out_rep.getvalue())
            self.assertFalse(bool(app_m._rejected_seqs))

    def test_round9_deferred_modal_rejection_quoted_headings_non1_ordered_and_inbox_budget(self):
        # 1. Deferred modal rejection on allow_nav=False while a prior seq is running carries onto its own ack
        def_notes = tempfile.mkdtemp(dir=TMP)
        def_spool = tempfile.mkdtemp(dir=TMP)
        for nm in ("A.md", "B.md"):
            with open(os.path.join(def_notes, nm), "w", encoding="utf-8") as fh:
                fh.write(f"# {nm}\n")
        with open(os.path.join(def_spool, "fenced-000000000002-r.json"), "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"cmd": "close_others", "path": os.path.join(def_notes, "A.md")}) + "\n")
        with mock.patch.object(lawnotes, "NOTES_DIR", def_notes), \
             mock.patch.object(lawnotes, "SESSION_FILE", def_spool), \
             mock.patch.object(lawnotes, "CACHE_DIR", tempfile.mkdtemp(dir=TMP)), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", False), \
             mock.patch.object(lawnotes, "REPORT_TABS", True):
            app_r = self._make_app(def_notes)
            app_r.open(os.path.join(def_notes, "A.md"))
            app_r._running_cmd_depth = 1
            app_r._max_seen_fence_seq = 1
            app_r._ack_seq = 0
            out_imm = io.StringIO()
            with mock.patch.object(sys, "stdout", out_imm):
                nav = app_r._drain_modal_inbox(allow_nav=False, max_seq=2)
            self.assertEqual(nav, [])
            self.assertEqual(out_imm.getvalue(), "")
            self.assertEqual(app_r._rejected_seqs.get("close_others"), 2)
            app_r._running_cmd_depth = 0
            app_r._drain_pending_cmds()
            self.assertEqual(app_r._ack_seq, 2)
            out_later = io.StringIO()
            with mock.patch.object(sys, "stdout", out_later):
                app_r.report_tabs()
            self.assertIn('"ack":2', out_later.getvalue())
            self.assertIn('"rejected":true', out_later.getvalue())
            self.assertEqual(app_r._rejected_seqs, {})
            app_r._reported_tabs = None
            out_next = io.StringIO()
            with mock.patch.object(sys, "stdout", out_next):
                app_r.report_tabs()
            self.assertIn('"ack":2', out_next.getvalue())
            self.assertNotIn('"rejected"', out_next.getvalue())

        # 2. Mixed modal batch keeping reorder_tab does not false-reject; dropping all reorder_tab/close_others rejects
        mix_notes = tempfile.mkdtemp(dir=TMP)
        mix_spool = tempfile.mkdtemp(dir=TMP)
        for nm in ("A.md", "B.md"):
            with open(os.path.join(mix_notes, nm), "w", encoding="utf-8") as fh:
                fh.write(f"# {nm}\n")
        with mock.patch.object(lawnotes, "NOTES_DIR", mix_notes), \
             mock.patch.object(lawnotes, "SESSION_FILE", mix_spool), \
             mock.patch.object(lawnotes, "CACHE_DIR", tempfile.mkdtemp(dir=TMP)), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", False), \
             mock.patch.object(lawnotes, "REPORT_TABS", True):
            app_m2 = self._make_app(mix_notes)
            app_m2.open(os.path.join(mix_notes, "A.md"))
            app_m2.new_tab(os.path.join(mix_notes, "B.md"))
            with open(os.path.join(mix_spool, "fenced-000000000006-k.json"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmds": [
                    {"cmd": "reorder_tab", "path": os.path.join(mix_notes, "A.md"), "index": 1},
                    {"cmd": "switch_tab", "path": os.path.join(mix_notes, "B.md")},
                    {"cmd": "reorder_tab", "path": os.path.join(mix_notes, "A.md"), "index": 0},
                ]}) + "\n")
            nav_keep = app_m2._drain_modal_inbox(allow_nav=True, max_seq=6)
            self.assertEqual([c["cmd"] for c in nav_keep], ["switch_tab", "reorder_tab"])
            self.assertEqual(app_m2._rejected_seqs, {})
            app_m2._drain_pending_cmds(extra=nav_keep)
            out_keep = io.StringIO()
            with mock.patch.object(sys, "stdout", out_keep):
                app_m2.report_tabs()
            self.assertIn('"ack":6', out_keep.getvalue())
            self.assertNotIn('"rejected"', out_keep.getvalue())

            with open(os.path.join(mix_spool, "fenced-000000000007-d.json"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmds": [
                    {"cmd": "reorder_tab", "path": os.path.join(mix_notes, "A.md"), "index": 1},
                    {"cmd": "switch_tab", "path": os.path.join(mix_notes, "B.md")},
                ]}) + "\n")
            nav_drop = app_m2._drain_modal_inbox(allow_nav=True, max_seq=7)
            self.assertEqual([c["cmd"] for c in nav_drop], ["switch_tab"])
            self.assertEqual(app_m2._rejected_seqs.get("reorder_tab"), 7)
            app_m2._drain_pending_cmds(extra=nav_drop)
            out_drop = io.StringIO()
            with mock.patch.object(sys, "stdout", out_drop):
                app_m2.report_tabs()
            self.assertIn('"ack":7', out_drop.getvalue())
            self.assertIn('"rejected":true', out_drop.getvalue())

            # Cross-kind dropped close_others before kept [switch_tab, reorder_tab] still preserves close_others rejection
            with open(os.path.join(mix_spool, "fenced-000000000008-x.json"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmds": [
                    {"cmd": "close_others", "path": os.path.join(mix_notes, "A.md")},
                    {"cmd": "switch_tab", "path": os.path.join(mix_notes, "B.md")},
                    {"cmd": "reorder_tab", "path": os.path.join(mix_notes, "A.md"), "index": 0},
                ]}) + "\n")
            nav_cross = app_m2._drain_modal_inbox(allow_nav=True, max_seq=8)
            self.assertEqual([c["cmd"] for c in nav_cross], ["switch_tab", "reorder_tab"])
            self.assertEqual(app_m2._rejected_seqs.get("close_others"), 8)
            app_m2._drain_pending_cmds(extra=nav_cross)
            out_cross = io.StringIO()
            with mock.patch.object(sys, "stdout", out_cross):
                app_m2.report_tabs()
            self.assertIn('"ack":8', out_cross.getvalue())
            self.assertIn('"rejected":true', out_cross.getvalue())
            self.assertEqual(app_m2._rejected_seqs, {})

        # 3. Quoted heading with 2-space indent splits inline-code run cleanly
        out_q2, map_q2, err_q2 = lawnotes.renumber_footnotes_checked(
            ["Live[^7]", "", "> stray `", ">   # Heading[^7] and stray `", "", "[^7]: Authority."]
        )
        self.assertEqual(map_q2, {7: 1})
        self.assertIsNone(err_q2)
        self.assertEqual(out_q2[3], ">   # Heading[^1] and stray `")

        # 4. Indented code directly after ATX heading (inside or outside containers) stays masked
        for sample in (
            ["Live[^7]", "", "> # Examples", ">     literal [^7]", "", "[^7]: Authority."],
            ["Live[^7]", "", "> intro", "> # Examples", ">     literal [^7]", "", "[^7]: Authority."],
            ["Live[^7]", "", "# Examples", "    literal [^7]", "", "[^7]: Authority."],
            ["Live[^7]", "", "- item", "# Examples", "    literal [^7]", "", "[^7]: Authority."],
        ):
            out_h, map_h, err_h = lawnotes.renumber_footnotes_checked(sample)
            self.assertEqual(map_h, {7: 1})
            self.assertIsNone(err_h)
            lit_idx = next(i for i, ln in enumerate(sample) if "literal" in ln)
            self.assertEqual(out_h[lit_idx], sample[lit_idx])

        # 5. Non-1 ordered list does not interrupt paragraph as indented code, while sibling/bq container does
        for sample in (
            ["Live[^7] text", "2.     sample [^7]", "", "[^7]: Authority."],
            ["> Live[^7] text", "> 2.     sample [^7]", "", "[^7]: Authority."],
        ):
            out_p, map_p, err_p = lawnotes.renumber_footnotes_checked(sample)
            self.assertEqual(map_p, {7: 1})
            self.assertIsNone(err_p)
            self.assertIn("sample [^1]", out_p[1])
        for sample in (
            ["1. first[^7]", "2.     sample [^7]", "", "[^7]: Authority."],
            ["Live[^7] text", "> 2.     sample [^7]", "", "[^7]: Authority."],
        ):
            out_c, map_c, err_c = lawnotes.renumber_footnotes_checked(sample)
            self.assertEqual(map_c, {7: 1})
            self.assertIsNone(err_c)
            self.assertEqual(out_c[1], sample[1])

        # 6. 50 ms deadline bounds passes inside _consume_session_until_idle and _handle(("inbox", ...))
        bud_notes = tempfile.mkdtemp(dir=TMP)
        with mock.patch.object(lawnotes, "NOTES_DIR", bud_notes), \
             mock.patch.object(lawnotes, "CACHE_DIR", tempfile.mkdtemp(dir=TMP)), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", False):
            app_b = self._make_app(bud_notes)
            app_b._spool_backlog = {"x": (0, "x", "x")}
            app_b._spool_sweeping = False
            app_b._spool_overflow = False
            app_b._pending_nav_cmds = []
            app_b._running_cmd_depth = 0
            app_b._ack_seq = 0
            app_b._max_seen_fence_seq = 1
            calls = []
            ticks = [100.0]

            def fake_mono():
                ticks[0] += 0.015
                return ticks[0]

            def fake_consume(**_kw):
                calls.append(1)
                return True

            with mock.patch.object(lawnotes.time, "monotonic", side_effect=fake_mono), \
                 mock.patch.object(app_b, "_consume_session_file", side_effect=fake_consume):
                app_b._consume_session_until_idle(deadline=100.065)
            self.assertGreaterEqual(len(calls), 1)
            self.assertLess(len(calls), 64)
            self.assertTrue(app_b._inbox_signal)
            self.assertEqual(app_b._ack_seq, 0)

            calls.clear()
            app_b._inbox_signal = False
            ticks[0] = 200.0
            with mock.patch.object(lawnotes.time, "monotonic", side_effect=fake_mono), \
                 mock.patch.object(app_b, "normalise", return_value=("inbox", 1)), \
                 mock.patch.object(app_b, "_consume_session_file", side_effect=fake_consume):
                res = app_b._handle(("inbox", 1))
            self.assertEqual(res, "inbox")
            self.assertGreaterEqual(len(calls), 1)
            self.assertLess(len(calls), 64)
            self.assertTrue(app_b._inbox_signal)
            self.assertEqual(app_b._ack_seq, 0)

    def test_round10_thematic_breaks_post_fence_typing_attack_sheet_and_code_masking(self):
        # 1. Thematic breaks (***, ---, > ***) open blank/container boundaries for indented code & inline-code runs
        for sample in (
            ["Live[^7]", "***", "2.     literal [^7]", "", "[^7]: Authority."],
            ["Live[^7]", "---", "    literal [^7]", "", "[^7]: Authority."],
            ["Live[^7]", "> ***", ">     literal [^7]", "", "[^7]: Authority."],
        ):
            out_tb, map_tb, err_tb = lawnotes.renumber_footnotes_checked(sample)
            self.assertEqual(map_tb, {7: 1})
            self.assertIsNone(err_tb)
            lit_idx = next(i for i, ln in enumerate(sample) if "literal" in ln)
            self.assertEqual(out_tb[lit_idx], sample[lit_idx])

        out_tq, map_tq, err_tq = lawnotes.renumber_footnotes_checked(
            ["> stray `", "> ***", "> real [^7]", "", "[^7]: Authority."]
        )
        self.assertEqual(map_tq, {7: 1})
        self.assertIsNone(err_tq)
        self.assertEqual(out_tq[2], "> real [^1]")

        # 2. Post-fence keystroke ('X') does not preempt a deadline-split fenced switch_tab command
        pf_notes = tempfile.mkdtemp(dir=TMP)
        pf_spool = tempfile.mkdtemp(dir=TMP)
        note_a = os.path.join(pf_notes, "A.md")
        note_b = os.path.join(pf_notes, "B.md")
        with open(note_a, "w", encoding="utf-8") as fh:
            fh.write("# Alpha\n")
        with open(note_b, "w", encoding="utf-8") as fh:
            fh.write("# Beta\n")
        with mock.patch.object(lawnotes, "NOTES_DIR", pf_notes), \
             mock.patch.object(lawnotes, "SESSION_FILE", pf_spool), \
             mock.patch.object(lawnotes, "CACHE_DIR", tempfile.mkdtemp(dir=TMP)), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", False):
            app_pf = self._make_app(pf_notes)
            app_pf.open(note_a)
            app_pf.new_tab(note_b)
            app_pf.switch_tab(0)
            b_id = app_pf.tabs[1].id
            with open(os.path.join(pf_spool, "fenced-000000000001-a.json"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmd": "pin_tab", "id": b_id, "pinned": True}) + "\n")
            with open(os.path.join(pf_spool, "fenced-000000000002-b.json"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmd": "switch_tab", "id": b_id}) + "\n")

            key_events = [("inbox", 2), "X", "\x11"]
            clock = [1000.0]

            def fake_mono_pf():
                clock[0] += 0.060  # pass 1 reaches deadline so switch_tab waits for next inbox slice
                return clock[0]

            def fake_get_key():
                return key_events.pop(0) if key_events else "\x11"

            orig_handle = app_pf.handle

            def test_handle(k):
                if k == "\x11":
                    return "quit"
                return orig_handle(k)

            with mock.patch.object(app_pf, "SESSION_MAX_FILES_PER_PASS", 1), \
                 mock.patch.object(lawnotes, "write_running"), \
                 mock.patch.object(lawnotes, "clear_running"), \
                 mock.patch.object(lawnotes, "take_request", return_value=None), \
                 mock.patch.object(lawnotes, "abbreviation_rejects", return_value=[]), \
                 mock.patch.object(lawnotes.time, "monotonic", side_effect=fake_mono_pf), \
                 mock.patch.object(app_pf, "draw"), \
                 mock.patch.object(app_pf, "get_key", side_effect=fake_get_key), \
                 mock.patch.object(app_pf, "handle", side_effect=test_handle), \
                 mock.patch.object(app_pf, "safe_save", return_value=True), \
                 mock.patch.object(app_pf.history, "snapshot"):
                app_pf.run(path=note_a)

            self.assertEqual(os.path.realpath(app_pf.buf.path), os.path.realpath(note_b))
            tab_a = next(t for t in app_pf.tabs if os.path.realpath(t.pane.buf.path) == os.path.realpath(note_a))
            tab_b = next(t for t in app_pf.tabs if os.path.realpath(t.pane.buf.path) == os.path.realpath(note_b))
            self.assertIn("X", tab_b.pane.buf.lines[0])
            self.assertNotIn("X", "\n".join(tab_a.pane.buf.lines))

        # 3. --attack-sheet on missing single note exits non-zero
        miss_notes = tempfile.mkdtemp(dir=TMP)
        r_miss = subprocess.run(
            [sys.executable, os.path.join(ROOT, "lawnotes.py"), "--attack-sheet", "DoesNotExist.md"],
            capture_output=True, text=True,
            env={**os.environ, "LAWNOTES_DIR": miss_notes, "LAWNOTES_SPELL": "0"},
            timeout=30,
        )
        self.assertEqual(r_miss.returncode, 1)
        self.assertIn("note not found", r_miss.stderr.lower())

        # 4. Authority Hub and IRAC skip fenced, indented, and inline-code citations
        code_note = [
            "## Problem: Negligence",
            "### Issue",
            "Does D owe a duty?",
            "### Rule",
            "Compare `Donoghue v Stevenson` or `Occupiers' Liability Act 1957`:",
            "",
            "    Caparo Industries v Dickman [1990] 2 AC 605",
            "```",
            "R v Brown [1994] 1 AC 212",
            "```",
            "### Application",
            "Here D clearly owed C a duty on the facts.",
            "### Conclusion",
            "Liable.",
        ]
        hub = lawnotes.authority_hub_entries([("Note.md", "Note.md", code_note)])
        self.assertEqual(hub["cases"], [])
        self.assertEqual(hub["statutes"], [])
        self.assertIn("Rule section cites no case or statute", [m[3] for m in lawnotes.irac_issues(code_note)])

    def test_round11_codex_r2_thematic_break_scandir_lockout_rejected_cmds_and_multiline_code(self):
        # 1. Container-aware thematic break in list item keeps [^7] and [^7]: in sync;
        #    4-space indented line without blank/list container does not falsely break inline code
        out_lt, map_lt, err_lt = lawnotes.renumber_footnotes_checked(
            ["- item", "  stray `", "    ***", "  body [^7]", "", "[^7]: Authority."]
        )
        self.assertIsNone(err_lt, err_lt)
        self.assertEqual(map_lt, {7: 1})
        self.assertEqual(out_lt[3], "  body [^1]")
        self.assertEqual(out_lt[5], "[^1]: Authority.")

        out_p4, map_p4, err_p4 = lawnotes.renumber_footnotes_checked(
            ["stray `", "    ***", "end [^7]`", "", "Live[^7]", "", "[^7]: Authority."]
        )
        self.assertIsNone(err_p4, err_p4)
        self.assertEqual(map_p4, {7: 1})
        self.assertEqual(out_p4[2], "end [^7]`")
        self.assertEqual(out_p4[4], "Live[^1]")

        # 2. Failed os.scandir() or non-progressing inbox flag never locks out keyboard input (^Q still quits)
        lock_notes = tempfile.mkdtemp(dir=TMP)
        lock_spool = tempfile.mkdtemp(dir=TMP)
        note_l = os.path.join(lock_notes, "Note.md")
        with open(note_l, "w", encoding="utf-8") as fh:
            fh.write("# Note\n")
        with mock.patch.object(lawnotes, "NOTES_DIR", lock_notes), \
             mock.patch.object(lawnotes, "SESSION_FILE", lock_spool), \
             mock.patch.object(lawnotes, "CACHE_DIR", tempfile.mkdtemp(dir=TMP)), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", False):
            app_lk = self._make_app(lock_notes)
            app_lk.open(note_l)
            app_lk._spool_sweeping = True
            app_lk._scan_cursor = 10
            app_lk._spool_backlog = {"stuck": (1, os.path.join(lock_spool, "missing.json"), "missing.json")}
            keys = ["\x11"]

            def fake_get_key_lk():
                return keys.pop(0) if keys else "\x11"

            def fake_handle_lk(k):
                return "quit" if k == "\x11" else None

            with mock.patch.object(lawnotes, "write_running"), \
                 mock.patch.object(lawnotes, "clear_running"), \
                 mock.patch.object(lawnotes, "take_request", return_value=None), \
                 mock.patch.object(lawnotes, "abbreviation_rejects", return_value=[]), \
                 mock.patch("os.scandir", side_effect=PermissionError("denied")), \
                 mock.patch.object(app_lk, "draw"), \
                 mock.patch.object(app_lk, "get_key", side_effect=fake_get_key_lk), \
                 mock.patch.object(app_lk, "handle", side_effect=fake_handle_lk), \
                 mock.patch.object(app_lk, "safe_save", return_value=True), \
                 mock.patch.object(app_lk.history, "snapshot"):
                app_lk.run(path=note_l)

            self.assertEqual(app_lk.exit_reason, "quit with ^Q")
            self.assertFalse(app_lk._spool_sweeping)
            self.assertEqual(app_lk._spool_backlog, {})
            self.assertFalse(app_lk._inbox_signal)
            self.assertEqual(app_lk._ack_seq, 0)

        # 3. Reverse cross-kind modal batch [reorder_tab, switch_tab, close_others] emits rejected_cmds=["reorder_tab"]
        rev_notes = tempfile.mkdtemp(dir=TMP)
        rev_spool = tempfile.mkdtemp(dir=TMP)
        for nm in ("A.md", "B.md"):
            with open(os.path.join(rev_notes, nm), "w", encoding="utf-8") as fh:
                fh.write(f"# {nm}\n")
        with mock.patch.object(lawnotes, "NOTES_DIR", rev_notes), \
             mock.patch.object(lawnotes, "SESSION_FILE", rev_spool), \
             mock.patch.object(lawnotes, "CACHE_DIR", tempfile.mkdtemp(dir=TMP)), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", False), \
             mock.patch.object(lawnotes, "REPORT_TABS", True):
            app_rv = self._make_app(rev_notes)
            app_rv.open(os.path.join(rev_notes, "A.md"))
            app_rv.new_tab(os.path.join(rev_notes, "B.md"))
            with open(os.path.join(rev_spool, "fenced-000000000009-r.json"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmds": [
                    {"cmd": "reorder_tab", "path": os.path.join(rev_notes, "A.md"), "index": 0},
                    {"cmd": "switch_tab", "path": os.path.join(rev_notes, "B.md")},
                    {"cmd": "close_others", "path": os.path.join(rev_notes, "B.md")},
                ]}) + "\n")
            nav_rv = app_rv._drain_modal_inbox(allow_nav=True, max_seq=9)
            self.assertEqual([c["cmd"] for c in nav_rv], ["switch_tab", "close_others"])
            self.assertEqual(app_rv._rejected_seqs, {"reorder_tab": 9})
            app_rv._drain_pending_cmds(extra=nav_rv)
            out_rv = io.StringIO()
            with mock.patch.object(sys, "stdout", out_rv):
                app_rv.report_tabs()
            payload_rv = json.loads(out_rv.getvalue().split("\x1b]7770;", 1)[1].split("\x07", 1)[0])
            self.assertEqual(payload_rv["ack"], 9)
            self.assertTrue(payload_rv["rejected"])
            self.assertEqual(payload_rv["rejected_cmds"], ["reorder_tab"])

            # Sequence-safe deferral: older queued seq 4 does not clear newer deferred seq 5 rejection
            app_rv._rejected_seqs["reorder_tab"] = 5
            app_rv._run_session_cmd({"cmd": "reorder_tab", "id": app_rv.tabs[0].id, "index": 0})
            self.assertEqual(app_rv._rejected_seqs.get("reorder_tab"), 5)

        # 4. Multiline inline code is masked in Authority Hub & IRAC, while nested bullet citations stay active
        multi_note = [
            "## Problem: Negligence",
            "### Issue",
            "Does D owe C a duty?",
            "### Rule",
            "Compare `Donoghue v Stevenson",
            "[1932] AC 562`.",
            "### Application",
            "Here D owed no established duty cleanly.",
            "### Conclusion",
            "Not liable.",
        ]
        hub_ml = lawnotes.authority_hub_entries([("M.md", "M.md", multi_note)])
        self.assertEqual(hub_ml["cases"], [])
        self.assertIn("Rule section cites no case or statute", [m[3] for m in lawnotes.irac_issues(multi_note)])

        nested_bullet = [
            "## Problem: Negligence",
            "### Issue",
            "Duty?",
            "### Rule",
            "- Duty of care",
            "    - Caparo Industries v Dickman [1990] 2 AC 605",
            "### Application",
            "Here D clearly foresaw harm to C on the facts.",
            "### Conclusion",
            "Liable.",
        ]
        hub_nb = lawnotes.authority_hub_entries([("NB.md", "NB.md", nested_bullet)])
        self.assertEqual([c["name"] for c in hub_nb["cases"]], ["Caparo Industries v Dickman"])
        self.assertEqual(lawnotes.irac_issues(nested_bullet), [])

    def test_round12_spool_error_ordering_exact_rejected_seqs_and_code_comment_masking(self):
        # 1a. Mid-sweep OSError discards partial backlog and prevents out-of-order drain; recovery runs FIFO
        rec_notes = tempfile.mkdtemp(dir=TMP)
        rec_spool = tempfile.mkdtemp(dir=TMP)
        note_a = os.path.join(rec_notes, "A.md")
        note_b = os.path.join(rec_notes, "B.md")
        note_c = os.path.join(rec_notes, "C.md")
        for p, title in ((note_a, "# A\n"), (note_b, "# B\n"), (note_c, "# C\n")):
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(title)
        with open(os.path.join(rec_spool, "fenced-000000000002-b.json"), "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"cmd": "open", "path": note_b}) + "\n")
        with open(os.path.join(rec_spool, "fenced-000000000001-c.json"), "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"cmd": "open", "path": note_c}) + "\n")
        with mock.patch.object(lawnotes, "NOTES_DIR", rec_notes), \
             mock.patch.object(lawnotes, "SESSION_FILE", rec_spool), \
             mock.patch.object(lawnotes, "CACHE_DIR", tempfile.mkdtemp(dir=TMP)), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", False):
            app_err = self._make_app(rec_notes)
            app_err.open(note_a)
            opened = []
            app_err.goto = lambda path, *a, **kw: opened.append(os.path.basename(path))
            e2 = mock.MagicMock()
            e2.name = "fenced-000000000002-b.json"
            e2.path = os.path.join(rec_spool, e2.name)
            e1 = mock.MagicMock()
            e1.name = "fenced-000000000001-c.json"
            e1.path = os.path.join(rec_spool, e1.name)
            real_os_remove = os.remove
            scan_state = {"n": 0}

            def flaky_scandir(_path):
                scan_state["n"] += 1
                if scan_state["n"] == 2:
                    raise OSError("transient scandir failure")
                return contextlib.nullcontext(iter([e2, e1]))

            def fake_read(fpath, _name):
                with open(fpath, encoding="utf-8") as fh:
                    return fh.read()

            app_err.SESSION_MAX_SCAN_ENTRIES = 1
            with mock.patch.object(lawnotes.os, "scandir", side_effect=flaky_scandir), \
                 mock.patch.object(lawnotes.os, "remove", side_effect=real_os_remove), \
                 mock.patch.object(app_err, "_safe_read_spool", side_effect=fake_read):
                # Pass 1 hits EOF=False after seq 2; pass 2 fails scandir -> clears partial backlog, ack stays 0
                app_err._drain_session_commands(max_seq=2, signal_more=False)
                app_err._consume_session_until_idle(max_seq=2)
                self.assertEqual(app_err._spool_backlog, {})
                self.assertFalse(app_err._spool_sweeping)
                self.assertTrue(app_err._spool_scan_error)
                self.assertFalse(app_err._inbox_signal)
                self.assertEqual(app_err._ack_seq, 0)
                self.assertEqual(opened, [])

                # Once scandir recovers, full sweep runs seq 1 before seq 2 cleanly
                app_err.SESSION_MAX_SCAN_ENTRIES = 10
                app_err._consume_session_until_idle(max_seq=2)
                self.assertFalse(app_err._spool_scan_error)
                self.assertEqual(opened, ["C.md", "B.md"])
                self.assertEqual(app_err._ack_seq, 2)

            # 1b. Empty backlog + OSError does NOT advance ack_seq over unread fenced command
            with open(os.path.join(rec_spool, "fenced-000000000003-c.json"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmd": "open", "path": note_a}) + "\n")
            app_err._max_seen_fence_seq = 2
            app_err._ack_seq = 2
            with mock.patch.object(lawnotes.os, "scandir", side_effect=OSError("down")):
                app_err._consume_session_until_idle(max_seq=3)
                self.assertEqual(app_err._ack_seq, 2)
                self.assertTrue(app_err._spool_scan_error)

        # 2. Same-kind rejected_seqs carries rejected seq 4 without tagging newer accepted seq 6 close_others
        rej_notes = tempfile.mkdtemp(dir=TMP)
        rej_spool = tempfile.mkdtemp(dir=TMP)
        note_old = os.path.join(rej_notes, "Old.md")
        note_new = os.path.join(rej_notes, "New.md")
        for p, title in ((note_old, "# Old\n"), (note_new, "# New\n")):
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(title)
        with mock.patch.object(lawnotes, "NOTES_DIR", rej_notes), \
             mock.patch.object(lawnotes, "SESSION_FILE", rej_spool), \
             mock.patch.object(lawnotes, "CACHE_DIR", tempfile.mkdtemp(dir=TMP)), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", False), \
             mock.patch.object(lawnotes, "REPORT_TABS", True):
            app_sk = self._make_app(rej_notes)
            app_sk.open(note_old)
            app_sk.new_tab(note_new)
            with open(os.path.join(rej_spool, "fenced-000000000004-rej.json"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmd": "close_others", "id": app_sk.tabs[0].id}) + "\n")
            with open(os.path.join(rej_spool, "fenced-000000000005-pin.json"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmd": "pin_tab", "id": app_sk.tabs[1].id, "pinned": True}) + "\n")
            with open(os.path.join(rej_spool, "fenced-000000000006-ok.json"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmd": "close_others", "id": app_sk.tabs[1].id}) + "\n")
            app_sk.SESSION_MAX_FILES_PER_PASS = 1
            app_sk._drain_modal_inbox(allow_nav=False, max_seq=5)
            self.assertEqual(app_sk._rejected_seqs, {"close_others": 4})
            self.assertEqual(app_sk._ack_seq, 0)
            app_sk._consume_session_until_idle(max_seq=6)
            out_sk = io.StringIO()
            with mock.patch.object(sys, "stdout", out_sk):
                app_sk.report_tabs(note=False)
            rep_sk = json.loads(out_sk.getvalue().split("\x1b]7770;", 1)[1].split("\x07", 1)[0])
            self.assertEqual(rep_sk["ack"], 6)
            self.assertTrue(rep_sk["rejected"])
            self.assertEqual(rep_sk["rejected_cmds"], ["close_others"])
            self.assertEqual(rep_sk["rejected_seqs"], {"close_others": 4})

        # 3. Non-1 ordered continuation line does not split multiline inline code span; real sibling ol item does
        non1_lines = [
            "Live[^7] and `code",
            "2. Donoghue v Stevenson [1932] AC 562 [^7]` end.",
            "",
            "[^7]: Authority.",
        ]
        out_n1, map_n1, err_n1 = lawnotes.renumber_footnotes_checked(non1_lines)
        self.assertIsNone(err_n1, err_n1)
        self.assertEqual(map_n1, {7: 1})
        self.assertEqual(out_n1[0], "Live[^1] and `code")
        self.assertEqual(out_n1[1], non1_lines[1])

        irac_non1 = [
            "## Problem: Negligence",
            "### Issue",
            "Duty?",
            "### Rule",
            "See `code",
            "2. Donoghue v Stevenson [1932] AC 562`.",
            "### Application",
            "Applied cleanly here to the defendant.",
            "### Conclusion",
            "Not liable.",
        ]
        self.assertEqual(lawnotes.authority_hub_entries([("N1.md", "N1.md", irac_non1)])["cases"], [])
        self.assertIn("Rule section cites no case or statute", [m[3] for m in lawnotes.irac_issues(irac_non1)])

        sib_ol = [
            "1. `code",
            "2. end` [^7]",
            "",
            "[^7]: Authority.",
        ]
        out_ol, map_ol, err_ol = lawnotes.renumber_footnotes_checked(sib_ol)
        self.assertIsNone(err_ol, err_ol)
        self.assertEqual(map_ol, {7: 1})
        self.assertEqual(out_ol[1], "2. end` [^1]")

        # 4. Comment stripping across all COMMENT_RE forms in Authority Hub and IRAC Rule check
        comment_note = [
            "## Problem: Negligence",
            "### Issue",
            "Duty?",
            "### Rule",
            "// Donoghue v Stevenson [1932] AC 562",
            "Duty applies in principle // Donoghue v Stevenson [1932] AC 562",
            "General test only\t// Donoghue v Stevenson [1932] AC 562",
            "### Application",
            "Defendant owed no established duty on these facts.",
            "### Conclusion",
            "Not liable.",
        ]
        hub_cm = lawnotes.authority_hub_entries([("C.md", "C.md", comment_note)])
        self.assertEqual(hub_cm["cases"], [])
        self.assertEqual(hub_cm["statutes"], [])
        self.assertIn("Rule section cites no case or statute", [m[3] for m in lawnotes.irac_issues(comment_note)])

    def test_round13_stat_eio_barrier_setext_heading_and_malformed_cmd_type(self):
        # 1. Transient os.stat / os.lstat EIO prevents premature ack advancement
        eio_notes = tempfile.mkdtemp(dir=TMP)
        eio_spool = tempfile.mkdtemp(dir=TMP)
        note_a = os.path.join(eio_notes, "A.md")
        note_b = os.path.join(eio_notes, "B.md")
        for p, title in ((note_a, "# A\n"), (note_b, "# B\n")):
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(title)
        with open(os.path.join(eio_spool, "fenced-000000000002-b.json"), "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"cmd": "open", "path": note_b}) + "\n")
        with mock.patch.object(lawnotes, "NOTES_DIR", eio_notes), \
             mock.patch.object(lawnotes, "SESSION_FILE", eio_spool), \
             mock.patch.object(lawnotes, "CACHE_DIR", tempfile.mkdtemp(dir=TMP)), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", False):
            app_e = self._make_app(eio_notes)
            app_e.open(note_a)
            app_e._ack_seq = 1
            app_e._max_seen_fence_seq = 1
            real_stat = os.stat
            with mock.patch.object(lawnotes.os, "stat", side_effect=OSError(errno.EIO, "i/o error")), \
                 mock.patch.object(lawnotes.os, "lstat", side_effect=OSError(errno.EIO, "i/o error")):
                app_e._consume_session_until_idle(max_seq=2)
                self.assertTrue(app_e._spool_scan_error)
                self.assertEqual(app_e._ack_seq, 1)
                self.assertEqual(app_e._read_session_chunks(max_seq=2), [])
            with mock.patch.object(lawnotes.os, "stat", side_effect=real_stat):
                app_e._consume_session_until_idle(max_seq=2)
            self.assertFalse(app_e._spool_scan_error)
            self.assertEqual(app_e._ack_seq, 2)
            self.assertEqual(os.path.realpath(app_e.buf.path), os.path.realpath(note_b))

        # 2. Setext heading === breaks before 2. continuation, while === after blank line is not Setext
        setext_lines = ["Heading `x [^7]", "===", "2. item `y` [^8]", "", "[^7]: A.", "[^8]: B."]
        out_sx, map_sx, err_sx = lawnotes.renumber_footnotes_checked(setext_lines)
        self.assertIsNone(err_sx, err_sx)
        self.assertEqual(map_sx, {7: 1, 8: 2})
        self.assertEqual(out_sx[0], "Heading `x [^1]")
        self.assertEqual(out_sx[2], "2. item `y` [^2]")

        self.assertEqual(lawnotes._code_and_structure_masks(["", "==="])[3], [False, False])
        self.assertEqual(lawnotes._code_and_structure_masks(["Heading", "==="])[3], [False, True])
        self.assertEqual(lawnotes._code_and_structure_masks(["> quote", "==="])[3], [False, False])

        # 3. Non-string (unhashable list) cmd in kept tail of modal batch does not raise TypeError
        mal_notes = tempfile.mkdtemp(dir=TMP)
        mal_spool = tempfile.mkdtemp(dir=TMP)
        for nm in ("A.md", "B.md"):
            with open(os.path.join(mal_notes, nm), "w", encoding="utf-8") as fh:
                fh.write(f"# {nm}\n")
        with open(os.path.join(mal_spool, "fenced-000000000003-m.json"), "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"cmds": [
                {"cmd": "reorder_tab", "path": os.path.join(mal_notes, "A.md"), "index": 0},
                {"cmd": "switch_tab", "path": os.path.join(mal_notes, "B.md")},
                {"cmd": ["bad"]},
            ]}) + "\n")
        with mock.patch.object(lawnotes, "NOTES_DIR", mal_notes), \
             mock.patch.object(lawnotes, "SESSION_FILE", mal_spool), \
             mock.patch.object(lawnotes, "CACHE_DIR", tempfile.mkdtemp(dir=TMP)), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", False), \
             mock.patch.object(lawnotes, "REPORT_TABS", True):
            app_m = self._make_app(mal_notes)
            app_m.open(os.path.join(mal_notes, "A.md"))
            app_m.new_tab(os.path.join(mal_notes, "B.md"))
            kept = app_m._drain_modal_inbox(allow_nav=True, max_seq=3)
            self.assertEqual(len(kept), 2)
            self.assertEqual(app_m._rejected_seqs, {"reorder_tab": 3})

        # 4. Run-loop inbox continue cap lets ^Q preempt continuous spool work after 32 slices
        cap_notes = tempfile.mkdtemp(dir=TMP)
        with open(os.path.join(cap_notes, "A.md"), "w", encoding="utf-8") as fh:
            fh.write("# A\n")
        with mock.patch.object(lawnotes, "NOTES_DIR", cap_notes), \
             mock.patch.object(lawnotes, "CACHE_DIR", tempfile.mkdtemp(dir=TMP)), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", False):
            app_cap = self._make_app(cap_notes)
            key_calls = []

            def spin_inbox(**_kw):
                app_cap._inbox_last_worked = True
                app_cap._pending_nav_cmds = [{"cmd": "pin_tab"}]
                return True

            def stop_on_key():
                key_calls.append(1)
                return "\x11"

            with mock.patch.object(lawnotes, "write_running"), \
                 mock.patch.object(lawnotes, "clear_running"), \
                 mock.patch.object(lawnotes, "take_request", return_value=None), \
                 mock.patch.object(lawnotes, "abbreviation_rejects", return_value=[]), \
                 mock.patch.object(app_cap, "_consume_session_until_idle", side_effect=spin_inbox), \
                 mock.patch.object(app_cap, "draw"), \
                 mock.patch.object(app_cap, "get_key", side_effect=stop_on_key), \
                 mock.patch.object(app_cap, "safe_save", return_value=True), \
                 mock.patch.object(app_cap.history, "snapshot"):
                app_cap.run(path=os.path.join(cap_notes, "A.md"))
            self.assertEqual(app_cap.exit_reason, "quit with ^Q")
            self.assertEqual(len(key_calls), 1)

    def test_round14_read_eio_barrier_unlink_no_replay_and_leading_bad_cmd(self):
        # 1. Transient os.open / os.fstat EIO on spool read leaves file intact & holds _ack_seq
        rd_notes = tempfile.mkdtemp(dir=TMP)
        rd_spool = tempfile.mkdtemp(dir=TMP)
        note_a = os.path.join(rd_notes, "A.md")
        note_b = os.path.join(rd_notes, "B.md")
        for p, title in ((note_a, "# A\n"), (note_b, "# B\n")):
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(title)
        f2 = os.path.join(rd_spool, "fenced-000000000002-open.json")
        with open(f2, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"cmd": "open", "path": note_b}) + "\n")
        with mock.patch.object(lawnotes, "NOTES_DIR", rd_notes), \
             mock.patch.object(lawnotes, "SESSION_FILE", rd_spool), \
             mock.patch.object(lawnotes, "CACHE_DIR", tempfile.mkdtemp(dir=TMP)), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", False):
            app_rd = self._make_app(rd_notes)
            app_rd.open(note_a)
            app_rd._ack_seq = 1
            app_rd._max_seen_fence_seq = 1
            real_open = os.open

            def eio_open(path, flags, *a, **kw):
                if path == f2:
                    raise OSError(errno.EIO, "transient read err")
                return real_open(path, flags, *a, **kw)

            with mock.patch.object(lawnotes.os, "open", side_effect=eio_open):
                app_rd._consume_session_until_idle(max_seq=2)
                self.assertTrue(app_rd._spool_scan_error)
                self.assertEqual(app_rd._ack_seq, 1)
                self.assertTrue(os.path.exists(f2))

            with mock.patch.object(lawnotes.os, "fstat", side_effect=OSError(errno.EIO, "fstat err")):
                app_rd._consume_session_until_idle(max_seq=2)
                self.assertTrue(app_rd._spool_scan_error)
                self.assertEqual(app_rd._ack_seq, 1)
                self.assertTrue(os.path.exists(f2))

            app_rd._consume_session_until_idle(max_seq=2)
            self.assertFalse(app_rd._spool_scan_error)
            self.assertEqual(app_rd._ack_seq, 2)
            self.assertFalse(os.path.exists(f2))
            self.assertEqual(os.path.realpath(app_rd.buf.path), os.path.realpath(note_b))

        # 2. Failed os.remove after consuming fenced command does not replay it on next poll
        rp_notes = tempfile.mkdtemp(dir=TMP)
        rp_spool = tempfile.mkdtemp(dir=TMP)
        rp_a = os.path.join(rp_notes, "A.md")
        with open(rp_a, "w", encoding="utf-8") as fh:
            fh.write("# A\n")
        with mock.patch.object(lawnotes, "NOTES_DIR", rp_notes), \
             mock.patch.object(lawnotes, "SESSION_FILE", rp_spool), \
             mock.patch.object(lawnotes, "CACHE_DIR", tempfile.mkdtemp(dir=TMP)), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", False):
            app_rp = self._make_app(rp_notes)
            app_rp.open(rp_a)
            f_dup = os.path.join(rp_spool, "fenced-000000000001-dup.json")
            with open(f_dup, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmd": "duplicate_tab", "id": app_rp.tabs[0].id}) + "\n")
            real_rm = os.remove

            def flaky_rm(path):
                if path == f_dup:
                    raise OSError(errno.EIO, "unlink failed")
                return real_rm(path)

            with mock.patch.object(lawnotes.os, "remove", side_effect=flaky_rm):
                app_rp._consume_session_until_idle(max_seq=1)
                self.assertEqual(len(app_rp.tabs), 2)
                app_rp._consume_session_until_idle(max_seq=1)
                self.assertEqual(len(app_rp.tabs), 2)
            # Once os.remove recovers, stale file is swept without replaying
            app_rp._consume_session_until_idle(max_seq=1)
            self.assertEqual(len(app_rp.tabs), 2)
            self.assertFalse(os.path.exists(f_dup))

        # 3. Leading non-string cmd {"cmd": ["bad"]} before switch_tab in modal batch does not fail
        ld_notes = tempfile.mkdtemp(dir=TMP)
        ld_spool = tempfile.mkdtemp(dir=TMP)
        for nm in ("A.md", "B.md"):
            with open(os.path.join(ld_notes, nm), "w", encoding="utf-8") as fh:
                fh.write(f"# {nm}\n")
        with open(os.path.join(ld_spool, "fenced-000000000004-lead.json"), "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"cmds": [
                {"cmd": ["bad"]},
                {"cmd": "reorder_tab", "path": os.path.join(ld_notes, "A.md"), "index": 0},
                {"cmd": "switch_tab", "path": os.path.join(ld_notes, "B.md")},
            ]}) + "\n")
        with mock.patch.object(lawnotes, "NOTES_DIR", ld_notes), \
             mock.patch.object(lawnotes, "SESSION_FILE", ld_spool), \
             mock.patch.object(lawnotes, "CACHE_DIR", tempfile.mkdtemp(dir=TMP)), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", False), \
             mock.patch.object(lawnotes, "REPORT_TABS", True):
            app_ld = self._make_app(ld_notes)
            app_ld.open(os.path.join(ld_notes, "A.md"))
            app_ld.new_tab(os.path.join(ld_notes, "B.md"))
            kept = app_ld._drain_modal_inbox(allow_nav=True, max_seq=4)
            self.assertEqual(len(kept), 1)
            self.assertEqual(kept[0]["cmd"], "switch_tab")
            self.assertEqual(app_ld._rejected_seqs, {"reorder_tab": 4})

    def test_round15_eof_cleanup_cap_singlefile_and_batch_rewrite(self):
        # 1. Paginated scan defers _done_spool_names unlink until EOF so later commands are not skipped/acked early
        ef_notes = tempfile.mkdtemp(dir=TMP)
        ef_spool = tempfile.mkdtemp(dir=TMP)
        note_a = os.path.join(ef_notes, "A.md")
        note_b = os.path.join(ef_notes, "B.md")
        for p, title in ((note_a, "# A\n"), (note_b, "# B\n")):
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(title)
        f_done = os.path.join(ef_spool, "fenced-000000000001-done.json")
        f_two = os.path.join(ef_spool, "fenced-000000000002-two.json")
        with open(f_done, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"cmd": "pin_tab", "pinned": True}) + "\n")
        with open(f_two, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"cmd": "open", "path": note_b}) + "\n")
        with mock.patch.object(lawnotes, "NOTES_DIR", ef_notes), \
             mock.patch.object(lawnotes, "SESSION_FILE", ef_spool), \
             mock.patch.object(lawnotes, "CACHE_DIR", tempfile.mkdtemp(dir=TMP)), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", False):
            app_ef = self._make_app(ef_notes)
            app_ef.open(note_a)
            app_ef._spool_dir = ef_spool
            app_ef._done_spool_names = {"fenced-000000000001-done.json"}
            e_done = mock.MagicMock(name="fenced-000000000001-done.json", path=f_done)
            e_done.name = "fenced-000000000001-done.json"
            e_mid = mock.MagicMock(name="mid.tmp", path=os.path.join(ef_spool, "mid.tmp"))
            e_mid.name = "mid.tmp"
            e_two = mock.MagicMock(name="fenced-000000000002-two.json", path=f_two)
            e_two.name = "fenced-000000000002-two.json"
            disk = [e_done, e_two, e_mid]  # eager mid-scan unlink would shift e_two out of page 2
            real_rm = os.remove

            def list_scandir(_p):
                return contextlib.nullcontext(iter(list(disk)))

            def sync_rm(path):
                nonlocal disk
                disk = [e for e in disk if e.path != path]
                real_rm(path)

            app_ef.SESSION_MAX_SCAN_ENTRIES = 1
            with mock.patch.object(lawnotes.os, "scandir", side_effect=list_scandir), \
                 mock.patch.object(lawnotes.os, "remove", side_effect=sync_rm):
                app_ef._consume_session_until_idle(max_seq=2)
            self.assertEqual(os.path.realpath(app_ef.buf.path), os.path.realpath(note_b))
            self.assertEqual(app_ef._ack_seq, 2)
            self.assertFalse(os.path.exists(f_done))

            # 2. 4,096 failed unlink cap retains all markers (never replays or clears them) and holds ack
            f_extra = os.path.join(ef_spool, "fenced-000000000003-keep.json")
            with open(f_extra, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmd": "duplicate_tab", "id": app_ef.tabs[0].id}) + "\n")
            markers = [f"fenced-{i:012d}-x.json" for i in range(4096)]
            app_ef._done_spool_names = set(markers)
            app_ef._remove_defer_logged = set()
            app_ef.SESSION_MAX_SCAN_ENTRIES = 100
            cap_disk = []
            for nm in markers:
                ent = mock.MagicMock(path=os.path.join(ef_spool, nm))
                ent.name = nm
                cap_disk.append(ent)
            e_extra = mock.MagicMock(path=f_extra)
            e_extra.name = os.path.basename(f_extra)
            cap_disk.append(e_extra)
            cap_scandir = lambda _p: contextlib.nullcontext(iter(list(cap_disk)))  # noqa: E731
            with mock.patch.object(lawnotes.os, "scandir", side_effect=cap_scandir), \
                 mock.patch.object(lawnotes.os, "remove", side_effect=OSError(errno.EIO, "sticky")):
                app_ef._consume_session_until_idle(max_seq=3)
            self.assertEqual(len(app_ef._done_spool_names), 4096)
            self.assertTrue(app_ef._spool_scan_error)
            self.assertEqual(app_ef._ack_seq, 2)
            self.assertEqual(len(app_ef.tabs), 1)

        # 3. Legacy single-file SESSION_FILE retains .taking.<pid> on transient EIO and retries cleanly
        sf_notes = tempfile.mkdtemp(dir=TMP)
        sf_a = os.path.join(sf_notes, "A.md")
        sf_b = os.path.join(sf_notes, "B.md")
        for p, title in ((sf_a, "# A\n"), (sf_b, "# B\n")):
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(title)
        sf_file = os.path.join(tempfile.mkdtemp(dir=TMP), "session.json")
        with open(sf_file, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"cmd": "open", "path": sf_b}) + "\n")
        with mock.patch.object(lawnotes, "NOTES_DIR", sf_notes), \
             mock.patch.object(lawnotes, "SESSION_FILE", sf_file), \
             mock.patch.object(lawnotes, "CACHE_DIR", tempfile.mkdtemp(dir=TMP)), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", False):
            app_sf = self._make_app(sf_notes)
            app_sf.open(sf_a)
            real_open = os.open
            taking_path = f"{sf_file}.taking.{os.getpid()}"

            def eio_taking(path, flags, *a, **kw):
                if path == taking_path:
                    raise OSError(errno.EIO, "transient single-file read err")
                return real_open(path, flags, *a, **kw)

            with mock.patch.object(lawnotes.os, "open", side_effect=eio_taking):
                app_sf._consume_session_until_idle(max_seq=1)
            self.assertTrue(app_sf._spool_scan_error)
            self.assertEqual(app_sf._ack_seq, 0)
            self.assertTrue(os.path.exists(taking_path))
            app_sf._consume_session_until_idle(max_seq=1)
            self.assertFalse(app_sf._spool_scan_error)
            self.assertEqual(app_sf._ack_seq, 1)
            self.assertEqual(os.path.realpath(app_sf.buf.path), os.path.realpath(sf_b))
            self.assertFalse(os.path.exists(taking_path))

        # 4. Batched >64 cmd rewrite preserves original file and holds head+ack on transient OSError
        bw_notes = tempfile.mkdtemp(dir=TMP)
        bw_spool = tempfile.mkdtemp(dir=TMP)
        bw_a = os.path.join(bw_notes, "A.md")
        with open(bw_a, "w", encoding="utf-8") as fh:
            fh.write("# A\n")
        f_bw = os.path.join(bw_spool, "fenced-000000000001-batch.json")
        with open(f_bw, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"cmds": [{"cmd": "pin_tab", "pinned": i % 2 == 1} for i in range(65)]}) + "\n")
        with mock.patch.object(lawnotes, "NOTES_DIR", bw_notes), \
             mock.patch.object(lawnotes, "SESSION_FILE", bw_spool), \
             mock.patch.object(lawnotes, "CACHE_DIR", tempfile.mkdtemp(dir=TMP)), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", False):
            app_bw = self._make_app(bw_notes)
            app_bw.open(bw_a)
            ran = []
            app_bw._run_session_cmd = lambda c: ran.append(c)
            with mock.patch.object(lawnotes, "_atomic_write_text", side_effect=OSError(errno.EIO, "rewrite eio")):
                app_bw._consume_session_until_idle(max_seq=1)
            self.assertTrue(app_bw._spool_scan_error)
            self.assertEqual(app_bw._ack_seq, 0)
            self.assertEqual(len(ran), 0)
            self.assertTrue(os.path.exists(f_bw))
            app_bw._consume_session_until_idle(max_seq=1)
            self.assertFalse(app_bw._spool_scan_error)
            self.assertEqual(app_bw._ack_seq, 1)
            self.assertEqual(len(ran), 65)
            self.assertFalse(os.path.exists(f_bw))


    def test_round16_codex_r7_spool_cap_taking_backtick_ctrl_o_and_irac(self):
        # 1. 4,095 deferred markers + 2 queued files whose unlinks fail: only the first runs and the
        #    done set stops at 4,096; once the markers vanish, the EOF sweep prunes them and resumes.
        cp_notes = tempfile.mkdtemp(dir=TMP)
        cp_spool = tempfile.mkdtemp(dir=TMP)
        cp_a = os.path.join(cp_notes, "A.md")
        with open(cp_a, "w", encoding="utf-8") as fh:
            fh.write("# A\n")
        markers = [f"zz-marker-{i:05d}.json" for i in range(4095)]
        for nm in markers:
            open(os.path.join(cp_spool, nm), "w").close()
        f_first = os.path.join(cp_spool, "fenced-000000000001-first.json")
        f_second = os.path.join(cp_spool, "fenced-000000000002-second.json")
        with open(f_first, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"cmd": "pin_tab", "pinned": True, "tag": "first"}) + "\n")
        with open(f_second, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"cmd": "pin_tab", "pinned": False, "tag": "second"}) + "\n")
        real_rm = os.remove

        def spool_rm_fails(path):
            if os.path.dirname(path) == cp_spool:
                raise OSError(errno.EIO, "sticky unlink")
            real_rm(path)

        with mock.patch.object(lawnotes, "NOTES_DIR", cp_notes), \
             mock.patch.object(lawnotes, "SESSION_FILE", cp_spool), \
             mock.patch.object(lawnotes, "CACHE_DIR", tempfile.mkdtemp(dir=TMP)), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", False):
            app_cp = self._make_app(cp_notes)
            app_cp.open(cp_a)
            ran = []
            app_cp._run_session_cmd = lambda c: ran.append(c.get("tag"))
            app_cp._spool_dir = cp_spool
            app_cp._done_spool_names = set(markers)
            app_cp._remove_defer_logged = set(markers)
            with mock.patch.object(lawnotes.os, "remove", side_effect=spool_rm_fails):
                app_cp._consume_session_until_idle(max_seq=2)
                self.assertEqual(ran, ["first"])
                self.assertEqual(len(app_cp._done_spool_names), 4096)
                self.assertTrue(app_cp._spool_scan_error)
                self.assertEqual(getattr(app_cp, "_ack_seq", 0), 0)
                app_cp._consume_session_until_idle(max_seq=2)  # still wedged: no replay, no growth
                self.assertEqual(ran, ["first"])
                self.assertEqual(len(app_cp._done_spool_names), 4096)
                self.assertEqual(getattr(app_cp, "_ack_seq", 0), 0)
            for nm in markers + [os.path.basename(f_first)]:
                real_rm(os.path.join(cp_spool, nm))
            app_cp._consume_session_until_idle(max_seq=2)
            self.assertEqual(ran, ["first", "second"])
            self.assertEqual(app_cp._done_spool_names, set())
            self.assertEqual(app_cp._remove_defer_logged, set())
            self.assertFalse(app_cp._spool_scan_error)
            self.assertEqual(app_cp._ack_seq, 2)
            self.assertFalse(os.path.exists(f_second))

        # 2. Legacy single-file .taking.<pid>: a failed unlink never replays and holds the ack;
        #    a recovered .taking with a newer SESSION_FILE holds the ack until both are drained.
        sf_notes = tempfile.mkdtemp(dir=TMP)
        sf_a = os.path.join(sf_notes, "A.md")
        with open(sf_a, "w", encoding="utf-8") as fh:
            fh.write("# A\n")
        sf_file = os.path.join(tempfile.mkdtemp(dir=TMP), "session.json")
        taking_path = f"{sf_file}.taking.{os.getpid()}"
        with open(sf_file, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"cmd": "pin_tab", "tag": "x"}) + "\n")

        def taking_rm_fails(path):
            if path == taking_path:
                raise OSError(errno.EIO, "sticky taking unlink")
            real_rm(path)

        with mock.patch.object(lawnotes, "NOTES_DIR", sf_notes), \
             mock.patch.object(lawnotes, "SESSION_FILE", sf_file), \
             mock.patch.object(lawnotes, "CACHE_DIR", tempfile.mkdtemp(dir=TMP)), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", False):
            app_sf = self._make_app(sf_notes)
            app_sf.open(sf_a)
            sf_ran = []
            app_sf._run_session_cmd = lambda c: sf_ran.append(c.get("tag"))
            with mock.patch.object(lawnotes.os, "remove", side_effect=taking_rm_fails):
                app_sf._consume_session_until_idle(max_seq=1)
                self.assertEqual(sf_ran, ["x"])
                self.assertTrue(app_sf._spool_scan_error)
                self.assertEqual(getattr(app_sf, "_ack_seq", 0), 0)
                self.assertTrue(os.path.exists(taking_path))
                app_sf._consume_session_until_idle(max_seq=1)
                self.assertEqual(sf_ran, ["x"])
                self.assertEqual(getattr(app_sf, "_ack_seq", 0), 0)
            app_sf._consume_session_until_idle(max_seq=1)
            self.assertEqual(sf_ran, ["x"])
            self.assertFalse(os.path.exists(taking_path))
            self.assertFalse(app_sf._spool_scan_error)
            self.assertEqual(app_sf._ack_seq, 1)

            with open(taking_path, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmd": "pin_tab", "tag": "recovered"}) + "\n")
            with open(sf_file, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmd": "pin_tab", "tag": "newer"}) + "\n")
            app_sf._consume_session_until_idle(max_seq=3, max_passes=1)
            self.assertEqual(sf_ran, ["x", "recovered"])
            self.assertEqual(app_sf._ack_seq, 1)
            self.assertTrue(app_sf._singlefile_more)
            self.assertTrue(app_sf._has_pending_inbox_work())
            app_sf._consume_session_until_idle(max_seq=3)
            self.assertEqual(sf_ran, ["x", "recovered", "newer"])
            self.assertFalse(app_sf._singlefile_more)
            self.assertEqual(app_sf._ack_seq, 3)
            self.assertFalse(os.path.exists(sf_file))
            self.assertFalse(os.path.exists(taking_path))

        # 3. Escaped backticks do not open code spans; backslashes inside a span stay literal
        fn_lines = [
            "Escaped \\` tick [^9] and `code` here.",
            "",
            "[^9]: Def",
        ]
        renumbered, mapping = lawnotes.renumber_footnotes(fn_lines)
        self.assertEqual(renumbered[0], "Escaped \\` tick [^1] and `code` here.")
        self.assertEqual(renumbered[2], "[^1]: Def")
        self.assertEqual(mapping, {9: 1})
        masked = lawnotes._mask_code_and_comments("a \\\\`[^7]` b")
        self.assertNotIn("[^7]", masked)
        self.assertEqual(len(masked), len("a \\\\`[^7]` b"))
        self.assertIn("[^9]", lawnotes._mask_code_and_comments("`foo\\` [^9]"))
        self.assertNotIn("foo", lawnotes._mask_code_and_comments("`foo\\` [^9]"))

        # 4. Ctrl+O on a note duplicated into another tab keeps the one shared Buffer
        co_notes = tempfile.mkdtemp(dir=TMP)
        co_a = os.path.join(co_notes, "A.md")
        with open(co_a, "w", encoding="utf-8") as fh:
            fh.write("# A\n\nbody\n" + "".join(f"line {k}\n" for k in range(60)))
        with mock.patch.object(lawnotes, "NOTES_DIR", co_notes), \
             mock.patch.object(lawnotes, "CACHE_DIR", tempfile.mkdtemp(dir=TMP)), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", False):
            app_co = self._make_app(co_notes)
            app_co.open(co_a)
            self.assertTrue(app_co.duplicate_tab())
            self.assertEqual(len(app_co.tabs), 2)
            self.assertTrue(app_co.switch_tab(0))
            self.assertEqual(app_co.tab_index, 0)
            dup_pane = app_co.tabs[1].layout.leaves()[0]
            self.assertIs(app_co.buf, dup_pane.buf)
            app_co.buf.cy, app_co.buf.cx = 40, 3
            app_co.top = 25
            self.assertTrue(app_co.open(co_a))
            self.assertIs(app_co.buf, dup_pane.buf)
            self.assertEqual((app_co.buf.cy, app_co.buf.cx, app_co.top), (40, 3, 25))
            app_co.buf.lines[2] = "edited in tab 0"
            self.assertEqual(dup_pane.buf.lines[2], "edited in tab 0")
            app_co.store_view()
            self.assertIs(app_co.tabs[0].layout.leaves()[0].buf, app_co.tabs[1].layout.leaves()[0].buf)

        # 5. IRAC Application made only of inline code is too brief; five prose words pass
        def irac(app_line):
            return [
                "## Problem 1",
                "### Issue",
                "- Whether Alex owes Sam a duty of care.",
                "### Rule",
                "- Under Donoghue v Stevenson [1932] AC 562, a neighbour is owed reasonable care.",
                "### Application",
                app_line,
                "### Conclusion",
                "- Therefore Alex owes a duty of care.",
            ]

        code_msgs = [m[3] for m in lawnotes.irac_issues(irac("- `alpha` `beta` `gamma` `delta` `epsilon`"))]
        self.assertIn("Application section is too brief", code_msgs)
        self.assertNotIn("Empty Application section", code_msgs)
        self.assertEqual(lawnotes.irac_issues(irac("- Alex foresaw injury to Sam.")), [])

    def test_round17_codex_r8_sweep_shift_singlefile_tail_and_irac_list_markers(self):
        # 1. A temp file before an eligible command that vanishes (unlink or rename) between sweep pages
        #    must not shift the command into the skipped prefix and let the ack pass it unhandled.
        for mode in ("unlink", "rename"):
            sh_notes = tempfile.mkdtemp(dir=TMP)
            sh_spool = tempfile.mkdtemp(dir=TMP)
            note_a = os.path.join(sh_notes, "A.md")
            note_b = os.path.join(sh_notes, "B.md")
            for p, title in ((note_a, "# A\n"), (note_b, "# B\n")):
                with open(p, "w", encoding="utf-8") as fh:
                    fh.write(title)
            f_cmd = os.path.join(sh_spool, "fenced-000000000002-cmd.json")
            with open(f_cmd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"cmd": "open", "path": note_b}) + "\n")
            e_tmp = mock.MagicMock(path=os.path.join(sh_spool, ".spool-pub.tmp"))
            e_tmp.name = ".spool-pub.tmp"
            e_cmd = mock.MagicMock(path=f_cmd)
            e_cmd.name = os.path.basename(f_cmd)
            e_new = mock.MagicMock(path=os.path.join(sh_spool, "fenced-000000000003-new.json"))
            e_new.name = "fenced-000000000003-new.json"
            disk = [e_tmp, e_cmd]
            calls = []

            def shifting_scandir(_p):
                nonlocal disk
                calls.append(1)
                snap = list(disk)
                if len(calls) == 1:  # the publisher finishes its temp file right after page 1
                    disk = [e_cmd] if mode == "unlink" else [e_cmd, e_new]
                return contextlib.nullcontext(iter(snap))

            with mock.patch.object(lawnotes, "NOTES_DIR", sh_notes), \
                 mock.patch.object(lawnotes, "SESSION_FILE", sh_spool), \
                 mock.patch.object(lawnotes, "CACHE_DIR", tempfile.mkdtemp(dir=TMP)), \
                 mock.patch.object(lawnotes, "TUTORIAL_MODE", False):
                app_sh = self._make_app(sh_notes)
                app_sh.open(note_a)
                app_sh._spool_dir = sh_spool
                app_sh.SESSION_MAX_SCAN_ENTRIES = 1
                ran_at_ack = []
                real_run = app_sh._run_session_cmd

                def run_and_note_ack(item, _real=real_run, _app=app_sh, _log=ran_at_ack):
                    _log.append(_app._ack_seq)
                    return _real(item)

                with mock.patch.object(app_sh, "_run_session_cmd", side_effect=run_and_note_ack), \
                     mock.patch.object(lawnotes.os, "scandir", side_effect=shifting_scandir):
                    app_sh._consume_session_file(max_seq=2)  # page 1: sees only the temp file
                    self.assertEqual(app_sh._ack_seq, 0, mode)
                    app_sh._consume_session_until_idle(max_seq=2)
                self.assertEqual(ran_at_ack, [0], mode)
                self.assertEqual(os.path.realpath(app_sh.buf.path), os.path.realpath(note_b), mode)
                self.assertEqual(app_sh._ack_seq, 2, mode)

        # 2. A legacy single-file inbox with 65 commands runs all 65 and holds the ack until the tail drains
        lf_notes = tempfile.mkdtemp(dir=TMP)
        lf_a = os.path.join(lf_notes, "A.md")
        with open(lf_a, "w", encoding="utf-8") as fh:
            fh.write("# A\n")
        lf_file = os.path.join(tempfile.mkdtemp(dir=TMP), "session.json")
        with open(lf_file, "w", encoding="utf-8") as fh:
            for k in range(65):
                fh.write(json.dumps({"cmd": "noop", "n": k}) + "\n")
        with mock.patch.object(lawnotes, "NOTES_DIR", lf_notes), \
             mock.patch.object(lawnotes, "SESSION_FILE", lf_file), \
             mock.patch.object(lawnotes, "CACHE_DIR", tempfile.mkdtemp(dir=TMP)), \
             mock.patch.object(lawnotes, "TUTORIAL_MODE", False):
            app_lf = self._make_app(lf_notes)
            app_lf.open(lf_a)
            seen = []
            with mock.patch.object(app_lf, "_run_session_cmd", side_effect=lambda c: seen.append((c["n"], app_lf._ack_seq))):
                app_lf._consume_session_file(max_seq=5)
                self.assertEqual([n for n, _ in seen], list(range(64)))
                self.assertFalse(os.path.exists(lf_file))
                self.assertEqual(app_lf._ack_seq, 0)
                self.assertTrue(app_lf._has_pending_inbox_work())
                app_lf._consume_session_until_idle(max_seq=5)
            self.assertEqual([n for n, _ in seen], list(range(65)))
            self.assertEqual(seen[64], (64, 0))
            self.assertEqual(app_lf._ack_seq, 5)

            # discard drops a pending tail instead of replaying it later
            with open(lf_file, "w", encoding="utf-8") as fh:
                for k in range(66):
                    fh.write(json.dumps({"cmd": "noop", "n": 100 + k}) + "\n")
            seen.clear()
            with mock.patch.object(app_lf, "_run_session_cmd", side_effect=lambda c: seen.append((c["n"], app_lf._ack_seq))):
                app_lf._consume_session_file(max_seq=6)
                self.assertEqual(len(seen), 64)
                app_lf._consume_session_until_idle(discard=True, max_seq=6)
                app_lf._consume_session_until_idle(max_seq=6)
            self.assertEqual(len(seen), 64)
            self.assertEqual(app_lf._ack_seq, 6)

        # 3. Line-leading list markers are not Application prose; inline numbers still count
        def irac(*app_lines):
            return [
                "## Problem 1",
                "### Issue",
                "- Whether Alex owes Sam a duty of care.",
                "### Rule",
                "- Under Donoghue v Stevenson [1932] AC 562, a neighbour is owed reasonable care.",
                "### Application",
                *app_lines,
                "### Conclusion",
                "- Therefore Alex owes a duty of care.",
            ]

        too_brief = "Application section is too brief"
        code_items = [f"{k}. `c{k}`" for k in range(1, 6)]
        self.assertIn(too_brief, [m[3] for m in lawnotes.irac_issues(irac(*code_items))])
        self.assertIn(too_brief, [m[3] for m in lawnotes.irac_issues(irac("1) Alex foresaw", "2) injury here"))])
        self.assertIn(too_brief, [m[3] for m in lawnotes.irac_issues(irac("- `a`", "* `b`", "+ `c`", "-", "1."))])
        self.assertEqual(lawnotes.irac_issues(irac("1. Alex foresaw", "2. injury to Sam")), [])
        self.assertEqual(lawnotes.irac_issues(irac("- Under s 2(1) Alex")), [])
        # Stacked list/blockquote markers do not count as prose; wrapped prose numbers do.
        self.assertIn(too_brief, [m[3] for m in lawnotes.irac_issues(irac("- 1. Alex foresaw injury here."))])
        self.assertIn(too_brief, [m[3] for m in lawnotes.irac_issues(irac("> 1. Alex foresaw injury here."))])
        self.assertEqual(lawnotes.irac_issues(irac("Signed in", "2024. Sam objected.")), [])
        self.assertEqual(lawnotes.irac_issues(irac("> Signed in", "> 2024. Sam objected.")), [])
        # Empty ordered sibling does not count as prose; tabbed continuation closing a multiline code span preserves prose.
        self.assertIn(too_brief, [m[3] for m in lawnotes.irac_issues(irac("1. Alex foresaw injury here.", "2."))])
        self.assertIn(too_brief, [m[3] for m in lawnotes.irac_issues(irac("1. Alex foresaw injury here.", "2)"))])
        self.assertEqual(lawnotes.irac_issues(irac("10. `hidden", "\t`I saw Sam run away.")), [])
        self.assertEqual(lawnotes.irac_issues(irac("10. `hidden", "    `I saw Sam run away.")), [])
        # An empty list item cannot continue past a blank line, so subsequent 4-space/tabbed lines are indented code.
        empty_code_lines = irac("1.", "", "\tSmith v Jones [2024] UKSC 1.")
        self.assertIn(too_brief, [m[3] for m in lawnotes.irac_issues(empty_code_lines)])
        self.assertEqual(
            [c["name"] for c in lawnotes.authority_hub_entries([("/tmp/t.md", "t.md", empty_code_lines)])["cases"]],
            ["Donoghue v Stevenson"],
        )
        self.assertIn(too_brief, [m[3] for m in lawnotes.irac_issues(irac("> 1.", ">", ">     Alex foresaw injury right here."))])
        # Closing an empty nested list/quote item must not close its nonempty outer list item.
        nested_list_lines = irac("- -", "", "    Smith v Jones [2024] UKSC 1.")
        self.assertEqual(lawnotes.irac_issues(nested_list_lines), [])
        self.assertEqual(
            [c["name"] for c in lawnotes.authority_hub_entries([("/tmp/t.md", "t.md", nested_list_lines)])["cases"]],
            ["Donoghue v Stevenson", "Smith v Jones"],
        )
        nested_bq_lines = irac("- >", "", "    Smith v Jones [2024] UKSC 1.")
        self.assertEqual(lawnotes.irac_issues(nested_bq_lines), [])
        self.assertEqual(
            [c["name"] for c in lawnotes.authority_hub_entries([("/tmp/t.md", "t.md", nested_bq_lines)])["cases"]],
            ["Donoghue v Stevenson", "Smith v Jones"],
        )

if __name__ == "__main__":
    unittest.main()
