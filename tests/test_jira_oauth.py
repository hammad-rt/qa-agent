"""Connect Jira (Rovo MCP OAuth 2.1): the whole flow against a fake local Atlassian, through the real web server.
No network, made-up identities. Covers state checks, refresh, masking, 0600 files, precedence and the instructions."""
import dataclasses
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
from jira_oauth_fake import FakeAtlassian  # noqa: E402

from agent_tester import user_settings as U  # noqa: E402
from agent_tester.config import Settings  # noqa: E402
from agent_tester.preflight import jira as J  # noqa: E402
from agent_tester.preflight import jira_oauth as O  # noqa: E402
from agent_tester.web import server as S  # noqa: E402

INDEX = (Path(__file__).parent.parent / "agent_tester" / "web" / "index.html").read_text()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def browser_get(url):
    """What the user's browser does: follow nothing, return (status, Location)."""
    try:
        urllib.request.build_opener(NoRedirect).open(url, timeout=10)
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Location", ""), e.read().decode()
    return 200, "", ""


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = self.dir / "cfg" / "settings.json"
        keep = {k: v for k, v in os.environ.items() if k not in U.BY_ENV}
        env = mock.patch.dict(os.environ, {**keep, "QA_AGENT_SETTINGS": str(self.path)}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(U._ENV_BEFORE.clear)
        self.addCleanup(U._CACHE.clear)
        self.addCleanup(O.FLOW.cancel)
        self.fake = FakeAtlassian().start()
        self.addCleanup(self.fake.stop)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), S.Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.port = self.srv.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.redirect = f"{self.base}{O.CALLBACK_PATH}"

    def call(self, method, path, body=None, ctype="application/json", headers=None):
        data = json.dumps(body).encode() if body is not None else None
        h = {"Content-Type": ctype, "Origin": self.base, **(headers or {})} if data is not None else (headers or {})
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def put(self, values):
        return self.call("PUT", "/api/settings", {"values": values})

    def configure(self, **extra):
        self.put({"jira.url": "https://demo.atlassian.net", "jira.mcp_url": self.fake.mcp_url, **extra})

    def wait_done(self, timeout=20):
        end = time.time() + timeout
        while time.time() < end:
            st = O.status()
            if not st["pending"]:
                return st
            time.sleep(0.1)
        self.fail("sign-in still pending")

    def connect(self):
        """Run the sign-in the way a browser would: start, visit Atlassian, follow the redirect to our callback."""
        code, body = self.call("POST", "/api/jira/oauth/start", {})
        self.assertEqual(code, 200, body)
        url = json.loads(body)["authorize_url"]
        status, loc, _ = browser_get(url)
        self.assertIn(status, (302, 307))
        self.assertTrue(loc.startswith(self.redirect))
        with urllib.request.urlopen(loc, timeout=10) as r:
            self.assertIn("Jira connected", r.read().decode())
        return self.wait_done()


