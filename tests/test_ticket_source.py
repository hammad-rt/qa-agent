"""Run-screen ticket flow: source choice, ticket card (parent, subtasks, related, Test Cases, environment), the
per-session ticket copy, and the run starting from exactly that copy. Redmine and Jira, stubs only, read only."""
import dataclasses
import io
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from contextlib import redirect_stdout
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import yaml

from agent_tester import main as M
from agent_tester import user_settings as U
from agent_tester.config import Settings
from agent_tester.models import PlannedCase, Step, TestPlan
from agent_tester.preflight import tracker as T
from agent_tester.web import server as S

ROOT = Path(__file__).resolve().parents[1]
INDEX = (ROOT / "agent_tester" / "web" / "index.html").read_text()
TC = "Test Cases - "


def issue(iid, subject, desc="", children=(), relations=(), parent=None, notes=(), fields=None, project=None):
    d = {"id": iid, "subject": subject, "description": desc, "project": project or {"id": 9, "name": "Demo"},
         "status": {"name": "In QA"}, "children": [{"id": c, "subject": s} for c, s in children],
         "relations": [{"relation_type": "relates", "issue_id": a, "issue_to_id": b} for a, b in relations],
         "journals": [{"notes": n} for n in notes], "attachments": [],
         "custom_fields": [{"name": k, "value": v} for k, v in (fields or {}).items()]}
    if parent:
        d["parent"] = {"id": parent}
    return d


def world(kind):
    """A feature with a subtask, a normal related ticket, and a *separate* Test Cases ticket linked as related."""
    if kind == "redmine":
        main, sub, rel, tcid, par = 186160, 186161, 186200, 186770, 186100
        proj = {"id": 9, "name": "Demo"}
    else:
        main, sub, rel, tcid, par = "DEMO-7", "DEMO-8", "DEMO-9", "DEMO-10", "DEMO-1"
        proj = {"id": "DEMO", "name": "Demo"}
    m = issue(main, "Show shipment value", "Check the field. Target: staging.", children=[(sub, "Portal value")],
              relations=[(main, tcid), (main, rel)], parent=par, notes=["cover portal first"], project=proj)
    m["attachments"] = [{"filename": "shot.png", "filesize": 44,
                         "content_url": "https://files.example.test/shot.png?key=SECRET"}]
    items = {main: m,
             sub: issue(sub, "Portal value", "SUBTASK-TEXT", parent=main, project=proj),
             rel: issue(rel, "Related change", "RELATED-TEXT", project=proj),
             tcid: issue(tcid, TC + "Shipment value", "TC1: open the portal SHIPMENT-TC-TEXT", project=proj),
             par: issue(par, "Epic", "PARENT-TEXT", project=proj)}
    return main, items


class FakeTracker(T.TaskWalker):
    """Read-only tracker stub that counts every issue read."""

    def __init__(self, kind, items):
        self.kind, self.items, self.reads = kind, items, []

    def issue(self, issue_id):
        self.reads.append(issue_id)
        return json.loads(json.dumps(self.items[issue_id]))


def make_pack(packs: Path):
    d = packs / "demo"
    d.mkdir(parents=True)
    cfg = {"slug": "demo", "name": "Demo", "redmine": {"project_ids": [9]}, "jira": {"project_keys": ["DEMO"]},
           "apps": {"web": {"envs": {"staging": "https://stg.example.test", "preprod": "https://pre.example.test"}}},
           "allowlist": {"staging": ["stg.example.test"]}, "always_ask_actions": ["prod_write"], "risky_patterns": []}
    (d / "pack.yaml").write_text(yaml.safe_dump(cfg))
    (d / "facts.md").write_text("# Demo\n")


