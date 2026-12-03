"""Jira task end to end with stubs (no network): key -> fetch -> plan -> run -> results saved locally, with no
Jira write; and the manual send: refused while JIRA_ALLOW_POST is off, exactly one comment when on and approved."""
import dataclasses
import io
import json
import re
import shutil
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import yaml

from agent_tester import main as M
from agent_tester.config import ROOT, Settings
from agent_tester.models import CaseResult, PlannedCase, Step, TestPlan
from agent_tester.preflight import jira as J
from agent_tester.run_state import RunState

KEY = "DEMO-7"


def jira_issue(key, summary, subtasks=(), desc="Shows the total."):
    return {"key": key, "names": {}, "fields": {
        "summary": summary, "description": desc, "project": {"key": "DEMO", "name": "Demo"},
        "issuetype": {"name": "Story"}, "status": {"name": "In QA"}, "priority": {"name": "Medium"},
        "subtasks": [{"key": k, "fields": {"summary": s}} for k, s in subtasks],
        "attachment": [], "comment": {"comments": []}, "issuelinks": []}}


ISSUES = {KEY: jira_issue(KEY, "Cart total", [("DEMO-8", "Test Cases - Cart total")]),
          "DEMO-8": jira_issue("DEMO-8", "Test Cases - Cart total", desc="TC1: open cart, total shows")}


class RecordingMcp:
    """Stub Rovo MCP session. Records every tool call."""
    TOOLS = ["getJiraIssue", "execute", "addOrEditJiraIssueComment", "createJiraIssue", "searchJiraIssuesUsingJql"]

    def __init__(self):
        self.calls = []

    async def list_tools(self):
        return types.SimpleNamespace(tools=[types.SimpleNamespace(name=n) for n in self.TOOLS])

    async def call_tool(self, name, args):
        self.calls.append((name, args))
        if name == "getJiraIssue":
            body = ISSUES[args["issueIdOrKey"]]
        elif name == "execute":
            body = {"comments": []}
        else:
            body = {"id": "10001"}
        return types.SimpleNamespace(isError=False, structuredContent=None,
                                     content=[types.SimpleNamespace(text=json.dumps(body))])

    def writes(self):
        return [c for c in self.calls if c[0] not in ("getJiraIssue",) and
                not (c[0] == "execute" and c[1].get("name") == "listJiraIssueComments")]


def factory(sess):
    async def f():
        async def close():
            pass
        return sess, close
    return f


def make_pack(packs: Path):
    d = packs / "demo"
    d.mkdir(parents=True)
    cfg = {"slug": "demo", "name": "Demo", "jira": {"project_keys": ["DEMO"]},
           "apps": {"web": {"envs": {"staging": "https://app.example.test"}}},
           "allowlist": {"staging": ["app.example.test"]}, "always_ask_actions": ["prod_write", "redmine_post", "send_email"], "risky_patterns": []}
    (d / "pack.yaml").write_text(yaml.safe_dump(cfg))
    (d / "facts.md").write_text("# Demo\n")
    return d


class JiraEndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        make_pack(self.tmp / "packs")
        self.settings = dataclasses.replace(
            Settings.load(), runs_dir=self.tmp / "runs", packs_dir=self.tmp / "packs",
            memory_db=self.tmp / "memory.db", min_free_gb=0, jira_url="https://demo.atlassian.net",
            jira_mode="auto", jira_email="qa@example.test", jira_api_token="stub-token-not-real",
            jira_mcp_url=J.MCP_URL, jira_cloud_id="", jira_allow_post=False)
        self.mcp = RecordingMcp()
        real = J.make_jira
        self.patch_make = mock.patch.object(J, "make_jira", lambda st, **k: real(st, mcp_session_factory=factory(self.mcp)))
        self.patch_make.start()
        self.addCleanup(self.patch_make.stop)

    def _plan(self, *a, **k):
        async def go():
            self.planned_text = a[2]
            return TestPlan(task_id=a[3], env="staging", cases=[
                PlannedCase(id="TC1", title="Total shows", steps=[Step(text="open cart")], expected="total shows")])
        return go()

    def _execute(self, settings, pack, plan, state, policy, memory):
        state.set_result(CaseResult(case_id="TC1", verdict="PASS", expected="total shows", actual="total shows"))
        state.checkpoint("run done", status="done")
        memory.store.close()
        return 0

    def run_default(self):
        with mock.patch("agent_tester.agents.planner.plan_task", self._plan), \
             mock.patch.object(M, "_execute", self._execute), \
             mock.patch("agent_tester.gate.plan_gate", lambda *a, **k: (True, [])), \
             mock.patch("agent_tester.main.model_fingerprint", lambda s: {}), \
             redirect_stdout(io.StringIO()) as out:
            rc = M.cmd_test(self.settings, KEY, None, "staging", False)
        return rc, out.getvalue()

    def test_1_default_run_reads_jira_plans_runs_saves_locally_and_never_writes(self):
        rc, out = self.run_default()
        self.assertEqual(rc, 0, out)
        self.assertIn("Fetching #DEMO-7 from Jira", out)
        self.assertIn("TC1: open cart", self.planned_text)          # the Test Cases subtask reached the planner
        runs = list((self.settings.runs_dir).glob(f"{KEY}-*"))
        self.assertEqual(len(runs), 1)
        st = RunState(runs[0])
        self.assertEqual(st.plan.task_id, KEY)
        self.assertEqual(st.data["results"]["TC1"]["verdict"], "PASS")
        self.assertNotIn("tracker_comment", st.data)
        self.assertTrue(self.mcp.calls)
        self.assertEqual(self.mcp.writes(), [], "a default Jira run must make no write call")
        from agent_tester.preflight.tracker import task_of_run
        self.assertEqual(task_of_run(runs[0].name), KEY)

    def _send(self, approve):
        self.run_default()
        run = next(self.settings.runs_dir.glob(f"{KEY}-*"))
        self.mcp.calls.clear()
        asked = []

        def approver(action, reason, details):
            asked.append(action)
            return approve
        with redirect_stdout(io.StringIO()) as out:
            rc = M.cmd_send_jira(self.settings, run, True, None, approver=approver)
        return rc, out.getvalue(), asked, run

    def test_3_send_refused_while_allow_post_is_off(self):
        rc, out, asked, run = self._send(approve=True)
        self.assertEqual(rc, 3)
        self.assertIn("turned off", out)
        self.assertEqual(asked, [])
        self.assertEqual(self.mcp.calls, [])
        self.assertNotIn("tracker_comment", RunState(run).data)

    def test_2_send_posts_exactly_one_comment_after_approval_with_flag_on(self):
        self.settings = dataclasses.replace(self.settings, jira_allow_post=True)
        rc, out, asked, run = self._send(approve=True)
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(asked), 1)
        self.assertEqual([c[0] for c in self.mcp.calls if c[0] != "getJiraIssue"], ["addOrEditJiraIssueComment"])
        name, args = self.mcp.calls[-1]
        self.assertEqual(args["issueIdOrKey"], KEY)
        self.assertIn("1 PASS", args["commentBody"])
        self.assertNotIn("stub-token-not-real", args["commentBody"])
        self.assertFalse(any("create" in c[0].lower() for c in self.mcp.calls))
        self.assertEqual(RunState(run).data["tracker_comment"]["id"], "10001")
        with redirect_stdout(io.StringIO()) as again:                 # a second send does nothing
            M.cmd_send_jira(self.settings, run, True, None, approver=lambda *a: True)
        self.assertEqual(sum(1 for c in self.mcp.calls if c[0] == "addOrEditJiraIssueComment"), 1)
        self.assertIn("already sent", again.getvalue())

    def test_send_denied_posts_nothing(self):
        self.settings = dataclasses.replace(self.settings, jira_allow_post=True)
        rc, out, asked, run = self._send(approve=False)
        self.assertEqual(rc, 1)
        self.assertEqual(len(asked), 1)
        self.assertEqual(self.mcp.calls, [])

    def test_bugs_post_routes_jira_runs_to_the_gated_send(self):
        self.run_default()
        run = next(self.settings.runs_dir.glob(f"{KEY}-*"))
        with redirect_stdout(io.StringIO()) as out:
            rc = M.cmd_bugs(self.settings, run, True, None)
        self.assertEqual(rc, 3)
        self.assertIn("turned off", out.getvalue())

    def test_cases_post_is_refused_for_jira(self):
        self.run_default()
        run = next(self.settings.runs_dir.glob(f"{KEY}-*"))
        st = RunState(run)
        plan = st.plan.model_copy(update={"cases_source": "generated"})
        st.set_plan(plan)
        with redirect_stdout(io.StringIO()) as out:
            rc = M.cmd_cases(self.settings, run, True, None)
        self.assertEqual(rc, 1)
        self.assertIn("never created on Jira", out.getvalue())
        self.assertEqual(self.mcp.writes(), [])


