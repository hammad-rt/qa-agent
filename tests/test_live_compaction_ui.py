"""The web console shows compaction and the case ledger live, with the summary (prompt) that was used."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_tester.agents import case_ledger as CL
from agent_tester.web import server as W

import test_history_compact as H  # noqa: E402  (tests dir is on sys.path under discover)

INDEX = (Path(__file__).resolve().parents[1] / "agent_tester" / "web" / "index.html").read_text()


class Page(unittest.TestCase):
    def test_script_is_valid_javascript(self):
        if not shutil.which("node"):
            self.skipTest("node not installed")
        js = re.findall(r"<script>(.*?)</script>", INDEX, re.S)[-1]
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
            f.write(js)
        r = subprocess.run(["node", "--check", f.name], capture_output=True, text=True)
        os.unlink(f.name)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_page_handles_both_event_kinds_and_shows_the_prompt(self):
        self.assertIn("a=='compaction'||a=='ledger'", INDEX)
        self.assertIn("Summary the agent was given", INDEX)
        self.assertIn("recall_history", INDEX)
        self.assertIn("Case ledger the agent sees now", INDEX)
        self.assertIn("details.keep", INDEX)              # opened boxes stay open across live redraws


class Feed(H.Case):
    def test_a_real_compaction_reaches_the_live_feed_with_its_prompt(self):
        self.run_model()
        tr = W.trace_lines(self.state.dir, 0)
        kinds = [r.get("author") for r in tr["lines"]]
        self.assertIn("compaction", kinds)
        self.assertIn("ledger", kinds)
        c = next(r for r in tr["lines"] if r.get("author") == "compaction")
        self.assertEqual(c["case_id"], "TC1")                   # grouped under its case in the view
        self.assertIn("CASE LEDGER", c["compaction"]["prompt"])
        self.assertTrue(c["compaction"]["items"])
        self.assertEqual(W.trace_lines(self.state.dir, tr["next"])["lines"], [])     # polling by line number still works

    def test_run_detail_lists_compactions_and_ledgers(self):
        self.run_model()
        det = W.run_detail(self.state.dir)
        self.assertEqual(len(det["compactions"]), 1)
        self.assertIn("TC1", det["case_ledgers"])
        self.assertIn("CASE LEDGER", det["case_ledgers"]["TC1"]["text"])

    def test_off_means_nothing_extra_in_the_feed(self):
        with mock.patch.dict(os.environ, {"TESTER_CASE_LEDGER": "0"}):
            self.run_model()
        p = self.state.dir / "trace.jsonl"
        self.assertFalse(p.exists() and "compaction" in p.read_text())


if __name__ == "__main__":
    unittest.main()