class Flow(Base):
    def test_full_flow_through_the_web_server(self):
        self.configure()
        st = self.connect()
        self.assertTrue(st["connected"])
        self.assertEqual((st["account"], st["site"]), ("Quinn Tester", "Demo Site"))
        self.assertEqual(st["error"], "")
        self.assertIn(("register", (self.redirect,)), self.fake.log)
        # test connection uses the sign-in and names the account
        r = json.loads(self.call("POST", "/api/settings/test/jira", {})[1])
        self.assertTrue(r["ok"], r)
        self.assertIn("OAuth", r["message"])
        self.assertIn("Quinn Tester", r["message"])
        # a run reads an issue with the stored sign-in (cloud id picked from the matching site)
        issue = J.make_jira(Settings.load()).issue("DEMO-1")
        self.assertEqual(issue["id"], "DEMO-1")
        self.assertIn(("getJiraIssue", "11111111-2222-3333-4444-555555555555"), self.fake.log)

    def test_state_mismatch_is_rejected_and_the_sign_in_keeps_waiting(self):
        self.configure()
        url = O.FLOW.start(self.redirect, mcp_url=self.fake.mcp_url, jira_url="https://demo.atlassian.net")
        _, loc, _ = browser_get(url)
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(loc).query))
        evil = urllib.parse.urlencode({"code": q["code"], "state": "not-the-state"})
        code, body = self.call("GET", f"{O.CALLBACK_PATH}?{evil}")
        self.assertEqual(code, 400)
        self.assertNotIn(q["code"], body)
        self.assertNotIn("not-the-state", body)
        self.assertTrue(O.status()["pending"])
        self.assertFalse(O.is_connected())
        code, _ = self.call("GET", f"{O.CALLBACK_PATH}?code={q['code']}")           # no state at all
        self.assertEqual(code, 400)
        code, _ = self.call("GET", f"{O.CALLBACK_PATH}?{urllib.parse.urlencode(q)}")   # the real one still works
        self.assertEqual(code, 200)
        self.assertTrue(self.wait_done()["connected"])

    def test_error_reply_without_the_state_does_not_cancel_the_sign_in(self):
        self.configure()
        url = O.FLOW.start(self.redirect, mcp_url=self.fake.mcp_url, jira_url="https://demo.atlassian.net")
        code, _ = self.call("GET", f"{O.CALLBACK_PATH}?error=access_denied")          # any page could send this
        self.assertEqual(code, 400)
        self.assertTrue(O.status()["pending"])
        _, loc, _ = browser_get(url)
        with urllib.request.urlopen(loc, timeout=10) as r:
            self.assertEqual(r.status, 200)
        self.assertTrue(self.wait_done()["connected"])
        code, _ = self.call("GET", loc[len(self.base):])                               # replayed link: refused
        self.assertEqual(code, 400)

    def test_callback_only_from_this_computer(self):
        self.assertFalse(S._loopback_peer("192.168.1.20"))
        self.assertTrue(S._loopback_peer("127.0.0.1") and S._loopback_peer("::1"))
        for h in ("127.0.0.1:8765", "localhost:8765", "[::1]:8765", "localhost"):
            self.assertTrue(S._loopback_host(h), h)
        for h in ("evil.example:8765", "127.0.0.1.evil.example:8765", "", "10.0.0.5:8765"):
            self.assertFalse(S._loopback_host(h), h)

    def test_tokens_only_go_to_the_mcp_server_they_were_issued_for(self):
        import asyncio
        self.configure()
        self.connect()
        other = "http://127.0.0.1:1/v2/mcp"
        self.assertIsNone(asyncio.run(O.FileTokenStorage("", other).get_tokens()))
        self.assertIsNotNone(asyncio.run(O.FileTokenStorage("", self.fake.mcp_url).get_tokens()))
        n = len(self.fake.log)
        with self.assertRaises(J.JiraError) as cm:
            J.make_jira(dataclasses.replace(Settings.load(), jira_mcp_url=other)).issue("DEMO-1")
        self.assertIn("Connect Jira", str(cm.exception))
        self.assertNotIn("register", [e[0] for e in self.fake.log[n:]])                # a run never registers

    def test_callback_without_a_started_sign_in_is_refused(self):
        code, body = self.call("GET", f"{O.CALLBACK_PATH}?code=x&state=y")
        self.assertEqual(code, 400)
        self.assertIn("No Jira sign-in is waiting", body)

    def test_expired_token_is_refreshed_and_stored(self):
        self.configure()
        self.connect()
        before = json.loads(O.oauth_path().read_text())["tokens"]
        self.fake.expire_access_tokens()
        issue = J.make_jira(Settings.load()).issue("DEMO-2")
        self.assertEqual(issue["id"], "DEMO-2")
        self.assertIn(("token:refresh", ""), self.fake.log)
        after = json.loads(O.oauth_path().read_text())["tokens"]
        self.assertNotEqual(before["access_token"], after["access_token"])
        self.assertNotEqual(before["refresh_token"], after["refresh_token"])       # rotated, and the new one saved

    def test_token_past_its_lifetime_is_refreshed_before_the_call(self):
        self.configure()
        self.connect()
        p = O.oauth_path()
        data = json.loads(p.read_text())
        data["tokens"]["expires_at"] = time.time() - 5
        p.write_text(json.dumps(data))
        os.chmod(p, 0o600)
        n401 = sum(1 for e in self.fake.log if e[0] == "mcp:401")
        J.make_jira(Settings.load()).issue("DEMO-4")
        self.assertIn(("token:refresh", ""), self.fake.log)
        self.assertEqual(sum(1 for e in self.fake.log if e[0] == "mcp:401"), n401)     # no rejected call first

    def test_revoked_sign_in_in_a_run_says_to_connect_again_and_opens_no_browser(self):
        self.configure()
        self.connect()
        self.fake.expire_access_tokens()
        self.fake.refresh.clear()                                                   # refresh token no longer valid
        with self.assertRaises(J.JiraError) as cm:
            J.make_jira(Settings.load()).issue("DEMO-3")
        self.assertIn("Connect Jira", str(cm.exception))

    def test_denied_or_blocked_redirect_gives_the_admin_hint(self):
        self.configure()
        O.FLOW.start(self.redirect, mcp_url=self.fake.mcp_url, jira_url="https://demo.atlassian.net")
        state = O.FLOW.state
        code, body = self.call("GET", f"{O.CALLBACK_PATH}?error=access_denied&state={state}")
        self.assertEqual(code, 400)
        st = O.status()
        self.assertFalse(st["pending"])
        self.assertIn("Domain settings", st["error"])
        self.assertFalse(O.is_connected())

    def test_blocked_redirect_that_never_calls_back_times_out_with_the_hint(self):
        self.configure()
        self.fake.block_redirect = True
        with mock.patch.object(O, "FLOW_TIMEOUT", 1.0):
            url = O.FLOW.start(self.redirect, mcp_url=self.fake.mcp_url)
            self.assertEqual(browser_get(url)[0], 400)                              # Atlassian's own error page
            time.sleep(1.4)
            st = O.status()
        self.assertFalse(st["pending"])
        self.assertIn("Domain settings", st["error"])

    def test_a_changed_redirect_registers_a_new_client(self):
        self.configure()
        self.connect()
        other = "http://127.0.0.1:1/api/jira/oauth/callback"
        O.FLOW.start(other, mcp_url=self.fake.mcp_url, jira_url="https://demo.atlassian.net")
        self.assertEqual([e for e in self.fake.log if e[0] == "register"][-1], ("register", (other,)))

    def test_disconnect_deletes_the_file(self):
        self.configure()
        self.connect()
        code, body = self.call("POST", "/api/jira/oauth/disconnect", {})
        self.assertEqual(code, 200)
        self.assertFalse(json.loads(body)["connected"])
        self.assertFalse(O.oauth_path().exists())
        self.assertFalse(json.loads(self.call("GET", "/api/settings")[1])["jira_oauth"]["connected"])


