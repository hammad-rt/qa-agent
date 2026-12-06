"""The code-owned case queue: attempts, FLAKY, redo (after the case / now), undo, account switch for one attempt."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agent_tester import case_queue as CQ
from agent_tester.agents.tester import TesterSession
from agent_tester.coordinator import run_plan
from agent_tester.models import CaseResult, CaseType, PlannedCase, Step, StepResult, TestPlan
from agent_tester.run_state import RunState


def _plan(n=3, app="crm"):
    return TestPlan(task_id=1, cases=[
        PlannedCase(id=f"TC{i}", title=f"Case {i}", area="shipping", type=CaseType.UI,
                    steps=[Step(text=f"step a{i}", app=app), Step(text=f"step b{i}", app=app)])
        for i in range(1, n + 1)])


def _dep_plan():
    p = _plan()
    p.cases[1].depends_on = ["TC1"]
    return p


def _judge(verdicts=None):
    seen = {}

    def judge(brief, actions, results, state):
        cid = brief["case_id"]
        seen[cid] = seen.get(cid, 0) + 1
        v = (verdicts or {}).get((cid, seen[cid]), "PASS")
        return CaseResult(case_id=cid, verdict=v, actual=f"{cid} attempt {seen[cid]}",
                          evidence=[x for r in results for x in r.screenshots])
    return judge


def _session(state, case_id, last_tool="mark_step", steps_done=(1,)):
    sess = TesterSession.__new__(TesterSession)
    sess.state, sess.case_id, sess.app = state, case_id, "crm"
    sess.brief = {"case_id": case_id}
    sess.result = StepResult(case_id=case_id, app="crm", steps_done=list(steps_done))
    sess.finished, sess._last_tool, sess.current_step, sess._log_mark = False, last_tool, 1, 0
    return sess


class Queue(unittest.TestCase):
    def setUp(self):
        self._d = tempfile.TemporaryDirectory()
        self.addCleanup(self._d.cleanup)
        self.state = RunState(Path(self._d.name) / "run")
        self.plan = _plan()
        self.state.set_plan(self.plan)

    def test_built_from_plan_and_rebuilt_on_resume(self):
        q = CQ.ensure(self.state, self.plan)
        self.assertEqual([(e["case_id"], e["attempt"], e["status"]) for e in q],
                         [("TC1", 1, "queued"), ("TC2", 1, "queued"), ("TC3", 1, "queued")])
        CQ.start(self.state, q[0])                      # a crash leaves it running: it is queued again on resume
        again = CQ.ensure(self.state, self.plan)
        self.assertEqual(again[0]["status"], "queued")
        self.assertTrue(again[0].get("interrupted"))
        self.assertEqual(len(again), 3)

    def test_old_run_without_queue_is_derived_from_results_and_previous_attempts(self):
        self.state.data["previous_attempts"] = {"TC1": [{"verdict": "FAIL", "note": "x"}]}
        self.state.set_result(CaseResult(case_id="TC1", verdict="PASS"))
        q = CQ.ensure(self.state, self.plan)
        self.assertEqual([(e["case_id"], e["attempt"], e["status"]) for e in q if e["case_id"] == "TC1"],
                         [("TC1", 1, "done"), ("TC1", 2, "done")])
        self.assertEqual([a["verdict"] for a in CQ.attempts_for(self.state, "TC1")], ["FAIL", "PASS"])
        self.assertTrue(CQ.flaky(self.state, "TC1"))

    def test_redo_is_idempotent_and_dependents_follow(self):
        plan = _dep_plan()
        self.state.set_plan(plan)
        for c in ("TC1", "TC2", "TC3"):
            self.state.set_result(CaseResult(case_id=c, verdict="PASS"))
        CQ.ensure(self.state, plan)
        one = CQ.request_redo(self.state, plan, "TC1", "after_current", requested_by="ui", request_id="r1")
        self.assertEqual([e["case_id"] for e in one], ["TC1", "TC2"])         # TC2 depends on TC1, TC3 does not
        again = CQ.request_redo(self.state, plan, "TC1", "after_current", requested_by="ui", request_id="r2")
        self.assertEqual(again, [])
        self.assertEqual(len([e for e in CQ.entries(self.state) if e["status"] == "queued"]), 2)
        self.assertFalse(self.state.data["queue_log"][-1]["ok"])

    def test_redo_of_a_case_that_has_not_run_or_is_running_is_refused(self):
        CQ.ensure(self.state, self.plan)
        self.assertEqual(CQ.request_redo(self.state, self.plan, "TC2", "now", row={"rid": "x", "op": "redo"}), [])
        self.assertIn("not run yet", self.state.data["queue_log"][-1]["why"])
        CQ.start(self.state, CQ.entries(self.state)[0])
        self.assertEqual(CQ.request_redo(self.state, self.plan, "TC1", "now", row={"rid": "y", "op": "redo"}), [])
        self.assertIn("running now", self.state.data["queue_log"][-1]["why"])
        self.assertEqual(CQ.request_redo(self.state, self.plan, "NOPE", "now", row={"rid": "z", "op": "redo"}), [])

    def test_undo_drops_a_queued_redo_and_its_guidance_and_its_pause(self):
        for c in ("TC1", "TC2"):
            self.state.set_result(CaseResult(case_id=c, verdict="PASS"))
        CQ.ensure(self.state, self.plan)
        CQ.start(self.state, CQ.next_entry(self.state))                      # TC3 runs
        new = CQ.request_redo(self.state, self.plan, "TC1", "now", request_id="r9", guidance=["use the other order"])
        self.assertTrue(CQ.running_entry(self.state)["pause_requested"])
        CQ.undo(self.state, {"rid": "u1", "op": "undo", "target": "r9"})
        self.assertEqual(new[0]["status"], "skipped")
        self.assertEqual(new[0]["reason"], "undone by the user")
        self.assertEqual(new[0]["guidance"], [])
        self.assertIsNone(CQ.running_entry(self.state)["pause_requested"])

    def test_account_switch_is_for_one_queued_attempt(self):
        self.state.set_result(CaseResult(case_id="TC1", verdict="PASS"))
        CQ.ensure(self.state, self.plan)
        new = CQ.request_redo(self.state, self.plan, "TC1", "after_current", request_id="r1")
        CQ.set_account(self.state, {"rid": "a", "op": "account", "target": new[0]["id"], "app": "crm", "account": "admin"})
        self.assertEqual(new[0]["account"], {"app": "crm", "account": "admin"})
        CQ.set_account(self.state, {"rid": "b", "op": "account", "target": new[0]["id"], "app": "crm", "account": "a b;"})
        self.assertEqual(new[0]["account"]["account"], "admin")                 # invalid name refused
        CQ.start(self.state, new[0])
        CQ.set_account(self.state, {"rid": "c", "op": "account", "target": new[0]["id"], "app": "crm", "account": "x"})
        self.assertEqual(new[0]["account"]["account"], "admin")                 # not after it started

    def test_now_falls_back_when_the_running_case_depends_on_the_redo(self):
        plan = _dep_plan()
        self.state.set_plan(plan)
        self.state.set_result(CaseResult(case_id="TC1", verdict="PASS"))
        CQ.ensure(self.state, plan)
        CQ.start(self.state, CQ.next_entry(self.state))                      # TC2 (depends on TC1) is running
        new = CQ.request_redo(self.state, plan, "TC1", "now", request_id="r1")
        self.assertEqual(new[0]["mode"], "after_current")
        self.assertIsNone(CQ.running_entry(self.state).get("pause_requested"))

    def test_a_half_written_request_line_is_read_next_time(self):
        self.state.set_result(CaseResult(case_id="TC1", verdict="PASS"))
        CQ.ensure(self.state, self.plan)
        f = self.state.dir / CQ.REQUESTS_FILE
        f.write_text('{"rid": "a1", "op": "redo", "case": "TC1", "mo')
        CQ.absorb(self.state, self.plan)
        self.assertFalse([e for e in CQ.entries(self.state) if e["kind"] == "redo"])
        f.write_text('{"rid": "a1", "op": "redo", "case": "TC1", "mode": "after_current"}\n')
        CQ.absorb(self.state, self.plan)
        self.assertEqual(len([e for e in CQ.entries(self.state) if e["kind"] == "redo"]), 1)

    def test_flaky_and_attempt_lines(self):
        for v in ("FAIL", "PASS"):
            self.state.data.setdefault("attempts", {}).setdefault("TC3", []).append(
                {"n": len(self.state.data.get("attempts", {}).get("TC3", [])) + 1, "verdict": v, "status": "done"})
        self.assertTrue(CQ.flaky(self.state, "TC3"))
        self.assertEqual(CQ.flaky_note(self.state, "TC3"), "FLAKY: failed on attempt 1, passed on attempt 2")
        self.assertEqual(CQ.attempts_line(self.state, "TC3"), "#1 FAIL, #2 PASS")
        # an incomplete first try is not flaky, and neither is a lone pass
        self.state.data["attempts"]["TC4"] = [{"n": 1, "verdict": "AGENT INCOMPLETE"}, {"n": 2, "verdict": "PASS"}]
        self.assertFalse(CQ.flaky(self.state, "TC4"))
        self.assertFalse(CQ.flaky(self.state, "TC1"))

    def test_text_note_becomes_a_queued_redo_not_a_silent_reorder(self):
        for c in ("TC1", "TC2"):
            self.state.set_result(CaseResult(case_id=c, verdict="PASS"))
        CQ.ensure(self.state, self.plan)
        (self.state.dir / "guidance.jsonl").write_text(json.dumps({"text": "TC1 was fine, thanks"}) + "\n")
        CQ.absorb(self.state, self.plan)
        self.assertFalse([e for e in CQ.entries(self.state) if e["status"] == "queued" and e["kind"] == "redo"])
        (self.state.dir / "guidance.jsonl").write_text(
            json.dumps({"text": "TC1 was fine, thanks"}) + "\n" + json.dumps({"text": "please redo TC1"}) + "\n")
        CQ.absorb(self.state, self.plan)
        redo = [e for e in CQ.entries(self.state) if e["status"] == "queued" and e["kind"] == "redo"]
        self.assertEqual([e["case_id"] for e in redo], ["TC1"])
        self.assertEqual(redo[0]["requested_by"], "text")
        self.assertTrue([e for e in CQ.view(self.state)["entries"] if e["inferred"]])
        self.assertIn("please redo TC1", redo[0]["guidance"])
        CQ.undo(self.state, {"rid": "u", "op": "undo", "target": redo[0]["id"]})
        self.assertEqual(redo[0]["status"], "skipped")

    def test_requests_file_is_applied_once(self):
        self.state.set_result(CaseResult(case_id="TC1", verdict="PASS"))
        CQ.ensure(self.state, self.plan)
        CQ.add_request(self.state.dir, "redo", case="TC1", mode="after_current")
        CQ.absorb(self.state, self.plan)
        CQ.absorb(self.state, self.plan)
        self.assertEqual(len([e for e in CQ.entries(self.state) if e["kind"] == "redo"]), 1)
        self.assertEqual(CQ.view(self.state)["pending"], [])


class RunLoop(unittest.TestCase):
    """End to end through the real run_plan with stub testers (no LLM, no browser)."""

    def setUp(self):
        self._d = tempfile.TemporaryDirectory()
        self.addCleanup(self._d.cleanup)
        self.state = RunState(Path(self._d.name) / "run")

    def run_it(self, plan, tester, judge):
        self.state.set_plan(plan)
        return run_plan(plan, self.state, {"crm": tester}, judge)

    def test_after_current_redo_runs_next_keeps_both_attempts_and_flags_flaky(self):
        order = []

        def tester(app, brief, state):
            cid = brief["case_id"]
            order.append((cid, state.data["case_attempts"].get(cid)))
            if cid == "TC2" and not state.data.get("asked"):
                state.data["asked"] = True
                CQ.add_request(state.dir, "redo", case="TC1", mode="after_current")
            return StepResult(case_id=cid, app=app, steps_done=[1, 2])
        plan = _plan()
        res = self.run_it(plan, tester, _judge({("TC1", 1): "FAIL"}))
        self.assertEqual(order[:1], [("TC1", 1)])
        # TC2 finishes (never skipped), then the redo of TC1 (attempt 2), then TC3.
        self.assertEqual([c for c, _ in order], ["TC1", "TC2", "TC1", "TC3"])
        self.assertEqual(order[2], ("TC1", 2))
        self.assertEqual(res["TC1"].verdict, "PASS")
        self.assertEqual(res["TC2"].verdict, "PASS")
        self.assertEqual([a["verdict"] for a in self.state.data["attempts"]["TC1"]], ["FAIL", "PASS"])
        self.assertTrue(CQ.flaky(self.state, "TC1"))
        self.assertEqual(self.state.data["status"], "finished")
        self.assertTrue(CQ.all_ended(self.state))
        self.assertEqual(self.state.data["previous_attempts"]["TC1"][0]["verdict"], "FAIL")

    def test_now_redo_pauses_the_running_case_at_a_boundary_then_it_continues(self):
        """The bug Sidney hit: a redo during a case must never end it as a verdict or skip it."""
        calls = []

        def tester(app, brief, state):
            cid = brief["case_id"]
            cont = brief.get("continue_from")
            calls.append((cid, state.data["case_attempts"].get(cid), bool(cont)))
            if cid == "TC2" and not cont:
                CQ.add_request(state.dir, "redo", case="TC1", mode="now")
                sess = _session(state, "TC2")
                self.assertTrue(sess._pause_poll())                      # applies the request, then pauses at the boundary
                self.assertTrue(sess.result.paused)
                return sess.result
            if cid == "TC2":
                self.assertEqual(cont["steps_done"], [1])
                return StepResult(case_id=cid, app=app, steps_done=[2], values={"b": 2})
            return StepResult(case_id=cid, app=app, steps_done=[1, 2])
        plan = _plan()
        res = self.run_it(plan, tester, _judge())
        self.assertEqual([c for c in calls], [("TC1", 1, False), ("TC2", 1, False), ("TC1", 2, False),
                                              ("TC2", 1, True), ("TC3", 1, False)])
        self.assertEqual(res["TC2"].verdict, "PASS")
        self.assertEqual(len(self.state.data["attempts"]["TC2"]), 1)            # one attempt, paused then resumed
        self.assertEqual(self.state.data["attempts"]["TC2"][0]["verdict"], "PASS")
        self.assertEqual(self.state.data["status"], "finished")
        self.assertEqual([(e["case_id"], e["attempt"], e["status"]) for e in CQ.entries(self.state)],
                         [("TC1", 1, "done"), ("TC1", 2, "done"), ("TC2", 1, "done"), ("TC3", 1, "done")])
        labels = " ".join(c["label"] for c in self.state.data["checkpoints"])
        self.assertIn("TC2 paused after step(s) [1]", labels)

    def test_now_redo_after_a_data_change_waits_for_the_case_to_finish(self):
        order = []

        def tester(app, brief, state):
            cid = brief["case_id"]
            order.append(cid)
            if cid == "TC2":
                state.log_action(case_id="TC2", app=app, tool="browser_click", args={}, approval="approved")
                CQ.add_request(state.dir, "redo", case="TC1", mode="now")
                sess = _session(state, "TC2")
                sess._absorb_queue()
                self.assertFalse(sess._pause_poll())                     # an approved change ran: no pause
                self.assertFalse(sess.result.paused)
            return StepResult(case_id=cid, app=app, steps_done=[1, 2])
        res = self.run_it(_plan(), tester, _judge())
        self.assertEqual(order, ["TC1", "TC2", "TC1", "TC3"])
        self.assertEqual(res["TC2"].verdict, "PASS")
        redo = [e for e in CQ.entries(self.state) if e["kind"] == "redo"][0]
        self.assertEqual(redo["status"], "done")
        self.assertTrue([e for e in CQ.entries(self.state) if e.get("pause_denied")])

    def test_account_switch_reaches_only_that_attempt_and_nothing_is_learned_from_it(self):
        seen = []

        def tester(app, brief, state):
            cid = brief["case_id"]
            seen.append((cid, brief.get("account_override")))
            if cid == "TC2" and not state.data.get("asked"):
                state.data["asked"] = True
                CQ.add_request(state.dir, "redo", case="TC1", mode="after_current", app="crm", account="admin")
            return StepResult(case_id=cid, app=app, steps_done=[1, 2])
        with mock.patch("agent_tester.coordinator._learn_route") as route, \
                mock.patch("agent_tester.coordinator._learn_outcome") as outcome:
            res = self.run_it(_plan(), tester, _judge())
        self.assertEqual(seen, [("TC1", None), ("TC2", None), ("TC1", "admin"), ("TC3", None)])
        self.assertEqual(route.call_count, 3)                                  # the switched attempt wrote no route
        self.assertEqual(outcome.call_count, 3)
        self.assertIn("ran as admin on crm", res["TC1"].note)
        self.assertNotIn("admin", json.dumps([e for e in self.state.data["queue"] if e["case_id"] == "TC3"]))

    def test_undone_redo_never_runs(self):
        order = []

        def tester(app, brief, state):
            order.append(brief["case_id"])
            if brief["case_id"] == "TC2" and not state.data.get("asked"):
                state.data["asked"] = True
                row = CQ.add_request(state.dir, "redo", case="TC1", mode="after_current")
                CQ.add_request(state.dir, "undo", target=row["rid"])
            return StepResult(case_id=brief["case_id"], app=app, steps_done=[1, 2])
        self.run_it(_plan(), tester, _judge())
        self.assertEqual(order, ["TC1", "TC2", "TC3"])

    def test_resume_continues_a_paused_case_without_a_new_attempt(self):
        plan = _plan(2)
        self.state.set_plan(plan)
        n = {"TC2": 0}

        def tester(app, brief, state):
            cid = brief["case_id"]
            if cid == "TC2":
                n["TC2"] += 1
                if n["TC2"] == 1:
                    raise KeyboardInterrupt        # the process dies while TC2 runs
            return StepResult(case_id=cid, app=app, steps_done=[1, 2])
        with self.assertRaises(KeyboardInterrupt):
            run_plan(plan, self.state, {"crm": tester}, _judge())
        state2 = RunState(self.state.dir)
        self.assertEqual([e["status"] for e in state2.data["queue"]], ["done", "queued"])   # put back at once
        self.assertTrue(state2.data["queue"][1].get("interrupted"))
        res = run_plan(plan, state2, {"crm": tester}, _judge())
        self.assertEqual(res["TC2"].verdict, "PASS")
        self.assertEqual([e["attempt"] for e in state2.data["queue"]], [1, 1])
        self.assertEqual(len(state2.data["attempts"]["TC2"]), 1)

    def test_switched_account_attempt_saves_no_failure_lesson_and_no_recipe(self):
        def tester(app, brief, state):
            cid = brief["case_id"]
            if cid == "TC2" and not state.data.get("asked"):
                state.data["asked"] = True
                CQ.add_request(state.dir, "redo", case="TC1", mode="after_current", app="crm", account="admin")
            if brief.get("account_override"):
                return StepResult(case_id=cid, app=app, steps_done=[1], stuck=True, notes="stuck on the admin screen")
            return StepResult(case_id=cid, app=app, steps_done=[1, 2])
        plan = _plan()
        self.state.set_plan(plan)
        with mock.patch("agent_tester.coordinator._learn_failure") as fail, \
                mock.patch("agent_tester.coordinator._propose_success_recipe") as recipe, \
                mock.patch("agent_tester.coordinator.ensure_discovery",
                           return_value={"source": "no_memory", "recipes": [], "notes": ""}):
            run_plan(plan, self.state, {"crm": tester}, _judge(),
                     memory=SimpleNamespace(preload=lambda areas: [], recall=lambda *a, **k: [],
                                            propose=lambda *a, **k: 1))
        self.assertEqual(fail.call_count, 0)                    # the stuck switched attempt wrote nothing
        self.assertEqual(recipe.call_count, 3)                  # TC1, TC2, TC3 on their own accounts only

    def test_switched_account_note_behaviour_is_not_saved(self):
        sess = _session(self.state, "TC1")
        sess.brief = {"case_id": "TC1", "account_override": "admin", "area": "shipping"}
        sess.toolset, sess.memory, sess.ledger = None, None, None
        with mock.patch("agent_tester.learned.record_behaviour") as rec:
            tools = {t.__name__: t for t in TesterSession.tools(sess)}
            out = tools["note_behaviour"]("The save shows no message and the value is reverted")
        rec.assert_not_called()
        self.assertFalse(out["saved"])

    def test_crash_puts_the_running_entry_back_in_the_queue(self):
        from agent_tester.coordinator import RunPaused
        plan = _plan(2)
        self.state.set_plan(plan)

        def tester(app, brief, state):
            if brief["case_id"] == "TC2":
                raise RunPaused("model server stayed down")
            return StepResult(case_id=brief["case_id"], app=app, steps_done=[1, 2])
        with self.assertRaises(RunPaused):
            run_plan(plan, self.state, {"crm": tester}, _judge())
        disk = RunState(self.state.dir).data
        self.assertEqual([e["status"] for e in disk["queue"]], ["done", "queued"])
        self.assertEqual(disk["attempts"]["TC2"][-1]["status"], "queued")
        self.assertIsNone(CQ.running_entry(RunState(self.state.dir)))

    def test_run_with_a_queued_entry_left_ends_paused_not_finished(self):
        plan = _plan(2)
        self.state.set_plan(plan)
        real = CQ.next_entry
        calls = {"n": 0}

        def one_then_stop(state):
            calls["n"] += 1
            return real(state) if calls["n"] == 1 else None
        with mock.patch("agent_tester.case_queue.next_entry", side_effect=one_then_stop):
            run_plan(plan, self.state, {"crm": lambda app, brief, state: StepResult(
                case_id=brief["case_id"], app=app, steps_done=[1, 2])}, _judge())
        self.assertEqual(RunState(self.state.dir).data["status"], "paused")

    def test_run_is_not_finished_while_an_entry_is_queued(self):
        plan = _plan(1)
        self.state.set_plan(plan)
        CQ.ensure(self.state, plan)
        self.assertFalse(CQ.all_ended(self.state))
        CQ.entries(self.state)[0]["status"] = "skipped"
        self.assertTrue(CQ.all_ended(self.state))


class Reports(unittest.TestCase):
    def setUp(self):
        self._d = tempfile.TemporaryDirectory()
        self.addCleanup(self._d.cleanup)
        self.state = RunState(Path(self._d.name) / "run")
        self.plan = _plan(2)
        self.state.set_plan(self.plan)

    def _two_attempts(self, first, second):
        def tester(app, brief, state):
            cid = brief["case_id"]
            if cid == "TC2" and not state.data.get("asked"):
                state.data["asked"] = True
                CQ.add_request(state.dir, "redo", case="TC1", mode="after_current")
            return StepResult(case_id=cid, app=app, steps_done=[1, 2], screenshots=[f"{cid}-{state.data['case_attempts'][cid]}.png"])
        run_plan(self.plan, self.state, {"crm": tester}, _judge({("TC1", 1): first, ("TC1", 2): second}))

    def test_tracker_comment_flags_flaky(self):
        from agent_tester.report.tracker_comment import results_comment
        self._two_attempts("FAIL", "PASS")
        text = results_comment(self.state)
        self.assertIn("TC1", text)
        self.assertIn("FLAKY: failed on attempt 1, passed on attempt 2", text)
        self.assertIn("#1 FAIL, #2 PASS", text)

    def test_bug_draft_uses_the_latest_attempt_and_links_the_earlier(self):
        from agent_tester.report.bug_drafts import build_drafts, draft_text
        self._two_attempts("FAIL", "FAIL")
        pack = SimpleNamespace(known_bugs=[], apps={}, url=lambda a, e: "")
        out = build_drafts(self.state, pack)
        d = [x for x in out["drafts"] if x["linked_cases"] == ["TC1"]][0]
        self.assertEqual(d["attempt"], "2 of 2")
        self.assertEqual(d["actual"], "TC1 attempt 2")                          # the latest attempt
        self.assertEqual(d["earlier_attempt"]["n"], 1)
        self.assertIn("TC1-1.png", d["earlier_attempt"]["evidence"])
        text = draft_text(d)
        self.assertIn("Attempt:* 2 of 2", text)
        self.assertIn("Earlier attempt #1:* FAIL", text)

    def test_report_lists_attempts_and_flaky(self):
        from agent_tester.report.builder import build_report
        self._two_attempts("FAIL", "PASS")
        html = build_report(self.state, None, pdf=False).read_text()
        self.assertIn("#1 FAIL, #2 PASS", html)
        self.assertIn("FLAKY", html)

    def test_single_attempt_reads_exactly_as_before(self):
        from agent_tester.report.tracker_comment import results_comment
        plan = _plan(1)
        run_plan(plan, self.state, {"crm": lambda a, b, s: StepResult(case_id=b["case_id"], app=a)}, _judge())
        self.assertNotIn("attempt", results_comment(self.state))


class WebSide(unittest.TestCase):
    def test_queue_request_validates_and_only_appends(self):
        from agent_tester.web import server
        with tempfile.TemporaryDirectory() as t:
            d = Path(t) / "run"
            st = RunState(d)
            st.set_plan(_plan(2))
            r = server.queue_request(d, {"op": "redo", "case": "TC1", "mode": "now"})
            self.assertTrue(r["ok"])
            self.assertEqual(server.queue_request(d, {"op": "redo", "case": "ZZ"})["status"], 400)
            self.assertEqual(server.queue_request(d, {"op": "undo"})["status"], 400)
            self.assertEqual(server.queue_request(d, {"op": "boom"})["status"], 400)
            rows = [json.loads(x) for x in (d / CQ.REQUESTS_FILE).read_text().splitlines()]
            self.assertEqual([x["op"] for x in rows], ["redo"])
            self.assertEqual(rows[0]["mode"], "now")
            self.assertNotIn("queue", json.loads((d / "state.json").read_text()))     # the page never writes state.json

    def test_run_detail_has_the_queue_and_page_has_the_controls(self):
        from agent_tester.web import server
        with tempfile.TemporaryDirectory() as t:
            d = Path(t) / "run"
            st = RunState(d)
            plan = _plan(2)
            st.set_plan(plan)
            st.set_result(CaseResult(case_id="TC1", verdict="PASS"))
            CQ.ensure(st, plan)
            CQ.request_redo(st, plan, "TC1", "after_current", request_id="r1")
            CQ.add_request(d, "redo", case="TC1", mode="now")
            det = server.run_detail(d)
            self.assertEqual([e["status"] for e in det["queue"]["entries"] if e["kind"] == "redo"], ["queued"])
            self.assertEqual(len(det["queue"]["pending"]), 1)
            self.assertNotIn("guidance", json.dumps(det["queue"]["entries"]))
        page = (Path(server.__file__).parent / "index.html").read_text()
        for needle in ('id="queueBox"', "op:'redo'", "mode:'now'", "op:'undo'", "this attempt only", "FLAKY"):
            self.assertIn(needle, page)


class QueueEndpoint(unittest.TestCase):
    """The real HTTP handler: JSON from this page only, appends a request, never touches state.json."""

    def setUp(self):
        import threading
        import urllib.request
        from http.server import ThreadingHTTPServer
        from agent_tester.web import server as S
        self._t = tempfile.TemporaryDirectory()
        self.addCleanup(self._t.cleanup)
        self.runs = Path(self._t.name)
        self.state = RunState(self.runs / "7-run")
        self.state.set_plan(_plan(2))
        p = mock.patch.object(S, "RUNS", self.runs)
        p.start()
        self.addCleanup(p.stop)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), S.Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/api/runs/7-run/queue"
        self.urlreq = urllib.request

    def post(self, body, ctype="application/json", origin=None):
        h = {"Content-Type": ctype}
        if origin:
            h["Origin"] = origin
        req = self.urlreq.Request(self.url, data=json.dumps(body).encode(), method="POST", headers=h)
        try:
            with self.urlreq.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except Exception as e:  # noqa: BLE001
            return e.code, json.loads(e.read())

    def test_redo_request_is_appended_and_checked(self):
        code, out = self.post({"op": "redo", "case": "TC1", "mode": "now"})
        self.assertEqual((code, out["ok"]), (200, True))
        self.assertEqual(self.post({"op": "redo", "case": "NOPE"})[0], 400)
        self.assertEqual(self.post({"op": "redo", "case": "TC1"}, ctype="text/plain")[0], 403)
        self.assertEqual(self.post({"op": "redo", "case": "TC1"}, origin="http://evil.example")[0], 403)
        rows = (self.runs / "7-run" / CQ.REQUESTS_FILE).read_text().splitlines()
        self.assertEqual(len(rows), 1)


if __name__ == "__main__":
    unittest.main()
