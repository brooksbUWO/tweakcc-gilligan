"""Black-box tests for check_claims.py (stdlib unittest, subprocess only)."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "check_claims.py")


def run(*args, timeout=60, env=None):
    return subprocess.run([sys.executable, SCRIPT, *args], capture_output=True, text=True, timeout=timeout,
                          env=env)


GROUNDED = "the appliance keeps a filed register of its faults"  # no trigger word
VB_OPEN = "<verbatim>"
VB_CLOSE = "</verbatim>"


class P(unittest.TestCase):
    """Quoted-span exemption and 1.0.0 prose role and deixis gates (contract rules A1-A10).

    Each test builds its own temp dir with claims.json, a prose file, and
    (where the rule needs it) a references/ folder next to the prose file.
    The claims file is self-passing so every failure originates in the prose.
    """

    def setUp(self):
        self.d = tempfile.mkdtemp()

    def _claims(self):
        p = os.path.join(self.d, "c.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"claims": [{"id": "c1", "category": "prior", "text": "ok"}]}, f)
        return p

    def _prose(self, text, refs=None):
        """Write prose.md; refs maps a filename -> contents inside references/."""
        pp = os.path.join(self.d, "prose.md")
        with open(pp, "w", encoding="utf-8") as f:
            f.write(text)
        if refs is not None:
            rd = os.path.join(self.d, "references")
            os.makedirs(rd, exist_ok=True)
            for name, body in refs.items():
                fp = os.path.join(rd, name)
                os.makedirs(os.path.dirname(fp), exist_ok=True)
                with open(fp, "w", encoding="utf-8") as f:
                    f.write(body)
        return pp

    def _untagged_lines(self, out):
        return [ln for ln in out.splitlines() if "prose: untagged sentence:" in ln]

    # ---- A5 / A6 / A7: exemption and the sentence boundary ----

    def test_grounded_verbatim_with_trigger_is_exempt(self):
        """A5: an untagged 'must'/'never' sentence inside a grounded verbatim span passes."""
        inner = "the system must stay up and it never resets"
        c = self._claims()
        pp = self._prose("The sky is blue. " + VB_OPEN + inner + VB_CLOSE + " Grass is green.",
                         refs={"src.md": "Context: " + inner + " as recorded."})
        r = run(c, "--prose", pp)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_grounded_source_quote_with_trigger_is_exempt(self):
        """A5: grounding works for <source_quote> spans too."""
        inner = "the box must never flood"
        c = self._claims()
        pp = self._prose("The sky is blue. <source_quote>" + inner + "</source_quote> Plain tail.",
                         refs={"q.txt": "quoted: " + inner})
        r = run(c, "--prose", pp)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_exempt_quote_with_no_references_folder_fails(self):
        """A5 last sentence / A7: with no references/ folder the span is not exempt and the
        trigger sentence inside it is scanned as before. No grounding line is added."""
        inner = "the system must stay up and it never resets"
        c = self._claims()
        pp = self._prose("The sky is blue. " + VB_OPEN + inner + VB_CLOSE + " Grass is green.")
        r = run(c, "--prose", pp)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("prose: untagged sentence:", r.stdout)
        self.assertNotIn("prose: quote not grounded in references/:", r.stdout)

    def test_ungrounded_quote_fails_with_grounding_line(self):
        """A5: a well-formed, in-cap span whose inner text is not in any reference file is not
        exempt and adds the 'quote not grounded' line."""
        inner = "this exact phrase is absent from every reference file"
        c = self._claims()
        pp = self._prose("Fine here. " + VB_OPEN + inner + VB_CLOSE + " Fine there.",
                         refs={"other.md": "completely unrelated reference text"})
        r = run(c, "--prose", pp)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("prose: quote not grounded in references/:", r.stdout)

    def test_grounding_line_shows_first_80_chars(self):
        """A5: the grounding line is followed by the first 80 characters of the inner text."""
        inner = "x" * 200
        c = self._claims()
        pp = self._prose(VB_OPEN + inner + VB_CLOSE, refs={"r.md": "nope"})
        r = run(c, "--prose", pp)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("prose: quote not grounded in references/: " + ("x" * 80), r.stdout)
        self.assertNotIn("x" * 81, r.stdout)

    def test_case_insensitive_tag_names_exempt(self):
        """A2/A5 terms: tag names match case-insensitively."""
        inner = "the appliance must hold under load"
        c = self._claims()
        pp = self._prose("Head. <VeRbAtIm>" + inner + "</VeRbAtIm> Tail.",
                         refs={"r.md": inner})
        r = run(c, "--prose", pp)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_whitespace_before_close_angle_exempt(self):
        """A2/A5 terms: whitespace is allowed before the closing '>' ('<verbatim >')."""
        inner = "the appliance must hold under load"
        c = self._claims()
        pp = self._prose("Head. <verbatim >" + inner + "</verbatim > Tail.",
                         refs={"r.md": inner})
        r = run(c, "--prose", pp)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_normalize_equivalences_ground(self):
        """A5 Normalize: curly quotes, en/em dash, * _ ` markup, case, whitespace and an HTML
        tag inside the reference file all normalize to the same comparable text."""
        inner = "the \u201cserver\u201d must \u2014 never \u2013 flood"
        ref = "The \"*SERVER*\" must   <b>\u2014</b> NEVER - flood, `logged`."
        c = self._claims()
        pp = self._prose("Intro. <verbatim>" + inner + "</verbatim> Outro.", refs={"r.md": ref})
        r = run(c, "--prose", pp)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_quote_split_across_two_files_not_grounded(self):
        """A5: a quote never matches across two reference files."""
        inner = "the server must stay up and it never resets at all"
        c = self._claims()
        pp = self._prose("A. <verbatim>" + inner + "</verbatim> B.",
                         refs={"one.md": "the server must stay up and",
                               "two.md": "it never resets at all"})
        r = run(c, "--prose", pp)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("prose: quote not grounded in references/:", r.stdout)

    def test_reference_in_subfolder_does_not_ground(self):
        """A5: only files directly inside references/ count, not ones in a subfolder."""
        inner = "the appliance must hold under load and never flood"
        c = self._claims()
        pp = self._prose("A. <verbatim>" + inner + "</verbatim> B.",
                         refs={os.path.join("sub", "r.md"): inner})
        r = run(c, "--prose", pp)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("prose: quote not grounded in references/:", r.stdout)

    def test_reference_wrong_extension_does_not_ground(self):
        """A5: a references/ file with a non-matching extension (.json) does not ground."""
        inner = "the appliance must hold under load and never flood"
        c = self._claims()
        pp = self._prose("A. <verbatim>" + inner + "</verbatim> B.",
                         refs={"r.json": inner})
        r = run(c, "--prose", pp)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("prose: quote not grounded in references/:", r.stdout)

    def test_a6_exempt_span_does_not_cover_trigger_after_it(self):
        """A6: the text after an exempt span is a separate sentence; a trigger after the span is
        still caught, and the flagged line carries no tag markup nor the span's inner text."""
        inner = "the system must stay up"
        c = self._claims()
        pp = self._prose(VB_OPEN + inner + VB_CLOSE + " The log never rotates.",
                         refs={"r.md": inner})
        r = run(c, "--prose", pp)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        lines = self._untagged_lines(r.stdout)
        self.assertEqual(len(lines), 1, r.stdout)
        self.assertIn("The log never rotates.", lines[0])
        self.assertNotIn("<verbatim", lines[0])
        self.assertNotIn("must stay up", r.stdout)

    def test_a6_trigger_before_exempt_span_still_caught(self):
        """A6: a trigger sentence before an exempt span is caught; the span's own trigger inner
        text is not flagged (so exactly one untagged-sentence line is reported)."""
        inner = "this rule never bends"
        c = self._claims()
        pp = self._prose("The box must fail. " + VB_OPEN + inner + VB_CLOSE,
                         refs={"r.md": inner})
        r = run(c, "--prose", pp)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        lines = self._untagged_lines(r.stdout)
        self.assertEqual(len(lines), 1, r.stdout)
        self.assertIn("The box must fail.", lines[0])
        self.assertNotIn("never bends", r.stdout)

    def test_a7_non_exempt_span_is_still_scanned(self):
        """A7: a span is scanned by the sentence rule when it is not exempt (no
        references/ folder here), so a trigger inside it fails."""
        c = self._claims()
        pp = self._prose(VB_OPEN + "the service must never restart" + VB_CLOSE)
        r = run(c, "--prose", pp)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("prose: untagged sentence:", r.stdout)

    # ---- A2: void tag sets ----

    def test_void_nested(self):
        """A2: a data tag nested inside another data tag voids the set; no exemption."""
        c = self._claims()
        pp = self._prose("<verbatim>outer must <source_quote>inner never</source_quote></verbatim>",
                         refs={"r.md": "outer must inner never"})
        r = run(c, "--prose", pp)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("prose: data tags void:", r.stdout)
        self.assertNotIn("GATE PASSED", r.stdout)

    def test_void_stray_close(self):
        """A2: a closing tag with no open tag voids the set."""
        c = self._claims()
        pp = self._prose("Text must hold. </verbatim> more", refs={"r.md": "text must hold"})
        r = run(c, "--prose", pp)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("prose: data tags void:", r.stdout)

    def test_void_mismatched(self):
        """A2: a closing tag whose name differs from the open tag voids the set."""
        c = self._claims()
        pp = self._prose("<verbatim>must hold here</source_quote>", refs={"r.md": "must hold here"})
        r = run(c, "--prose", pp)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("prose: data tags void:", r.stdout)

    def test_void_unclosed(self):
        """A2: a tag left open at the end voids the set."""
        c = self._claims()
        pp = self._prose("<verbatim>must hold here with no close", refs={"r.md": "must hold here with no close"})
        r = run(c, "--prose", pp)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("prose: data tags void:", r.stdout)

    # ---- A3: per-span size caps (boundaries both sides) ----

    def test_verbatim_200_words_exempt(self):
        """A3: a verbatim span with exactly 200 words of inner text is within cap and exempt."""
        inner = ("must " + "alpha " * 199).strip()
        c = self._claims()
        pp = self._prose(VB_OPEN + inner + VB_CLOSE, refs={"r.md": inner})
        r = run(c, "--prose", pp)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("prose: data tag over cap:", r.stdout)

    def test_verbatim_201_words_over_cap(self):
        """A3: a verbatim span with 201 words of inner text is over cap (not exempt)."""
        inner = ("must " + "alpha " * 200).strip()
        c = self._claims()
        pp = self._prose(VB_OPEN + inner + VB_CLOSE, refs={"r.md": inner})
        r = run(c, "--prose", pp)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("prose: data tag over cap:", r.stdout)

    def test_source_quote_60_words_exempt(self):
        """A3: a source_quote with exactly 60 words (one sentence) is within cap and exempt."""
        inner = " ".join(["must"] + ["alpha"] * 58 + ["end."])
        c = self._claims()
        pp = self._prose("<source_quote>" + inner + "</source_quote>", refs={"r.md": inner})
        r = run(c, "--prose", pp)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("prose: data tag over cap:", r.stdout)

    def test_source_quote_61_words_over_cap(self):
        """A3: a source_quote with 61 words is over the word cap (not exempt)."""
        inner = " ".join(["must"] + ["alpha"] * 59 + ["end."])
        c = self._claims()
        pp = self._prose("<source_quote>" + inner + "</source_quote>", refs={"r.md": inner})
        r = run(c, "--prose", pp)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("prose: data tag over cap:", r.stdout)

    def test_source_quote_3_sentences_exempt(self):
        """A3: a source_quote of exactly 3 sentences is within the sentence cap and exempt."""
        inner = "This must hold. Water is wet. Sky is blue."
        c = self._claims()
        pp = self._prose("<source_quote>" + inner + "</source_quote>", refs={"r.md": inner})
        r = run(c, "--prose", pp)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("prose: data tag over cap:", r.stdout)

    def test_source_quote_4_sentences_over_cap(self):
        """A3: a source_quote of 4 sentences is over the sentence cap (not exempt)."""
        inner = "This must hold. Water is wet. Sky is blue. Grass is green."
        c = self._claims()
        pp = self._prose("<source_quote>" + inner + "</source_quote>", refs={"r.md": inner})
        r = run(c, "--prose", pp)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("prose: data tag over cap:", r.stdout)

    # ---- A4: aggregate cap (boundaries) ----

    def test_aggregate_over_cap_fires(self):
        """A4: two spans, total inner words 151 (>150), share far above 0.40, voids exemption."""
        a = ("must " + "alpha " * 75).strip()
        b = ("never " + "beta " * 74).strip()
        c = self._claims()
        pp = self._prose(VB_OPEN + a + VB_CLOSE + " " + VB_OPEN + b + VB_CLOSE,
                         refs={"r.md": a + " " + b})
        r = run(c, "--prose", pp)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("prose: data tags over aggregate cap:", r.stdout)

    def test_aggregate_at_150_words_does_not_fire(self):
        """A4: two spans whose total inner words equal 150 (not >150) do not trip the cap."""
        a = ("must " + "alpha " * 74).strip()
        b = ("never " + "beta " * 74).strip()
        c = self._claims()
        pp = self._prose(VB_OPEN + a + VB_CLOSE + " " + VB_OPEN + b + VB_CLOSE,
                         refs={"r.md": a + " " + b})
        r = run(c, "--prose", pp)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("prose: data tags over aggregate cap:", r.stdout)

    def test_aggregate_share_at_040_does_not_fire(self):
        """A4: total inner words >150 but the share equal to 0.40 (not >0.40) does not trip."""
        a = ("must " + "alpha " * 75).strip()
        b = ("never " + "beta " * 75).strip()
        filler = "gamma " * 228
        c = self._claims()
        pp = self._prose(VB_OPEN + a + VB_CLOSE + " " + VB_OPEN + b + VB_CLOSE + " " + filler.strip(),
                         refs={"r.md": a + " " + b})
        r = run(c, "--prose", pp)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("prose: data tags over aggregate cap:", r.stdout)

    # ---- Order paragraph ----

    def test_order_void_suppresses_cap_and_grounding(self):
        """Order: when A2 voids the set, A3/A4/A5 add no lines (only the void line appears)."""
        over = ("must " + "alpha " * 205).strip()
        c = self._claims()
        pp = self._prose(VB_OPEN + over, refs={"r.md": "unrelated"})
        r = run(c, "--prose", pp)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("prose: data tags void:", r.stdout)
        self.assertNotIn("prose: data tag over cap:", r.stdout)
        self.assertNotIn("prose: quote not grounded in references/:", r.stdout)
        self.assertNotIn("prose: data tags over aggregate cap:", r.stdout)

    def test_order_aggregate_suppresses_per_span_cap_and_grounding(self):
        """Order: when A4 fires, A3 (per-span cap) and A5 (grounding) add no lines."""
        a = ("must " + "alpha " * 205).strip()
        b = ("never " + "beta " * 74).strip()
        c = self._claims()
        pp = self._prose(VB_OPEN + a + VB_CLOSE + " " + VB_OPEN + b + VB_CLOSE,
                         refs={"r.md": "unrelated reference text"})
        r = run(c, "--prose", pp)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("prose: data tags over aggregate cap:", r.stdout)
        self.assertNotIn("prose: data tag over cap:", r.stdout)
        self.assertNotIn("prose: quote not grounded in references/:", r.stdout)

    # ---- A1 / A8: unchanged surfaces ----

    def test_a1_no_prose_quote_tags_behave_as_102(self):
        """A1: without --prose, a claims file containing quote tags behaves as 1.0.2."""
        p = os.path.join(self.d, "c.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"claims": [
                {"id": "c1", "category": "prior", "text": "<verbatim>must hold</verbatim>"}]}, f)
        r = run(p)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_a8_missing_prose_file_is_exit_2(self):
        """A8: a missing --prose file is an input error (exit 2)."""
        c = self._claims()
        r = run(c, "--prose", os.path.join(self.d, "absent.md"))
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)

    # ---- 1.0.0: capability refusal, mutation, and undated deixis prose scans ----

    def test_untagged_capability_refusal_in_prose_fails(self):
        c = self._claims()
        pp = self._prose("Automated agents lack permission to delete scheduled tasks.")
        r = run(c, "--prose", pp)
        self.assertEqual(r.returncode, 1)
        self.assertIn("prose: untagged sentence:", r.stdout)

    def test_untagged_mutation_claim_in_prose_fails(self):
        c = self._claims()
        pp = self._prose("The scheduled task prompt has been updated.")
        r = run(c, "--prose", pp)
        self.assertEqual(r.returncode, 1)
        self.assertIn("prose: untagged sentence:", r.stdout)

    def test_undated_deixis_in_prose_fails(self):
        c = self._claims()
        pp = self._prose("The service is currently active.")
        r = run(c, "--prose", pp)
        self.assertEqual(r.returncode, 1)
        self.assertIn("prose: undated deixis:", r.stdout)


class T(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        with open(os.path.join(self.d, "src.txt"), "w", encoding="utf-8") as f:
            f.write("line one\nthe server listens on 443\nline three\n")

    def write(self, name, obj):
        p = os.path.join(self.d, name)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(obj, f) if isinstance(obj, dict) else f.write(obj)
        return p

    def test_pass(self):
        p = self.write("c.json", {
            "claims": [
                {"id": "c1", "category": "observation", "anchor": "src.txt:2", "quote": "listens on 443"},
                {"id": "c2", "category": "inference", "from": ["c1"], "text": "443 is open"},
                {"id": "c3", "category": "prior", "text": "nginx supports SNI"},
            ],
            "decisions": [{"id": "d1", "depends_on": ["c2"]}],
        })
        r = run(p)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_decision_on_prior_fails(self):
        p = self.write("c.json", {
            "claims": [{"id": "c3", "category": "prior", "text": "nginx supports SNI"}],
            "decisions": [{"id": "d1", "depends_on": ["c3"]}],
        })
        r = run(p)
        self.assertEqual(r.returncode, 1)
        self.assertIn("ungrounded claim c3", r.stdout)

    def test_bad_quote_fails(self):
        p = self.write("c.json", {"claims": [
            {"id": "c1", "category": "observation", "anchor": "src.txt:2", "quote": "listens on 80"}]})
        r = run(p)
        self.assertEqual(r.returncode, 1)
        self.assertIn("quote not found", r.stdout)

    def test_prose_untagged_process_claim_fails(self):
        p = self.write("c.json", {"claims": [
            {"id": "c1", "category": "observation", "anchor": "src.txt:2"}]})
        prose = self.write("p.md", "I reviewed the list. The port is 443 [c1]. Every tool needs a server.")
        r = run(p, "--prose", prose)
        self.assertEqual(r.returncode, 1)
        self.assertIn("I reviewed the list", r.stdout)
        self.assertIn("Every tool", r.stdout)

    def test_enumeration_gate_fails_unenumerated_citation(self):
        p = self.write("c.json", {
            "claims": [{"id": "c1", "category": "observation", "anchor": "src.txt:2"}],
            "decisions": [{"id": "d1", "cites": ["router log system"], "depends_on": ["c1"]}],
        })
        r = run(p)
        self.assertEqual(r.returncode, 1)
        self.assertIn("no enumerated attributes", r.stdout)

    def test_enumerated_attribute_needs_no_justification(self):
        p = self.write("c.json", {
            "claims": [
                {"id": "c1", "category": "example-attribute", "source": "router log system",
                 "attribute": "stored on a USB drive", "kind": "incidental"},
                {"id": "c2", "category": "observation", "anchor": "src.txt:2"},
            ],
            "decisions": [{"id": "d1", "cites": ["router log system"], "depends_on": ["c2"]}],
        })
        r = run(p)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_load_bearing_attribute_needs_breakage_test(self):
        p = self.write("c.json", {
            "claims": [{"id": "c1", "category": "example-attribute", "source": "router log system",
                        "attribute": "rotate 9999", "kind": "essential"}],
            "decisions": [{"id": "d1", "cites": ["router log system"], "depends_on": ["c1"]}],
        })
        r = run(p)
        self.assertEqual(r.returncode, 1)
        self.assertIn("breaks_if_absent", r.stdout)

    def test_ctx_quote_found_in_file(self):
        self.write("CLAUDE.md", "Evidence is a tool result from this session,\nor a verbatim quote.")
        p = self.write("c.json", {
            "claims": [{"id": "c1", "category": "observation", "anchor": "ctx: CLAUDE.md",
                        "quote": "Evidence is a tool result from this session, or"}],
            "decisions": [{"id": "d1", "depends_on": ["c1"]}],
        })
        r = run(p)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_ctx_quote_missing_from_file_fails(self):
        self.write("CLAUDE.md", "Evidence is a tool result from this session.")
        p = self.write("c.json", {"claims": [
            {"id": "c1", "category": "observation", "anchor": "ctx: CLAUDE.md",
             "quote": "Evidence is anything the writer remembers"}]})
        r = run(p)
        self.assertEqual(r.returncode, 1)
        self.assertIn("ctx quote not found", r.stdout)

    def test_ctx_without_quote_fails(self):
        p = self.write("c.json", {"claims": [
            {"id": "c1", "category": "observation", "anchor": "ctx: system-prompt"}]})
        r = run(p)
        self.assertEqual(r.returncode, 1)
        self.assertIn("ctx anchor without quote", r.stdout)

    def test_ctx_off_disk_needs_five_words(self):
        short = self.write("s.json", {"claims": [
            {"id": "c1", "category": "observation", "anchor": "ctx: system-prompt", "quote": "be concise"}]})
        self.assertEqual(run(short).returncode, 1)
        long = self.write("l.json", {"claims": [
            {"id": "c1", "category": "observation", "anchor": "ctx: system-prompt",
             "quote": "Keep your responses short and direct"}]})
        r = run(long)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_ctx_digits_stays_path_line(self):
        self.write("ctx", "actual file content\n")
        fab = self.write("f.json", {
            "claims": [{"id": "c1", "category": "observation", "anchor": "ctx:1",
                        "quote": "this quote is completely fabricated"}],
            "decisions": [{"id": "d1", "depends_on": ["c1"]}],
        })
        self.assertEqual(run(fab).returncode, 1)
        legit = self.write("l.json", {"claims": [
            {"id": "c1", "category": "observation", "anchor": "ctx:1"}]})
        r = run(legit)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_ctx_without_filename_fails(self):
        p = self.write("c.json", {"claims": [
            {"id": "c1", "category": "observation", "anchor": "ctx:  ",
             "quote": "Keep your responses short and direct"}]})
        r = run(p)
        self.assertEqual(r.returncode, 1)
        self.assertIn("without a prompt filename", r.stdout)

    def test_ctx_off_disk_word_floor_boundary(self):
        four = self.write("4.json", {"claims": [
            {"id": "c1", "category": "observation", "anchor": "ctx: system-prompt",
             "quote": "keep responses short please"}]})
        self.assertEqual(run(four).returncode, 1)
        five = self.write("5.json", {"claims": [
            {"id": "c1", "category": "observation", "anchor": "ctx: system-prompt",
             "quote": "keep   responses\nshort and direct"}]})
        r = run(five)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_ctx_path_line_grammar_stays_legacy(self):
        fab = self.write("f.json", {
            "claims": [{"id": "c1", "category": "observation", "anchor": "ctx:prompt.md:1",
                        "quote": "this quote is completely fabricated"}],
            "decisions": [{"id": "d1", "depends_on": ["c1"]}],
        })
        self.assertEqual(run(fab).returncode, 1)
        if os.name != "nt":
            self.write("ctx:prompt.md", "actual file content\n")
            legit = self.write("l.json", {"claims": [
                {"id": "c1", "category": "observation", "anchor": "ctx:prompt.md:1"}]})
            r = run(legit)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_ctx_on_disk_short_quote_passes(self):
        self.write("CLAUDE.md", "Be concise.\n")
        p = self.write("c.json", {"claims": [
            {"id": "c1", "category": "observation", "anchor": "ctx: CLAUDE.md", "quote": "Be  concise."}]})
        r = run(p)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_ctx_whitespace_quote_fails(self):
        p = self.write("c.json", {"claims": [
            {"id": "c1", "category": "observation", "anchor": "ctx: system-prompt", "quote": "   "}]})
        r = run(p)
        self.assertEqual(r.returncode, 1)
        self.assertIn("ctx anchor without quote", r.stdout)

    def test_ctx_absolute_base_and_home(self):
        home = tempfile.mkdtemp()
        with open(os.path.join(home, "CLAUDE.md"), "w", encoding="utf-8") as f:
            f.write("Be concise.\n")
        other = tempfile.mkdtemp()
        cases = [
            (os.path.join(home, "CLAUDE.md"), []),
            ("CLAUDE.md", ["--base", home]),
            ("~/CLAUDE.md", []),
        ]
        env = dict(os.environ, HOME=home, USERPROFILE=home)
        for name, extra in cases:
            p = os.path.join(other, "c.json")
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"claims": [{"id": "c1", "category": "observation",
                                       "anchor": "ctx: " + name, "quote": "Be concise."}]}, f)
            r = run(p, *extra, env=env)
            self.assertEqual(r.returncode, 0, name + ": " + r.stdout + r.stderr)

    def test_cycle_fails(self):
        p = self.write("c.json", {"claims": [
            {"id": "c1", "category": "inference", "from": ["c2"]},
            {"id": "c2", "category": "inference", "from": ["c1"]}]})
        r = run(p)
        self.assertEqual(r.returncode, 1)
        self.assertIn("cycle", r.stdout)

    def test_usage_errors(self):
        self.assertEqual(run("nope.json").returncode, 2)
        p = self.write("bad.json", "{not json")
        self.assertEqual(run(p).returncode, 2)
        self.assertEqual(run(p, "--max-seconds", "0").returncode, 2)

    def test_watchdog_kills(self):
        p = self.write("c.json", {"claims": [{"id": "c1", "category": "prior"}]})
        t0 = time.monotonic()
        r = run(p, "--watchdog-probe", "10", "--max-seconds", "1")
        self.assertEqual(r.returncode, 3)
        self.assertLess(time.monotonic() - t0, 5)

    def test_help_mentions_flags(self):
        r = run("--help")
        self.assertIn("--max-seconds", r.stdout)
        self.assertIn("--watchdog-probe", r.stdout)

    # ---- 1.0.0: Blast-radius role floor tests ----

    def test_negative_role_requires_two_routes_and_index(self):
        p = self.write("c.json", {
            "claims": [
                {"id": "c1", "category": "observation", "anchor": "src.txt:2"},
                {"id": "c2", "category": "inference", "role": "negative", "from": ["c1"], "text": "broken"},
            ],
            "decisions": [{"id": "d1", "depends_on": ["c2"]}],
        })
        r = run(p)
        self.assertEqual(r.returncode, 1)
        self.assertIn("at least 2 distinct grounded observations", r.stdout)

    def test_mutation_role_requires_after_anchor(self):
        p = self.write("c.json", {
            "claims": [
                {"id": "c1", "category": "observation", "role": "mutation",
                 "anchor": "cmd: scheduler:schedule", "output": "scheduled"},
            ],
            "decisions": [{"id": "d1", "depends_on": ["c1"]}],
        })
        r = run(p)
        self.assertEqual(r.returncode, 1)
        self.assertIn("after_anchor", r.stdout)

    def test_mutation_role_passes_with_after_anchor(self):
        p = self.write("c.json", {
            "claims": [
                {"id": "c1", "category": "observation", "role": "mutation",
                 "anchor": "cmd: scheduler:delete", "output": "deleted",
                 "after_anchor": "cmd: scheduler:show_all_in_conversation", "after_output": "1 remaining"},
            ],
            "decisions": [{"id": "d1", "depends_on": ["c1"]}],
        })
        r = run(p)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_capability_refusal_role_requires_manifest_and_probe(self):
        p = self.write("c.json", {
            "claims": [
                {"id": "c1", "category": "observation", "role": "capability_refusal",
                 "anchor": "ctx: system-prompt", "quote": "You are an adaptive collaborator here"},
            ],
        })
        r = run(p)
        self.assertEqual(r.returncode, 1)
        self.assertIn("probe_anchor", r.stdout)


if __name__ == "__main__":
    unittest.main()
