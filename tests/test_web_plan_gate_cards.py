"""Plan cases as cards at the plan gate: the structured `gate` field of the run detail and the page that shows it."""
import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_tester.models import PlannedCase, Step, TestPlan
from agent_tester.web import server as W
from agent_tester.web.plan_gate_view import MAX_CASES, MAX_TEXT, plan_gate_view

INDEX = (Path(__file__).resolve().parents[1] / "agent_tester" / "web" / "index.html").read_text()
SCRIPTS = "\n".join(re.findall(r"<script>(.*?)</script>", INDEX, re.S))


def make_plan():
    return TestPlan(task_id=186160, env="staging", cases_source="generated", data_to_create=["a draft order"],
                    preapprovable_actions=["create_draft"], global_conflicts=["TC1 and TC2 edit the same record"], cases=[
        PlannedCase(id="TC1", title="Totals match", area="checkout", preconditions=["a customer exists"],
                    steps=[Step(text="Open the cart", app="portal"),
                           Step(text="Add a line", app="portal", changes_data=True, inferred=True,
                                inferred_reason="the ticket implies it")],
                    expected="The total is 12.00", expected_source='description: "total is 12.00"'),
        PlannedCase(id="TC2", title="Second", generated=True, depends_on=["TC1"], open_question="Which currency?",
                    steps=[Step(text="Pay", costs_money=True, irreversible=True)])]).model_dump(mode="json")


class View(unittest.TestCase):
    def test_every_case_becomes_a_card_with_its_fields(self):
        g = plan_gate_view(make_plan())
        self.assertEqual([c["id"] for c in g["cases"]], ["TC1", "TC2"])
        self.assertEqual((g["env"], g["generated"], g["total"]), ("staging", True, 2))
        c1, c2 = g["cases"]
        self.assertEqual(c1["title"], "Totals match")
        self.assertEqual(c1["expected"], "The total is 12.00")
        self.assertEqual(c1["preconditions"], ["a customer exists"])
        self.assertEqual([s["text"] for s in c1["steps"]], ["Open the cart", "Add a line"])
        self.assertTrue(c1["steps"][1]["changes_data"] and c1["steps"][1]["inferred"])
        self.assertEqual(c1["steps"][1]["inferred_reason"], "the ticket implies it")
        self.assertNotIn("changes_data", c1["steps"][0])
        self.assertTrue(c2["steps"][0]["costs_money"] and c2["steps"][0]["irreversible"])
        self.assertEqual((c2["depends_on"], c2["open_question"], c2["generated"]), (["TC1"], "Which currency?", True))
        self.assertEqual(g["data_to_create"], ["a draft order"])
        self.assertEqual(g["preapprovable_actions"], ["create_draft"])

    def test_priority_and_tags_show_only_when_the_plan_has_them(self):
        p = make_plan()
        self.assertNotIn("priority", plan_gate_view(p)["cases"][0])
        self.assertNotIn("tags", plan_gate_view(p)["cases"][0])
        p["cases"][0].update(priority="High", tags=["smoke", "", 5])
        c = plan_gate_view(p)["cases"][0]
        self.assertEqual((c["priority"], c["tags"]), ("High", ["smoke", "5"]))

    def test_nothing_to_list_gives_none(self):
        for plan in (None, {}, [], "x", {"cases": []}, {"cases": "TC1"}, {"cases": [None, 3, {"title": "no id"}]}):
            self.assertIsNone(plan_gate_view(plan), plan)

    def test_wrong_types_are_dropped_not_raised(self):
        g = plan_gate_view({"task_id": ["x"], "env": {"a": 1}, "global_conflicts": "one", "data_to_create": {"a": 1},
                            "cases": [{"id": "TC1", "title": ["t"], "steps": "open", "expected": {"x": 1},
                                       "preconditions": 7, "depends_on": None, "conflicts": [None, "c"],
                                       "type": ["ui"]},
                                      {"id": "TC2", "steps": ["a string step", {"text": ""}, 5, {"text": "ok", "app": 3}]}]})
        self.assertEqual(g["task"], "")
        self.assertEqual(g["env"], "")
        self.assertEqual(g["global_conflicts"], ["one"])
        self.assertEqual(g["data_to_create"], [])
        c1, c2 = g["cases"]
        self.assertEqual((c1["title"], c1["steps"], c1["expected"], c1["preconditions"], c1["conflicts"], c1["type"]),
                         ("TC1", [], "", ["7"], ["c"], ""))
        self.assertEqual([s["text"] for s in c2["steps"]], ["a string step", "ok"])
        self.assertTrue(all(not isinstance(v, (dict,)) for v in c2.values()))
        json.dumps(g)

    def test_text_and_list_sizes_are_bounded(self):
        plan = {"cases": [{"id": f"TC{i}", "title": "t", "expected": "x" * (MAX_TEXT * 3)} for i in range(MAX_CASES + 30)]}
        g = plan_gate_view(plan)
        self.assertEqual((len(g["cases"]), g["total"]), (MAX_CASES, MAX_CASES + 30))
        self.assertLessEqual(len(g["cases"][0]["expected"]), MAX_TEXT)

    def test_text_is_data_not_markup(self):
        g = plan_gate_view({"cases": [{"id": "TC1", "title": "<img src=x onerror=alert(1)>"}]})
        self.assertEqual(g["cases"][0]["title"], "<img src=x onerror=alert(1)>")      # escaped by the page, not here


