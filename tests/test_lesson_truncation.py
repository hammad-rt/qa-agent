"""PR 7: nothing from stuck/failed runs reaches the pack; passed paths are cut where they diverged;
save guards (shapes, provenance, contradictions, confirmed bugs, login field names)."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agent_tester import coordinator as C
from agent_tester import learned, lessons
from agent_tester.coordinator import run_plan
from agent_tester.memory.service import Memory
from agent_tester.memory.store import MemoryStore, UnsafeMemory
from agent_tester.models import CaseResult, PlannedCase, Step, StepResult, TestPlan
from agent_tester.run_state import RunState


def act(tool, app="portal", n=None, outcome="ok", deviation=None, inferred=False, approval="not_needed", **args):
    if tool == "mark_step":
        args = {"n": n}
    return {"case_id": "TC3", "app": app, "tool": tool, "args": args, "outcome": outcome,
            "deviation": deviation, "inferred": inferred, "approval": approval, "plan_step": (n or 1) - 1}


def tc3_actions():
    """Run-185929 shape: login, open the order, edit details (steps 1-2 clean), then step 3 loops and stops."""
    a = [act("browser_navigate", url="https://host.example.com/orders"), act("browser_click", element="Orders"),
         act("mark_step", n=1),
         act("browser_click", element="Open order"), act("browser_click", element="Edit Order Details"),
         act("mark_step", n=2)]
    a += [act("browser_snapshot") for _ in range(3)]
    a += [act("explore", outcome="explore", tried=["click:e1"]), act("browser_snapshot", outcome="stop")]
    return a


class Align(unittest.TestCase):
    def test_tc3_keeps_clean_prefix_only(self):
        al = lessons.align_path([1, 2, 3], tc3_actions())
        self.assertEqual((al.reached, al.total, al.diverged_at), (2, 3, 3))
        self.assertIn("not reached", al.why)
        self.assertEqual([a["args"].get("element") for a in al.actions if a["tool"] == "browser_click"],
                         ["Orders", "Open order", "Edit Order Details"])
        self.assertNotIn("explore", [a["tool"] for a in al.actions])      # nothing from the loop
        self.assertFalse(al.full)

    def test_pass_is_full_path(self):
        a = [act("browser_click", element="A"), act("mark_step", n=1), act("browser_click", element="B"), act("mark_step", n=2)]
        al = lessons.align_path([1, 2], a)
        self.assertTrue(al.full)
        self.assertEqual((al.reached, al.total), (2, 2))

    def test_off_by_one_plan_step_is_ignored(self):
        a = [act("browser_click", element="open order"), act("mark_step", n=2), act("browser_click", element="later")]
        al = lessons.align_path([2, 3], a)          # plan_step on the rows is k-1; segments come from mark_step rows
        self.assertEqual(al.reached, 1)
        self.assertEqual([x["args"]["element"] for x in al.actions], ["open order"])
        self.assertEqual(al.diverged_at, 3)

    def test_denied_cross_app_step_is_a_divergence(self):          # TC2 shape
        a = [act("browser_click", element="A"), act("mark_step", n=1),
             act("browser_navigate", url="https://crm.example.com/x", approval="denied", outcome="not the crm turn"),
             act("mark_step", n=2)]
        al = lessons.align_path([1, 2], a)
        self.assertEqual((al.reached, al.diverged_at), (1, 2))
        self.assertIn("denied", al.why)

    def test_deviation_or_inferred_mark_is_unclean(self):
        a = [act("browser_click", element="A"), act("mark_step", n=1, deviation="did it another way")]
        self.assertEqual(lessons.align_path([1], a).reached, 0)
        a = [act("browser_click", element="A"), act("mark_step", n=1, inferred=True)]
        self.assertEqual(lessons.align_path([1], a).reached, 0)


class Shapes(unittest.TestCase):
    def test_refused_shapes(self):
        for t in ("login as bob@corp.com", "see https://staging.example.com/x", "api.shop.example.com failed",
                  "order A1186 stuck", "password: Hunter22!x", "token=abcd1234efgh", "on 10.0.0.5:8080", "localhost:4220",
                  "key sk-abcdefghijklmnop1234", "Zm9vYmFyYmF6cXV4cXV1eEZvb0JhclF1eDEyMw1234567890"):
            self.assertIsNotNone(lessons.refuse_reason(t), t)

    def test_ordinary_lessons_pass(self):
        for t in ("Route: open /shipping-only -> click 'Edit Order Details' (2026-12-03, TC1 PASS)",
                  "Behaviour: Save with 12.5 shows no message; the old value is back after a reload.",
                  "click 'Password' -> click 'Sign in'", "Password: field is on the second tab"):
            self.assertIsNone(lessons.refuse_reason(t), t)

    def test_learned_add_refuses(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertFalse(learned.add(Path(d), "a", "crm", "Behaviour: user a.b@corp.com can edit (2026-12-03, T1)"))
            self.assertFalse(learned.add(Path(d), "a", "crm", "Route: open order A1186 -> click 'Save' (2026-12-03, T1)"))
            self.assertFalse((Path(d) / "learned.md").exists())
            self.assertTrue(learned.add(Path(d), "a", "crm", "Route: open /x -> click 'Save' (2026-12-03, T1)"))

    def test_memory_refuses_but_resources_still_work(self):
        with tempfile.TemporaryDirectory() as d:
            st = MemoryStore(Path(d) / "m.db")
            with self.assertRaises(UnsafeMemory):
                st.add("lesson", "project:x", "use admin@corp.com with password: Zx9!zzzzz", "t")
            with self.assertRaises(UnsafeMemory):
                st.add("recipe", "project:x", "open https://staging.example.com/a", "t")
            self.assertTrue(st.add("resource", "project:x", "account = someone", "t", key="account", value_or_ref="someone"))

    @mock.patch.dict("os.environ", {"LOGIN_LEARN": "1"})
    def test_login_fields_names_only(self):
        from agent_tester.helpers.core import login_form as LF
        with tempfile.TemporaryDirectory() as d:
            ctx = SimpleNamespace(pack=SimpleNamespace(root=d), app="portal")
            LF._save_learned(ctx, {"user": "email", "password": "password", "submit": "Sign in"})
            p = Path(d) / "learned_logins.json"
            self.assertEqual(json.loads(p.read_text())["portal"]["user"], "email")
            LF._save_learned(ctx, {"user": "someone@corp.com", "password": "Hunter22!xyz", "submit": "Enter"})
            self.assertEqual(json.loads(p.read_text())["portal"]["user"], "email")           # refused, file unchanged
            p.write_text(json.dumps({"crm": {"user": "bob@corp.com", "password": "Hunter22!xyz"},
                                     "portal": {"user": "email", "password": "password", "submit": "Sign in"}}))
            LF._save_learned(ctx, {"user": "username", "password": "pass", "submit": "Enter"})
            data = json.loads(p.read_text())
            self.assertNotIn("crm", data)                                                    # old bad entry dropped
            self.assertEqual(data["portal"]["user"], "username")


    @mock.patch.dict("os.environ", {"LOGIN_LEARN": "1", "PORTAL_PW_T": "Kestrel4Blue"})
    def test_login_values_that_are_real_logins_are_refused_and_dropped(self):
        """A plain username and password (no @, no symbols) pass the shape check, so they are compared with the
        logins this run knows: the typed ones and the pack's accounts."""
        from agent_tester.helpers.core import login_form as LF
        with tempfile.TemporaryDirectory() as d:
            pack = SimpleNamespace(root=d, config={"apps": {"portal": {"accounts": {
                "buyer": {"username": "Sidney07Test", "password_env": "PORTAL_PW_T"}}}}})
            p = Path(d) / "learned_logins.json"
            ctx = SimpleNamespace(pack=pack, app="crm", state=None)
            p.write_text(json.dumps({"portal": {"user": "Sidney07Test", "password": "Kestrel4Blue", "submit": "Log In"}}))
            LF._save_learned(ctx, {"user": "user_name", "password": "username_password", "submit": "Log In"},
                             typed=("crmuser", "crm-pass-1"))
            data = json.loads(p.read_text())
            self.assertNotIn("portal", data)                       # old entry with the real login is dropped
            self.assertEqual(data["crm"]["user"], "user_name")
            LF._save_learned(ctx, {"user": "crmuser", "password": "pw", "submit": "Log In"}, typed=("crmuser", "x"))
            self.assertEqual(json.loads(p.read_text())["crm"]["user"], "user_name")   # typed username refused


