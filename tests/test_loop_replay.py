"""Loop-replay harness: scripted model + recorded snapshots through TesterSession (no LLM)."""
from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_tester.evals.loop_replay import (
    FIXTURE_185929_TC3,
    ScriptedModel,
    check_expectations,
    final_status,
    fixture_paths,
    load_fixture,
    replay,
    replay_fixture,
)
from agent_tester.models import StepResult

FIXTURE = Path(__file__).resolve().parent / "fixtures/loop_replay/185929_tc3.json"

# Shapes of environment identity that must never appear in a checked-in fixture. Patterns only:
# the real hosts, ids and names are never written into the repo, not even as a deny-list.
_ALLOWED_HOSTS = {"portal.example.test", "crm.example.test", "example.test"}
_URL_HOST = re.compile(r"https?://([^/\s\"'?#:]+)", re.I)
_SCRUB_PATTERNS = {
    "email": re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    "uuid / record id": re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I),
    "order number": re.compile(r"\b[A-Z]{1,3}\d{3,}\b"),
    "tracking number": re.compile(r"\b(?=[A-Z0-9]*\d)(?=[A-Z0-9]*[A-Z])[A-Z0-9]{10,}\b"),
    "bare domain": re.compile(r"\b[a-z0-9-]+\.(?:com|net|org|io|store|co|ke|pk)\b", re.I),
    "secret-ish key": re.compile(r"\"(?:password|passwd|api[_-]?key|token|secret)\"\s*:", re.I),
}


def scrub_problems(raw: str) -> list[str]:
    bad = [f"host {h}" for h in _URL_HOST.findall(raw) if h.lower() not in _ALLOWED_HOSTS]
    for what, rx in _SCRUB_PATTERNS.items():
        bad += [f"{what}: {m.group(0)[:3]}..." for m in rx.finditer(raw)]
    return bad


class FixtureScrub(unittest.TestCase):
    def test_every_fixture_has_no_environment_identity(self):
        paths = fixture_paths()
        self.assertIn(FIXTURE_185929_TC3, paths)
        for path in paths:
            with self.subTest(fixture=path.name):
                self.assertEqual(scrub_problems(path.read_text()), [])

    def test_scrub_catches_identity_shapes(self):
        for leak in ("https://shop.real-host.net/x", "a.b@c.org", "A1234",
                     "1d017373-aaaa-bbbb-cccc-0123456789ab", '"password": "x"', "QA12345678XY"):
            with self.subTest(leak=leak[:3]):
                self.assertTrue(scrub_problems(leak))
        self.assertEqual(scrub_problems("https://portal.example.test/home ORDER_1 TRACKING_1 RECORD_ID"), [])

    def test_tc3_fixture_shape(self):
        data = json.loads(FIXTURE.read_text())
        self.assertIn("ORDER_1", json.dumps(data["pages"]))
        self.assertIn("Edit Tracking Information", data["pages"]["edit"])
        self.assertNotIn("Remove", data["pages"]["edit"])  # the page had no remove control
        snaps = [c for c in data["calls"] if c["tool"] == "browser_snapshot"]
        # 1 home + 1 after opening the order + 1 after Edit + 8 idle + 8 after explore
        self.assertEqual(len(snaps), 19)


class EveryFixture(unittest.TestCase):
    """Generic: each fixture with an "expect" block replays to that outcome. New fixtures need no code."""

    def test_fixtures_meet_their_expectations(self):
        for path in fixture_paths():
            fix = load_fixture(path)
            if "expect" not in fix:
                continue
            with self.subTest(fixture=path.name), tempfile.TemporaryDirectory() as d:
                out = replay(fix, Path(d) / "run")
                self.assertEqual(check_expectations(out, fix["expect"]), [])

    def test_replay_is_deterministic(self):
        a, b = replay_fixture(FIXTURE), replay_fixture(FIXTURE)
        self.assertEqual([(x["tool"], x["held"]) for x in a.tool_results],
                         [(x["tool"], x["held"]) for x in b.tool_results])
        self.assertEqual(a.result.model_dump(), b.result.model_dump())