class Snapshot(unittest.TestCase):
    def snap(self, kind="redmine"):
        main, items = world(kind)
        ft = FakeTracker(kind, items)
        return main, ft, T.build_snapshot(ft, kind, main, TC)

    def test_walk_reads_each_ticket_once_and_finds_the_linked_test_cases(self):
        for kind in ("redmine", "jira"):
            main, ft, snap = self.snap(kind)
            self.assertEqual(len(ft.reads), len(set(ft.reads)), f"{kind}: a ticket was fetched twice: {ft.reads}")
            ids = [b["issue"]["id"] for b in snap["feature"]]
            self.assertEqual(ids[0], main)                       # the feature itself is planned with its linked cases
            self.assertEqual(len(snap["linked_test_cases"]), 1)
            main_b = T.bundle_from_dict(snap["main"])
            self.assertIn("SHIPMENT-TC-TEXT", main_b.all_text())
            self.assertTrue(all(b["test_case_task"] for b in snap["feature"][:1]))

    def test_snapshot_has_no_file_urls_and_round_trips(self):
        _, _, snap = self.snap()
        blob = json.dumps(snap)
        self.assertNotIn("SECRET", blob)
        self.assertNotIn("content_url", blob)
        b = T.bundle_from_dict(snap["main"])
        self.assertEqual(b.issue["attachments"], [{"filename": "shot.png", "filesize": 44}])
        self.assertEqual(b.comments, ["cover portal first"])

    def test_card_shows_parent_related_test_cases_and_no_urls(self):
        main, _, snap = self.snap()
        card = T.preview_from_snapshot(snap)
        self.assertEqual(card["subject"], "Show shipment value")
        self.assertEqual(card["parent"]["id"], 186100)
        self.assertEqual(card["attachments"], [{"filename": "shot.png", "filesize": 44}])
        vias = {r["id"]: r["via"] for r in card["related"]}
        self.assertEqual(vias, {186161: "subtask", 186200: "related"})
        self.assertTrue(card["test_case_tickets"]["read"])
        self.assertEqual(card["test_case_tickets"]["ids"], ["186770"])
        self.assertEqual(card["test_case_tickets"]["linked"][0]["id"], 186770)
        self.assertNotIn("SECRET", json.dumps(card))

    def test_card_says_when_no_test_cases_ticket_exists(self):
        main, items = world("redmine")
        items[main]["relations"] = [r for r in items[main]["relations"] if r["issue_to_id"] != 186770]
        snap = T.build_snapshot(FakeTracker("redmine", items), "redmine", main, TC)
        card = T.preview_from_snapshot(snap)
        self.assertFalse(card["test_case_tickets"]["read"])
        self.assertIn("No Test Cases ticket", card["test_case_tickets"]["note"])

    def test_environment_check_matches_the_start_health_check(self):
        main, items = world("redmine")
        pack = mock.Mock(config={}, apps={"web": {"envs": {"staging": "https://stg.example.test",
                                                           "preprod": "https://pre.example.test"}}})
        snap = T.build_snapshot(FakeTracker("redmine", items), "redmine", main, TC)
        ok = T.preview_from_snapshot(snap, pack, "staging")
        self.assertEqual(ok["target_env"]["named"], ["staging"])
        self.assertEqual(ok["env_check"]["severity"], "ok")
        bad = T.preview_from_snapshot(snap, pack, "pre-prod")
        self.assertEqual(bad["env_check"]["severity"], "warn")          # a word in the text is weak evidence
        self.assertIn("staging", bad["env_check"]["text"])
        items[main]["custom_fields"] = [{"name": "Environment", "value": "staging"}]
        strong = T.preview_from_snapshot(T.build_snapshot(FakeTracker("redmine", items), "redmine", main, TC),
                                         pack, "pre-prod")
        self.assertEqual(strong["env_check"]["severity"], "block")      # a named field is strong: Start would stop
        none = T.preview_from_snapshot(snap, pack, None)
        self.assertIsNone(none["env_check"])

    def test_snapshot_file_is_only_used_for_the_same_ticket(self):
        main, _, snap = self.snap()
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        T.write_snapshot(d / "a.json", snap)
        self.assertEqual(oct((d / "a.json").stat().st_mode & 0o777), "0o600")
        self.assertEqual(T.load_snapshot(d / "a.json", "redmine", main)[0]["task_id"], main)
        self.assertIsNone(T.load_snapshot(d / "a.json", "redmine", 1)[0])
        self.assertIsNone(T.load_snapshot(d / "a.json", "jira", main)[0])
        (d / "bad.json").write_text("{not json")
        self.assertIsNone(T.load_snapshot(d / "bad.json", "redmine", main)[0])
        self.assertIsNone(T.load_snapshot(d / "missing.json", "redmine", main)[0])

    def test_snapshot_client_serves_the_ticket_without_the_tracker_and_the_rest_live(self):
        main, _, snap = self.snap()
        inner = FakeTracker("redmine", world("redmine")[1])
        c = T.SnapshotClient(snap, inner)
        self.assertEqual(c.issue(main)["subject"], "Show shipment value")
        self.assertEqual(c.fetch_task(main, TC).test_case_task["id"], 186770)
        self.assertEqual(len(c.feature_tasks(main, TC)), len(snap["feature"]))
        self.assertEqual(inner.reads, [])
        c.fetch_task(main, "Other - ")                 # another Test Cases prefix: not the copy, read live
        self.assertTrue(inner.reads)

    def test_freshness_and_ttl_setting(self):
        _, _, snap = self.snap()
        now = snap["saved_at"] + 100
        self.assertTrue(T.snapshot_fresh(snap, 300, now))
        self.assertFalse(T.snapshot_fresh(snap, 60, now))
        self.assertFalse(T.snapshot_fresh(snap, 0, now))
        with mock.patch.dict(os.environ, {"QA_TICKET_CACHE_S": "42"}):
            self.assertEqual(T.snapshot_ttl(), 42.0)
        with mock.patch.dict(os.environ, {"QA_TICKET_CACHE_S": "junk"}):
            self.assertEqual(T.snapshot_ttl(), T.DEFAULT_TTL_S)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("QA_TICKET_CACHE_S", None)
            self.assertEqual(T.snapshot_ttl(), 300.0)