class Tags(unittest.TestCase):
    def test_tags_round_trip_and_dedupe(self):
        prov = {"run": "185929-1", "ticket": "185929", "env": "staging", "deploy": "confirmed"}
        tg = lessons.tag_string(prov, steps=["Open the editable order", "Edit Tracking"], reached=(2, 3))
        self.assertEqual(lessons.parse_tags(tg)["reached"], "2/3")
        self.assertEqual(lessons.parse_tags(tg)["env"], "staging")
        with tempfile.TemporaryDirectory() as d:
            l1 = f"Route: open /a -> click 'B' {tg} (2026-12-03, TC1 PASS)"
            l2 = l1.replace("185929-1", "999-2")
            self.assertTrue(learned.add(Path(d), "a", "portal", l1))
            self.assertFalse(learned.add(Path(d), "a", "portal", l2))                        # same route, other run: dup
            self.assertEqual(learned.read(Path(d), "a", "portal"), ["Route: open /a -> click 'B' (2026-12-03, TC1 PASS)"])

    def test_provenance_from_state(self):
        with tempfile.TemporaryDirectory() as d:
            st = RunState(Path(d) / "185929-20261203")
            st.set_plan(TestPlan(task_id=185929, env="staging", cases=[PlannedCase(id="TC1", title="t")]))
            self.assertEqual(lessons.provenance(st)["deploy"], "unknown")
            st.data["preflight"] = {"findings": [{"kind": "deploy", "severity": "ok", "text": "deploy marker matched"}]}
            p = lessons.provenance(st, "TC1")
            self.assertEqual((p["env"], p["ticket"], p["deploy"], p["run"]), ("staging", "185929", "confirmed", "185929-20261203"))
            st.data["preflight"]["findings"][0]["severity"] = "warn"
            self.assertEqual(lessons.provenance(st)["deploy"], "unconfirmed")

    def test_load_alignment_skips_stale_steps_and_loads_untagged(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "learned.md").write_text(
                "# x\n\n## t:portal\n"
                "- Route: open /a -> click 'Old' [steps: refund wallet balance statement] (2026-12-03, T1 PASS)\n"
                "- Route: open /b -> click 'New' [steps: open editable order edit tracking] (2026-12-03, T2 PASS)\n"
                "- Route: open /c (2026-10-14, T0 reached)\n")
            skipped: list[str] = []
            got = learned.read(Path(d), "t", "portal", "Edit tracking rows",
                               steps=["Open the editable order", "Edit Tracking and remove rows"], skipped=skipped)
            self.assertEqual([g.split(" -> ")[0] for g in got], ["Route: open /b", "Route: open /c (2026-10-14, T0 reached)"])
            self.assertEqual(len(skipped), 1)
            self.assertIn("Old", skipped[0])


