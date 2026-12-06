"""Done-gate and stuck handling: code writes the final status from state."""
import tempfile
import unittest
from pathlib import Path

from agent_tester.agents.judge import enforce_rules
from agent_tester.agents.llm import llm_call_cap, llm_limit_in
from agent_tester.coordinator import required_steps, run_plan, stopped_turn_result, blocked_turn_result
from agent_tester.evals.loop_replay import make_session
from agent_tester.models import CaseResult, PlannedCase, Step, StepResult, TestPlan
from agent_tester.run_state import RunState
from types import SimpleNamespace


def sr(done, **kw):
    return SimpleNamespace(steps_done=done, screenshots=["a.png"], **kw)


def passing():
    return CaseResult(case_id="TC1", verdict="PASS", actual="ok", evidence=["a.png"])


class JudgeGate(unittest.TestCase):
    def test_pass_with_unperformed_step_is_not_verified(self):
        r = enforce_rules(passing(), {"case_id": "TC1", "required_steps": [1, 2, 3]}, [], [sr([1, 3])])
        self.assertEqual(r.verdict, "NOT VERIFIED")
        self.assertIn("Step 2 not performed", r.note)

    def test_all_steps_done_keeps_pass(self):
        r = enforce_rules(passing(), {"case_id": "TC1", "required_steps": [1, 2]}, [], [sr([1]), sr([2])])
        self.assertEqual(r.verdict, "PASS")

    def test_no_required_steps_means_no_gate(self):
        self.assertEqual(enforce_rules(passing(), {"case_id": "TC1"}, [], [sr([])]).verdict, "PASS")

    def test_fail_is_kept_with_a_note(self):
        f = CaseResult(case_id="TC1", verdict="FAIL", actual="x != y", evidence=["a.png"])
        r = enforce_rules(f, {"case_id": "TC1", "required_steps": [1, 2]}, [], [sr([1])])
        self.assertEqual(r.verdict, "FAIL")
        self.assertIn("Step 2 not performed", r.note)


class StatusFromState(unittest.TestCase):
    def case(self):
        return PlannedCase(id="TC1", title="t", steps=[Step(text="login", app="portal"),
                                                       Step(text="check totals in the CRM", app="crm"),
                                                       Step(text="log it", app="none")])

    def test_required_steps_skip_steps_without_a_browser_app(self):
        self.assertEqual(required_steps(self.case()), [1, 2])

    def test_stuck_names_last_step_and_text(self):
        s = StepResult(case_id="TC1", app="crm", stuck=True, steps_done=[1], notes="page never changed")
        r, why = stopped_turn_result("TC1", "x", "crm", s, [s], self.case())
        self.assertEqual(r.verdict, "NOT VERIFIED")
        self.assertTrue(r.note.startswith("STUCK at step 1 (login)"), r.note)
        self.assertEqual(why, "got stuck")

    def test_blocked_beats_stuck_and_keeps_the_reason(self):
        s = StepResult(case_id="TC1", app="crm", stuck=True, notes="BLOCKED: no export button", steps_done=[1])
        self.assertEqual(blocked_turn_result("TC1", "x", "crm", s, [s]).note, "crm: no export button")

    def test_agent_incomplete_stays_for_crashes(self):
        def boom(app, brief, state):
            raise ValueError("bug in tester")
        with tempfile.TemporaryDirectory() as d:
            plan = TestPlan(task_id=1, cases=[self.case()])
            res = run_plan(plan, RunState(Path(d) / "r"), {"portal": boom, "crm": boom}, lambda *a: None)
        self.assertEqual(res["TC1"].verdict, "AGENT INCOMPLETE")

    def test_e2e_stub_unmarked_step_cannot_pass(self):
        # The turn ends normally but never marks step 2: the judge claims PASS, the gate says NOT VERIFIED.
        seen = {}

        def tester(app, brief, state):
            return StepResult(case_id=brief["case_id"], app=app, steps_done=[1] if app == "portal" else [],
                              screenshots=["a.png"])

        def judge(brief, actions, results, state):
            seen["brief"], seen["results"] = brief, results
            return enforce_rules(passing(), brief, actions, results)
        with tempfile.TemporaryDirectory() as d:
            plan = TestPlan(task_id=1, cases=[self.case()])
            res = run_plan(plan, RunState(Path(d) / "r"), {"portal": tester, "crm": tester}, judge)
        self.assertEqual(seen["brief"]["required_steps"], [1, 2])
        self.assertEqual(res["TC1"].verdict, "NOT VERIFIED")
        self.assertIn("Step 2 not performed", res["TC1"].note)


