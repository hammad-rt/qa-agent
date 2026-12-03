"""Login failures from an environment outage (auth backend down) are BLOCKED with the reason, never a bad password."""
import asyncio
import contextlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agent_tester.env_errors import classify_env_text, markers_for
from agent_tester.helpers import HelperContext, McpBrowser, load_helpers, run_helper
from agent_tester.helpers.core import login_form
from agent_tester.models import PlannedCase, Requirement, Step, TestPlan
from agent_tester.preflight import health as H
from agent_tester.preflight import login_probe as LP
from agent_tester.run_state import RunState
from agent_tester.coordinator import blocked_turn_result
from agent_tester.models import StepResult

LOGIN = '''- generic [ref=e1]:
  - textbox "Username" [ref=e5]
  - textbox "Password" [ref=e6]
  - button "Log In" [ref=e7]'''
FORM = {"has_password": True, "user": {"idx": 0, "name": "user_name", "label": "Username"},
        "password": {"idx": 1, "name": "pw", "label": "Password"},
        "submit": {"id": "go", "label": "Log In"}}
HOME = '- banner [ref=e1]:\n  - link "Admin" [ref=e2]'


class FakePack:
    slug = "demo"
    root = Path("/nonexistent-pack")
    apps = {"crm": {"label": "CRM", "envs": {"staging": "https://crm.example.test/"},
                    "accounts": {"admin": {"username": "admin-user", "password_env": "DEMO_PW_ADMIN", "role_markers": []},
                                 "editor": {"username": "editor-user", "password_env": "DEMO_PW_EDITOR",
                                            "role_markers": []}}},
            "portal": {"label": "Portal", "envs": {"staging": "https://portal.example.test/"},
                       "accounts": {"customer": {"username": "c", "password_env": "DEMO_PW_C", "role_markers": []}}}}
    config = {"manual_login_apps": ["portal"], "error_markers": ["custom outage banner"], "helpers": {"login_form": {}}}

    def url(self, app, env):
        return self.apps[app]["envs"][env]

    def accounts(self, app):
        return self.apps.get(app, {}).get("accounts", {})


class FakeLoginBrowser:
    """A login form; after the click it either logs in or stays with the given error text."""

    def __init__(self, error="", page_extra="", ok=False, no_form_page=None):
        self.error, self.page_extra, self.ok, self.no_form_page = error, page_extra, ok, no_form_page
        self.clicked, self.calls = False, []

    async def __call__(self, tool, args):
        self.calls.append(tool)
        if tool == "browser_evaluate":
            if self.no_form_page is not None:
                return json.dumps({"has_password": False, "error": ""})
            if self.clicked and self.ok:
                return json.dumps({"has_password": False})
            return json.dumps({**FORM, "error": self.error if self.clicked else ""})
        if tool == "browser_snapshot":
            if self.no_form_page is not None:
                return self.no_form_page
            return HOME if (self.clicked and self.ok) else LOGIN + self.page_extra
        if tool == "browser_click":
            self.clicked = True
        return "ok"


def run_login(browser, account="editor", state=None):
    pack = FakePack()
    ctx = HelperContext(pack=pack, env="staging", app="crm", case_id="TC4", state=state, policy=None)
    info = load_helpers(pack)["login_form"]
    env = {"DEMO_PW_EDITOR": "pw-x", "DEMO_PW_ADMIN": "pw-y", "LOGIN_WAIT": "0"}
    with mock.patch.dict(os.environ, env):
        return asyncio.run(run_helper(info, McpBrowser(browser), ctx, {"account": account}))


class Classifier(unittest.TestCase):
    def test_outage_texts_are_environment(self):
        for t in ("Can't contact LDAP server", "Can\u2019t contact LDAP server", "Unable to contact LDAP server",
                  "502 Bad Gateway", "Service Unavailable", "The authentication service is unavailable",
                  "Database error: too many connections"):
            with self.subTest(t=t):
                self.assertIsNotNone(classify_env_text(t))

    def test_password_texts_are_not(self):
        for t in ("Invalid username or password", "You must specify a valid username and password.",
                  "Wrong password, try again", "Account locked"):
            with self.subTest(t=t):
                self.assertIsNone(classify_env_text(t))

    def test_pack_adds_app_specific_markers(self):
        self.assertIsNone(classify_env_text("custom outage banner"))
        self.assertEqual(classify_env_text("Custom Outage Banner", FakePack()), "custom outage banner")
        self.assertIn("custom outage banner", markers_for(FakePack()))
        self.assertEqual(H.classify_page_error("bad gateway"), "bad gateway")      # the health check shares the list

    def test_core_has_no_app_or_host_specific_text(self):
        import agent_tester.env_errors as E
        src = Path(E.__file__).read_text().lower()
        for word in ("savostore", "rolustech", "suitecrm"):
            self.assertNotIn(word, src)


