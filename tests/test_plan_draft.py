"""plan_draft: the drafted plan is saved under its own key so the web page can show the plan cards while the requirement
questions are open, at the approval gate of a normal run and at the gate of a rerun, without ever standing in for an
approved plan. Resume, rerun and plan-only drafts trust "plan" as "questions answered and approved"; these tests stop a
run at the questions and at the gate and check that nothing treats the draft that way.

Stand-ins only (no model, no network): the Jira stub of test_jira_e2e, a patched planner and patched gate prompts."""
import contextlib
import dataclasses
import io
import json
import re
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import test_jira_e2e as JE
from agent_tester import main as M
from agent_tester import modes
from agent_tester.config import Settings
from agent_tester.models import PlannedCase, Requirement, Step, TestPlan
from agent_tester.preflight import jira as J
from agent_tester.run_state import RunState
from agent_tester.web import server as W
from agent_tester.web.plan_gate_view import MAX_CASES, gate_plan_view

KEY = JE.KEY
SRC = Path(__file__).resolve().parents[1] / "agent_tester"


def plan_of(task_id, ids=("TC1",), requirements=()):
    return TestPlan(task_id=task_id, env="staging", requirements=list(requirements), cases=[
        PlannedCase(id=i, title=f"Case {i}", steps=[Step(text=f"open {i}")], expected=f"{i} shows") for i in ids])


class Stop(BaseException):
    """A crash or Ctrl-C: nothing in the run catches it, so the run stops where it is."""


