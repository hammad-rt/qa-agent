"""PR 3: verdicts and docs agree (AGENT INCOMPLETE is for crashes only), the report rebuilds without the tracker,
and the CLI can only create Redmine issues behind the explicit --allow-create-issues flag."""
import dataclasses
import io
import json
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from agent_tester import main as M
from agent_tester.agents import prompts
from agent_tester.agents.judge import enforce_rules
from agent_tester.config import ROOT, Settings
from agent_tester.coordinator import run_plan
from agent_tester.models import CaseResult, PlannedCase, Step, StepResult, TestPlan
from agent_tester.run_state import RunState


def plan_of(task=1567_001):
    return TestPlan(task_id=task, cases=[PlannedCase(id="TC1", title="t", steps=[Step(text="s", app="portal")],
                                                     expected="x")])


class JudgeNeverChoosesAgentIncomplete(unittest.TestCase):
    def test_prompt_does_not_offer_it_as_a_verdict(self):
        line = next(l for l in prompts.JUDGE.splitlines() if l.startswith("Verdicts:"))
        self.assertNotIn("AGENT INCOMPLETE", line.split(".")[0])
        self.assertIn("NOT VERIFIED", prompts.JUDGE)

    def test_judge_chosen_agent_incomplete_becomes_not_verified_with_its_note(self):
        sr = StepResult(case_id="TC1", app="portal", steps_done=[1], screenshots=["a.png"])
        r = CaseResult(case_id="TC1", verdict="AGENT INCOMPLETE", expected="x", note="could not tell")
        out = enforce_rules(r, {"required_steps": [1]}, [], [sr])
        self.assertEqual(out.verdict, "NOT VERIFIED")
        self.assertIn("could not tell", out.note)
        self.assertIn("judge could not decide", out.note)
        self.assertEqual(out.evidence, ["a.png"])

    def test_other_verdicts_are_untouched(self):
        sr = StepResult(case_id="TC1", app="portal", steps_done=[1], screenshots=["a.png"])
        for v in ("PASS", "BLOCKED", "NOT VERIFIED", "SKIPPED"):
            out = enforce_rules(CaseResult(case_id="TC1", verdict=v, expected="x"), {"required_steps": [1]}, [], [sr])
            self.assertEqual(out.verdict, v)


