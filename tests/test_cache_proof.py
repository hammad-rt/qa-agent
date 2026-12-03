"""Cache-proof check: unchanged asset tokens make JS/CSS/template cases NOT VERIFIED (cache)."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from agent_tester.agents.judge import enforce_rules
from agent_tester.cache_proof import (
    DEFAULT_RESET_PATTERNS,
    apply_verdict,
    capture,
    extract_asset_markers,
    is_cache_reset_case,
    is_cache_reset_text,
    is_cache_sensitive_case,
    is_enabled,
    markers_unchanged,
    record_markers,
)
from agent_tester.models import CaseResult, StepResult
from agent_tester.preflight.pack_loader import load_pack
from agent_tester.run_state import RunState

PACK = Path(__file__).resolve().parents[1] / "packs/savostore"


class _EnabledPack:
    """In-memory pack that opts in to verdict changes."""
    root = None
    config = {"cache_probe": {"enabled": True}}


class _DisabledPack:
    root = None
    config = {"cache_probe": {"enabled": False}}

HTML_V1 = """<!doctype html><html><head>
<link rel="stylesheet" href="/static/app.css?v=token-aaa">
<script src="/static/app.8f3c1ab2.js"></script>
</head><body></body></html>"""

HTML_V1_AGAIN = """<!doctype html><html><head>
<link href="/static/app.css?v=token-aaa" rel="stylesheet">
<script src="/assets/app.8f3c1ab2.js"></script>
</head></html>"""

HTML_V2 = """<!doctype html><html><head>
<link rel="stylesheet" href="/static/app.css?v=token-bbb">
<script src="/static/app.9e4d2bc3.js"></script>
</head></html>"""

JS_BRIEF = {
    "case_id": "TC8",
    "title": "New layout field is visible after the JS/CSS template deploy",
    "expected": "The new CSS class and template field show on the edit view.",
    "area": "ui",
    "steps": [{"n": 1, "text": "Hard-reload the page and check the new template field", "app": "crm"}],
}

REPAIR_BRIEF = {
    "case_id": "TC0",
    "title": "Run Quick Repair and Rebuild on the target environment",
    "expected": "The repair completes without errors",
    "area": "admin",
    "steps": [
        {"n": 1, "text": "Click Quick Repair and Rebuild and wait until it finishes", "app": "crm"},
        {"n": 2, "text": "Hard-reload the screens the later cases use (bypass the cache)", "app": "crm"},
    ],
}

PLAIN_BRIEF = {
    "case_id": "TC2",
    "title": "Declared value follows the last saved parcel",
    "expected": "Declared Value matches the parcels from the most recent save.",
    "area": "portal_shipping_only",
    "steps": [{"n": 1, "text": "Save the parcel and read Declared Value", "app": "portal"}],
}


class ExtractMarkers(unittest.TestCase):
    def test_v_param_and_chunk_hash(self):
        marks = extract_asset_markers(HTML_V1)
        self.assertIn("v=token-aaa", marks)
        self.assertTrue(any(m.startswith("chunk:") and "8f3c1ab2" in m for m in marks), marks)

    def test_ignores_non_asset_tags(self):
        self.assertEqual(extract_asset_markers("<p>no assets</p><a href='/x'>x</a>"), set())

    def test_empty(self):
        self.assertEqual(extract_asset_markers(""), set())


class ResetAndSensitive(unittest.TestCase):
    def test_default_reset_wording(self):
        self.assertTrue(is_cache_reset_text("Run Quick Repair and Rebuild"))
        # browser-only resets can't change server-rendered markers, so they don't count
        self.assertFalse(is_cache_reset_text("Hard-reload each page (bypass the cache)"))
        self.assertFalse(is_cache_reset_text("a hard cache reset"))
        self.assertFalse(is_cache_reset_text("Open the order and Save"))

    def test_pack_sidecar_patterns_and_repair_case(self):
        pack = load_pack(PACK)
        self.assertTrue(is_cache_reset_case(REPAIR_BRIEF, pack))
        self.assertFalse(is_cache_reset_case(PLAIN_BRIEF, pack))
        self.assertTrue(any("quick" in p.lower() for p in DEFAULT_RESET_PATTERNS))

    def test_sensitive_case_detects_js_css_template(self):
        self.assertTrue(is_cache_sensitive_case(JS_BRIEF))
        self.assertFalse(is_cache_sensitive_case(PLAIN_BRIEF))
        self.assertFalse(is_cache_sensitive_case({"title": "Invoice email template shows the new total",
                                                  "steps": [{"text": "Edit the PDF template"}]}))
        self.assertTrue(is_cache_sensitive_case({"title": "Edit view template shows the badge"}))


class RecordAndApply(unittest.TestCase):
    def test_unchanged_tokens_are_detected(self):
        with tempfile.TemporaryDirectory() as d:
            st = RunState(Path(d) / "run")
            record_markers(st, before=extract_asset_markers(HTML_V1),
                           after=extract_asset_markers(HTML_V1_AGAIN))
            self.assertIs(markers_unchanged(st), True)
            record_markers(st, after=extract_asset_markers(HTML_V2))
            self.assertIs(markers_unchanged(st), False)

    def test_missing_side_is_unknown(self):
        with tempfile.TemporaryDirectory() as d:
            st = RunState(Path(d) / "run")
            record_markers(st, before=extract_asset_markers(HTML_V1))
            self.assertIsNone(markers_unchanged(st))


class CacheProofE2E(unittest.TestCase):
    """E2E stub: after a cache-reset capture, an unchanged token turns FAIL into NOT VERIFIED (cache)."""

    def _state(self, tmp, before=HTML_V1, after=HTML_V1_AGAIN):
        st = RunState(Path(tmp) / "run")
        pack = load_pack(PACK)
        capture(st, REPAIR_BRIEF, pack, phase="before", html=before)
        capture(st, REPAIR_BRIEF, pack, phase="after", html=after)
        return st

    def test_unchanged_token_gives_not_verified_cache(self):
        with tempfile.TemporaryDirectory() as d:
            st = self._state(d)
            fail = CaseResult(case_id="TC8", verdict="FAIL", expected=JS_BRIEF["expected"],
                              actual="the new field is missing", values={"seen": "old layout"})
            out = enforce_rules(fail, JS_BRIEF, [], [StepResult(case_id="TC8", app="crm",
                                                                screenshots=["tc8-final.png"],
                                                                values={"seen": "old layout"})],
                                state=st, pack=_EnabledPack())
            self.assertEqual(out.verdict, "NOT VERIFIED (cache)")
            self.assertIn("did not change", out.note)
            self.assertIn("Judge verdict was FAIL", out.note)
            self.assertIn("the new field is missing", out.note)

    def test_unchanged_token_never_overrides_pass(self):
        with tempfile.TemporaryDirectory() as d:
            st = self._state(d)
            ok = CaseResult(case_id="TC8", verdict="PASS", expected=JS_BRIEF["expected"])
            out = apply_verdict(ok, JS_BRIEF, st, pack=_EnabledPack())
            self.assertEqual(out.verdict, "PASS")
            self.assertIn("did not change", out.note)

    def test_other_verdicts_untouched(self):
        with tempfile.TemporaryDirectory() as d:
            st = self._state(d)
            for v in ("BLOCKED", "NOT VERIFIED", "SKIPPED", "AGENT INCOMPLETE"):
                r = apply_verdict(CaseResult(case_id="TC8", verdict=v), JS_BRIEF, st, pack=_EnabledPack())
                self.assertEqual(r.verdict, v)

    def test_changed_token_keeps_fail(self):
        with tempfile.TemporaryDirectory() as d:
            st = self._state(d, before=HTML_V1, after=HTML_V2)
            fail = CaseResult(case_id="TC8", verdict="FAIL", actual="missing", values={"x": 1})
            out = enforce_rules(fail, JS_BRIEF, [], [StepResult(case_id="TC8", app="crm",
                                                                screenshots=["s.png"], values={"x": 1})],
                                state=st, pack=_EnabledPack())
            self.assertEqual(out.verdict, "FAIL")

    def test_non_js_case_is_not_overridden(self):
        with tempfile.TemporaryDirectory() as d:
            st = self._state(d)
            fail = CaseResult(case_id="TC2", verdict="FAIL", actual="value stayed 300", values={"v": 300})
            out = apply_verdict(fail, PLAIN_BRIEF, st, pack=_EnabledPack())
            self.assertEqual(out.verdict, "FAIL")

    def test_capture_skips_non_reset_case(self):
        with tempfile.TemporaryDirectory() as d:
            st = RunState(Path(d) / "run")
            got = capture(st, PLAIN_BRIEF, load_pack(PACK), phase="before", html=HTML_V1)
            self.assertEqual(got, set())
            self.assertNotIn("cache_proof", st.data)


class OptIn(unittest.TestCase):
    """Verdict changes are off unless the pack sets cache_probe.enabled: true."""

    def _state(self, tmp):
        st = RunState(Path(tmp) / "run")
        capture(st, REPAIR_BRIEF, load_pack(PACK), phase="before", html=HTML_V1)
        capture(st, REPAIR_BRIEF, load_pack(PACK), phase="after", html=HTML_V1_AGAIN)
        return st

    def test_savostore_is_off(self):
        pack = load_pack(PACK)
        self.assertFalse(is_enabled(pack))
        self.assertFalse(is_enabled(None))
        self.assertFalse(is_enabled(_DisabledPack()))
        self.assertFalse(is_enabled(type("P", (), {"root": None, "config": {}})()))
        self.assertTrue(is_enabled(_EnabledPack()))

    def test_disabled_pack_keeps_fail(self):
        with tempfile.TemporaryDirectory() as d:
            st = self._state(d)
            fail = CaseResult(case_id="TC8", verdict="FAIL", expected=JS_BRIEF["expected"],
                              actual="the new field is missing", values={"seen": "old layout"})
            out = enforce_rules(fail, JS_BRIEF, [], [StepResult(case_id="TC8", app="crm",
                                                                screenshots=["tc8-final.png"],
                                                                values={"seen": "old layout"})],
                                state=st, pack=load_pack(PACK))
            self.assertEqual(out.verdict, "FAIL")
            out2 = apply_verdict(CaseResult(case_id="TC8", verdict="FAIL", actual="missing"),
                                 JS_BRIEF, st)  # no pack: default off
            self.assertEqual(out2.verdict, "FAIL")

    def test_capture_still_records_when_disabled(self):
        with tempfile.TemporaryDirectory() as d:
            st = self._state(d)
            self.assertIs(markers_unchanged(st), True)


class VerdictLiteralWiring(unittest.TestCase):
    def test_extractor_reads_cache_verdict(self):
        from agent_tester.evals.extract import _HEAD, normalize_verdict
        m = _HEAD.match("TC1 - Badge shows after deploy  NOT VERIFIED (cache)  stale js")
        self.assertEqual(m.group(3), "NOT VERIFIED (cache)")
        self.assertEqual(normalize_verdict("NOT VERIFIED (cache)"), "NOT VERIFIED (cache)")
        self.assertEqual(normalize_verdict("NOT VERIFIED"), "NOT VERIFIED")

    def test_judge_prompt_does_not_offer_cache_verdict(self):
        from agent_tester.agents import prompts
        self.assertNotIn("NOT VERIFIED (cache)", prompts.JUDGE)


class FetchGuards(unittest.TestCase):
    def test_test_runner_detected_without_argv_words(self):
        import os
        from unittest import mock
        from agent_tester import cache_proof as C
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("QA_CACHE_PROBE", None)
            self.assertFalse(C._auto_fetch_ok())          # run under python -m unittest
            os.environ["QA_CACHE_PROBE"] = "1"
            self.assertTrue(C._auto_fetch_ok())
            os.environ["QA_CACHE_PROBE"] = "0"
            self.assertFalse(C._auto_fetch_ok())
        import sys
        import types
        fake_main = types.ModuleType("__main__")
        fake_main.__spec__ = None                          # a real CLI run, even with odd argv words
        with mock.patch.dict(sys.modules, {"__main__": fake_main}), \
                mock.patch.object(sys, "argv", ["agent_tester", "discover", "unittest"]), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("QA_CACHE_PROBE", None)
            os.environ.pop("PYTEST_CURRENT_TEST", None)
            self.assertTrue(C._auto_fetch_ok())

    def test_probe_uses_run_host_only(self):
        from agent_tester import cache_proof as C
        seen = []

        class P:
            root = None
            config = {"cache_probe": {"pages": [
                {"app": "crm", "path": "/index.php?module=Home"},
                {"app": "crm", "path": "https://elsewhere.example/x"},
                {"app": "portal", "path": "/home"},
                "https://elsewhere.example/y",
            ]}}
        C._fetch_probe_pages(P(), fetch=lambda u: seen.append(u) or "", base_urls={"crm": "https://crm.test/sub/"})
        self.assertEqual(seen, ["https://crm.test/sub/index.php?module=Home"])


if __name__ == "__main__":
    unittest.main()