class PageMarkup(unittest.TestCase):
    def test_run_form_has_source_fetch_card_and_hints(self):
        for needle in ('id="source"', 'option value="redmine">Redmine', 'option value="jira">Jira', "Fetch ticket",
                       "Connect Jira in Settings", "tracker:$('#source').value", "/api/ticket", 'id="ticketCard"',
                       "Redmine # or Jira KEY-123", "Ticket targets:", "envwarn", "Test Cases read:",
                       "Subtasks and related tickets", "onEnvChange()", "hideTicket()", "er.connect"):
            self.assertIn(needle, INDEX, needle)


class Web(unittest.TestCase):
    """E2E stubs: /api/ticket -> /api/start -> `agent_tester test --ticket-cache` for both sources."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        keep = {k: v for k, v in os.environ.items() if k not in U.BY_ENV and k != "QA_TICKET_CACHE_S"}
        env = mock.patch.dict(os.environ, {**keep, "QA_AGENT_SETTINGS": str(self.dir / "cfg" / "settings.json")},
                              clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(U._ENV_BEFORE.clear)
        self.addCleanup(U._CACHE.clear)
        self.runs = self.dir / "runs"
        self.runs.mkdir()
        make_pack(self.dir / "packs")
        self.settings = dataclasses.replace(Settings.load(), runs_dir=self.runs, packs_dir=self.dir / "packs",
                                            memory_db=self.dir / "memory.db", min_free_gb=0)
        S._TICKETS.clear()
        self.addCleanup(S._TICKETS.clear)
        self.trackers = {}
        for p in (mock.patch.object(S, "RUNS", self.runs),
                  mock.patch.object(Settings, "load", classmethod(lambda cls: self.settings)),
                  mock.patch("agent_tester.main.tracker_for", side_effect=self._tracker_for)):
            p.start()
            self.addCleanup(p.stop)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), S.Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def _tracker_for(self, settings, task_id):
        kind = "jira" if isinstance(task_id, str) else "redmine"
        ft = FakeTracker(kind, world(kind)[1])
        self.trackers.setdefault(kind, []).append(ft)
        return ft

    def reads(self, kind):
        return sum(len(t.reads) for t in self.trackers.get(kind, []))

    def call(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"} if data is not None else {})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode())

    def card(self, task, tracker, **extra):
        return self.call("GET", "/api/ticket?" + urllib.parse.urlencode({"task": task, "tracker": tracker, **extra}))

    def start(self, body):
        started = []

        class FakeJob:
            def __init__(self, args):
                started.append(args)
                self.id = "j1"

            def info(self, since=0):
                return {"id": "j1"}

        with mock.patch.object(S, "Job", FakeJob), mock.patch.object(S, "JOBS", {}):
            code, out = self.call("POST", "/api/start", body)
        return code, out, started[-1] if started else None

    def test_card_is_cached_per_session_and_refetched_on_demand_or_when_old(self):
        code, d = self.card("186160", "redmine")
        self.assertEqual(code, 200, d)
        self.assertFalse(d["cached"])
        first = self.reads("redmine")
        self.assertGreater(first, 0)
        code, d = self.card("186160", "redmine", env="staging")
        self.assertTrue(d["cached"])
        self.assertEqual(self.reads("redmine"), first, "a fresh copy must not be fetched again")
        self.assertEqual(d["env_check"]["severity"], "ok")
        code, d = self.card("186160", "redmine", refresh="1")
        self.assertFalse(d["cached"])
        self.assertEqual(self.reads("redmine"), first * 2)
        with mock.patch.dict(os.environ, {"QA_TICKET_CACHE_S": "0"}):         # configurable: 0 = always fetch
            self.assertFalse(self.card("186160", "redmine")[1]["cached"])

    def test_redmine_card_start_and_run_use_one_copy(self):
        self._whole_flow("186160", "redmine")

    def test_jira_card_start_and_run_use_one_copy(self):
        self._whole_flow("DEMO-7", "jira")

    def _whole_flow(self, task, kind):
        code, d = self.card(task, kind, env="staging")
        self.assertEqual(code, 200, d)
        self.assertEqual(d["source"], kind)
        self.assertEqual({r["via"] for r in d["related"]}, {"subtask", "related"})
        self.assertTrue(d["test_case_tickets"]["read"])
        shown = self.reads(kind)
        # plan only, then start: both get the copy the card showed
        for dry in (True, False):
            code, _, args = self.start({"task": task, "tracker": kind, "env": "staging", "dry_run": dry})
            self.assertEqual(code, 200)
            self.assertEqual(args[args.index("--tracker") + 1], kind)
            self.assertIn("--ticket-cache", args)
        self.assertEqual(self.reads(kind), shown, "starting must not fetch the ticket or its related tickets again")
        path = Path(args[args.index("--ticket-cache") + 1])
        self.assertTrue(path.is_file())
        self.assertEqual(path.parent, self.runs / ".ticket-cache")
        self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")
        # the run: reads the copy, plans from every ticket's text (CLI feature mode), makes no tracker read
        planned = {}

        async def plan(*a, **k):
            planned["text"] = "\n".join(f"{b.issue['id']}: {b.all_text()}" for b in a[2]) if isinstance(a[2], list) \
                else a[2]
            return TestPlan(task_id=a[3], env="staging", cases=[
                PlannedCase(id="TC1", title="Value shows", steps=[Step(text="open the portal")], expected="shows")])

        run_tracker = FakeTracker(kind, world(kind)[1])
        out = self._run_cli(task, kind, run_tracker, path, planned)
        self.assertEqual(run_tracker.reads, [], f"the run fetched from the tracker: {run_tracker.reads}\n{out}")
        self.assertIn("no second fetch", out)
        for needle in ("SHIPMENT-TC-TEXT", "SUBTASK-TEXT", "RELATED-TEXT"):
            self.assertIn(needle, planned["text"], needle)
        run = next(self.runs.glob(f"{task}-*"))
        self.assertTrue((run / "ticket_snapshot.json").is_file())
        # CLI unchanged without the flag: it fetches by itself
        again = FakeTracker(kind, world(kind)[1])
        self._run_cli(task, kind, again, None, {})
        self.assertTrue(again.reads)

    def _run_cli(self, task, kind, tracker, cache, planned):
        pid = world(kind)[0]

        async def fake_plan_task(settings, pack, task_text, *a, **k):
            planned["text"] = task_text
            return TestPlan(task_id=pid, env="staging", cases=[
                PlannedCase(id="TC1", title="Value shows", steps=[Step(text="open the portal")], expected="shows")])

        async def fake_plan_feature(settings, pack, feature, fid, env, prefix, *a, **k):
            planned["text"] = "\n".join(b.all_text() for b in feature)
            return TestPlan(task_id=fid, env="staging", cases=[
                PlannedCase(id=f"{fid}.TC1", title="Value shows", steps=[Step(text="open the portal")],
                            expected="shows", source_task=fid)])

        def execute(settings, pack, plan, state, policy, memory):
            state.checkpoint("run done", status="done")
            memory.store.close()
            return 0

        patches = [mock.patch("agent_tester.agents.planner.plan_task", fake_plan_task),
                   mock.patch("agent_tester.feature.plan_feature", fake_plan_feature),
                   mock.patch.object(M, "_execute", execute),
                   mock.patch("agent_tester.gate.plan_gate", lambda *a, **k: (True, [])),
                   mock.patch("agent_tester.main.model_fingerprint", lambda s: {}),
                   mock.patch("agent_tester.main.tracker_for", lambda s, t: tracker),
                   mock.patch("agent_tester.preflight.redmine.Redmine", lambda *a, **k: tracker)]
        for p in patches:
            p.start()
        try:
            with redirect_stdout(io.StringIO()) as out:
                rc = M.cmd_test(self.settings, int(task) if kind == "redmine" else task, None, "staging", False,
                                fresh_plan=True, ticket_cache=cache)
        finally:
            for p in reversed(patches):
                p.stop()
        self.assertEqual(rc, 0, out.getvalue())
        return out.getvalue()

    def test_start_without_a_fetch_leaves_the_cli_to_fetch(self):
        code, _, args = self.start({"task": "186160", "tracker": "redmine", "env": "staging"})
        self.assertEqual(code, 200)
        self.assertNotIn("--ticket-cache", args)
        self.assertEqual(args[:5], ["test", "186160", "--env", "staging", "--tracker"])

    def test_start_fetches_again_when_the_copy_is_older_than_the_limit(self):
        self.card("186160", "redmine")
        S._TICKETS[("redmine", "186160")]["saved_at"] = time.time() - 4000
        before = self.reads("redmine")
        code, _, args = self.start({"task": "186160", "tracker": "redmine", "env": "staging"})
        self.assertIn("--ticket-cache", args)
        self.assertGreater(self.reads("redmine"), before)
        snap = json.loads(Path(args[args.index("--ticket-cache") + 1]).read_text())
        self.assertLess(time.time() - snap["saved_at"], 60)

    def test_wrong_source_for_the_id_and_unknown_source_are_refused(self):
        self.assertEqual(self.card("186160", "jira")[0], 400)
        self.assertEqual(self.card("ABC-1", "redmine")[0], 400)
        self.assertEqual(self.card("186160", "svn")[0], 400)
        self.assertEqual(self.card("", "redmine")[0], 400)
        self.assertEqual(self.start({"task": "186160", "tracker": "svn"})[0], 400)

    def test_jira_not_connected_error_carries_the_connect_flag(self):
        from agent_tester.preflight.jira import JiraError

        def boom(settings, task_id):
            raise JiraError("JIRA_URL is not set (Settings page)")

        with mock.patch("agent_tester.main.tracker_for", boom):
            code, d = self.card("DEMO-7", "jira")
        self.assertEqual(code, 400)
        self.assertTrue(d["connect"])

    def test_nothing_in_the_flow_writes_to_a_tracker(self):
        class ReadOnly(FakeTracker):
            def __getattr__(self, name):
                if name.startswith(("create", "update", "post", "add", "comment", "delete", "transition")):
                    raise AssertionError(f"write call {name}")
                raise AttributeError(name)

        with mock.patch("agent_tester.main.tracker_for",
                        lambda s, t: ReadOnly("redmine", world("redmine")[1])):
            self.assertEqual(self.card("186160", "redmine")[0], 200)


if __name__ == "__main__":
    unittest.main()
