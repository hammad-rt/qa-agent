import os
import unittest
from pathlib import Path
from unittest import mock

from agent_tester.facts_pick import checklists, core_checklists

CORE = Path(__file__).resolve().parents[1] / "core"
TEXT = (CORE / "qa-checklists.md").read_text()


class CoreChecklists(unittest.TestCase):
    def test_round_trip_case_gets_round_trip_and_follow_the_number(self):
        out = checklists(TEXT, "Switch currency, change quantity, save, reopen and compare the total")
        self.assertIn("## Round trip and re-entry", out)
        self.assertIn("## Follow the number", out)
        self.assertNotIn("Triggers:", out)

    def test_panel_case_gets_overlay_and_states_the_rule(self):
        out = checklists(TEXT, "Open the change panel from the edit link")
        self.assertIn("## Overlay, not reflow", out)
        self.assertIn("the ticket and design win", out)

    def test_unrelated_case_gets_nothing_and_limit_holds(self):
        self.assertEqual(checklists(TEXT, "zzz qqq"), "")
        every = "currency form button responsive dropdown load browser flow total"
        self.assertLessEqual(len(checklists(TEXT, every, limit=1500)), 1500)

    def test_every_section_has_triggers_and_no_project_identity(self):
        from agent_tester.facts_pick import sections
        for head, body in sections(TEXT):
            self.assertIn("Triggers:", body, head)
        for bad in ("savostore", "http", "@", "#18"):
            self.assertNotIn(bad, TEXT.lower())

    def test_off_switch(self):
        with mock.patch.dict(os.environ, {"TESTER_CHECKLISTS": "0"}):
            self.assertEqual(core_checklists("currency total save"), "")
        with mock.patch.dict(os.environ, {"TESTER_CHECKLISTS": "1"}):
            self.assertTrue(core_checklists("currency total save"))

    def test_core_spec_and_prompts_carry_the_knowledge_rules(self):
        spec = (CORE / "core-testing-spec.md").read_text()
        self.assertIn("Acceptance wins over notes", spec)
        self.assertIn("map, not an oracle", spec)
        from agent_tester.agents import prompts
        tester = " ".join(prompts.TESTER.split())
        self.assertIn("not the expected result", tester)
        self.assertIn("contradicts the ticket or design", tester)
        self.assertIn("the task or design wins", " ".join(prompts.JUDGE.split()))


if __name__ == "__main__":
    unittest.main()