class Routing(unittest.TestCase):
    def test_cli_accepts_keys_and_numbers(self):
        seen = {}
        with mock.patch.object(M, "cmd_test", lambda s, t, *a, **k: seen.setdefault("t", t) and 0), \
             mock.patch.object(M, "model_host_ok", lambda s: None):
            M._main(["test", "demo-7", "--dry-run"])
            self.assertEqual(seen.pop("t"), "DEMO-7")
            M._main(["test", "186160", "--dry-run"])
            self.assertEqual(seen.pop("t"), 186160)
            with self.assertRaises(SystemExit), redirect_stdout(io.StringIO()):
                M._main(["test", "123", "--tracker", "jira", "--dry-run"])

    def test_pack_found_by_jira_key_and_validates(self):
        from agent_tester.preflight.pack_loader import NoPackFound, find_pack
        from agent_tester.preflight.packs import validate
        with tempfile.TemporaryDirectory() as d:
            make_pack(Path(d))
            pack = find_pack(Path(d), ["DEMO"])
            self.assertEqual(pack.slug, "demo")
            self.assertEqual(validate(pack, Path(d)), [])
            with self.assertRaises(NoPackFound) as cm:
                find_pack(Path(d), ["OTHER"])
            self.assertIn("jira.project_keys", str(cm.exception))
            with self.assertRaises(NoPackFound):
                find_pack(Path(d), [42])

    def test_friendly_error_names_jira(self):
        self.assertTrue(M.friendly_error(J.JiraError("x")).startswith("Jira: "))


class NoJiraCreateCall(unittest.TestCase):
    """(4) The code never creates anything on Jira: no create-issue tool or endpoint anywhere in the package."""

    def test_grep(self):
        bad = re.compile(r"createJiraIssue|create_issue\(|/rest/api/\d/issue['\"]|/rest/api/\d/issue/?\s*['\"]\s*,|"
                         r"createIssueLink|transitionJiraIssue|editJiraIssue(?!Comment)|bulk", re.I)
        hits = []
        for p in (ROOT / "agent_tester").rglob("*.py"):
            for n, line in enumerate(p.read_text().splitlines(), 1):
                if bad.search(line) and "jira" in (p.name + line).lower():
                    hits.append(f"{p.relative_to(ROOT)}:{n}: {line.strip()}")
        self.assertEqual(hits, [])
        src = (ROOT / "agent_tester/preflight/jira.py").read_text()
        self.assertNotIn("def create", src)
        self.assertEqual(re.findall(r"self\.s\.(post|put|delete)\(", src), ["post"])   # only add_comment posts


if __name__ == "__main__":
    unittest.main()