class Contradictions(unittest.TestCase):
    P1 = {"run": "r1", "env": "staging", "deploy": "confirmed"}

    def test_unit(self):
        a = "Behaviour: Protection cost updates live while typing the parcel value."
        b = "Behaviour: Protection cost does not update live while typing the parcel value; only after reload."
        self.assertTrue(lessons.contradicts(a, b))
        self.assertFalse(lessons.contradicts(a, "Behaviour: the Orders list has a Print button."))
        self.assertFalse(lessons.contradicts(a, a))
        self.assertTrue(lessons.same_conditions(self.P1, dict(self.P1, run="r2")))
        self.assertFalse(lessons.same_conditions(self.P1, dict(self.P1, env="preprod")))
        self.assertFalse(lessons.same_conditions(self.P1, dict(self.P1, deploy="unconfirmed")))
        self.assertFalse(lessons.same_conditions(self.P1, {"env": "unknown", "deploy": "unknown"}))

    def test_learned_same_conditions_retires_old(self):
        with tempfile.TemporaryDirectory() as d:
            t1 = lessons.tag_string(self.P1)
            t2 = lessons.tag_string(dict(self.P1, run="r2"))
            learned.record_behaviour(Path(d), "a", "portal", "Protection cost updates live while typing the parcel value", "TC1", t1)
            learned.record_behaviour(Path(d), "a", "portal",
                                     "Protection cost does not update live while typing the parcel value only after reload", "TC2", t2)
            text = (Path(d) / "learned.md").read_text()
            self.assertIn("[retired: replaced by run r2]", text)
            got = learned.read(Path(d), "a", "portal")
            self.assertEqual(len(got), 1)
            self.assertIn("does not update", got[0])

    def test_learned_other_environment_keeps_both_and_flags(self):
        with tempfile.TemporaryDirectory() as d:
            learned.record_behaviour(Path(d), "a", "portal", "Protection cost updates live while typing the parcel value", "TC1",
                                     lessons.tag_string(self.P1))
            learned.record_behaviour(Path(d), "a", "portal",
                                     "Protection cost does not update live while typing the parcel value only after reload", "TC2",
                                     lessons.tag_string(dict(self.P1, run="r2", env="preprod", deploy="unconfirmed")))
            got = learned.read(Path(d), "a", "portal")
            self.assertEqual(len(got), 2)
            self.assertTrue(all("conflicts with another lesson" in g for g in got))

    def test_memory_settle(self):
        with tempfile.TemporaryDirectory() as d:
            mem = Memory(MemoryStore(Path(d) / "m.db"), "x")
            mem.context = {"env": "staging", "deploy": "confirmed"}
            a = mem.propose("lesson", "Protection cost updates live while typing the parcel value", area="p")
            mem.approve([a])
            b = mem.propose("lesson", "Protection cost does not update live while typing the parcel value only after reload", area="p")
            mem.approve([b])
            self.assertEqual(mem.store.get(a)["status"], "retired")
            self.assertEqual(mem.store.get(b)["env_label"], "staging")
            # different environment: both stay active and point at each other
            mem.context = {"env": "preprod", "deploy": "unconfirmed"}
            c = mem.propose("lesson", "Protection cost updates live while typing the parcel value on the form", area="p")
            mem.approve([c])
            self.assertEqual(mem.store.get(b)["status"], "active")
            self.assertEqual((mem.store.get(b)["conflict_with"], mem.store.get(c)["conflict_with"]), (c, b))
            self.assertIn("verify", mem.as_prompt([mem.store.get(b)]))


