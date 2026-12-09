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


class QaPassOn71(unittest.TestCase):
    """Fixes from the UI QA pass on #71 (report-pr71.md)."""

    def test_new_question_reaches_the_user_whatever_run_is_current(self):     # UI-28
        self.assertIn("const fresh=j.waiting&&followed!==j.prompt;if(fresh){followed=j.prompt;if(document.body.dataset.view==='home')", SCRIPTS)
        self.assertIn('id="askNote"', INDEX)
        self.assertIn("function goToAsk()", SCRIPTS)

    def test_dialog_focus_returns_to_the_run_menu_button(self):               # UI-26
        self.assertIn("focusBack(prev,o.returnTo)", SCRIPTS)
        self.assertIn('.rmore`);if(focusable(b))', SCRIPTS)
        self.assertIn("runFocusRestore(fk)", SCRIPTS)

    def test_run_card_has_no_role_and_menu_keys(self):                        # UI-05 / UI-06
        card = SCRIPTS[SCRIPTS.index("function runCardHtml"):SCRIPTS.index("async function loadRuns")]
        self.assertNotIn('role="button"', card)
        self.assertIn("e.key==='ArrowDown'||e.key==='ArrowUp'", SCRIPTS)

    def test_phone_home_has_a_main_landmark(self):                            # UI-30
        self.assertIn("w.setAttribute('role','main')", SCRIPTS)                # UI-32: on the wrapper, not the <aside>
        self.assertIn("a.setAttribute('role','none')", SCRIPTS)
        self.assertIn('<aside id="sideCol" aria-label="New run and runs"><div id="sideMain"', INDEX)

    def test_start_busy_keeps_focus(self):                                    # UI-11
        start = SCRIPTS[SCRIPTS.index("async function start(dry)"):SCRIPTS.index("async function rerun(")]
        self.assertNotIn(".disabled=true", start)
        self.assertIn("b.setAttribute('aria-busy','true')", SCRIPTS)


class PhaseBadge(unittest.TestCase):
    def test_badge_leaves_the_plan_gate_once_testing(self):
        from agent_tester.web import server as W
        gate = {"status": "running", "plan": {"cases": [{"id": "TC1"}]},
                "checkpoints": [{"label": "plan drafted: waiting at the plan gate"}]}
        self.assertEqual(W.run_phase(gate, True), "plan_gate")
        self.assertEqual(W.run_phase({**gate, "approved": True}, True), "testing")
        self.assertEqual(W.run_phase({**gate, "results": {"TC1": {"verdict": "PASS"}}}, True), "testing")
        self.assertEqual(W.run_phase({**gate, "queue": [{"case_id": "TC1", "status": "running"}]}, True), "testing")

    def test_approval_is_saved_before_the_health_checks(self):
        src = (Path(__file__).resolve().parents[1] / "agent_tester" / "main.py").read_text()
        i = src.index('state.data["approved"], state.data["preapproved"] = True, pre')
        self.assertLess(src.index("state.save()", i), src.index("return _execute(", i))
