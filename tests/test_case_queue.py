"""The case queue: code owns what runs next. Redo, attempts, pause at a step boundary, undo, one-attempt account."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from agent_tester import case_queue as CQ
from agent_tester.agents.tester import TesterSession
from agent_tester.coordinator import run_plan
from agent_tester.models import CaseResult, CaseType, PlannedCase, Step, StepResult, TestPlan
from agent_tester.run_state import RunState


def _plan():
    return TestPlan(task_id=1, cases=[
        PlannedCase(id=c, title=c, area="a", type=CaseType.UI, steps=[Step(text=f"do {c}", app="crm")])
        for c in ("TC1", "TC2", "TC3")])


def _session(state, cid, steps=()):
    s = TesterSession.__new__(TesterSession)
    s.state, s.case_id, s.app, s.finished = state, cid, "crm", False
    s.result = StepResult(case_id=cid, app="crm", steps_done=list(steps))
    return s


class Harness:
    """Runs the real run_plan with a stub tester; `during[cid]` runs inside that case's first turn."""

    def __init__(self, test, verdicts=None):
        self.tmp = tempfile.TemporaryDirectory()
        test.addCleanup(self.tmp.cleanup)
        self.st = RunState(Path(self.tmp.name) / "run")
        self.plan = _plan()
        self.st.set_plan(self.plan)
        self.order, self.during, self.briefs, self.overrides = [], {}, [], []
        self.verdicts = verdicts or {}                      # {(cid, attempt): verdict}

    def tester(self, app, brief, state):
        cid = brief["case_id"]
        if brief.get("discovery"):
            return StepResult(case_id=cid, app=app)
        self.briefs.append((cid, dict(brief)))
        self.overrides.append((cid, dict(state.data.get("attempt_override") or {})))
        hook = self.during.pop(cid, None)
        if hook:
            r = hook(state)
            if r is not None:
                self.order.append(f"{cid}-paused")
                return r
        self.order.append(f"{cid}#{state.data['case_attempts'][cid]}" + ("+" if brief.get("continue_from") else ""))
        return StepResult(case_id=cid, app=app, steps_done=[2] if brief.get("continue_from") else [1])

    def judge(self, brief, actions, results, state):
        cid = brief["case_id"]
        return CaseResult(case_id=cid, verdict=self.verdicts.get((cid, state.data["case_attempts"][cid]), "PASS"))

    def run(self):
        return run_plan(self.plan, self.st, {"crm": self.tester}, self.judge)


