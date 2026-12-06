"""Guidance that names finished cases must re-queue them (and dependents)."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from agent_tester import guidance_redo as G
from agent_tester.coordinator import run_plan
from agent_tester.models import CaseResult, CaseType, PlannedCase, Step, StepResult, TestPlan
from agent_tester.agents.tester import TesterSession
from agent_tester.run_state import RunState


def _plan():
    return TestPlan(task_id=1, cases=[
        PlannedCase(id="E1", title="Earn", area="rewards", type=CaseType.UI,
                    steps=[Step(text="Pay the earn order", app="portal")], depends_on=[]),
        PlannedCase(id="E2", title="After earn", area="rewards", type=CaseType.UI,
                    steps=[Step(text="Check wallet", app="portal")], depends_on=["E1"]),
        PlannedCase(id="B9", title="Other", area="rewards", type=CaseType.UI,
                    steps=[Step(text="Open the multi order", app="portal")]),
    ])


def _tc_plan():
    return TestPlan(task_id=1, cases=[
        PlannedCase(id="TC1", title="First", area="shipping", type=CaseType.UI,
                    steps=[Step(text="Open the order", app="crm")]),
        PlannedCase(id="TC2", title="Second", area="shipping", type=CaseType.UI,
                    steps=[Step(text="Change a value", app="crm")]),
        PlannedCase(id="TC3", title="Third", area="shipping", type=CaseType.UI,
                    steps=[Step(text="Set a flag", app="crm")]),
    ])


def _write_notes(state, *texts, at=None):
    lines = []
    for text in texts:
        row = {"text": text}
        if at:
            row["at"] = at
        lines.append(json.dumps(row))
    (state.dir / "guidance.jsonl").write_text("\n".join(lines) + "\n")


class RedoDetect(unittest.TestCase):

    def test_redo_intent_phrases(self):
        for phrase in ("redo TC3", "so redo TC3", "rerun tc3", "retest TC 3", "re-run TC3",
                       "test tc3 again"):
            self.assertTrue(G.is_redo_intent(phrase), phrase)
        self.assertFalse(G.is_redo_intent("before E1 set the earn % to 80"))

    def test_guide_targets_accepts_spaced_id(self):
        plan = _tc_plan()
        self.assertEqual(G.guide_targets("retest TC 3", plan), {"TC3"})
        self.assertEqual(G.guide_targets("redo TC3", plan), {"TC3"})
        self.assertEqual(G.guide_targets("rerun tc3", plan), {"TC3"})

    def test_pending_redo_when_cases_finished(self):
        with tempfile.TemporaryDirectory() as d:
            st = RunState(Path(d) / "run")
            st.set_plan(_plan())
            st.set_result(CaseResult(case_id="E1", verdict="BLOCKED", note="no data"))
            st.set_result(CaseResult(case_id="E2", verdict="BLOCKED", note="depends"))
            _write_notes(st, "Re do E1, E2 from the portal side")
            hit = G.pending_redo(st, st.plan)
            self.assertIsNotNone(hit)
            self.assertEqual(set(hit["cases"]), {"E1", "E2"})

    def test_no_redo_when_there_is_no_note(self):
        with tempfile.TemporaryDirectory() as d:
            st = RunState(Path(d) / "run")
            st.set_plan(_plan())
            st.set_result(CaseResult(case_id="E1", verdict="PASS"))
            self.assertIsNone(G.pending_redo(st, st.plan))
            self.assertEqual(G.infer_redo(st, st.plan), 0)
            self.assertEqual(st.result("E1").verdict, "PASS")
            self.assertEqual(G.undelivered_guidance(st, st.plan), [])

    def test_infer_redo_queues_dependents_once_and_keeps_the_result(self):
        from agent_tester import case_queue as CQ
        with tempfile.TemporaryDirectory() as d:
            st = RunState(Path(d) / "run")
            plan = _plan()
            st.set_plan(plan)
            st.set_result(CaseResult(case_id="E1", verdict="BLOCKED"))
            st.set_result(CaseResult(case_id="E2", verdict="BLOCKED"))
            CQ.ensure(st, plan)
            _write_notes(st, "redo E1")
            self.assertEqual(G.infer_redo(st, plan), 1)             # one request; E2 depends on E1 and comes with it
            queued = [e for e in CQ.entries(st) if e["status"] == "queued"]
            self.assertEqual([e["case_id"] for e in queued], ["E1", "E2", "B9"])
            self.assertEqual(st.result("E1").verdict, "BLOCKED")        # the last verdict shows until the redo lands
            self.assertIn("redo E1", queued[0]["guidance"])
            self.assertEqual(G.infer_redo(st, plan), 0)                 # same note must not redo twice

    def test_a_note_without_a_redo_verb_queues_nothing(self):
        from agent_tester import case_queue as CQ
        with tempfile.TemporaryDirectory() as d:
            st = RunState(Path(d) / "run")
            plan = _plan()
            st.set_plan(plan)
            st.set_result(CaseResult(case_id="E1", verdict="PASS"))
            CQ.ensure(st, plan)
            _write_notes(st, "E1 was fine")
            self.assertIsNone(G.pending_redo(st, plan))
            self.assertEqual(G.infer_redo(st, plan), 0)

    def test_batch_notes_go_to_the_redone_case(self):
        from agent_tester import case_queue as CQ
        with tempfile.TemporaryDirectory() as d:
            st = RunState(Path(d) / "run")
            plan = _tc_plan()
            st.set_plan(plan)
            st.set_result(CaseResult(case_id="TC1", verdict="AGENT INCOMPLETE"))
            CQ.ensure(st, plan)
            _write_notes(st,
                         "use another order it doesn't have to be the one already used",
                         "for TC1 use another order than before",
                         "so redo TC1")
            self.assertEqual(G.infer_redo(st, plan), 1)
            texts = [e for e in CQ.entries(st) if e["status"] == "queued" and e["kind"] == "redo"][0]["guidance"]
            self.assertTrue(any("so redo TC1" in t for t in texts))
            self.assertTrue(any("for TC1 use another order" in t for t in texts))
            # an untargeted note is not swallowed by the redo batch: it stays for the case running now
            self.assertFalse(any(t.startswith("use another order it doesn") for t in texts))
            self.assertEqual(G.infer_redo(st, plan), 0)

    def test_undelivered_listed(self):
        with tempfile.TemporaryDirectory() as d:
            st = RunState(Path(d) / "run")
            st.set_plan(_plan())
            st.set_result(CaseResult(case_id="E1", verdict="PASS"))
            st.set_result(CaseResult(case_id="E2", verdict="PASS"))
            st.set_result(CaseResult(case_id="B9", verdict="PASS"))
            _write_notes(st, "E1 needs a different approach")
            left = G.undelivered_guidance(st, st.plan)
            self.assertEqual(len(left), 1)
            G.report_undelivered(st, st.plan)
            self.assertTrue(any("Undelivered" in n for n in st.data["notes"]))

    def test_unconsumed_redo_note_listed(self):
        with tempfile.TemporaryDirectory() as d:
            st = RunState(Path(d) / "run")
            st.set_plan(_tc_plan())
            st.set_result(CaseResult(case_id="TC1", verdict="FAIL", note="editable"))
            st.set_result(CaseResult(case_id="TC2", verdict="PASS"))
            _write_notes(st, "test tc1 again")
            left = G.undelivered_guidance(st, st.plan)
            self.assertEqual(len(left), 1)
            self.assertEqual(left[0]["targets"], ["TC1"])
            self.assertIn("never consumed", left[0]["why"])
            G.report_undelivered(st, st.plan)
            self.assertTrue(any("test tc1 again" in n for n in st.data["notes"]))


class RedoRunLoop(unittest.TestCase):
    """End-to-end: the real run_plan loop, stub testers, no network."""

    def test_finished_case_is_rerun_with_batch_guidance(self):
        """TC1 finishes, then during TC2 the user writes a batch including 'redo TC1'.
        TC1 runs again with both notes in its brief; TC2 never sees the accompanying note.
        """
        with tempfile.TemporaryDirectory() as d:
            st = RunState(Path(d) / "run")
            plan = _tc_plan()
            st.set_plan(plan)
            order, redo_briefs, leaked = [], [], []

            def tester(app, brief, state):
                if brief.get("discovery"):
                    return StepResult(case_id=brief["case_id"], app=app, notes="mapped")
                cid = brief["case_id"]
                if cid == "TC1" and not (state.data.get("previous_attempts") or {}).get("TC1"):
                    order.append("TC1-first")
                    return StepResult(case_id="TC1", app=app, notes="first")
                if cid == "TC2":
                    _write_notes(state,
                                 "use another order it doesn't have to be the one already used",
                                 "so redo TC1")
                    sess = TesterSession.__new__(TesterSession)
                    sess.state = state
                    sess.case_id = "TC2"
                    sess.app = app
                    sess.result = StepResult(case_id="TC2", app=app)
                    leaked.append(sess._new_guidance())
                    order.append("TC2")
                    return StepResult(case_id="TC2", app=app, notes="ok")
                if cid == "TC1":
                    order.append("TC1-redo")
                    redo_briefs.append(dict(brief))
                    return StepResult(case_id="TC1", app=app, notes="redo")
                order.append(cid)
                return StepResult(case_id=cid, app=app)

            def judge(brief, actions, results, state):
                cid = brief["case_id"]
                if cid == "TC1" and (state.data.get("previous_attempts") or {}).get("TC1"):
                    return CaseResult(case_id="TC1", verdict="PASS", note="redone")
                if cid == "TC1":
                    return CaseResult(case_id="TC1", verdict="AGENT INCOMPLETE", note="first")
                return CaseResult(case_id=cid, verdict="PASS")

            run_plan(plan, st, {"crm": tester}, judge)
            self.assertEqual(order, ["TC1-first", "TC2", "TC1-redo", "TC3"])
            self.assertTrue(redo_briefs)
            texts = " ".join(redo_briefs[0].get("redo_guidance") or [])
            self.assertIn("so redo TC1", texts)
            self.assertNotIn("another order", texts)
            # The untargeted note stays with the live TC2; only the redo request itself is kept from it.
            leaked_text = " ".join(x or "" for x in leaked)
            self.assertIn("another order", leaked_text)
            self.assertNotIn("so redo TC1", leaked_text)
            self.assertEqual(st.result("TC1").verdict, "PASS")
            self.assertEqual(st.result("TC1").note, "redone")
            self.assertEqual(st.data["previous_attempts"]["TC1"][0]["verdict"], "AGENT INCOMPLETE")
            labels = " ".join(c["label"] for c in st.data.get("checkpoints") or [])
            self.assertIn("queued: redo TC1", labels)
            log = (st.dir / "progress.log").read_text() if (st.dir / "progress.log").exists() else ""
            notes = " ".join(st.data.get("notes") or [])
            self.assertTrue(
                "Redo of TC1 requested by guidance; it runs next" in log
                or "Redo of TC1 requested by guidance; it runs next" in notes)
            saved = json.loads((st.dir / "state.json").read_text())
            self.assertEqual(saved["results"]["TC1"]["verdict"], "PASS")
            self.assertEqual(saved["previous_attempts"]["TC1"][0]["verdict"], "AGENT INCOMPLETE")
            self.assertTrue(any("redo TC1" in (c.get("label") or "") for c in saved["checkpoints"]))

    def test_a_redo_note_while_a_case_waits_never_ends_that_case(self):
        """'redo TC1' typed while TC2 waits for an answer: TC2 finishes with its own verdict (it is not turned into
        PARTIAL or skipped), then TC1 runs again, then TC3."""
        with tempfile.TemporaryDirectory() as d:
            st = RunState(Path(d) / "run")
            plan = _tc_plan()
            st.set_plan(plan)
            order = []

            def tester(app, brief, state):
                cid = brief["case_id"]
                if cid == "TC1" and not (state.data.get("previous_attempts") or {}).get("TC1"):
                    order.append("TC1-first")
                    return StepResult(case_id="TC1", app=app, notes="first")
                if cid == "TC2":
                    _write_notes(state, "redo TC1")
                    sess = TesterSession.__new__(TesterSession)
                    sess.state, sess.case_id, sess.app = state, "TC2", app
                    sess.result = StepResult(case_id="TC2", app=app)
                    sess.finished, sess.brief = False, {"case_id": "TC2"}
                    self.assertIsNone(sess._new_guidance())          # applied to the queue, not delivered to TC2
                    self.assertFalse(sess._pause_poll(wake=True))    # after_current: nothing to pause for
                    order.append("TC2")
                    return StepResult(case_id="TC2", app=app, steps_done=[1])
                if cid == "TC1":
                    order.append("TC1-redo")
                    return StepResult(case_id="TC1", app=app, notes="redo")
                order.append(cid)
                return StepResult(case_id=cid, app=app)

            def judge(brief, actions, results, state):
                return CaseResult(case_id=brief["case_id"], verdict="PASS")

            results = run_plan(plan, st, {"crm": tester}, judge)
            self.assertEqual(order, ["TC1-first", "TC2", "TC1-redo", "TC3"])
            self.assertEqual(results["TC2"].verdict, "PASS")
            self.assertEqual(st.result("TC1").verdict, "PASS")
            self.assertTrue(st.data["previous_attempts"]["TC1"])
            labels = " ".join(c["label"] for c in st.data.get("checkpoints") or [])
            self.assertIn("queued: redo TC1", labels)

    def test_no_redo_note_keeps_plan_order(self):
        with tempfile.TemporaryDirectory() as d:
            st = RunState(Path(d) / "run")
            plan = _tc_plan()
            st.set_plan(plan)
            order = []

            def tester(app, brief, state):
                order.append(brief["case_id"])
                return StepResult(case_id=brief["case_id"], app=app)

            def judge(brief, actions, results, state):
                return CaseResult(case_id=brief["case_id"], verdict="PASS")

            run_plan(plan, st, {"crm": tester}, judge)
            self.assertEqual(order, ["TC1", "TC2", "TC3"])
            self.assertIsNone(st.data.get("redos"))
            self.assertFalse(st.data.get("previous_attempts"))


if __name__ == "__main__":
    unittest.main()