class ScriptedModelUnit(unittest.TestCase):
    def test_yields_calls_in_order_then_stops(self):
        m = ScriptedModel([{"tool": "a"}, {"tool": "b"}])
        self.assertEqual(m.next_call()["tool"], "a")
        self.assertEqual(m.next_call()["tool"], "b")
        self.assertIsNone(m.next_call())

    def test_final_status_maps_loop_stop_to_stuck_with_last_step(self):
        # Code writes the status from state: a loop stop is STUCK at the last step reached, not AGENT INCOMPLETE.
        sr = StepResult(case_id="TC3", app="portal", loop=True, limit_hit=True, steps_done=[1, 2],
                        notes="You keep re-reading the page without doing anything.")
        r = final_status(sr, expected="x")
        self.assertEqual(r.verdict, "NOT VERIFIED")
        self.assertTrue(r.note.startswith("STUCK at step 2"), r.note)
        self.assertIn("repeating the same action", r.note)
        self.assertEqual(final_status(StepResult(case_id="TC3", app="portal", limit_hit=True)).note[:20],
                         "STUCK before step 1:")

    def test_missing_control_is_blocked_with_the_reason(self):
        sr = StepResult(case_id="TC3", app="portal", stuck=True, notes="no way on", missing_control="Remove button")
        r = final_status(sr)
        self.assertEqual(r.verdict, "BLOCKED")
        self.assertIn("missing: Remove button", r.note)

    def test_final_status_uses_the_coordinator_mapping(self):
        # BLOCKED and stuck turns come from the coordinator helpers; a finished turn goes to the judge. A turn paused
        # for a requested redo is no verdict at all: the case queue parks it and continues it later.
        paused = StepResult(case_id="TC3", app="portal", paused=True, notes="paused for a requested redo")
        self.assertIsNone(final_status(paused))
        blocked = StepResult(case_id="TC3", app="portal", notes="BLOCKED: no remove control")
        r = final_status(blocked)
        self.assertEqual((r.verdict, r.note), ("BLOCKED", "portal: no remove control"))
        self.assertIsNone(final_status(StepResult(case_id="TC3", app="portal", steps_done=[1])))

    def test_final_status_matches_run_case(self):
        # Run the real coordinator._run_case with a tester that returns the replayed StepResult.
        from agent_tester import coordinator
        from agent_tester.models import PlannedCase, Step, TestPlan
        from agent_tester.run_state import RunState
        out = replay_fixture(FIXTURE)
        sr = out.session.result
        fix = load_fixture(FIXTURE)
        case = PlannedCase(id="TC3", title=fix["title"], expected=fix["expected"], area=fix["area"],
                           steps=[Step(text=s["text"], app=s["app"]) for s in fix["steps"]])
        plan = TestPlan(task_id=1, env="staging", cases=[case])
        with tempfile.TemporaryDirectory() as d, mock.patch.object(coordinator, "_learn_failure"):
            state = RunState(Path(d) / "run")
            got = coordinator._run_case(plan, case, state, {"portal": lambda app, brief, st: sr},
                                        judge=None, max_retries=0)
        want = final_status(sr, expected=fix["expected"], case=case)
        self.assertEqual((got.verdict, got.note), (want.verdict, want.note))


class Replay185929TC3(unittest.TestCase):
    """E2E stub: replay the scrubbed first TC3 attempt through a real TesterSession.

    Expected outcome: the idle-read guard explores after 8 snapshots, then stops on
    the next 8. Code writes the status from state: STUCK at the last step reached
    (NOT VERIFIED with a "STUCK at step N" note), never AGENT INCOMPLETE.
    """

    def test_idle_read_loop_stops_as_stuck(self):
        with tempfile.TemporaryDirectory() as d:
            out = replay(load_fixture(FIXTURE), Path(d) / "run")
        sr, result = out.session.result, out.result
        self.assertTrue(sr.limit_hit, "loop guard should have set limit_hit")
        self.assertTrue(sr.loop, "idle-read stop should be marked as a loop")
        self.assertEqual(result.verdict, "NOT VERIFIED")
        self.assertTrue(result.note.startswith("STUCK at step"), result.note)
        self.assertIn("repeating the same action without progress", result.note)
        self.assertTrue(sr.snapshots and any("stopped" in n for n in sr.snapshots), "stop evidence kept")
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
        self.assertEqual(out.result.verdict, "NOT VERIFIED")
        self.assertTrue(out.session.result.loop)


if __name__ == "__main__":
    unittest.main()