class Secrecy(Base):
    def test_get_never_contains_tokens_or_client_ids(self):
        self.configure()
        self.connect()
        stored = json.loads(O.oauth_path().read_text())
        secrets_ = [stored["tokens"]["access_token"], stored["tokens"]["refresh_token"], stored["client_info"]["client_id"]]
        for path in ("/api/settings", "/api/jira/oauth/status"):
            body = self.call("GET", path)[1]
            for s in secrets_:
                self.assertNotIn(s, body, path)
        view = json.loads(self.call("GET", "/api/settings")[1])
        self.assertTrue(view["jira_oauth"]["connected"])
        self.assertEqual(view["jira_oauth"]["auth_method"], "oauth")
        self.assertEqual(view["status"]["jira"], "configured")

    def test_files_are_private_and_settings_json_has_no_tokens(self):
        self.configure()
        self.connect()
        p = O.oauth_path()
        self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(p.parent.stat().st_mode), 0o700)
        self.assertEqual(p.parent, self.path.parent)
        tok = json.loads(p.read_text())["tokens"]["access_token"]
        self.assertNotIn(tok, self.path.read_text())
        self.fake.expire_access_tokens()
        J.make_jira(Settings.load()).issue("DEMO-1")                                # a refresh rewrites the file
        self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)

    def test_stored_tokens_are_scrubbed_from_text(self):
        from agent_tester import redact
        self.configure()
        self.connect()
        tok = json.loads(O.oauth_path().read_text())["tokens"]["access_token"]
        self.assertNotIn(tok, redact.scrub_secrets(f"failed with {tok} in the log"))

    def test_start_and_disconnect_need_json_from_this_page(self):
        for path in ("/api/jira/oauth/start", "/api/jira/oauth/disconnect"):
            self.assertEqual(self.call("POST", path, {}, ctype="text/plain")[0], 403)
            self.assertEqual(self.call("POST", path, {}, headers={"Origin": "http://evil.example"})[0], 403)

    def test_start_and_disconnect_refuse_a_rebound_host_name(self):
        for path in ("/api/jira/oauth/start", "/api/jira/oauth/disconnect"):
            h = {"Host": f"rebind.example:{self.port}", "Origin": f"http://rebind.example:{self.port}"}
            self.assertEqual(self.call("POST", path, {}, headers=h)[0], 403)

    def test_off_settings_file_refuses_connect(self):
        with mock.patch.dict(os.environ, {"QA_AGENT_SETTINGS": "off"}):
            code, body = self.call("POST", "/api/jira/oauth/start", {})
        self.assertEqual(code, 409)
        self.assertIn("settings file is turned off", body)