class OpenBugs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mem = Memory(MemoryStore(Path(self.tmp.name) / "m.db"), "x")
        self.mem.context = {"env": "staging", "deploy": "unknown"}

    def tearDown(self):
        self.tmp.cleanup()

    def fail(self, **kw):
        return CaseResult(case_id="TC1", verdict="FAIL", expected="$40", actual="shows $34 total", evidence=["tc1.png"], **kw)

    def test_no_evidence_saves_nothing(self):
        r = CaseResult(case_id="TC1", verdict="FAIL", expected="$40", actual="$34")
        self.assertEqual(self.mem.record_open_bugs([r], "run1", 7), [])
        self.assertEqual(self.mem.store.query(self.mem.scopes, ["open_bug_found"], statuses=("active", "needs_recheck", "proposed")), [])

    def test_first_sighting_is_kept_aside_then_confirmed_by_a_later_failure(self):
        self.assertEqual(self.mem.record_open_bugs([self.fail()], "run1", 7), [])
        self.assertEqual(self.mem.preload(), [])                                    # not in any prompt
        cands = self.mem.store.query(self.mem.scopes, ["open_bug_found"], statuses=("needs_recheck",))
        self.assertEqual(len(cands), 1)
        ids = self.mem.record_open_bugs([self.fail()], "run2", 7)                   # same failure, later run
        self.assertEqual(ids, [cands[0]["id"]])
        self.assertEqual(self.mem.store.get(ids[0])["status"], "active")

    def test_reproduced_in_run_saves_directly_with_provenance(self):
        ids = self.mem.record_open_bugs([self.fail(reproduced=True)], "run1", 7)
        row = self.mem.store.get(ids[0])
        self.assertEqual((row["status"], row["linked_issue"], row["evidence"], row["env_label"]), ("active", 7, "run1", "staging"))

    def test_order_number_is_masked_and_email_is_dropped(self):
        r = CaseResult(case_id="TC1", verdict="FAIL", expected="x", actual="order A1186 shows 5", evidence=["a.png"], reproduced=True)
        ids = self.mem.record_open_bugs([r], "run1", 7)                 # the finding is kept, the order number is not
        self.assertEqual(len(ids), 1)
        self.assertNotIn("A1186", self.mem.store.get(ids[0])["text"])
        r2 = CaseResult(case_id="TC2", verdict="FAIL", expected="x", actual="mail went to bob@corp.com", evidence=["a.png"],
                        reproduced=True)
        self.assertEqual(self.mem.record_open_bugs([r2], "run1", 7), [])

    def test_mark_reproduced(self):
        with tempfile.TemporaryDirectory() as d:
            st = RunState(Path(d) / "run")
            st.data["previous_attempts"] = {"TC1": [{"verdict": "FAIL", "actual": "shows $34 total"}]}
            r = self.fail()
            C._mark_reproduced(st, r)
            self.assertTrue(r.reproduced)
            r2 = CaseResult(case_id="TC1", verdict="FAIL", actual="blank page appeared", evidence=["a.png"])
            C._mark_reproduced(st, r2)
            self.assertFalse(r2.reproduced)