class LoginHelperOutage(unittest.TestCase):
    def test_ldap_text_on_the_form_is_an_environment_block(self):
        out = run_login(FakeLoginBrowser(error="Can't contact LDAP server"))
        self.assertEqual(out["error_kind"], "environment")
        self.assertIn("not a wrong password", out["error"])
        self.assertIn("Do not retry", out["error"])

    def test_outage_text_outside_the_alert_box_is_found_in_the_page(self):
        out = run_login(FakeLoginBrowser(error="", page_extra='\n  - text: Can\'t contact LDAP server'))
        self.assertEqual(out["error_kind"], "environment")

    def test_wrong_password_stays_a_rejection(self):
        out = run_login(FakeLoginBrowser(error="Invalid username or password"))
        self.assertEqual(out["error_kind"], "rejected")
        self.assertIn("login failed", out["error"])

    def test_outage_page_without_a_form(self):
        out = run_login(FakeLoginBrowser(no_form_page="### Page\n- heading \"502 Bad Gateway\" [ref=e1]"))
        self.assertEqual(out["error_kind"], "environment")

    def test_plain_missing_form_is_unchanged(self):
        out = run_login(FakeLoginBrowser(no_form_page="- heading \"Home\" [ref=e1]"))
        self.assertIn("no login form", out["error"])
        self.assertNotIn("error_kind", out)

    def test_success_is_unchanged(self):
        out = run_login(FakeLoginBrowser(ok=True), account="admin")
        self.assertEqual(out["values"]["logged_in"], "yes")

    def test_environment_block_never_asks_for_a_password(self):
        # run() re-prompts only for LoginRejected; an environment block goes straight through.
        asked = []
        acct = {"password_env": "DEMO_PW_EDITOR", "username": "editor-user"}

        async def fake_attempt(*a):
            raise login_form.LoginEnvironmentDown("environment problem on crm")

        ctx = SimpleNamespace(account=lambda a: acct, app="crm", ask=lambda *a: asked.append(a))
        with mock.patch.object(login_form, "_attempt", fake_attempt), self.assertRaises(login_form.LoginEnvironmentDown):
            asyncio.run(login_form.run(None, ctx, "editor"))
        self.assertEqual(asked, [])
        self.assertFalse(issubclass(login_form.LoginEnvironmentDown, login_form.LoginRejected))


class BlockedFromTesterSession(unittest.TestCase):
    """The tester turn ends BLOCKED with the reason, and a second login_form call does not touch the page again."""

    def test_e2e_stub_tester_turn_is_blocked_not_a_reprompt(self):
        from agent_tester.evals.loop_replay import make_session
        from agent_tester.agents import tester as T
        with tempfile.TemporaryDirectory() as d:
            s = make_session({"case_id": "TC4", "steps": [{"n": 1}]}, Path(d) / "run", app="crm")
            s.pack = FakePack()
            s.policy.allow_hosts.append("crm.example.test")
            s.helpers = load_helpers(s.pack)
            s.toolset = object()
            tools = {f.__name__: f for f in s.tools()}
            browser = FakeLoginBrowser(error="Can't contact LDAP server")
            ctx = SimpleNamespace()

            async def go():
                with mock.patch("agent_tester.helpers.adk_caller", lambda ts, tc: browser), \
                        mock.patch.dict(os.environ, {"DEMO_PW_EDITOR": "pw", "LOGIN_WAIT": "0"}):
                    first = await tools["run_helper"]("login_form", json.dumps({"account": "editor"}), ctx)
                    n = len(browser.calls)
                    second = await tools["run_helper"]("login_form", json.dumps({"account": "editor"}), ctx)
                    return first, second, n, len(browser.calls)
            first, second, n1, n2 = asyncio.run(go())
        self.assertEqual(first["error_kind"], "environment")
        self.assertIn("BLOCKED", first["next"].upper())
        self.assertEqual(second["error_kind"], "environment")
        self.assertEqual(n1, n2, "the page was not hit again")
        self.assertTrue(s.finished and s.result.notes.startswith("BLOCKED:"))
        r = blocked_turn_result("TC4", "x", "crm", s.result, [s.result])
        self.assertEqual(r.verdict, "BLOCKED")
        self.assertIn("LDAP", r.note)


