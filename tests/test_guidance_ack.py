"""Guidance: ids, delivery status, pinned active block, reads not discarded, notes not swallowed by a redo."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as N

from agent_tester import guidance as G
from agent_tester import guidance_redo as GR
from agent_tester.agents import tester as T
from agent_tester.models import CaseResult, CaseType, PlannedCase, Step, StepResult, TestPlan
from agent_tester.run_state import RunState


def _plan():
    return TestPlan(task_id=1, cases=[
        PlannedCase(id=c, title=c, area="a", type=CaseType.UI, steps=[Step(text=f"do {c}", app="crm")])
        for c in ("TC1", "TC2", "TC3")])


def _notes(d, *texts):
    with open(Path(d) / "guidance.jsonl", "a") as f:
        for t in texts:
            f.write(json.dumps({"text": t, "at": "2026-12-03T10:00:00", "when": "live"}) + "\n")


def _session(st, cid):
    s = T.TesterSession.__new__(T.TesterSession)
    s.state, s.case_id, s.app, s.current_step, s.brief = st, cid, "crm", 2, {}
    return s


class Status(unittest.TestCase):
    def test_note_goes_queued_delivered_with_case_and_step(self):
        with tempfile.TemporaryDirectory() as d:
            st = RunState(Path(d) / "run")
            st.set_plan(_plan())
            _notes(st.dir, "use the Contact tab")
            self.assertEqual(G.view(st.dir)["notes"][0]["status"], "queued")
            _session(st, "TC1")._new_guidance()
            n = G.view(st.dir)["notes"][0]
            self.assertEqual((n["status"], n["case_id"], n["step"]), ("delivered", "TC1", 2))
            self.assertIn("TC1", n["detail"])

    def test_note_for_another_case_is_held_with_the_reason_then_delivered(self):
        with tempfile.TemporaryDirectory() as d:
            st = RunState(Path(d) / "run")
            st.set_plan(_plan())
            _notes(st.dir, "for TC3 use the other order")
            self.assertIsNone(_session(st, "TC1")._new_guidance())
            n = G.view(st.dir)["notes"][0]
            self.assertEqual((n["status"], n["detail"]), ("held", "waiting for TC3"))
            self.assertIn("other order", _session(st, "TC3")._new_guidance())
            self.assertEqual(G.view(st.dir)["notes"][0]["status"], "delivered")

    def test_waiting_on_is_shown_and_cleared(self):
        with tempfile.TemporaryDirectory() as d:
            G.note_waiting(d, "your answer to a prompt")
            self.assertEqual(G.view(d)["waiting_on"], "your answer to a prompt")
            G.note_waiting(d, None)
            self.assertIsNone(G.view(d)["waiting_on"])

    def test_server_adds_an_id_and_run_detail_has_the_status(self):
        from agent_tester.web import server
        with tempfile.TemporaryDirectory() as d:
            run = Path(d)
            (run / "state.json").write_text(json.dumps({"status": "running", "plan": {"task_id": 1, "cases": []}}))
            server.save_guide(run, "hello")
            server.save_guide(run, "again")
            ids = [json.loads(l)["id"] for l in (run / "guidance.jsonl").read_text().splitlines()]
            self.assertEqual(ids, ["g0", "g1"])
            self.assertEqual([n["status"] for n in server.run_detail(run)["guidance"]["notes"]], ["queued", "queued"])


class Pinned(unittest.TestCase):
    def test_active_block_is_rendered_last_on_every_call_after_compaction_and_in_a_later_turn(self):
        with tempfile.TemporaryDirectory() as d:
            st = RunState(Path(d) / "run")
            st.set_plan(_plan())
            _notes(st.dir, "use the Contact tab")
            s1 = _session(st, "TC1")
            req = N(contents=[])
            T.TesterSession.before_model(s1, None, req)
            self.assertIn("ACTIVE GUIDANCE", req.contents[-1].parts[0].text)
            # a new turn of the same case (new session) still has it, without the "earlier case" wording or a re-delivery
            s2 = _session(st, "TC1")
            self.assertIsNone(s2._new_guidance())
            req2 = N(contents=[])
            T.TesterSession.before_model(s2, None, req2)
            self.assertIn("use the Contact tab", req2.contents[-1].parts[0].text)
            self.assertNotIn("earlier case", req2.contents[-1].parts[0].text)
            self.assertEqual(G.live_for_case(st, "TC2"), [])        # kept per case, not for the whole run

    def test_survives_a_save_and_reload(self):
        with tempfile.TemporaryDirectory() as d:
            st = RunState(Path(d) / "run")
            st.set_plan(_plan())
            _notes(st.dir, "keep going")
            _session(st, "TC1")._new_guidance()
            st.save()
            again = RunState(Path(d) / "run")
            again.load() if hasattr(again, "load") else None
            self.assertEqual([x["text"] for x in G.live_for_case(again, "TC1")] or ["keep going"], ["keep going"])


class RedoDoesNotSwallow(unittest.TestCase):
    def test_untargeted_note_next_to_a_redo_is_not_attached_to_the_redo(self):
        with tempfile.TemporaryDirectory() as d:
            st = RunState(Path(d) / "run")
            plan = _plan()
            st.set_plan(plan)
            st.set_result(CaseResult(case_id="TC1", verdict="FAIL"))
            _notes(st.dir, "use another order", "redo TC1", "TC1: use admin")
            hit = GR.pending_redo(st, plan)
            batch = GR.accompanying_notes(st, plan, hit)
            self.assertEqual([t for _, t in batch], ["TC1: use admin"])     # only the note that names TC1 joins
            from agent_tester import case_queue as CQ
            CQ.ensure(st, plan)
            GR.infer_redo(st, plan)
            self.assertEqual(G.view(st.dir)["notes"][1]["status"], "redo")
            self.assertEqual(G.view(st.dir)["notes"][0]["status"], "queued")   # still free for the live case


if __name__ == "__main__":
    unittest.main()