class Gate(unittest.TestCase):
    """run_plan end to end with stub tester/judge and a real pack dir: what reaches learned.md."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "pack"
        self.root.mkdir()
        self.state = RunState(Path(self.tmp.name) / "run")
        self.state.data["pack_root"] = str(self.root)
        self.plan = TestPlan(task_id=185929, env="staging", cases=[PlannedCase(
            id="TC3", title="Edit tracking", area="tracking",
            steps=[Step(text="Open the order list", app="portal"), Step(text="Open the editable order", app="portal"),
                   Step(text="Remove every editable tracking row", app="portal")])])
        self.state.set_plan(self.plan)

    def tearDown(self):
        self.tmp.cleanup()

    def mk_tester(self, stuck: bool):
        def t(app, brief, state):
            for a in tc3_actions() if stuck else [
                    act("browser_click", element="Orders"), act("mark_step", n=1), act("browser_click", element="Open order"),
                    act("mark_step", n=2), act("browser_click", element="Remove row"), act("mark_step", n=3)]:
                a = dict(a, case_id=brief["case_id"])
                state.log_action(**{k: v for k, v in a.items() if k != "seq"})
            return StepResult(case_id=brief["case_id"], app=app, steps_done=[1, 2] if stuck else [1, 2, 3])
        return t

    def pack_text(self):
        p = self.root / "learned.md"
        return p.read_text() if p.exists() else ""

    def test_failed_case_writes_nothing(self):
        run_plan(self.plan, self.state, {"portal": self.mk_tester(False)},
                 lambda b, a, r, s: CaseResult(case_id=b["case_id"], verdict="FAIL", expected="x", actual="shows 5 rows"))
        self.assertEqual(self.pack_text(), "")

    def test_passed_case_saves_tagged_route(self):
        run_plan(self.plan, self.state, {"portal": self.mk_tester(False)},
                 lambda b, a, r, s: CaseResult(case_id=b["case_id"], verdict="PASS", expected="x", actual="rows removed"))
        text = self.pack_text()
        self.assertIn("Route: click 'Orders' -> click 'Open order'", text)
        self.assertIn("[reached: 3/3]", text)
        self.assertIn("[env: staging]", text)
        self.assertIn("[ticket: 185929]", text)
        self.assertNotIn("Stuck", text)

    def test_stuck_turn_writes_nothing_and_stays_in_run_state(self):
        t = self.mk_tester(True)

        def stuck(app, brief, state):
            sr = t(app, brief, state)
            sr.stuck = True
            sr.notes = "the page was read 8 times in a row"
            return sr
        res = run_plan(self.plan, self.state, {"portal": stuck}, lambda *a: CaseResult(case_id="TC3", verdict="PASS"))
        self.assertEqual(self.pack_text(), "")                                       # no Stuck line, no half route
        tried = self.state.data["already_tried"]["TC3"][0]
        self.assertIn("TC3", tried)
        self.assertNotIn("TC3", [k for k in self.state.data.get("discovery", {}) if "recipe" in str(k)])
        self.assertNotEqual(res["TC3"].verdict, "PASS")

    def test_poisoned_line_is_not_a_recipe_and_does_not_skip_discovery(self):
        (self.root / "learned.md").write_text(
            "# x\n\n## tracking:portal\n- Stuck (loop): kept repeating. reached click 'checkbox'. (2026-12-03, TC3)\n")
        got = learned.read(self.root, "tracking", "portal", "Edit tracking")
        self.assertEqual(got, [])
        case = self.plan.cases[0]
        entry = C.ensure_discovery(self.plan, case, "portal", self.state, {}, None)
        self.assertEqual(entry["source"], "no_memory")                                # not "discovery skipped: N recipe(s)"
        self.assertEqual(entry["recipes"], [])

    def test_redo_sees_already_tried_as_notes_not_recipes(self):
        b = C.inject_discovery({"case_id": "TC3"}, {"recipes": ["Route: open /a"], "notes": ""}, tried=["TC3: stopped"])
        self.assertEqual(b["recipes"], ["Route: open /a"])
        self.assertIn("Already tried in this run", b["discovery_notes"])

    def test_note_behaviour_is_kept_until_pass(self):
        tool = self._note_tool()
        self.assertTrue(tool("Threshold Save with 12.5 shows no message")["saved"])
        self.assertEqual(self.pack_text(), "")                                        # staged only
        self.assertEqual(len(self.state.data["pending_behaviour"]["TC3"]), 1)
        case = self.plan.cases[0]
        C._learn_pass(case, CaseResult(case_id="TC3", verdict="FAIL"), self.state, [])
        self.assertEqual(self.pack_text(), "")
        self.assertNotIn("TC3", self.state.data["pending_behaviour"])                 # dropped with the failed case
        tool = self._note_tool()
        tool("Threshold Save with 12.5 shows no message")
        C._learn_pass(case, CaseResult(case_id="TC3", verdict="PASS"), self.state, [])
        self.assertIn("Behaviour: Threshold Save with 12.5 shows no message", self.pack_text())
        self.assertIn("[env: staging]", self.pack_text())

    def _note_tool(self):
        from agent_tester.agents.tester import TesterSession
        from agent_tester.config import ROOT
        from agent_tester.preflight.pack_loader import load_pack
        from agent_tester.tools.policy import from_pack
        from agent_tester.tools.screenshots import Evidence
        policy = from_pack(load_pack(ROOT / "packs" / "savostore"), "staging")
        brief = {"case_id": "TC3", "area": "tracking", "requirements": {}}
        s = TesterSession("portal", brief, self.state, policy, Evidence(self.state.dir), 10, 5)
        return {f.__name__: f for f in s.tools()}["note_behaviour"]


if __name__ == "__main__":
    unittest.main()