class RunDetail(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.run = self.tmp / "186160-20261210-100000"
        self.run.mkdir()

    def detail(self, state, live):
        (self.run / "state.json").write_text(json.dumps(state))
        with mock.patch.object(W, "RUNS", self.tmp), mock.patch.object(W, "_live", return_value=live):
            return W.run_detail(self.run)

    def gate_state(self, **extra):
        return {"status": "running", "plan": make_plan(),
                "checkpoints": [{"at": 1, "label": "plan drafted: waiting at the plan gate"}], **extra}

    def test_gate_is_listed_while_the_run_waits_at_the_plan_gate(self):
        d = self.detail(self.gate_state(), True)
        self.assertEqual(d["summary"]["phase"], "plan_gate")
        self.assertEqual([c["id"] for c in d["gate"]["cases"]], ["TC1", "TC2"])
        self.assertEqual(d["plan"]["cases"][0]["id"], "TC1")          # the full plan is still there

    def test_gate_is_gone_once_approved_testing_or_idle(self):
        self.assertIsNone(self.detail(self.gate_state(approved=True), True)["gate"])
        self.assertIsNone(self.detail(self.gate_state(results={"TC1": {"verdict": "PASS"}}), True)["gate"])
        self.assertIsNone(self.detail(self.gate_state(), False)["gate"])          # stopped: not waiting for an answer
        self.assertIsNone(self.detail({"status": "running"}, True)["gate"])      # nothing drafted yet

    def test_a_plan_without_readable_cases_gives_no_gate(self):
        s = self.gate_state()
        s["plan"] = {"task_id": 1, "cases": []}
        self.assertIsNone(self.detail(s, True)["gate"])


class Page(unittest.TestCase):
    def test_gate_region_sits_under_the_question_bar_and_above_the_tabs(self):
        a, g, t = (INDEX.index(x) for x in ('id="askPin"', 'id="gatePlan"', 'id="tabBar"'))
        self.assertLess(a, g)
        self.assertLess(g, t)
        self.assertIn('<section id="gatePlan" class="gateplan" aria-labelledby="gatePlanH" hidden>', INDEX)

    def test_cards_are_keyboard_reachable_details_and_all_text_is_escaped(self):
        self.assertIn('<details class="pcase" open><summary>', SCRIPTS)
        body = SCRIPTS[SCRIPTS.index("function gateCaseHtml"):SCRIPTS.index("function gateFold")]
        for field in ("c.id", "c.title", "c.expected", "c.expected_source", "c.open_question", "st.text", "st.app",
                      "c.skip_reason", "g.env", "t"):
            self.assertIn(f"esc({field})", body, field)
        self.assertNotRegex(body, r"\$\{(?:c|st|g)\.[a-z_]+\}")                    # no raw field in a template
        self.assertIn("gateFold(true)", body)
        self.assertIn("gateFold(false)", body)

    def test_console_is_a_focusable_region_so_the_gate_view_passes_axe(self):
        self.assertIn('<pre class="console" id="console" tabindex="0" role="region" aria-label="Agent console"></pre>', INDEX)

    def test_case_type_label_lookup_ignores_inherited_names(self):
        self.assertIn("Object.prototype.hasOwnProperty.call(GTYPE,c.type)", SCRIPTS)

    def test_render_shows_the_gate_and_hides_it_when_there_are_no_cases(self):
        self.assertIn("function render(d){const res=d.results||{};gateShow(d);", SCRIPTS)
        self.assertIn("function gateShow(d){", SCRIPTS)
        self.assertIn("el.hidden=!h", SCRIPTS)
        self.assertIn("if(!g||!Array.isArray(g.cases)||!g.cases.length)return '';", SCRIPTS)

    def test_approving_and_declining_are_unchanged(self):
        self.assertIn('<button class="dan" onclick="decide(\'n\')">Decline</button><button class="pri" onclick="decide(\'y\')">Approve</button>', SCRIPTS)
        self.assertIn("async function decide(v){try{await api(`/api/jobs/${job.id}/input`,{text:v})}", SCRIPTS)
        self.assertNotIn("decide(", SCRIPTS[SCRIPTS.index("function gateCaseHtml"):SCRIPTS.index("function gateFold")])

    def test_the_gate_is_read_only_no_new_post_route(self):
        src = (Path(__file__).resolve().parents[1] / "agent_tester" / "web" / "plan_gate_view.py").read_text()
        self.assertNotIn("open(", src)
        self.assertNotIn("subprocess", src)


if __name__ == "__main__":
    unittest.main()