class NonCrashPaths(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = RunState(Path(self.tmp.name) / "1-20261209-100000")
        self.addCleanup(self.tmp.cleanup)

    def ok_tester(self, app, brief, state):
        return StepResult(case_id=brief["case_id"], app=app, steps_done=[1], screenshots=["s.png"])

    def test_judge_outage_is_blocked_and_keeps_evidence(self):
        def judge(*a):
            raise ConnectionError("model down")
        with mock.patch("agent_tester.reliability.wait_for_model", return_value=False):
            res = run_plan(plan_of(), self.state, {"portal": self.ok_tester}, judge)
        self.assertEqual(res["TC1"].verdict, "BLOCKED")
        self.assertEqual(res["TC1"].evidence, ["s.png"])
        self.assertIn("judge model was unreachable", res["TC1"].note)

    def test_unusable_judge_output_is_not_verified(self):
        def judge(*a):
            raise ValueError("returned no JSON")
        res = run_plan(plan_of(), self.state, {"portal": self.ok_tester}, judge)
        self.assertEqual(res["TC1"].verdict, "NOT VERIFIED")
        self.assertEqual(res["TC1"].evidence, ["s.png"])
        self.assertIn("could not decide", res["TC1"].note)

    def test_outage_after_a_data_change_is_blocked(self):
        def tester(app, brief, state):
            state.log_action(case_id="TC1", app=app, tool="browser_click", args={}, approval="approved")
            raise ConnectionError("dns failure")
        with mock.patch("agent_tester.reliability.wait_for_model", return_value=False):
            res = run_plan(plan_of(), self.state, {"portal": tester}, lambda *a: None)
        self.assertEqual(res["TC1"].verdict, "BLOCKED")

    def test_a_real_crash_stays_agent_incomplete(self):
        def boom(app, brief, state):
            raise ValueError("bug in tester")
        res = run_plan(plan_of(), self.state, {"portal": boom}, lambda *a: None)
        self.assertEqual(res["TC1"].verdict, "AGENT INCOMPLETE")


class DocsAgree(unittest.TestCase):
    def read(self, rel):
        return (ROOT / rel).read_text()

    def test_limit_hit_is_documented_as_not_verified_stuck(self):
        rdp = self.read("docs/test-agent-rdp.md")
        row = next(l for l in rdp.splitlines() if l.startswith("| FR-17 "))
        self.assertIn("NOT VERIFIED", row)
        self.assertIn("STUCK at step N", row)
        self.assertNotRegex(row, r"mark AGENT INCOMPLETE")
        spec = self.read("docs/test-agent-technical-spec.md")
        line = next(l for l in spec.splitlines() if l.startswith("- **Limits**"))
        self.assertIn("NOT VERIFIED `STUCK at step N`", line)
        self.assertNotIn("Limit hit: AGENT INCOMPLETE", line)

    def test_core_spec_places_the_non_crash_cases(self):
        core = self.read("core/core-testing-spec.md")
        blocked = next(l for l in core.splitlines() if l.startswith("| BLOCKED "))
        nv = next(l for l in core.splitlines() if l.startswith("| NOT VERIFIED |"))
        ai = next(l for l in core.splitlines() if l.startswith("| AGENT INCOMPLETE "))
        self.assertIn("unreachable", blocked)
        self.assertIn("judge", nv)
        self.assertIn("crash", ai)
        self.assertIn("never chooses", ai)

    def test_rdp_fr2_matches_the_self_built_pack(self):
        row = next(l for l in self.read("docs/test-agent-rdp.md").splitlines() if l.startswith("| FR-2 "))
        self.assertIn("build one", row)
        self.assertNotIn("stop and offer onboarding |", row)

    def test_docs_show_the_opt_in_flag(self):
        self.assertIn("--allow-create-issues", self.read("README.md"))
        self.assertIn("--allow-create-issues", self.read("docs/stack/redmine-memory.md"))


class ReportRebuildWithoutTracker(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = Path(self.tmp.name)
        self.settings = dataclasses.replace(Settings.load(), runs_dir=d / "runs", packs_dir=ROOT / "packs")
        self.run = d / "runs" / "1567001-20261209-100000"
        st = RunState(self.run)
        st.set_plan(plan_of())
        st.set_result(CaseResult(case_id="TC1", verdict="FAIL", expected="x", actual="y", bug_title="Wrong y"))
        self.snap = {"kind": "redmine", "task_id": 1567001, "main": {"issue": {"project": {"id": 1567}}}}

    def rebuild(self, **kw):
        out = io.StringIO()
        with mock.patch.dict("os.environ", {"REPORT_PDF": "0"}), redirect_stdout(out), \
                mock.patch.object(M, "_project_of", side_effect=ConnectionError("couldn't reach Redmine")) as po:
            rc = M.cmd_report(self.settings, self.run, kw.get("project"))
        return rc, out.getvalue(), po

    def test_no_pack_info_and_tracker_down_still_builds_the_report(self):
        rc, out, po = self.rebuild()
        self.assertEqual(rc, 0)
        self.assertTrue((self.run / "report.html").exists())
        self.assertIn("without bug drafts", out)
        self.assertIn("tracker could not be reached", out)

    def test_saved_ticket_copy_finds_the_pack_without_the_tracker(self):
        (self.run / "ticket_snapshot.json").write_text(json.dumps(self.snap))
        rc, out, po = self.rebuild()
        self.assertEqual(rc, 0)
        po.assert_not_called()
        self.assertNotIn("without bug drafts", out)
        self.assertTrue((self.run / "bug_drafts.json").exists())          # drafts were built from the pack

    def test_pack_slug_saved_with_the_run_is_used(self):
        st = RunState(self.run)
        st.data["pack_slug"] = "savostore"
        st.save()
        rc, out, po = self.rebuild()
        self.assertEqual(rc, 0)
        po.assert_not_called()
        self.assertTrue((self.run / "bug_drafts.json").exists())

    def test_a_pack_slug_that_is_a_path_is_ignored(self):
        st = RunState(self.run)
        st.data["pack_slug"] = "../savostore"
        st.save()
        with mock.patch.object(M, "_project_of", side_effect=ConnectionError("down")):
            pack, why = M.pack_for_report(self.settings, self.run, RunState(self.run))
        self.assertIsNone(pack)

    def test_jira_key_needs_no_lookup(self):
        st = RunState(self.run)
        st.data["plan"]["task_id"] = "SAVO-7"
        st.save()
        with mock.patch.object(M, "_project_of") as po:
            pack, why = M.pack_for_report(self.settings, self.run, RunState(self.run))
        po.assert_not_called()
        self.assertIsNone(pack)                    # no pack lists SAVO: still no tracker call, and a clear reason
        self.assertIn("SAVO", why)

    def test_earlier_drafts_still_show_when_there_is_no_pack(self):
        (self.run / "ticket_snapshot.json").write_text(json.dumps(self.snap))
        self.rebuild()                              # builds bug_drafts.json with the pack
        (self.run / "ticket_snapshot.json").unlink()
        (self.run / "report.html").unlink()
        rc, out, po = self.rebuild()
        self.assertEqual(rc, 0)
        self.assertIn("without bug drafts", out)
        self.assertIn("Wrong y", (self.run / "report.html").read_text())

    def test_no_plan_is_a_clear_message(self):
        empty = self.run.parent / "9-20261209-100000"
        RunState(empty)
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(M.cmd_report(self.settings, empty, None), 1)
        self.assertIn("no plan yet", out.getvalue())


class CliPostIsOptIn(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = Path(self.tmp.name)
        self.settings = dataclasses.replace(Settings.load(), runs_dir=d, packs_dir=ROOT / "packs")
        self.run = d / "1567001-20261209-100000"
        st = RunState(self.run)
        st.set_plan(plan_of().model_copy(update={"cases_source": "generated"}))
        st.set_result(CaseResult(case_id="TC1", verdict="FAIL", expected="x", actual="y"))
        from agent_tester.report import bug_drafts
        bug_drafts.save(self.run, {"drafts": [{"id": "D1", "severity": "High", "title": "T", "status": "draft",
                                               "environment": "staging", "what_this_means": "m", "steps": [], "expected": "", "actual": "", "linked_cases": ["TC1"],
                                               "task_id": 1567001}], "still_present": []})

    def run_cmd(self, fn, *a, **kw):
        out = io.StringIO()
        with redirect_stdout(out), mock.patch("agent_tester.preflight.redmine.Redmine") as rm:
            rc = fn(self.settings, self.run, *a, **kw)
        return rc, out.getvalue(), rm

    def test_bugs_post_without_the_flag_only_previews(self):
        with mock.patch("agent_tester.report.bug_drafts.review_and_post") as post:
            rc, out, rm = self.run_cmd(M.cmd_bugs, True, None)
        self.assertEqual(rc, 2)
        self.assertIn("D1 [High] T", out)
        self.assertIn("--allow-create-issues", out)
        self.assertIn("Nothing was created", out)
        rm.assert_not_called()
        post.assert_not_called()

    def test_bugs_without_post_is_a_plain_preview(self):
        rc, out, rm = self.run_cmd(M.cmd_bugs, False, None)
        self.assertEqual(rc, 0)
        rm.assert_not_called()

    def test_bugs_post_with_the_flag_goes_to_the_per_draft_approval(self):
        with mock.patch("agent_tester.report.bug_drafts.review_and_post", return_value=[11]) as post:
            rc, out, rm = self.run_cmd(M.cmd_bugs, True, "savostore", allow_create=True)
        self.assertEqual(rc, 0)
        post.assert_called_once()
        self.assertIn("Posted 1 bug(s): #11", out)

    def test_cases_post_without_the_flag_only_prints(self):
        with mock.patch("agent_tester.casegen.post_cases") as post:
            rc, out, rm = self.run_cmd(M.cmd_cases, True, None)
        self.assertEqual(rc, 2)
        self.assertIn("Nothing was created", out)
        rm.assert_not_called()
        post.assert_not_called()

    def test_cases_post_with_the_flag_asks_and_posts(self):
        rm_inst = mock.MagicMock()
        rm_inst.issue.return_value = {"project": {"id": 1567}, "subject": "S"}
        with mock.patch("agent_tester.casegen.post_cases", return_value=99) as post, \
                mock.patch("agent_tester.preflight.redmine.Redmine", return_value=rm_inst), \
                redirect_stdout(io.StringIO()) as out:
            rc = M.cmd_cases(self.settings, self.run, True, "savostore", allow_create=True)
        self.assertEqual(rc, 0)
        post.assert_called_once()
        self.assertIn("Posted as #99", out.getvalue())

    def test_the_flag_is_wired_and_defaults_off(self):
        seen = {}
        with mock.patch.object(M, "cmd_bugs", lambda s, r, p, proj, allow=False: seen.update(bugs=(p, allow)) or 0), \
                mock.patch.object(M, "cmd_cases", lambda s, r, p, proj, allow=False: seen.update(cases=(p, allow)) or 0), \
                mock.patch.object(M, "model_host_ok", lambda s: None):
            M._main(["bugs", "x", "--post"])
            self.assertEqual(seen["bugs"], (True, False))
            M._main(["bugs", "x", "--post", "--allow-create-issues"])
            self.assertEqual(seen["bugs"], (True, True))
            M._main(["cases", "x", "--post"])
            self.assertEqual(seen["cases"], (True, False))
            M._main(["cases", "x", "--post", "--allow-create-issues"])
            self.assertEqual(seen["cases"], (True, True))


if __name__ == "__main__":
    unittest.main()
