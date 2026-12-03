"""Loop-replay harness: scripted model + recorded snapshots through TesterSession (no LLM)."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

os.environ["TESTER_SETTLE_SECONDS"] = "0"

from agent_tester.evals.loop_replay import (
    FIXTURE_185929_TC3,
    ScriptedModel,
    final_status,
    load_fixture,
    replay,
    replay_fixture,
)
from agent_tester.models import StepResult

FIXTURE = Path(__file__).resolve().parent / "fixtures/loop_replay/185929_tc3.json"

# Identity that must never appear in the checked-in fixture (hosts, emails, order ids, secrets).
_FORBIDDEN = (
    "rolustech.com",
    "savostore.com",
    "savo.store",
    "staging5",
    "westeros",
    "@",
    "A1174",
    "A1165",
    "A1142",
    "QA180966DEC1",
    "1d017373-bc06-d70d-3834-6acf2b8e0fc4",
    "Hammad",
    "hammad",
    "password",
    "api_key",
    "secret",
)


class FixtureScrub(unittest.TestCase):
    def test_fixture_has_no_environment_identity(self):
        raw = FIXTURE.read_text()
        for token in _FORBIDDEN:
            self.assertNotIn(token, raw, f"fixture still contains {token!r}")
        data = json.loads(raw)
        self.assertIn("ORDER_1", json.dumps(data["pages"]))
        self.assertIn("Edit Tracking Information", data["pages"]["edit"])
        self.assertNotIn("Remove", data["pages"]["edit"])  # the page had no remove control
        snaps = [c for c in data["calls"] if c["tool"] == "browser_snapshot"]
        # 1 home + 1 after opening the order + 1 after Edit + 8 idle + 8 after explore
        self.assertEqual(len(snaps), 19)


class ScriptedModelUnit(unittest.TestCase):
    def test_yields_calls_in_order_then_stops(self):
        m = ScriptedModel([{"tool": "a"}, {"tool": "b"}])
        self.assertEqual(m.next_call()["tool"], "a")
        self.assertEqual(m.next_call()["tool"], "b")
        self.assertIsNone(m.next_call())

    def test_final_status_maps_loop_stop_to_agent_incomplete(self):
        # Current coordinator behaviour; the done-gate PR will change this.
        sr = StepResult(case_id="TC3", app="portal", loop=True, limit_hit=True,
                        notes="You keep re-reading the page without doing anything.")
        r = final_status(sr, expected="x")
        self.assertEqual(r.verdict, "AGENT INCOMPLETE")
        self.assertIn("repeating the same action", r.note)


class Replay185929TC3(unittest.TestCase):
    """E2E stub: replay the scrubbed first TC3 attempt through a real TesterSession.

    Expected outcome today: the idle-read guard explores after 8 snapshots, then
    stops on the next 8 as AGENT INCOMPLETE. Later PRs will change that status
    (done-gate: BLOCKED / STUCK with a reason). This test pins the current behaviour.
    """

    def test_idle_read_loop_stops_as_agent_incomplete(self):
        self.assertEqual(FIXTURE.resolve(), FIXTURE_185929_TC3.resolve())
        with tempfile.TemporaryDirectory() as d:
            out = replay(load_fixture(FIXTURE), Path(d) / "run")
        sr, result = out.session.result, out.result
        self.assertTrue(sr.limit_hit, "loop guard should have set limit_hit")
        self.assertTrue(sr.loop, "idle-read stop should be marked as a loop")
        self.assertEqual(result.verdict, "AGENT INCOMPLETE")
        self.assertIn("repeating the same action without progress", result.note)
        tools = [a.get("tool") for a in out.session.state.data.get("action_log") or []]
        self.assertIn("explore", tools)
        self.assertIn("loop_detected", tools)
        # The 8th idle snapshot is held (explore); the 8th after that is held (loop stop).
        held = [x for x in out.tool_results if x.get("held")]
        self.assertGreaterEqual(len(held), 2)
        self.assertTrue(any("Explore" in str(x["result"]) or "explore" in str(x["result"]).lower()
                            or "STOP guessing" in str(x["result"]) for x in held))
        self.assertTrue(any("re-reading" in str(x["result"]) or "Stop now" in str(x["result"])
                            for x in held))


    def test_replay_fixture_helper_matches_direct_replay(self):
        with tempfile.TemporaryDirectory() as d:
            out = replay_fixture(FIXTURE, Path(d) / "run")
        self.assertEqual(out.result.verdict, "AGENT INCOMPLETE")
        self.assertTrue(out.session.result.loop)


if __name__ == "__main__":
    unittest.main()
