"""PR-5 run views: pinned question bar, guidance labels, deep links, run cards, stepper, home pane."""
import re
import unittest
from pathlib import Path

INDEX = (Path(__file__).resolve().parents[1] / "agent_tester" / "web" / "index.html").read_text()
SCRIPTS = "\n".join(re.findall(r"<script>(.*?)</script>", INDEX, re.S))


class RunViews(unittest.TestCase):
    def test_question_bar_is_pinned_above_the_tabs(self):
        pin = INDEX.index('<div id="askPin"')
        self.assertLess(pin, INDEX.index('id="tabBar"'))
        live = INDEX.index('<div id="live"')
        self.assertLess(pin, live)
        self.assertEqual(INDEX.count('id="askBox"'), 1)          # one box, outside every tab panel
        self.assertEqual(SCRIPTS.count("Waiting for your answer"), 2)
        self.assertIn("&&!$('#askBox').innerHTML)p.scrollTop", SCRIPTS)   # follow-live pauses for a question

    def test_guidance_labels(self):
        self.assertIn("Applies to the next run.", SCRIPTS)
        self.assertIn("Sent to the live run.", SCRIPTS)
        self.assertIn("Open a run to send guidance.", SCRIPTS)
        self.assertIn("$('#guideIn').disabled=off", SCRIPTS)

    def test_deep_links(self):
        self.assertIn("addEventListener('hashchange'", SCRIPTS)
        self.assertIn("history.replaceState", SCRIPTS)

    def test_run_card_has_no_nested_interactive_role(self):
        card = re.search(r"function runCardHtml\(r\)\{.*?\n", SCRIPTS, re.S).group(0)
        nxt = SCRIPTS[SCRIPTS.index(card):SCRIPTS.index("async function loadRuns")]
        self.assertNotIn('role="button"', nxt)
        self.assertIn('class="ropen"', nxt)
        self.assertIn('aria-label="Select run #', nxt)
        self.assertIn("runMenuKey(event,this.parentElement.querySelector('.rmore'))", nxt)

    def test_toolbar_stepper_home(self):
        for needle in ("Re-run same plan", "Re-run not passed", "Re-plan from ticket", 'id="stepper"', "aria-current=\"step\"",
                       'id="homePane"', "Which ticket should I test?", "Advanced options: scope, case ids, cases file, show browser",
                       "This run stopped before it had a plan", "Nothing here yet", 'class="skel"'):
            self.assertIn(needle, INDEX, needle)


if __name__ == "__main__":
    unittest.main()