class PreflightLoginProbe(unittest.TestCase):
    def plan(self):
        reqs = [Requirement(key="account.crm.admin", kind="account", value="admin-user"),
                Requirement(key="account.crm.editor", kind="account", value="editor-user"),
                Requirement(key="account.portal.customer", kind="account", value="c"),
                Requirement(key="env.staging.crm", kind="url", value="https://crm.example.test/")]
        return TestPlan(task_id=1, env="staging", requirements=reqs,
                        cases=[PlannedCase(id="TC1", title="t", steps=[Step(text="x", app="crm")])])

    def factory(self, per_account):
        """per-account FakeLoginBrowser by the order the probe asks for them."""
        queue = list(per_account)

        @contextlib.asynccontextmanager
        async def f(app):
            yield queue.pop(0)
        return f

    def test_targets_skip_manual_login_apps_and_unknown_accounts(self):
        self.assertEqual(LP.probe_targets(FakePack(), self.plan()), [("crm", "admin"), ("crm", "editor")])

    def test_off_unless_the_pack_opts_in(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(LP.run_login_probes(FakePack(), self.plan(), RunState(Path(d) / "r")), [])

    def test_broken_editor_blocks_while_admin_is_ok(self):
        factory = self.factory([FakeLoginBrowser(ok=True), FakeLoginBrowser(error="Can't contact LDAP server")])
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(
                os.environ, {"DEMO_PW_EDITOR": "p", "DEMO_PW_ADMIN": "p", "LOGIN_WAIT": "0"}):
            findings = LP.run_login_probes(FakePack(), self.plan(), RunState(Path(d) / "r"), factory=factory,
                                           enabled=True)
        by = {f.target: f for f in findings}
        self.assertEqual(by["crm login as admin"].severity, "ok")
        self.assertEqual(by["crm login as editor"].severity, "block")
        self.assertIn("BLOCKED", by["crm login as editor"].text)
        self.assertNotIn("pw", " ".join(f.text for f in findings).replace("password", ""))

    def test_rejected_password_is_only_a_warning(self):
        factory = self.factory([FakeLoginBrowser(error="Invalid username or password")] * 2)
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(
                os.environ, {"DEMO_PW_EDITOR": "p", "DEMO_PW_ADMIN": "p", "LOGIN_WAIT": "0"}):
            findings = LP.run_login_probes(FakePack(), self.plan(), RunState(Path(d) / "r"), factory=factory,
                                           enabled=True)
        self.assertEqual({f.severity for f in findings}, {"warn"})

    def test_a_crashing_probe_is_a_warning_not_a_crash(self):
        @contextlib.asynccontextmanager
        async def boom(app):
            raise OSError("no chrome")
            yield
        with tempfile.TemporaryDirectory() as d:
            findings = LP.run_login_probes(FakePack(), self.plan(), RunState(Path(d) / "r"), factory=boom, enabled=True)
        self.assertEqual({f.severity for f in findings}, {"warn"})

    def test_apply_health_stops_on_a_blocked_account_and_run_anyway_continues(self):
        factory_args = lambda: self.factory([FakeLoginBrowser(ok=True), FakeLoginBrowser(error="Can't contact LDAP server")])
        pack = FakePack()
        pack.config = {**FakePack.config, "preflight_login": True}
        pack.slug = "demo"
        S = SimpleNamespace(llm_base_url="", llm_api_key="", llm_model="", redmine_url="", redmine_api_key="",
                            jira_url="", jira_api_token="")
        env = {"DEMO_PW_EDITOR": "p", "DEMO_PW_ADMIN": "p", "LOGIN_WAIT": "0"}
        for run_anyway, want in ((False, 2), (True, None)):
            with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, env), \
                    mock.patch.object(H, "run_health", return_value=[]):
                st = RunState(Path(d) / "r")
                lines = []
                got = H.apply_health(S, pack, self.plan(), st, run_anyway=run_anyway, out=lines.append,
                                     login_factory=factory_args())
                self.assertEqual(got, want)
                self.assertIn("editor", "\n".join(lines))
                self.assertTrue(any(f["kind"] == "login" and f["severity"] == "block"
                                    for f in st.data["preflight"]["findings"]))


if __name__ == "__main__":
    unittest.main()