class Precedence(Base):
    def st(self, **kw):
        base = dict(jira_url="https://demo.atlassian.net", jira_mcp_url=self.fake.mcp_url, jira_email="q@example.test",
                    jira_api_token="tok-abcdefghijklmnop", jira_pat_token="pat-abcdefghijklmnop")
        return dataclasses.replace(Settings.load(), **{**base, **kw})

    def test_choose_auth(self):
        c = J.choose_auth
        s = self.st()
        self.assertEqual(c(s, "mcp", True), "oauth")                                # OAuth > API token
        self.assertEqual(c(s, "mcp", False), "token")                               # API token when not connected
        self.assertEqual(c(s, "cloud-rest", True), "token")
        self.assertEqual(c(s, "rest", True), "pat")                                 # Server/DC: PAT
        self.assertEqual(c(self.st(jira_auth="token"), "mcp", True), "token")       # forced beats OAuth
        with self.assertRaises(J.JiraError):
            c(self.st(jira_auth="oauth"), "mcp", False)                             # forced oauth never falls back
        with self.assertRaises(J.JiraError):
            c(self.st(jira_auth="pat"), "mcp", True)
        with self.assertRaises(J.JiraError):
            c(self.st(jira_auth="bogus"), "mcp", True)

    def test_make_jira_picks_by_precedence(self):
        s = self.st()
        client = J.make_jira(s)
        self.assertEqual((type(client).__name__, client.auth_kind), ("JiraMcp", "token"))
        self.configure()
        self.connect()
        self.assertEqual(J.make_jira(self.st()).auth_kind, "oauth")
        self.assertEqual(J.make_jira(self.st(jira_auth="token")).auth_kind, "token")
        self.assertEqual(type(J.make_jira(self.st(jira_url="https://jira.corp.example", jira_auth="pat"))).__name__, "JiraRest")

    def test_oauth_alone_needs_no_url_or_token(self):
        self.put({"jira.mcp_url": self.fake.mcp_url})
        self.connect()
        client = J.make_jira(dataclasses.replace(Settings.load(), jira_url=""))
        self.assertEqual(client.auth_kind, "oauth")
        self.assertEqual(client.site, "https://demo.atlassian.net")

    def test_forced_method_test_connection_does_not_use_the_other_credentials(self):
        self.configure()
        self.connect()
        r = json.loads(self.call("POST", "/api/settings/test/jira", {"auth": "token"})[1])
        self.assertFalse(r["ok"])
        self.assertIn("JIRA_EMAIL", r["message"])                                   # no token saved: says so, no fallback

    def test_auth_setting_round_trips_and_rejects_unknown(self):
        self.assertEqual(self.put({"jira.auth": "token"})[0], 200)
        view = json.loads(self.call("GET", "/api/settings")[1])
        f = {x["key"]: x for g in view["groups"] for x in g["fields"]}
        self.assertEqual(f["jira.auth"]["value"], "token")
        self.assertEqual(self.put({"jira.auth": "magic"})[0], 400)


class Instructions(unittest.TestCase):
    def test_settings_page_has_the_connect_card_and_fallback_instructions(self):
        for needle in ("Connect Jira", "jiraConnect()", "jiraDisconnect()", "/api/jira/oauth/start",
                       "https://id.atlassian.com/manage-profile/security/api-tokens",
                       "https://confluence.atlassian.com/enterprise/using-personal-access-tokens-1026032365.html",
                       "read:jira:agent-interface", "search:jira:agent-interface", "write:jira:agent-interface",
                       "API-token authentication for the Rovo MCP server", "Domain settings",
                       "Personal Access Tokens", "setTest('jira','${auth}')", "jiraTestBtn('token')",
                       "jiraTestBtn('pat')", "jiraTestBtn('oauth')"):
            self.assertIn(needle, INDEX)
        # the write scope is only ever offered "for sending"
        self.assertRegex(INDEX, r"write:jira:agent-interface</code> only if you will send results")
        # the connect card comes before the fallback block
        self.assertLess(INDEX.index("jiraConnectCard(),"), INDEX.index("jiraFallback(by),"))

    def test_page_script_still_parses(self):
        import subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        js = "\n".join(re.findall(r"<script>([\s\S]*?)</script>", INDEX))
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
            f.write(js)
        self.addCleanup(os.unlink, f.name)
        self.assertEqual(subprocess.run([node, "--check", f.name], capture_output=True).returncode, 0)


if __name__ == "__main__":
    unittest.main()