class FinishGate(unittest.TestCase):
    def session(self, d, steps):
        brief = {"case_id": "TC1", "steps": [{"n": n} for n in steps]}
        return make_session(brief, Path(d) / "run")

    def test_refused_once_then_accepted(self):
        with tempfile.TemporaryDirectory() as d:
            s = self.session(d, [1, 2])
            s.result.steps_done.append(1)
            first = s.unfinished_steps_notice("done", False)
            self.assertIn("Steps 2 are not marked done", first["error"])
            self.assertIsNone(s.unfinished_steps_notice("done", False))      # second finish goes through

    def test_blocked_stuck_and_missing_control_pass_straight_through(self):
        with tempfile.TemporaryDirectory() as d:
            for args in (("BLOCKED: no button", False, ""), ("lost", True, ""), ("x", False, "Remove button")):
                s = self.session(d, [1, 2])
                self.assertIsNone(s.unfinished_steps_notice(*args), args)

    def test_all_steps_done_finishes(self):
        with tempfile.TemporaryDirectory() as d:
            s = self.session(d, [1])
            s.result.steps_done.append(1)
            self.assertIsNone(s.unfinished_steps_notice("done", False))


class PageUnchanged(unittest.TestCase):
    PAGE = "### Page\n- Page URL: https://portal.example.test/x\n```yaml\n- generic [ref=e1]:\n  - button \"Save\" [ref=e2]\n```\n"

    def run_calls(self, d, n_clicks, snapshots_between=True):
        s = make_session({"case_id": "TC1", "steps": [{"n": 1}]}, Path(d) / "run")
        out = []
        for i in range(n_clicks):
            for tool, args in ((("browser_click", {"element": f"btn{i}", "target": f"e{i}"}),)
                               + ((("browser_snapshot", {}),) if snapshots_between else ())):
                t = SimpleNamespace(name=tool)
                held = s.before_tool(t, args, None)
                if held is None:
                    s.after_tool(t, args, None, self.PAGE if tool == "browser_snapshot" else "ok")
                out.append((tool, held))
        return s, out

    def test_actions_on_an_unchanged_page_explore_then_stop(self):
        with tempfile.TemporaryDirectory() as d:
            s, out = self.run_calls(d, 14)
            tools = [a["tool"] for a in s.state.data["action_log"]]
            self.assertIn("explore", tools)
            self.assertIn("loop_detected", tools)
            self.assertTrue(s.result.limit_hit and s.result.loop)

    def test_changing_page_never_triggers(self):
        with tempfile.TemporaryDirectory() as d:
            s = make_session({"case_id": "TC1", "steps": [{"n": 1}]}, Path(d) / "run")
            for i in range(14):
                for tool, args, obs in (("browser_click", {"element": f"b{i}", "target": f"e{i}"}, "ok"),
                                        ("browser_snapshot", {}, self.PAGE + f"  - text: step {i}\n")):
                    t = SimpleNamespace(name=tool)
                    if s.before_tool(t, args, None) is None:
                        s.after_tool(t, args, None, obs)
            self.assertFalse(s.result.limit_hit)

    def test_actions_without_snapshots_do_not_trigger(self):
        with tempfile.TemporaryDirectory() as d:
            s, _ = self.run_calls(d, 8, snapshots_between=False)
            self.assertNotIn("explore", [a["tool"] for a in s.state.data["action_log"]])


class LlmCallCap(unittest.TestCase):
    def test_cap_is_always_a_positive_number(self):
        self.assertEqual(llm_call_cap(70), 70)
        self.assertGreater(llm_call_cap(None), 0)
        self.assertGreater(llm_call_cap(0), 0)

    def test_env_var_overrides_the_callers_cap(self):
        from unittest import mock
        with mock.patch.dict("os.environ", {"ADK_MAX_LLM_CALLS": "33"}):
            self.assertEqual(llm_call_cap(70), 33)
            self.assertEqual(llm_call_cap(None), 33)
        for bad in ("0", "-5", "lots", ""):
            with mock.patch.dict("os.environ", {"ADK_MAX_LLM_CALLS": bad}):
                self.assertEqual(llm_call_cap(70), 70)          # a non-positive or broken value is ignored
        with mock.patch.dict("os.environ", {}, clear=True):
            self.assertEqual(llm_call_cap(70), 70)
            self.assertEqual(llm_call_cap(None), 500)

    def test_limit_error_is_found_through_wrapping(self):
        from google.adk.agents.invocation_context import LlmCallsLimitExceededError
        inner = LlmCallsLimitExceededError("Max number of llm calls limit of `5` exceeded")
        outer = RuntimeError("wrapped")
        outer.__cause__ = inner
        self.assertTrue(llm_limit_in(inner))
        self.assertTrue(llm_limit_in(outer))
        self.assertTrue(llm_limit_in(ExceptionGroup("g", [inner])))
        self.assertFalse(llm_limit_in(ValueError("other")))

    def test_run_agent_always_passes_an_explicit_run_config(self):
        import asyncio
        from unittest import mock
        from agent_tester.agents.llm import run_agent
        seen = []

        class FakeRunner:
            def __init__(self, **kw):
                pass

            async def run_async(self, **kw):
                seen.append(kw["run_config"].max_llm_calls)
                return
                yield
        settings = SimpleNamespace(llm_max_concurrency=1)
        with mock.patch("google.adk.runners.Runner", FakeRunner):
            asyncio.run(run_agent(object(), "hi", settings, max_llm_calls=77))
            asyncio.run(run_agent(object(), "hi", settings))
        self.assertEqual(seen[0], 77)
        self.assertGreater(seen[1], 0)


if __name__ == "__main__":
    unittest.main()
