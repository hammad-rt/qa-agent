"""Plan-time split of a step that names more than one pack app (PR 2 / item 3a)."""
import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path

from agent_tester.coordinator import app_turns, run_plan
from agent_tester.models import CaseResult, PlannedCase, Step, StepResult, TestPlan
from agent_tester.plan_checks import (
    autofix,
    check_plan,
    named_apps_in_text,
    split_multi_app_steps,
    text_for_app,
)
from agent_tester.run_state import RunState


# Generic pack: keys, labels and aliases only. No product-specific literals required in core.
PACK = SimpleNamespace(apps={
    "portal": {"label": "Customer portal", "aliases": ["portal", "customer portal"]},
    "crm": {"label": "CRM", "aliases": ["CRM"]},
    "web": {"label": "Storefront", "aliases": ["storefront"]},
    "admin": {"label": "Admin console", "aliases": ["admin console", "back office"]},
})


def _plan(*steps, cid="TC2"):
    return TestPlan(task_id=1, cases=[PlannedCase(
        id=cid, title="check values on both surfaces",
        steps=list(steps), expected="both surfaces checked")])


class AliasDetection(unittest.TestCase):
    def test_uses_keys_labels_and_aliases_not_hard_coded_names(self):
        text = "Compare the storefront total with the admin console total"
        self.assertEqual(named_apps_in_text(text, PACK), ["web", "admin"])
        # Without those aliases, and with keys that do not appear in the text, there is no match.
        bare = SimpleNamespace(apps={"web": {"label": "Web"}, "ops": {"label": "Operations"}})
        self.assertEqual(named_apps_in_text(text, bare), [])

    def test_tc2_like_text_names_portal_then_crm(self):
        text = "Check Declared Value and Shipment Protection on portal and CRM Detail"
        self.assertEqual(named_apps_in_text(text, PACK), ["portal", "crm"])
        self.assertEqual(text_for_app(text, "portal", PACK),
                         "Check Declared Value and Shipment Protection on portal")
        self.assertEqual(text_for_app(text, "crm", PACK),
                         "Check Declared Value and Shipment Protection on CRM Detail")


class SplitAndCheck(unittest.TestCase):
    def test_mixed_step_is_a_plan_issue_until_split(self):
        plan = _plan(Step(
            text="Check Declared Value and Shipment Protection on portal and CRM Detail",
            app="portal"))
        issues = check_plan(plan, pack=PACK)
        self.assertTrue(any("names more than one app" in i and "portal" in i and "crm" in i for i in issues), issues)
        # Without a pack, the rule does not fire (no app catalog).
        self.assertEqual(check_plan(plan), [])

    def test_autofix_splits_into_one_step_per_app(self):
        plan = _plan(Step(
            text="Check Declared Value and Shipment Protection on portal and CRM Detail",
            app="portal"))
        fixed = autofix(plan, pack=PACK)
        steps = fixed.cases[0].steps
        self.assertEqual([s.app for s in steps], ["portal", "crm"])
        self.assertIn("portal", steps[0].text.lower())
        self.assertNotIn("crm", steps[0].text.lower())
        self.assertIn("CRM", steps[1].text)
        self.assertNotIn("portal", steps[1].text.lower())
        self.assertTrue(steps[1].inferred)
        self.assertEqual(steps[1].inferred_reason, "step names two apps")
        self.assertEqual(steps[1].inferred_source, "plan check")
        self.assertFalse(any("names more than one app" in i for i in check_plan(fixed, pack=PACK)))
        # Idempotent.
        again = split_multi_app_steps(fixed, PACK)
        self.assertEqual([s.app for s in again.cases[0].steps], ["portal", "crm"])

    def test_already_single_app_steps_are_left_alone(self):
        plan = _plan(Step(text="Open the order on the portal", app="portal"),
                     Step(text="Open the same order in the CRM", app="crm"))
        fixed = autofix(plan, pack=PACK)
        self.assertEqual([s.app for s in fixed.cases[0].steps], ["portal", "crm"])
        self.assertEqual([s.text for s in fixed.cases[0].steps],
                         [s.text for s in plan.cases[0].steps])
        self.assertEqual(check_plan(fixed, pack=PACK), [])


class Tc2LikeTurns(unittest.TestCase):
    """End-to-end stub: a TC2-like mixed step becomes a portal turn and a CRM turn."""

    def test_split_plan_produces_portal_and_crm_turns(self):
        plan = _plan(Step(
            text="Check Declared Value and Shipment Protection on portal and CRM Detail",
            app="portal"))
        plan = autofix(plan, pack=PACK)
        self.assertEqual([app for app, _ in app_turns(plan.cases[0])], ["portal", "crm"])

        calls = []

        def tester(app, brief, state):
            calls.append((brief["case_id"], app, [s["n"] for s in brief["steps"]],
                          [s["text"] for s in brief["steps"]]))
            return StepResult(case_id=brief["case_id"], app=app,
                              steps_done=[s["n"] for s in brief["steps"]])

        def judge(brief, actions, results, state):
            return CaseResult(case_id=brief["case_id"], verdict="PASS")

        tmp = tempfile.TemporaryDirectory()
        try:
            res = run_plan(plan, RunState(Path(tmp.name) / "run"),
                           {"portal": tester, "crm": tester}, judge)
        finally:
            tmp.cleanup()
        self.assertEqual([c[1] for c in calls], ["portal", "crm"])
        self.assertEqual(calls[0][2], [1])
        self.assertEqual(calls[1][2], [2])
        self.assertIn("portal", calls[0][3][0].lower())
        self.assertNotIn("crm", calls[0][3][0].lower())
        self.assertIn("CRM", calls[1][3][0])
        self.assertEqual(res["TC2"].verdict, "PASS")


if __name__ == "__main__":
    unittest.main()
