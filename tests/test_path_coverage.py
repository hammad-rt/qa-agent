import os
import unittest
from unittest import mock

from agent_tester import casegen
from agent_tester.agents import planner
from agent_tester.models import PlannedCase, Step, TestPlan

TASK = "Switching the currency recalculates the cost and its USD companion. A Change panel opens from an edit link. Mobile layout follows the design. The form has fields."


def plan(*texts):
    return TestPlan(task_id=1, cases=[PlannedCase(id=f"G{i}", title=t, expected="x", generated=True, steps=[Step(text=t)])
                                      for i, t in enumerate(texts, 1)])


class PathNotes(unittest.TestCase):
    def test_thin_plan_gets_each_missing_path_hint_up_to_the_cap(self):
        notes = casegen.coverage_notes(plan("Happy path"), TASK)
        self.assertEqual(len([n for n in notes if "invalid" not in n]), 4)

    def test_covered_paths_get_no_hint(self):
        p = plan("Switch currency, switch back, re-save, reopen and compare", "Cost and USD companion agree on each screen",
                 "Change panel floats over the page, nothing pushes down", "Mobile 375 width", "Form hover and focus, tab order",
                 "Invalid input is rejected")
        self.assertEqual(casegen.coverage_notes(p, TASK), [])

    def test_task_that_does_not_touch_a_path_gets_no_hint(self):
        self.assertEqual(casegen.path_notes(plan("x"), "Rename the report"), [])

    def test_off_switch_keeps_old_notes(self):
        with mock.patch.dict(os.environ, {"TESTER_CHECKLISTS": "0"}):
            notes = casegen.coverage_notes(plan("Happy path"), TASK)
        self.assertEqual(notes, ["no case checks invalid or missing input"])

    def test_generation_ask_has_rules_and_matching_checklists_only(self):
        text = planner._gen_text("Switching the currency recalculates the total")
        self.assertIn("THIS TASK HAS NO TEST CASES", text)
        self.assertIn("Round trip and re-entry", text)
        self.assertNotIn("Cross-browser", text)
        with mock.patch.dict(os.environ, {"TESTER_CHECKLISTS": "0"}):
            self.assertNotIn("Checklists that fit", planner._gen_text("currency total"))


if __name__ == "__main__":
    unittest.main()
