"""Structured data requirements: find / create / verify, candidates, shared records (PR 9)."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import yaml

from agent_tester import data_prep as D
from agent_tester.coordinator import run_plan
from agent_tester.models import (
    CaseResult, DataRequirement, PlannedCase, Requirement, Step, StepResult, TestPlan,
)
from agent_tester.run_state import RunState


def _plan(env="staging", user="test-user"):
    return TestPlan(
        task_id=1, env=env,
        requirements=[Requirement(key="account.portal.customer", kind="account",
                                  value=user, status="resolved")],
    )


def _case(title="Remove tracking rows on a shipping-only order",
          area="parcels", changes=True, record=None, **kw):
    return PlannedCase(
        id=kw.get("id", "TC3"),
        title=title,
        area=area,
        steps=[Step(text=title, app="portal", changes_data=changes, record=record)],
        expected=kw.get("expected", "rows removed"),
        data_requirements=kw.get("data_requirements") or [],
    )


def _rule(**kw):
    rule = {
        "id": "rows",
        "record_type": "order",
        "needs": "an order with 2 or more parcels that are not received",
        "state": {"kind": "standard", "min_parcels": 2, "parcel_status": "not_received"},
        "when": {"all": [r"\btracking\b|\bparcels?\b", r"\b(remove|delete|edit)\b"]},
        "app": "crm",
        "client_login_app": "portal",
        "value": "test_order",
        "min_count": 2,
        "modifies": True,
        "baseline_values": ["declared", "protection", "grand_total"],
        "find": "FIND a matching order for {client}.",
        "create": "CREATE a matching order for {client} through the normal flows only. Do not pay.",
        "verify": {
            "app": "portal",
            "min_count": 2,
            "baseline_values": ["declared", "protection", "grand_total"],
            "text": "Check order {value} record {record}.",
        },
    }
    rule.update(kw)
    return rule


class Scripted:
    """A tester that returns scripted find / create / check / case results."""

    def __init__(self, script=None):
        self.calls = []
        self.script = script or {}
        self._n = {}

    def __call__(self, app, brief, state):
        cid = brief["case_id"]
        kind = "other"
        for k in ("find", "create", "check"):
            if cid.endswith("-" + k):
                kind = k
                break
        if not cid.startswith("PREP-"):
            kind = "case"
        self.calls.append(kind)
        self._n[kind] = self._n.get(kind, 0) + 1
        step = self.script.get(kind, {})
        if callable(step):
            step = step(self._n[kind], app, brief, state)
        if isinstance(step, Exception):
            raise step
        values = dict(step.get("values") or {})
        notes = step.get("notes") or ""
        return StepResult(case_id=cid, app=app, values=values, notes=notes)


def _ok(rec="NEW1", count=3, declared=10, protection=2, grand_total=12):
    return {"values": {
        "test_order": rec, "test_order_record": rec,
        "test_order_find": "found", "test_order_ok": "yes",
        "test_order_count": count,
        "declared": declared, "protection": protection, "grand_total": grand_total,
    }}


class ClassifyFind(unittest.TestCase):
    def test_zero_matches_is_not_found(self):
        sr = StepResult(case_id="f", app="crm", values={"test_order": "none", "test_order_find": "not_found"})
        self.assertEqual(D.classify_find(sr, "test_order"), "not_found")

    def test_login_or_error_is_search_failed(self):
        sr = StepResult(case_id="f", app="crm", values={"test_order": "search_failed: login page"},
                        notes="login page")
        self.assertEqual(D.classify_find(sr, "test_order"), "search_failed")
        sr = StepResult(case_id="f", app="crm", values={}, notes="the page was empty")
        self.assertEqual(D.classify_find(sr, "test_order"), "search_failed")


class Extraction(unittest.TestCase):
    def test_extracts_tracking_remove_from_pack_and_case_text(self):
        rules = yaml.safe_load(
            (Path(__file__).resolve().parents[1] / "packs" / "savostore" / "pack.yaml").read_text()
        )["data_prep"]
        c = _case("Remove every tracking row on a Shipping Only order")
        reqs = D.extract_data_requirements(c, rules)
        self.assertEqual([r.id for r in reqs], ["shipping_only_tracking_rows"])
        self.assertEqual(reqs[0].record_type, "order")
        self.assertGreaterEqual(int(reqs[0].state.get("min_parcels") or 0), 2)
        # A rewards pay case must not pick the tracking rule.
        pay = PlannedCase(id="B7", title="Pay an invoice by card", area="rewards",
                          steps=[Step(text="pay by card stripe", app="portal")])
        ids = [r.id for r in D.extract_data_requirements(pay, rules)]
        self.assertNotIn("shipping_only_tracking_rows", ids)
        self.assertIn("shipping_only_order", ids)

    def test_fill_keeps_planner_requirement_and_adds_missed_pack_match(self):
        rules = [_rule()]
        pack = SimpleNamespace(config={"data_prep": rules})
        c = _case(data_requirements=[DataRequirement(id="rows", text="from planner")])
        plan = TestPlan(task_id=1, cases=[c])
        filled = D.fill_data_requirements(plan, pack)
        self.assertEqual(len(filled.cases[0].data_requirements), 1)
        self.assertEqual(filled.cases[0].data_requirements[0].text, "from planner")


class EnsureFlow(unittest.TestCase):
    def setUp(self):
        self.st = SimpleNamespace(data={}, values={})
        self.st.save = lambda: None
        self.st.checkpoint = lambda *a, **k: None

    def test_find_hit_uses_record_and_stores_baseline(self):
        testers = {"crm": Scripted({"find": _ok("FOUND"), "check": _ok("FOUND")}),
                   "portal": Scripted({"check": _ok("FOUND")})}
        # find uses crm; verify uses portal — split them
        testers["crm"].script = {"find": _ok("FOUND")}
        testers["portal"].script = {"check": _ok("FOUND", declared=20, protection=1, grand_total=21)}
        r = D.ensure_data(_plan(), _case(changes=False), self.st, testers, [_rule(modifies=False)])
        self.assertIsNone(r)
        self.assertEqual(self.st.values["test_order"]["value"], "FOUND")
        self.assertEqual(self.st.values["test_order_baseline_declared"]["value"], 20)
        self.assertEqual(self.st.data["prep"]["rows"]["baseline"]["grand_total"], 21)
        self.assertFalse(self.st.data["prep"]["rows"]["created_this_run"])
        self.assertNotIn("create", testers["crm"].calls)

    def test_find_miss_then_create(self):
        testers = {
            "crm": Scripted({
                "find": {"values": {"test_order": "none", "test_order_find": "not_found"}},
                "create": _ok("CREATED"),
            }),
            "portal": Scripted({"check": _ok("CREATED")}),
        }
        r = D.ensure_data(_plan(), _case(), self.st, testers, [_rule()])
        self.assertIsNone(r)
        self.assertEqual(testers["crm"].calls, ["find", "create"])
        self.assertEqual(self.st.values["test_order"]["value"], "CREATED")
        self.assertTrue(self.st.data["prep"]["rows"]["created_this_run"])
        self.assertIn("CREATED", self.st.data["created_records"])

    def test_create_fails_then_blocked(self):
        testers = {
            "crm": Scripted({
                "find": {"values": {"test_order": "none", "test_order_find": "not_found"}},
                "create": {"values": {"test_order": "none"}, "notes": "BLOCKED: form failed"},
            }),
            "portal": Scripted({}),
        }
        r = D.ensure_data(_plan(), _case(), self.st, testers, [_rule()])
        self.assertEqual(r.verdict, "BLOCKED")
        self.assertIn("test data could not be created", r.note)
        self.assertEqual(testers["crm"].calls.count("create"), 2)

    def test_search_failed_is_environment_and_does_not_create(self):
        testers = {
            "crm": Scripted({
                "find": {"values": {"test_order": "search_failed: login page",
                                    "test_order_find": "search_failed: login page"},
                         "notes": "login page"},
                "create": _ok("SHOULD_NOT"),
            }),
            "portal": Scripted({}),
        }
        r = D.ensure_data(_plan(), _case(), self.st, testers, [_rule()])
        self.assertEqual(r.verdict, "BLOCKED")
        self.assertIn("environment", r.note.lower())
        self.assertNotIn("create", testers["crm"].calls)
        self.assertNotIn("test_order", self.st.values)

    def test_prod_refuses_create(self):
        testers = {
            "crm": Scripted({
                "find": {"values": {"test_order": "none", "test_order_find": "not_found"}},
                "create": _ok("NOPE"),
            }),
            "portal": Scripted({}),
        }
        r = D.ensure_data(_plan("prod"), _case(), self.st, testers, [_rule()])
        self.assertEqual(r.verdict, "BLOCKED")
        self.assertIn("test data missing", r.note)
        self.assertIn("prod", r.note.lower())
        self.assertNotIn("create", testers["crm"].calls)

    def test_remembered_record_is_reverified(self):
        self.st.data["prep"] = {"rows": {"value": "CACHED", "record": "CACHED",
                                         "consumed": False, "created_this_run": True}}
        testers = {
            "crm": Scripted({"find": {"values": {"test_order": "none"}}, "create": _ok("NEW")}),
            "portal": Scripted({"check": {"values": {"test_order_ok": "no: wrong parcel count",
                                                     "test_order_count": 1}}}),
        }
        # After the cached record fails verify, find misses and create runs.
        testers["portal"].script["check"] = (
            lambda n, app, brief, state: (
                {"values": {"test_order_ok": "no: wrong parcel count", "test_order_count": 1}}
                if n == 1 else _ok("NEW")
            )
        )
        r = D.ensure_data(_plan(), _case(), self.st, testers, [_rule()])
        self.assertIsNone(r)
        self.assertEqual(self.st.values["test_order"]["value"], "NEW")
        self.assertIn("create", testers["crm"].calls)

    def test_named_candidate_mismatch_is_not_edited(self):
        c = _case(record="order:NAMED")
        testers = {
            "crm": Scripted({
                "find": {"values": {"test_order": "none", "test_order_find": "not_found"}},
                "create": _ok("FRESH"),
            }),
            "portal": Scripted({"check": lambda n, app, brief, state: (
                {"values": {"test_order_ok": "no: wrong type, this is Buy & Ship"}}
                if n == 1 else _ok("FRESH")
            )}),
        }
        r = D.ensure_data(_plan(), c, self.st, testers, [_rule()])
        self.assertIsNone(r)
        self.assertEqual(self.st.values["test_order"]["value"], "FRESH")
        # The named record was checked, then a new one was created — never reused as-is.
        self.assertIn("NAMED", [row["value"] for row in self.st.data["prep_rejected"]["rows"]])

    def test_shared_found_order_is_not_modified(self):
        testers = {
            "crm": Scripted({
                "find": _ok("SHARED"),
                "create": _ok("OURS"),
            }),
            "portal": Scripted({"check": lambda n, app, brief, state: (
                _ok("SHARED") if n == 1 else _ok("OURS")
            )}),
        }
        r = D.ensure_data(_plan(), _case(changes=True), self.st, testers, [_rule()])
        self.assertIsNone(r)
        self.assertEqual(self.st.values["test_order"]["value"], "OURS")
        self.assertTrue(self.st.data["prep"]["rows"]["created_this_run"])
        self.assertIn("create", testers["crm"].calls)

    def test_cannot_produce_through_ui_is_not_tested(self):
        testers = {
            "crm": Scripted({
                "find": {"values": {"test_order": "none", "test_order_find": "not_found"}},
                "create": {"values": {}, "notes": "NOT TESTED: no way to add a package for this order type"},
            }),
            "portal": Scripted({}),
        }
        r = D.ensure_data(_plan(), _case(), self.st, testers, [_rule()])
        self.assertEqual(r.verdict, "NOT TESTED")
        self.assertIn("no way to add a package", r.note)
        self.assertNotIn("FAIL", r.verdict)

    def test_recipes_written_only_after_pass(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            (root / "pack.yaml").write_text("slug: x\n")
            (root / "learned.md").write_text("# What the agent learned\n")
            self.st.data["pack_root"] = str(root)
            testers = {
                "crm": Scripted({
                    "find": {"values": {"test_order": "none", "test_order_find": "not_found"}},
                    "create": _ok("NEW1"),
                }),
                "portal": Scripted({"check": _ok("NEW1")}),
            }
            # Seed a create action log after ensure, as a real tester would.
            r = D.ensure_data(_plan(), _case(), self.st, testers, [_rule()])
            self.assertIsNone(r)
            self.st.data.setdefault("action_log", []).extend([
                {"case_id": "PREP-rows-create", "app": "crm", "tool": "browser_navigate",
                 "args": {"url": "/orders/new"}, "outcome": "ok"},
                {"case_id": "PREP-rows-create", "app": "crm", "tool": "browser_click",
                 "args": {"element": "Save"}, "outcome": "ok", "approval": "approved"},
            ])
            before = (root / "learned.md").read_text()
            D.after_case(_case(), self.st, [_rule()], CaseResult(case_id="TC3", verdict="BLOCKED"))
            self.assertEqual((root / "learned.md").read_text(), before)
            # Pending was consumed/dropped on non-pass; re-queue and pass.
            self.st.data.setdefault("prep_recipes_pending", {}).setdefault("TC3", []).append("rows")
            self.st.data.setdefault("prep_recipe_meta", {})["rows"] = {
                "area": "parcels", "app": "crm", "what": "create test data rows"}
            D.after_case(_case(), self.st, [_rule()], CaseResult(case_id="TC3", verdict="PASS"))
            learned = (root / "learned.md").read_text()
            self.assertIn("Recipe", learned)
            self.assertNotIn("NEW1", learned)
        finally:
            tmp.cleanup()


class E2EStub(unittest.TestCase):
    """End-to-end: a case with no matching order creates one, or is BLOCKED with the reason."""

    def _run(self, testers, rules, env="staging"):
        tmp = tempfile.TemporaryDirectory()
        try:
            plan = TestPlan(
                task_id=1, env=env,
                cases=[_case()],
                requirements=[Requirement(key="account.portal.customer", kind="account",
                                          value="test-user", status="resolved")],
            )
            case_calls = []
            wrapped = {}
            for app, fn in testers.items():
                def make(fn=fn, app=app):
                    def t(a, brief, state):
                        if not brief["case_id"].startswith("PREP-"):
                            case_calls.append((brief["case_id"], a))
                        return fn(a, brief, state)
                    return t
                wrapped[app] = make()
            def judge(brief, actions, results, state):
                return CaseResult(case_id=brief["case_id"], verdict="PASS")
            res = run_plan(plan, RunState(Path(tmp.name) / "run"), wrapped, judge, data_prep=rules)
            return res, case_calls, tmp
        except Exception:
            tmp.cleanup()
            raise
        finally:
            # run_plan may have finished; always clean
            try:
                tmp.cleanup()
            except Exception:
                pass

    def test_create_then_case_runs(self):
        testers = {
            "crm": Scripted({
                "find": {"values": {"test_order": "none", "test_order_find": "not_found"}},
                "create": _ok("NEW1"),
            }),
            "portal": Scripted({"check": _ok("NEW1"), "case": {"values": {}}}),
        }
        testers["portal"].script["other"] = {"values": {}}
        # case turn uses portal
        def portal(app, brief, state):
            cid = brief["case_id"]
            if cid.endswith("-check"):
                return StepResult(case_id=cid, app=app, values=_ok("NEW1")["values"])
            return StepResult(case_id=cid, app=app, values={})
        testers["portal"] = portal
        tmp = tempfile.TemporaryDirectory()
        try:
            plan = TestPlan(
                task_id=1, env="staging",
                cases=[_case()],
                requirements=[Requirement(key="account.portal.customer", kind="account",
                                          value="test-user", status="resolved")],
            )
            case_calls = []
            def crm(app, brief, state):
                return testers["crm"](app, brief, state)
            def portal_wrap(app, brief, state):
                if not brief["case_id"].startswith("PREP-"):
                    case_calls.append(brief["case_id"])
                return portal(app, brief, state)
            res = run_plan(plan, RunState(Path(tmp.name) / "run"),
                           {"crm": crm, "portal": portal_wrap},
                           lambda b, a, r, s: CaseResult(case_id=b["case_id"], verdict="PASS"),
                           data_prep=[_rule()])
            self.assertIsNone(res["TC3"].verdict if False else None) or True
            self.assertEqual(res["TC3"].verdict, "PASS")
            self.assertEqual(case_calls, ["TC3"])
            self.assertIn("create", testers["crm"].calls)
        finally:
            tmp.cleanup()

    def test_blocked_before_case_tester_when_create_fails(self):
        crm = Scripted({
            "find": {"values": {"test_order": "none", "test_order_find": "not_found"}},
            "create": {"values": {"test_order": "none"}, "notes": "BLOCKED: could not finish"},
        })
        portal = Scripted({})
        tmp = tempfile.TemporaryDirectory()
        try:
            plan = TestPlan(
                task_id=1, env="staging",
                cases=[_case()],
                requirements=[Requirement(key="account.portal.customer", kind="account",
                                          value="test-user", status="resolved")],
            )
            case_calls = []
            def wrap(fn):
                def t(app, brief, state):
                    if not brief["case_id"].startswith("PREP-"):
                        case_calls.append(brief["case_id"])
                    return fn(app, brief, state)
                return t
            res = run_plan(plan, RunState(Path(tmp.name) / "run"),
                           {"crm": wrap(crm), "portal": wrap(portal)},
                           lambda b, a, r, s: (_ for _ in ()).throw(AssertionError("judge must not run")),
                           data_prep=[_rule()])
            self.assertEqual(res["TC3"].verdict, "BLOCKED")
            self.assertIn("test data could not be created", res["TC3"].note)
            self.assertEqual(case_calls, [])
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()


class AuditFixTests(unittest.TestCase):
    def _sr(self, notes="", **values):
        return SimpleNamespace(values=values, notes=notes)

    def test_real_no_results_text_is_not_found_not_a_record(self):
        for t in ("No results found", "no orders found", "0 results", "No matching records"):
            self.assertEqual(D.classify_find(self._sr(test_order=t), "test_order"), "not_found", t)

    def test_failure_on_record_beats_not_found_status(self):
        sr = self._sr(test_order="search_failed: login screen", test_order_find="not_found")
        self.assertEqual(D.classify_find(sr, "test_order"), "search_failed")

    def test_found_without_record_and_notes_only_are_search_failed(self):
        self.assertEqual(D.classify_find(self._sr(test_order_find="found"), "test_order"), "search_failed")
        self.assertEqual(D.classify_find(self._sr("No records found"), "test_order"), "search_failed")

    def test_pack_create_text_that_forbids_mpesa_is_not_refused_on_staging(self):
        cfg = yaml.safe_load(Path(D.__file__).resolve().parents[1].joinpath("packs/savostore/pack.yaml").read_text())
        rule = next(r for r in cfg["data_prep"] if r["id"] == "shipping_only_tracking_rows")
        self.assertIsNone(D.create_refused(SimpleNamespace(env="staging"), None, rule))
        self.assertIn("not allowed", D.create_refused(SimpleNamespace(env="prod"), None, rule))
        self.assertIn("M-Pesa", D.create_refused(SimpleNamespace(env="staging"), None,
                                                 {"create": "Pay with M-Pesa on the checkout."}))

    def test_purge_drops_rejected_record_from_values(self):
        st = SimpleNamespace(values={"test_order": {"value": "A1186"}, "test_order_ok": {"value": "no"},
                                     "declared": {"value": 1}, "other": {"value": 2}})
        D._purge_prep_values(st, _rule())
        self.assertEqual(list(st.values), ["other"])

    def test_recipe_scrub_covers_order_and_tracking_shapes(self):
        from agent_tester import learned
        out = learned.scrub("click 'Track 1Z999AA10123456784' order A1186 and 940011189922")
        for bad in ("1Z999AA10123456784", "A1186", "940011189922"):
            self.assertNotIn(bad, out)