class RedoQueue(unittest.TestCase):
    def test_redo_button_after_current_runs_next_and_keeps_every_attempt(self):
        h = Harness(self, {("TC1", 1): "FAIL"})
        h.during["TC2"] = lambda st: CQ.add_request(st.dir, "redo", case="TC1", mode="after_current") and None
        h.run()
        self.assertEqual(h.order, ["TC1#1", "TC2#1", "TC1#2", "TC3#1"])      # TC2 was not skipped or cut
        a = h.st.data["attempts"]["TC1"]
        self.assertEqual([(x["n"], x["verdict"]) for x in a], [(1, "FAIL"), (2, "PASS")])
        self.assertEqual(h.st.result("TC1").verdict, "PASS")
        self.assertTrue(CQ.flaky(h.st, "TC1"))
        self.assertIn("FLAKY", CQ.flaky_note(h.st, "TC1"))
        self.assertEqual(CQ.attempts_line(h.st, "TC1"), "#1 FAIL, #2 PASS")
        self.assertEqual(CQ.previous_failed_attempt(h.st, "TC1")["n"], 1)
        self.assertEqual(h.st.data["status"], "finished")
        self.assertFalse(CQ.flaky(h.st, "TC2"))

    def test_redo_now_pauses_at_the_boundary_and_the_case_continues(self):
        h = Harness(self)

        def ask_now(st):
            CQ.add_request(st.dir, "redo", case="TC1", mode="now")
            sess = _session(st, "TC2", steps=[1])
            out = sess._pause_if_asked()
            self.assertIn("paused for requested redo", out["error"])
            self.assertTrue(sess.result.paused)
            return sess.result
        h.during["TC2"] = ask_now
        h.run()
        self.assertEqual(h.order, ["TC1#1", "TC2-paused", "TC1#2", "TC2#1+", "TC3#1"])
        self.assertEqual(h.briefs[-2][1]["continue_from"]["steps_done"], [1])   # TC2 continues from its step 1
        self.assertEqual(h.st.result("TC2").verdict, "PASS")
        self.assertEqual(h.st.data["status"], "finished")
        self.assertEqual(len(h.st.data["attempts"]["TC2"]), 1)                  # a pause is not a second attempt

    def test_redo_now_after_a_data_change_waits_for_the_case_to_end(self):
        h = Harness(self)

        def ask_now(st):
            st.log_action(case_id="TC2", app="crm", tool="click", args={}, approval="approved")
            CQ.add_request(st.dir, "redo", case="TC1", mode="now")
            self.assertIsNone(_session(st, "TC2")._pause_if_asked())
            return None
        h.during["TC2"] = ask_now
        h.run()
        self.assertEqual(h.order, ["TC1#1", "TC2#1", "TC1#2", "TC3#1"])
        self.assertTrue(any("already made" in (e.get("pause_denied") or "") for e in CQ.entries(h.st)))

    def test_undo_before_it_starts_cancels_it(self):
        h = Harness(self)

        def ask_then_undo(st):
            row = CQ.add_request(st.dir, "redo", case="TC1", mode="after_current")
            CQ.absorb(st, h.plan)
            CQ.add_request(st.dir, "undo", target=row["rid"])
            return None
        h.during["TC2"] = ask_then_undo
        h.run()
        self.assertEqual(h.order, ["TC1#1", "TC2#1", "TC3#1"])
        redo = [e for e in CQ.entries(h.st) if e["kind"] == "redo"]
        self.assertEqual([e["status"] for e in redo], ["skipped"])
        self.assertEqual(redo[0]["reason"], "undone by the user")

    def test_redo_of_running_or_unrun_case_is_refused_and_idempotent(self):
        h = Harness(self)

        def ask(st):
            for c in ("TC2", "TC3", "TC1", "TC1"):
                CQ.add_request(st.dir, "redo", case=c)
            CQ.absorb(st, h.plan)
            return None
        h.during["TC2"] = ask
        h.run()
        self.assertEqual(h.order, ["TC1#1", "TC2#1", "TC1#2", "TC3#1"])
        self.assertEqual(sum(1 for e in CQ.entries(h.st) if e["kind"] == "redo"), 1)
        why = [x["why"] for x in h.st.data["queue_log"] if not x["ok"]]
        self.assertTrue(any("running now" in w for w in why) and any("not run yet" in w for w in why))
        self.assertTrue(any("already queued" in w for w in why))

    def test_account_switch_is_for_one_attempt_only(self):
        h = Harness(self)
        h.during["TC2"] = lambda st: CQ.add_request(st.dir, "redo", case="TC1", app="crm", account="alt_user") and None
        h.run()
        self.assertEqual(dict(h.overrides[0][1]), {})
        redo = [o for c, o in h.overrides if c == "TC1"][1]
        self.assertEqual(redo, {"crm": "alt_user"})
        self.assertNotIn("attempt_override", h.st.data)                 # gone when the attempt ends
        self.assertNotIn("alt_user", json.dumps(h.st.plan.model_dump(mode="json")))

    def test_text_redo_is_queued_with_inferred_flag_and_can_be_undone(self):
        h = Harness(self)

        def note(st):
            with (st.dir / "guidance.jsonl").open("a") as f:
                f.write(json.dumps({"text": "redo TC1", "at": "2026-12-03T10:00:00"}) + "\n")
            CQ.absorb(st, h.plan)
            e = [x for x in CQ.entries(st) if x["status"] == "queued" and x["kind"] == "redo"][0]
            self.assertEqual(e["requested_by"], "text")
            self.assertTrue(any(v["inferred"] for v in CQ.view(st)["entries"] if v["kind"] == "redo"))
            return None
        h.during["TC2"] = note
        h.run()
        self.assertEqual(h.order, ["TC1#1", "TC2#1", "TC1#2", "TC3#1"])
        redo = [b for c, b in h.briefs if c == "TC1"][1]
        self.assertIn("redo TC1", " ".join(redo.get("redo_guidance") or []))


class Recovery(unittest.TestCase):
    def test_old_run_without_a_queue_is_derived_from_results(self):
        with tempfile.TemporaryDirectory() as d:
            st = RunState(Path(d) / "run")
            plan = _plan()
            st.set_plan(plan)
            st.data["previous_attempts"] = {"TC1": [{"verdict": "FAIL"}]}
            st.set_result(CaseResult(case_id="TC1", verdict="PASS"))
            CQ.ensure(st, plan)
            self.assertEqual([(e["case_id"], e["attempt"], e["status"]) for e in CQ.entries(st)],
                             [("TC1", 1, "done"), ("TC1", 2, "done"), ("TC2", 1, "queued"), ("TC3", 1, "queued")])
            self.assertTrue(CQ.flaky(st, "TC1"))

    def test_crash_while_running_requeues_the_case(self):
        with tempfile.TemporaryDirectory() as d:
            st = RunState(Path(d) / "run")
            plan = _plan()
            st.set_plan(plan)
            CQ.ensure(st, plan)
            CQ.start(st, CQ.next_entry(st))
            CQ.ensure(st, plan)                                         # the run process restarted
            self.assertEqual(CQ.next_entry(st)["case_id"], "TC1")
            self.assertEqual(CQ.next_entry(st)["status"], "queued")

    def test_a_request_made_in_the_last_case_still_runs_before_the_end(self):
        h = Harness(self)
        h.during["TC3"] = lambda st: CQ.add_request(st.dir, "redo", case="TC1") and None
        h.run()
        self.assertEqual(h.order[-1], "TC1#2")        # the last case's own request still runs before the end
        self.assertEqual(h.st.data["status"], "finished")