class Harness(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        JE.make_pack(self.tmp / "packs")
        self.settings = dataclasses.replace(
            Settings.load(), runs_dir=self.tmp / "runs", packs_dir=self.tmp / "packs",
            memory_db=self.tmp / "memory.db", min_free_gb=0, jira_url="https://demo.atlassian.net",
            jira_mode="auto", jira_email="qa@example.test", jira_api_token="stub-token-not-real",
            jira_mcp_url=J.MCP_URL, jira_cloud_id="", jira_allow_post=False)
        mcp = JE.RecordingMcp()
        real = J.make_jira
        p = mock.patch.object(J, "make_jira", lambda st, **k: real(st, mcp_session_factory=JE.factory(mcp)))
        p.start()
        self.addCleanup(p.stop)
        self.plans = [lambda task_id: plan_of(task_id)]       # what the planner returns, call by call
        self.planner_calls = 0
        self.asked, self.gated, self.executed = [], [], []
        self.on_ask = None
        self.on_gate = None

    # --- stand-ins -----------------------------------------------------------------------------------------------
    def _plan(self, *a, **k):
        make = self.plans[min(self.planner_calls, len(self.plans) - 1)]
        self.planner_calls += 1

        async def go():
            return make(a[3])
        return go()

    def _ask(self, requirements, ctx):
        self.asked.append(self.disk())
        if self.on_ask:
            self.on_ask(requirements)

    def _gate(self, plan, **k):
        self.gated.append(self.disk())
        if self.on_gate:
            self.on_gate()
        return True, []

    def _execute(self, settings, pack, plan, state, policy, memory):
        self.executed.append(state.dir.name)
        state.save()                                  # the real _execute saves the approval it is handed
        memory.store.close()
        return 0

    # --- helpers -------------------------------------------------------------------------------------------------
    def runs(self):
        return sorted(p for p in (self.tmp / "runs").glob("*") if (p / "state.json").exists())

    def disk(self, run=None):
        run = run or self.runs()[-1]
        return json.loads((run / "state.json").read_text())

    def run_test(self, **kw):
        # a second run in the same second would reuse the first run's folder; make it a new one
        time.sleep(1.05)
        with contextlib.redirect_stdout(io.StringIO()) as out, \
                mock.patch("agent_tester.agents.planner.plan_task", self._plan), \
                mock.patch.object(M, "_execute", self._execute), \
                mock.patch("agent_tester.gate.ask_batch", self._ask), \
                mock.patch("agent_tester.gate.plan_gate", self._gate), \
                mock.patch("agent_tester.main.model_fingerprint", lambda s: {}):
            rc = M.cmd_test(self.settings, KEY, None, "staging", False, **kw)
        self.out = out.getvalue()
        return rc

    def run_rerun(self, src, **kw):
        time.sleep(1.05)
        with contextlib.redirect_stdout(io.StringIO()) as out, \
                mock.patch.object(M, "_execute", self._execute), \
                mock.patch("agent_tester.gate.ask_batch", self._ask), \
                mock.patch("agent_tester.gate.plan_gate", self._gate), \
                mock.patch("agent_tester.main.model_fingerprint", lambda s: {}):
            rc = M.cmd_rerun(self.settings, KEY, None, src_run=str(src), **kw)
        self.out = out.getvalue()
        return rc

    def resume(self, run):
        with contextlib.redirect_stdout(io.StringIO()) as out, mock.patch.object(M, "_execute", self._execute):
            rc = M.cmd_resume(self.settings, run)
        return rc, out.getvalue()

    def detail(self, run, live=True):
        with mock.patch.object(W, "RUNS", run.parent), mock.patch.object(W, "_live", return_value=live):
            return W.run_detail(run)

    def approved_run(self):
        """An approved, finished run of the task, as a rerun starts from."""
        self.assertEqual(self.run_test(), 0, self.out)
        run = self.runs()[-1]
        self.assertTrue(self.disk(run)["approved"])
        self.asked.clear(), self.gated.clear(), self.executed.clear()
        return run


class RunStateKeys(unittest.TestCase):
    def test_a_draft_is_not_the_plan_and_set_plan_drops_it(self):
        with tempfile.TemporaryDirectory() as t:
            st = RunState(Path(t) / "1-x")
            st.set_plan_draft(plan_of(1), "plan drafted: waiting at the plan gate")
            again = RunState(Path(t) / "1-x")                       # as the next process reads it
            self.assertIsNone(again.plan)                           # no plan: resume and rerun see nothing agreed
            self.assertEqual(again.data["plan_draft"]["cases"][0]["id"], "TC1")
            self.assertEqual(again.data["checkpoints"][-1]["label"], "plan drafted: waiting at the plan gate")
            self.assertFalse(again.data["approved"])
            again.set_plan(plan_of(1, ("TC1", "TC2")))
            final = RunState(Path(t) / "1-x")
            self.assertEqual([c.id for c in final.plan.cases], ["TC1", "TC2"])
            self.assertNotIn("plan_draft", final.data)

    def test_a_draft_without_a_label_adds_no_checkpoint(self):
        with tempfile.TemporaryDirectory() as t:
            st = RunState(Path(t) / "1-x")
            st.set_plan_draft(plan_of(1))
            self.assertEqual(st.data["checkpoints"], [])
            self.assertTrue((Path(t) / "1-x" / "state.json").exists())


class NormalRun(Harness):
    def test_the_draft_is_on_disk_while_the_requirement_questions_are_open(self):
        self.assertEqual(self.run_test(), 0, self.out)
        at_questions = self.asked[0]
        self.assertIsNone(at_questions["plan"])                     # never written as the plan before the answers
        self.assertEqual([c["id"] for c in at_questions["plan_draft"]["cases"]], ["TC1"])
        self.assertFalse(at_questions["approved"])
        self.assertEqual(at_questions["checkpoints"][-1]["label"], "plan drafted: waiting at the plan gate")

    def test_cards_show_while_the_questions_are_open(self):
        seen = {}

        def look(_):
            d = self.detail(self.runs()[-1])
            seen["phase"], seen["gate"], seen["plan"] = d["summary"]["phase"], d["gate"], d["plan"]
        self.on_ask = look
        self.assertEqual(self.run_test(), 0, self.out)
        self.assertEqual(seen["phase"], "plan_gate")
        self.assertEqual([c["id"] for c in seen["gate"]["cases"]], ["TC1"])
        self.assertEqual(seen["gate"]["cases"][0]["steps"][0]["text"], "open TC1")
        self.assertIsNone(seen["plan"])                             # the Cases tab has no agreed plan yet

    def test_cards_show_at_the_final_approval_gate(self):
        seen = {}

        def look():
            d = self.detail(self.runs()[-1])
            seen["phase"], seen["gate"] = d["summary"]["phase"], d["gate"]
        self.on_gate = look
        self.assertEqual(self.run_test(), 0, self.out)
        self.assertEqual(seen["phase"], "plan_gate")
        self.assertEqual([c["id"] for c in seen["gate"]["cases"]], ["TC1"])

    def test_answers_that_change_the_plan_update_the_cards(self):
        need = Requirement(key="data.balance", kind="data", question="Balance?")
        self.plans = [lambda t: plan_of(t, ("TC1",), [need]), lambda t: plan_of(t, ("TC1", "TC2"), [need])]

        def answer(reqs):
            if len(self.asked) == 1:
                for r in reqs:
                    r.status, r.source, r.value = "resolved", "user", "100"
        self.on_ask = answer
        self.assertEqual(self.run_test(), 0, self.out)
        self.assertEqual(self.planner_calls, 2)
        self.assertEqual([c["id"] for c in self.asked[0]["plan_draft"]["cases"]], ["TC1"])
        self.assertEqual([c["id"] for c in self.asked[1]["plan_draft"]["cases"]], ["TC1", "TC2"])   # the replan
        self.assertIsNone(self.asked[1]["plan"])

    def test_crash_at_the_requirement_questions_resume_and_a_new_start_still_ask_them(self):
        def crash(_):
            raise Stop()
        self.on_ask = crash
        with self.assertRaises(Stop):
            self.run_test()
        run = self.runs()[-1]
        st = self.disk(run)
        self.assertEqual([c["id"] for c in st["plan_draft"]["cases"]], ["TC1"])     # the draft survived the crash
        self.assertIsNone(st["plan"])
        self.assertFalse(st["approved"])
        # resume refuses: there is no approved plan, so the questions are not skipped
        rc, out = self.resume(run)
        self.assertEqual(rc, 1)
        self.assertIn("no approved plan", out)
        self.assertEqual(self.executed, [])
        # no later run picks the draft up as a plan to continue from or rerun
        self.assertEqual(modes.drafted_plan(self.settings.runs_dir, KEY), (None, None, {}))
        self.assertEqual(modes.latest_plan(self.settings.runs_dir, KEY), (None, None))
        self.assertEqual(modes.draft_from(self.settings.runs_dir, run.name, KEY), (None, None, {}))
        # starting the task again asks the questions and the gate
        self.on_ask = None
        self.asked.clear(), self.gated.clear()
        self.assertEqual(self.run_test(), 0, self.out)
        self.assertEqual(len(self.asked), 1)
        self.assertEqual(len(self.gated), 1)
        self.assertEqual(self.planner_calls, 2)                     # planned again: the draft was not reused
        self.assertEqual(len(self.executed), 1)

    def test_crash_at_the_approval_gate_resume_and_a_new_start_still_pause_there(self):
        def crash():
            raise Stop()
        self.on_gate = crash
        with self.assertRaises(Stop):
            self.run_test()
        run = self.runs()[-1]
        st = self.disk(run)
        self.assertFalse(st["approved"])
        self.assertEqual(st["status"], "new")
        rc, out = self.resume(run)                                  # not approved: it does not start running
        self.assertEqual(rc, 1)
        self.assertEqual(self.executed, [])
        self.assertEqual(modes.latest_plan(self.settings.runs_dir, KEY), (None, None))     # nor is it a plan to rerun
        self.assertEqual(modes.drafted_plan(self.settings.runs_dir, KEY), (None, None, {}))   # nor a plan-only draft
        self.on_gate = None
        self.asked.clear(), self.gated.clear()
        self.assertEqual(self.run_test(), 0, self.out)
        self.assertEqual((len(self.asked), len(self.gated)), (1, 1))      # questions and gate asked again
        self.assertEqual(len(self.executed), 1)

    def test_a_hand_written_draft_with_no_plan_cannot_be_resumed_or_continued(self):
        """The state a crash at the questions leaves, written out directly: every reader that trusts plan ignores it."""
        run = self.settings.runs_dir / f"{KEY}-20261217-090000"
        st = RunState(run)
        st.set_plan_draft(plan_of(KEY), "plan drafted: waiting at the plan gate")
        st.data["status"] = "stopped"
        st.save()
        self.assertEqual(self.resume(run)[0], 1)
        self.assertEqual(self.executed, [])
        self.assertIsNone(modes.latest_plan(self.settings.runs_dir, KEY)[0])
        self.assertIsNone(modes.drafted_plan(self.settings.runs_dir, KEY)[0])
        self.assertIsNone(modes.draft_from(self.settings.runs_dir, run.name, KEY)[0])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(M.cmd_rerun(self.settings, KEY, None, src_run=str(run)), 1)
        self.assertIn("no plan to rerun", out.getvalue())
        self.assertEqual(self.detail(run, live=False)["summary"]["phase"], "stopped_at_gate")

    def test_after_approval_the_plan_is_saved_and_the_draft_is_gone(self):
        self.assertEqual(self.run_test(), 0, self.out)
        final = self.disk()
        self.assertTrue(final["approved"])
        self.assertEqual([c["id"] for c in final["plan"]["cases"]], ["TC1"])
        self.assertNotIn("plan_draft", final)
        self.assertIsNone(self.detail(self.runs()[-1])["gate"])      # approved: no cards
        self.assertEqual(modes.latest_plan(self.settings.runs_dir, KEY)[0].cases[0].id, "TC1")   # rerun can use it now

    def test_declining_at_the_gate_keeps_no_approval(self):
        self.on_gate = None
        with contextlib.redirect_stdout(io.StringIO()), \
                mock.patch("agent_tester.agents.planner.plan_task", self._plan), \
                mock.patch.object(M, "_execute", self._execute), \
                mock.patch("agent_tester.gate.ask_batch", self._ask), \
                mock.patch("agent_tester.gate.plan_gate", lambda *a, **k: (False, [])):
            rc = M.cmd_test(self.settings, KEY, None, "staging", False)
        self.assertEqual(rc, 1)
        st = self.disk()
        self.assertFalse(st["approved"])
        self.assertEqual(st["status"], "stopped")
        self.assertEqual(self.executed, [])
        self.assertEqual(self.resume(self.runs()[-1])[0], 1)


class Rerun(Harness):
    def test_the_rerun_gate_has_the_draft_but_no_plan_until_approved(self):
        src = self.approved_run()
        self.assertEqual(self.run_rerun(src), 0, self.out)
        new = [r for r in self.runs() if r != src][-1]
        self.assertIsNone(self.gated[0]["plan"])
        self.assertEqual([c["id"] for c in self.gated[0]["plan_draft"]["cases"]], ["TC1"])
        self.assertFalse(self.gated[0]["approved"])
        self.assertEqual(self.gated[0]["checkpoints"][-1]["label"], "plan drafted: waiting at the plan gate")
        final = self.disk(new)                                      # approved: promoted, draft cleaned up
        self.assertTrue(final["approved"])
        self.assertEqual([c["id"] for c in final["plan"]["cases"]], ["TC1"])
        self.assertNotIn("plan_draft", final)
        self.assertEqual(final["mode"]["rerun_of"], src.name)

    def test_cards_show_at_the_rerun_gate(self):
        src = self.approved_run()
        seen = {}

        def look():
            new = [r for r in self.runs() if r != src][-1]
            d = self.detail(new)
            seen["phase"], seen["gate"], seen["plan"] = d["summary"]["phase"], d["gate"], d["plan"]
        self.on_gate = look
        self.assertEqual(self.run_rerun(src), 0, self.out)
        self.assertEqual(seen["phase"], "plan_gate")
        self.assertEqual([c["id"] for c in seen["gate"]["cases"]], ["TC1"])
        self.assertIsNone(seen["plan"])

    def test_crash_at_the_rerun_gate_leaves_nothing_resumable(self):
        src = self.approved_run()

        def crash():
            raise Stop()
        self.on_gate = crash
        with self.assertRaises(Stop):
            self.run_rerun(src)
        new = [r for r in self.runs() if r != src][-1]
        st = self.disk(new)
        self.assertIsNone(st["plan"])
        self.assertEqual([c["id"] for c in st["plan_draft"]["cases"]], ["TC1"])
        self.assertFalse(st["approved"])
        rc, _ = self.resume(new)
        self.assertEqual(rc, 1)
        self.assertEqual(self.executed, [])
        self.assertEqual(self.detail(new, live=False)["summary"]["phase"], "stopped_at_gate")
        # the newest run with an approved plan is still the first one, not this unapproved rerun
        self.assertEqual(modes.latest_plan(self.settings.runs_dir, KEY)[1].name, src.name)

    def test_declining_the_rerun_gate_keeps_the_draft_and_runs_nothing(self):
        src = self.approved_run()
        time.sleep(1.05)
        with contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(M, "_execute", self._execute), \
                mock.patch("agent_tester.gate.plan_gate", lambda *a, **k: (False, [])), \
                mock.patch("agent_tester.main.model_fingerprint", lambda s: {}):
            rc = M.cmd_rerun(self.settings, KEY, None, src_run=str(src))
        self.assertEqual(rc, 1)
        new = [r for r in self.runs() if r != src][-1]
        st = self.disk(new)
        self.assertEqual((st["plan"], st["approved"], st["status"]), (None, False, "stopped"))
        self.assertIn("plan_draft", st)
        self.assertEqual(self.executed, [])

    def test_the_draft_is_marked_once_even_with_account_questions(self):
        src = self.approved_run()
        from agent_tester.preflight import gap_resolver as G
        with mock.patch.object(G, "ask_accounts_each_run", lambda pack: True):
            self.assertEqual(self.run_rerun(src), 0, self.out)
        new = [r for r in self.runs() if r != src][-1]
        marks = [c for c in self.disk(new)["checkpoints"] if c["label"].startswith("plan drafted")]
        self.assertEqual(len(marks), 1)
        self.assertEqual([c["id"] for c in self.asked[-1]["plan_draft"]["cases"]], ["TC1"])   # cards while asking


class WebSide(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.run = self.tmp / "186160-20261217-100000"
        self.run.mkdir()

    def detail(self, state, live=True):
        (self.run / "state.json").write_text(json.dumps(state))
        with mock.patch.object(W, "RUNS", self.tmp), mock.patch.object(W, "_live", return_value=live):
            return W.run_detail(self.run)

    @staticmethod
    def dump(*ids, **extra):
        return plan_of(186160, ids, **extra).model_dump(mode="json")

    def draft_state(self, **extra):
        return {"status": "running", "plan": None, "plan_draft": self.dump("TC1", "TC2"),
                "checkpoints": [{"at": 1, "label": "plan drafted: waiting at the plan gate"}], **extra}

    def test_a_draft_alone_gives_cards_and_the_plan_stays_empty(self):
        d = self.detail(self.draft_state())
        self.assertEqual(d["summary"]["phase"], "plan_gate")
        self.assertEqual([c["id"] for c in d["gate"]["cases"]], ["TC1", "TC2"])
        self.assertIsNone(d["plan"])
        self.assertNotIn("plan_draft", d)                           # the raw draft is not an API field

    def test_a_draft_without_the_checkpoint_still_counts_as_the_gate(self):
        s = self.draft_state()
        s["checkpoints"] = []
        self.assertEqual(self.detail(s)["summary"]["phase"], "plan_gate")

    def test_the_draft_wins_over_an_older_plan_and_the_plan_is_the_fallback(self):
        s = self.draft_state(plan=self.dump("OLD"))
        self.assertEqual([c["id"] for c in self.detail(s)["gate"]["cases"]], ["TC1", "TC2"])
        s = {"status": "running", "plan": self.dump("OLD"), "checkpoints": [{"at": 1, "label": "plan drafted: x"}]}
        self.assertEqual([c["id"] for c in self.detail(s)["gate"]["cases"]], ["OLD"])
        for junk in ({"cases": []}, "x", 5, [], {"cases": [None]}):
            s = self.draft_state(plan=self.dump("OLD"))
            s["plan_draft"] = junk
            self.assertEqual([c["id"] for c in self.detail(s)["gate"]["cases"]], ["OLD"], junk)

    def test_no_cards_unless_the_run_is_waiting_for_the_user(self):
        self.assertIsNone(self.detail(self.draft_state(approved=True))["gate"])
        self.assertIsNone(self.detail(self.draft_state(results={"TC1": {"verdict": "PASS"}}))["gate"])
        self.assertIsNone(self.detail(self.draft_state(), live=False)["gate"])
        self.assertIsNone(self.detail({"status": "running"})["gate"])
        s = self.draft_state()
        s["plan_draft"] = {"cases": []}
        self.assertIsNone(self.detail(s)["gate"])

    def test_phases_with_a_draft(self):
        s = self.draft_state()
        self.assertEqual(W.run_phase(s, True), "plan_gate")
        self.assertEqual(W.run_phase(s, False), "stopped_at_gate" if s["status"] in ("new", "stopped", "blocked") else None)
        self.assertEqual(W.run_phase({**s, "status": "stopped"}, False), "stopped_at_gate")
        self.assertEqual(W.run_phase({**s, "approved": True}, True), "testing")
        self.assertEqual(W.run_phase({"status": "running", "checkpoints": []}, True), "planning")

    def test_the_caps_and_dropping_apply_to_a_draft_too(self):
        big = plan_of(186160, tuple(f"TC{i}" for i in range(MAX_CASES + 30))).model_dump(mode="json")
        big["cases"][0]["title"] = "T" * 9000
        big["cases"][1]["steps"] = "not a list"
        big["cases"][2]["expected"] = {"a": 1}
        s = self.draft_state()
        s["plan_draft"] = big
        g = self.detail(s)["gate"]
        self.assertEqual((len(g["cases"]), g["total"]), (MAX_CASES, MAX_CASES + 30))
        self.assertLessEqual(len(g["cases"][0]["title"]), 400)
        self.assertEqual(g["cases"][1]["steps"], [])
        self.assertEqual(g["cases"][2]["expected"], "")

    def test_requirement_values_and_secrets_never_reach_the_cards(self):
        req = Requirement(key="account.portal.admin", kind="account", value="someone-name", secret_env="PORTAL_SECRET_ENV",
                          status="resolved", source="user")
        s = self.draft_state()
        s["plan_draft"] = plan_of(186160, ("TC1",), [req]).model_dump(mode="json")
        blob = json.dumps(self.detail(s)["gate"])
        for leaked in ("someone-name", "PORTAL_SECRET_ENV", "account.portal.admin", "requirements"):
            self.assertNotIn(leaked, blob)

    def test_the_helper_is_read_only_and_tolerates_a_bad_state(self):
        self.assertIsNone(gate_plan_view(None))
        self.assertIsNone(gate_plan_view([]))
        self.assertIsNone(gate_plan_view({}))
        s = self.draft_state()
        before = json.dumps(s, sort_keys=True)
        gate_plan_view(s)
        self.assertEqual(json.dumps(s, sort_keys=True), before)


class Guards(unittest.TestCase):
    def test_nothing_that_resumes_or_reruns_reads_the_draft(self):
        """plan_draft is for showing the plan to a person; the code that runs, resumes or continues from a plan never
        reads it. Only the run page (server, view) and the writer (run_state, main) mention it."""
        users = {p.relative_to(SRC).as_posix() for p in SRC.rglob("*.py") if "plan_draft" in p.read_text()}
        self.assertEqual(users, {"run_state.py", "main.py", "web/server.py", "web/plan_gate_view.py"})
        main = (SRC / "main.py").read_text()
        self.assertNotIn('["plan_draft"]', main)
        self.assertNotIn('get("plan_draft")', main)

    def test_the_draft_is_never_written_to_plan(self):
        rs = (SRC / "run_state.py").read_text()
        body = rs[rs.index("def set_plan_draft"):rs.index("@property")]
        self.assertIn('self.data["plan_draft"]', body)
        self.assertNotIn('self.data["plan"]', body)

    def test_same_origin_and_loopback_guards_are_untouched(self):
        server = (SRC / "web" / "server.py").read_text()
        self.assertIn("gate_plan_view(st)", server)
        self.assertNotIn("plan_draft", server[server.index("def do_POST"):])      # no route reads or writes the draft


if __name__ == "__main__":
    unittest.main()