class Page(unittest.TestCase):
    def test_run_page_gets_entries_attempts_and_flaky(self):
        from agent_tester.web import server
        h = Harness(self, {("TC1", 1): "FAIL"})
        h.during["TC2"] = lambda st: CQ.add_request(st.dir, "redo", case="TC1") and None
        h.run()
        q = server.queue_info(h.st.data, h.st.dir)["queue"]
        self.assertEqual(q["flaky"], ["TC1"])
        self.assertEqual([a["verdict"] for a in q["attempts"]["TC1"]], ["FAIL", "PASS"])
        self.assertEqual([(e["case_id"], e["attempt"]) for e in q["entries"] if e["case_id"] == "TC1"], [("TC1", 1), ("TC1", 2)])


if __name__ == "__main__":
    unittest.main()


class Reports(unittest.TestCase):
    def test_report_tracker_and_drafts_show_attempts_and_flaky(self):
        from agent_tester.report import builder, tracker_comment
        h = Harness(self, {("TC1", 1): "FAIL"})
        h.during["TC2"] = lambda st: CQ.add_request(st.dir, "redo", case="TC1") and None
        h.run()
        self.assertIn("[attempts: #1 FAIL, #2 PASS; FLAKY]", tracker_comment.results_comment(h.st))
        builder.build_report(h.st, None, pdf=False)
        rep = json.loads((h.st.dir / "report.json").read_text())
        self.assertEqual(rep["flaky"], ["TC1"])
        self.assertEqual([a["verdict"] for a in rep["attempts"]["TC1"]], ["FAIL", "PASS"])
        self.assertIn("FLAKY", (h.st.dir / "report.html").read_text())

    def test_bug_draft_uses_the_latest_attempt_and_names_the_earlier_one(self):
        from agent_tester.report import bug_drafts
        from agent_tester.preflight.pack_loader import load_pack
        h = Harness(self, {("TC1", 1): "FAIL", ("TC1", 2): "FAIL"})
        h.during["TC2"] = lambda st: CQ.add_request(st.dir, "redo", case="TC1") and None
        h.run()
        out = bug_drafts.build_drafts(h.st, load_pack(Path(__file__).resolve().parents[1] / "packs/savostore"))
        d = [x for x in out["drafts"] if x["linked_cases"] == ["TC1"]][0]
        self.assertIn("#1 FAIL, #2 FAIL", d["what_this_means"])


class WebEndpoint(unittest.TestCase):
    """The page POSTs /api/runs/<id>/queue; only the run process writes state.json."""

    def setUp(self):
        import shutil
        import threading
        import urllib.request
        from http.server import ThreadingHTTPServer
        from unittest import mock
        from agent_tester.web import server as S
        self.S, self.urlreq = S, urllib.request
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        p = mock.patch.object(S, "RUNS", self.dir)
        p.start()
        self.addCleanup(p.stop)
        self.run_dir = self.dir / "1-20261203-100000"
        self.run_dir.mkdir()
        (self.run_dir / "state.json").write_text(json.dumps({"status": "running", "plan": {"task_id": 1, "env": "staging",
                                                  "cases": [{"id": "TC1"}]}, "results": {}}))
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), S.Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/api/runs/{self.run_dir.name}/queue"

    def post(self, body):
        req = self.urlreq.Request(self.url, data=json.dumps(body).encode(), method="POST",
                                  headers={"Content-Type": "application/json"})
        try:
            with self.urlreq.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except self.urlreq.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_idle_run_refuses_and_live_run_appends_a_request(self):
        from unittest import mock
        self.assertEqual(self.post({"case": "TC1", "mode": "now"})[0], 409)
        with mock.patch.object(self.S, "_live", return_value=True):
            self.assertEqual(self.post({"case": "", "mode": "now"})[0], 400)
            self.assertEqual(self.post({"case": "TC1", "mode": "sideways"})[0], 400)
            code, j = self.post({"case": "TC1", "mode": "now", "app": "crm", "account": "alt"})
            self.assertEqual(code, 200)
            row = json.loads((self.run_dir / CQ.REQUESTS_FILE).read_text().splitlines()[0])
            self.assertEqual((row["op"], row["case"], row["mode"], row["account"], row["rid"]),
                             ("redo", "TC1", "now", "alt", j["id"]))
            self.assertEqual(self.post({"undo": j["id"]})[0], 200)
        d = self.S.run_detail(self.run_dir)
        self.assertEqual(d["queue"]["entries"], [])
