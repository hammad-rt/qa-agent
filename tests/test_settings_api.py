"""Settings endpoints and the Jira send button gating, over a real local HTTP server (no external network)."""
import json
import os
import shutil
import stat
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from agent_tester import user_settings as U
from agent_tester.web import server as S
from agent_tester.web import settings_api as A

SECRETS = {"jira.api_token": "tok-abcdefghijklmnop", "redmine.api_key": "rk-abcdefghijklmnop",
           "jira.pat_token": "pat-zyxwvutsrqponm", "llm.api_key": "llm-key-abcdefghijk"}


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
        self.runs = self.dir / "runs"
        self.runs.mkdir()
        p = mock.patch.object(S, "RUNS", self.runs)
        p.start()
        self.addCleanup(p.stop)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), S.Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def call(self, method, path, body=None, ctype="application/json", headers=None):
        data = json.dumps(body).encode() if body is not None else None
        h = {"Content-Type": ctype, "Origin": self.base, **(headers or {})} if data is not None else (headers or {})
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def put(self, values, **k):
        return self.call("PUT", "/api/settings", {"values": values, **k})


class GetAndSave(Base):
    def test_get_never_returns_secret_values(self):
        os.environ["LLM_API_KEY"] = SECRETS["llm.api_key"]            # a secret that only lives in .env / env
        code, _ = self.put(SECRETS)
        self.assertEqual(code, 200)
        code, text = self.call("GET", "/api/settings")
        self.assertEqual(code, 200)
        for v in SECRETS.values():
            self.assertNotIn(v, text)
        # nor in the save response
        code, text = self.put({"redmine.url": "https://redmine.example.test"})
        for v in SECRETS.values():
            self.assertNotIn(v, text)
        f = {x["key"]: x for g in json.loads(self.call("GET", "/api/settings")[1])["groups"] for x in g["fields"]}
        self.assertTrue(f["jira.api_token"]["set"])
        self.assertEqual(f["jira.api_token"]["masked"], A.MASK)
        self.assertNotIn("value", f["jira.api_token"])

    def test_file_created_0600_in_0700_dir(self):
        self.assertFalse(self.path.exists())
        self.put({"jira.url": "https://example.atlassian.net", "jira.api_token": SECRETS["jira.api_token"]})
        self.assertEqual(oct(stat.S_IMODE(self.path.stat().st_mode)), "0o600")
        self.assertEqual(oct(stat.S_IMODE(self.path.parent.stat().st_mode)), "0o700")
        self.assertEqual(json.loads(self.path.read_text())["jira"]["api_token"], SECRETS["jira.api_token"])

    def test_blank_or_masked_secret_keeps_existing_value(self):
        self.put({"redmine.api_key": SECRETS["redmine.api_key"]})
        for blank in ("", "   ", A.MASK, None):
            code, _ = self.put({"redmine.api_key": blank, "redmine.url": "https://redmine.example.test"})
            self.assertEqual(code, 200)
            U._CACHE.clear()
            self.assertEqual(U.load()["redmine.api_key"], SECRETS["redmine.api_key"])
        self.put({"redmine.api_key": "rk-newnewnewnewnew1"})
        U._CACHE.clear()
        self.assertEqual(U.load()["redmine.api_key"], "rk-newnewnewnewnew1")

    def test_source_tags_saved_env_default(self):
        os.environ["LLM_MODEL"] = "env-model"
        self.put({"redmine.url": "https://redmine.example.test"})
        f = {x["key"]: x for g in json.loads(self.call("GET", "/api/settings")[1])["groups"] for x in g["fields"]}
        self.assertEqual(f["redmine.url"]["source"], "saved")
        self.assertEqual(f["llm.model"]["source"], "env")
        self.assertEqual(f["llm.max_tokens"]["source"], "default")
        self.assertEqual(f["llm.model"]["value"], "env-model")
        self.put({}, reset=["redmine.url"])
        f = {x["key"]: x for g in json.loads(self.call("GET", "/api/settings")[1])["groups"] for x in g["fields"]}
        self.assertEqual(f["redmine.url"]["source"], "default")

    def test_jira_allow_post_defaults_off_and_round_trips(self):
        f = {x["key"]: x for g in json.loads(self.call("GET", "/api/settings")[1])["groups"] for x in g["fields"]}
        self.assertIs(f["jira.allow_post"]["value"], False)
        self.put({"jira.allow_post": True})
        f = {x["key"]: x for g in json.loads(self.call("GET", "/api/settings")[1])["groups"] for x in g["fields"]}
        self.assertIs(f["jira.allow_post"]["value"], True)

    def test_validation_errors_are_400_and_write_nothing(self):
        for bad in ({"jira.url": "ftp://x"}, {"jira.mode": "soap"}, {"llm.max_tokens": "lots"}, {"nope": 1}):
            code, text = self.put(bad)
            self.assertEqual(code, 400, text)
        self.assertFalse(self.path.exists())

    def test_changes_apply_to_next_run_without_restart(self):
        from agent_tester.config import Settings
        self.put({"llm.model": "model-one", "redmine.url": "https://one.example.test"})
        self.assertEqual(Settings.load().llm_model, "model-one")
        self.put({"llm.model": "model-two"})
        self.assertEqual(Settings.load().llm_model, "model-two")

    def test_cross_site_and_non_json_writes_refused(self):
        self.assertEqual(self.call("PUT", "/api/settings", {"values": {}}, ctype="text/plain")[0], 403)
        self.assertEqual(self.call("PUT", "/api/settings", {"values": {}}, headers={"Origin": "http://evil.test"})[0], 403)
        self.assertEqual(self.call("POST", "/api/settings/test/jira", {}, ctype="text/plain")[0], 403)
        self.assertFalse(self.path.exists())

    def test_status_pills(self):
        st = json.loads(self.call("GET", "/api/settings")[1])["status"]
        self.assertEqual(st["jira"], "not_configured")
        self.put({"jira.url": "https://example.atlassian.net", "jira.email": "qa@example.test",
                  "jira.api_token": SECRETS["jira.api_token"]})
        self.assertEqual(json.loads(self.call("GET", "/api/settings")[1])["status"]["jira"], "configured")


class TestConnection(Base):
    def test_jira_redmine_model_stubs_and_no_secret_in_replies(self):
        self.put({"jira.url": "https://example.atlassian.net", "jira.email": "qa@example.test",
                  "jira.api_token": SECRETS["jira.api_token"], "redmine.url": "https://redmine.example.test",
                  "redmine.api_key": SECRETS["redmine.api_key"], "llm.base_url": "http://llm.example.test/v1",
                  "llm.model": "m1", "llm.api_key": SECRETS["llm.api_key"]})
        seen = {}

        class FakeJira:
            def test_connection(self):
                return "Connected to the Atlassian Rovo MCP server (7 tools)"

        def fake_make(st, **k):
            seen["jira"] = (st.jira_url, st.jira_api_token)
            return FakeJira()

        class Resp:
            status_code = 200
            def json(self):
                return {"data": [{"id": "m1"}]} if "llm" in seen.get("url", "") else {"user": {"login": "example.poster"}}

        def fake_get(self, path, **p):
            seen["redmine"] = (self.base, self.key)
            return {"user": {"login": "example.poster"}}

        def fake_http(url, **k):
            seen["url"] = url
            seen["auth"] = (k.get("headers") or {}).get("Authorization")
            return Resp()
        with mock.patch("agent_tester.preflight.jira.make_jira", fake_make), \
             mock.patch("agent_tester.preflight.redmine.Redmine._get", fake_get), \
             mock.patch("requests.get", fake_http):
            out = {s: json.loads(self.call("POST", f"/api/settings/test/{s}", {})[1]) for s in A.SECTIONS}
        self.assertTrue(all(o["ok"] for o in out.values()), out)
        self.assertIn("Connected as example.poster", out["redmine"]["message"])
        self.assertIn("m1 is served", out["model"]["message"])
        self.assertEqual(seen["jira"], ("https://example.atlassian.net", SECRETS["jira.api_token"]))   # read the file
        self.assertEqual(seen["redmine"], ("https://redmine.example.test", SECRETS["redmine.api_key"]))
        self.assertEqual(seen["url"], "http://llm.example.test/v1/models")
        self.assertEqual(seen["auth"], "Bearer " + SECRETS["llm.api_key"])
        self.assertNotIn("abcdefghijk", json.dumps(out))

    def test_failure_message_is_clear_and_secret_free(self):
        from agent_tester.preflight.jira import JiraError
        self.put({"jira.url": "https://example.atlassian.net", "jira.api_token": SECRETS["jira.api_token"]})

        def boom(st, **k):
            raise JiraError(f"Jira refused access (401): {st.jira_api_token}")
        with mock.patch("agent_tester.preflight.jira.make_jira", boom):
            r = json.loads(self.call("POST", "/api/settings/test/jira", {})[1])
        self.assertFalse(r["ok"])
        self.assertIn("refused access", r["message"])
        self.assertNotIn(SECRETS["jira.api_token"], r["message"])

    def test_unexpected_errors_show_only_their_type(self):
        self.put({"llm.base_url": "http://llm.example.test/v1"})
        with mock.patch("requests.get", side_effect=RuntimeError("leaked tok-abcdefghijklmnop")):
            r = json.loads(self.call("POST", "/api/settings/test/model", {})[1])
        self.assertEqual(r["message"], "connection test failed (RuntimeError)")

    def test_model_server_refusing_the_key_is_clear(self):
        self.put({"llm.base_url": "http://llm.example.test/v1", "llm.api_key": SECRETS["llm.api_key"]})
        with mock.patch("requests.get", return_value=mock.Mock(status_code=401)):
            r = json.loads(self.call("POST", "/api/settings/test/model", {})[1])
        self.assertEqual((r["ok"], r["message"]), (False, "the model server refused the API key"))

    def test_unreachable_model_reports_only_the_error_type(self):
        import requests
        with mock.patch("requests.get", side_effect=requests.ConnectionError("http://x?key=SECRETVALUE")):
            r = json.loads(self.call("POST", "/api/settings/test/model", {})[1])
        self.assertFalse(r["ok"])
        self.assertNotIn("SECRETVALUE", r["message"])
        self.assertIn("couldn't reach the server (ConnectionError)", r["message"])
        self.assertEqual(json.loads(self.call("POST", "/api/settings/test/nope", {})[1])["ok"], False)


class TestUnsavedValues(Base):
    """Test connection with what is in the form: used for that one test, never saved, never echoed."""
    TYPED = "rk-typed-unsaved-0123456789"

    def setUp(self):
        super().setUp()
        self.put({"redmine.url": "https://saved.example.test", "redmine.api_key": SECRETS["redmine.api_key"],
                  "llm.base_url": "http://llm-saved.example.test/v1", "llm.model": "m1"})
        self.before = self.path.read_bytes()
        self.env_before = {k: os.environ.get(k) for k in U.BY_ENV}
        self.seen = {}

    def fake_get(self, login="example.poster"):
        seen = self.seen

        def get(rm, path, **p):
            seen["redmine"] = (rm.base, rm.key)
            return {"user": {"login": login}}
        return mock.patch("agent_tester.preflight.redmine.Redmine._get", get)

    def ask(self, section, values, **extra):
        return json.loads(self.call("POST", f"/api/settings/test/{section}", {"values": values, **extra})[1])

    def assert_nothing_saved(self):
        self.assertEqual(self.path.read_bytes(), self.before)
        self.assertEqual({k: os.environ.get(k) for k in U.BY_ENV}, self.env_before)
        from agent_tester.config import Settings
        st = Settings.load()
        self.assertEqual((st.redmine_url, st.redmine_api_key), ("https://saved.example.test", SECRETS["redmine.api_key"]))

    def test_unsaved_values_are_used_and_nothing_is_persisted(self):
        with self.fake_get():
            r = self.ask("redmine", {"redmine.url": "https://unsaved.example.test/", "redmine.api_key": self.TYPED})
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["unsaved"])
        self.assertEqual(self.seen["redmine"], ("https://unsaved.example.test", self.TYPED))
        self.assert_nothing_saved()

    def test_blank_or_masked_secret_uses_the_saved_secret_never_the_mask(self):
        for masked in (A.MASK, "", "   ", "****", None):
            with self.subTest(masked=masked), self.fake_get():
                r = self.ask("redmine", {"redmine.url": "https://SAVED.example.test:443/redmine/", "redmine.api_key": masked})
                self.assertTrue(r["ok"], r)
                self.assertEqual(self.seen["redmine"], ("https://SAVED.example.test:443/redmine", SECRETS["redmine.api_key"]))
        with self.fake_get():                               # blank URL: the saved one
            self.ask("redmine", {"redmine.url": ""})
        self.assertEqual(self.seen["redmine"], ("https://saved.example.test", SECRETS["redmine.api_key"]))
        self.assert_nothing_saved()

    def test_saved_key_is_not_sent_to_another_server_unless_typed(self):
        from agent_tester.preflight.redmine import RedmineError

        def get(rm, path, **p):
            self.seen["redmine"] = (rm.base, rm.key)
            if not rm.key:
                raise RedmineError("REDMINE_API_KEY is not set")
            return {"user": {"login": "x"}}
        for url in ("https://other.example.test", "http://saved.example.test", "https://saved.example.test:8443"):
            with self.subTest(url=url), mock.patch("agent_tester.preflight.redmine.Redmine._get", get):
                r = self.ask("redmine", {"redmine.url": url, "redmine.api_key": A.MASK})
                self.assertFalse(r["ok"], r)
                self.assertEqual(self.seen["redmine"][1], "")
                self.assertIn("saved key was not sent", r["message"])
        with mock.patch("agent_tester.preflight.redmine.Redmine._get", get):     # typed: used, and not echoed
            r = self.ask("redmine", {"redmine.url": "https://other.example.test", "redmine.api_key": self.TYPED})
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.seen["redmine"], ("https://other.example.test", self.TYPED))
        seen = {}
        with mock.patch("requests.get", lambda url, **k: seen.update(auth=(k.get("headers") or {}).get("Authorization"))
                        or mock.Mock(status_code=401)):
            self.put({"llm.api_key": SECRETS["llm.api_key"]})
            self.before = self.path.read_bytes()
            self.env_before = {k: os.environ.get(k) for k in U.BY_ENV}
            r = self.ask("model", {"llm.base_url": "http://elsewhere.example.test/v1"})
        self.assertIsNone(seen["auth"])
        self.assertIn("saved key was not sent", r["message"])
        self.assert_nothing_saved()

    def test_typed_and_saved_secrets_are_never_echoed(self):
        from agent_tester.preflight.redmine import RedmineError

        def boom(rm, path, **p):
            raise RedmineError(f"Redmine refused access (401) for {rm.key} / {SECRETS['redmine.api_key']}")
        with mock.patch("agent_tester.preflight.redmine.Redmine._get", boom):
            text = self.call("POST", "/api/settings/test/redmine", {"values": {"redmine.api_key": self.TYPED}})[1]
        self.assertFalse(json.loads(text)["ok"])
        self.assertIn("refused access", text)
        self.assertNotIn(self.TYPED, text)
        self.assertNotIn(SECRETS["redmine.api_key"], text)
        with self.fake_get(login=self.TYPED):               # even a server that sends the key back in a field
            text = self.call("POST", "/api/settings/test/redmine", {"values": {"redmine.api_key": self.TYPED}})[1]
        self.assertNotIn(self.TYPED, text)
        self.assertEqual(set(json.loads(text)), {"ok", "message", "unsaved"})
        self.assert_nothing_saved()

    def test_upstream_body_and_headers_are_never_echoed(self):
        body = "<html>UPSTREAM-BODY-xyz internal stack</html>"
        resp = mock.Mock(status_code=500, text=body, headers={"X-Upstream": "HEADER-VALUE-xyz"})
        with mock.patch("requests.get", return_value=resp):
            r = self.ask("model", {"llm.base_url": "http://llm-unsaved.example.test/v1"})
        self.assertEqual((r["ok"], r["message"]), (False, "the model server answered 500"))
        from agent_tester.preflight.jira import JiraError
        self.put({"jira.url": "https://example.atlassian.net"})

        def mcp_err(st, **k):
            raise JiraError("Jira MCP tool error: UPSTREAM-BODY-xyz with details")
        with mock.patch("agent_tester.preflight.jira.make_jira", mcp_err):
            r = self.ask("jira", {})
        self.assertFalse(r["ok"])
        self.assertNotIn("UPSTREAM", r["message"])
        self.assertLessEqual(len(r["message"]), A.MAX_MESSAGE)

    def test_a_dead_server_times_out_as_a_failure(self):
        import time
        release = threading.Event()
        self.addCleanup(release.set)

        def hang(rm, path, **p):
            release.wait(5)
            return {"user": {}}
        with mock.patch.object(A, "TEST_TIMEOUT_S", 0.3), \
             mock.patch("agent_tester.preflight.redmine.Redmine._get", hang):
            t0 = time.monotonic()
            r = self.ask("redmine", {"redmine.url": "https://dead.example.test"})
            took = time.monotonic() - t0
        self.assertFalse(r["ok"])
        self.assertIn("no answer within 0.3 seconds", r["message"])
        self.assertLess(took, 3)
        self.assertEqual(A.TEST_TIMEOUT_S, 10.0)

    def test_invalid_unsaved_value_is_not_tested_and_names_its_field(self):
        with self.fake_get():
            r = self.ask("redmine", {"redmine.url": "ftp://nope"})
        self.assertEqual((r["ok"], r["field"]), (False, "redmine.url"))
        self.assertIn("Not tested", r["message"])
        self.assertNotIn("redmine", self.seen)
        self.assert_nothing_saved()

    def test_keys_of_other_sections_are_ignored(self):
        with self.fake_get():
            r = self.ask("redmine", {"jira.url": "https://other.example.test", "llm.model": "x",
                                      "report.email_to": "a@b.test"})
        self.assertTrue(r["ok"], r)
        self.assertFalse(r["unsaved"])
        self.assertEqual(self.seen["redmine"], ("https://saved.example.test", SECRETS["redmine.api_key"]))
        self.assert_nothing_saved()

    def test_model_test_uses_unsaved_url_model_and_key(self):
        seen = {}

        class Resp:
            status_code = 200

            def json(self):
                return {"data": [{"id": "m2"}]}

        def fake_http(url, **k):
            seen.update(url=url, auth=(k.get("headers") or {}).get("Authorization"), timeout=k.get("timeout"))
            return Resp()
        with mock.patch("requests.get", fake_http):
            r = self.ask("model", {"llm.base_url": "http://llm-unsaved.example.test/v1", "llm.model": "m2",
                                    "llm.api_key": "llm-typed-0123456789"})
        self.assertTrue(r["ok"], r)
        self.assertIn("m2 is served", r["message"])
        self.assertEqual(seen["url"], "http://llm-unsaved.example.test/v1/models")
        self.assertEqual(seen["auth"], "Bearer llm-typed-0123456789")
        self.assertLessEqual(seen["timeout"], A.TEST_TIMEOUT_S)
        self.assert_nothing_saved()


class PageMarkup(unittest.TestCase):
    """The page: a global view (not a run tab), reached from the sidebar, built on the endpoints above."""

    def setUp(self):
        self.html = (Path(S.__file__).with_name("index.html")).read_text()

    def test_settings_is_global_not_a_run_tab(self):
        import re
        tabs = re.search(r'<div class="tabs".*?</div></div>', self.html, re.S).group(0)
        self.assertNotIn("Settings", tabs)
        self.assertIn('id="setBtn"', self.html)                       # sidebar entry
        self.assertIn("Settings &mdash; applies to all runs", self.html)
        self.assertIn('id="setMain"', self.html)
        for name in ("Model (LLM)", "Redmine", "Jira", "Runs", "Per-job models", "Memory", "Report & email", "CAPTCHA"):
            self.assertIn(f"title:'{name}'", self.html)
        for path in ("/api/settings", "/api/settings/test/"):
            self.assertIn(path, self.html)

    def test_test_connection_sends_the_form_values_not_a_save_first_refusal(self):
        self.assertNotIn("Save first: Test connection uses the saved settings", self.html)
        self.assertIn("SET_TEST_KEYS", self.html)
        self.assertIn("'/api/settings/test/'+section,{...(auth?{auth}:{}),values}", self.html)

    def test_inline_scripts_parse(self):
        import re
        import shutil
        import subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        for i, b in enumerate(re.findall(r"<script>(.*?)</script>", self.html, re.S)):
            f = Path(tempfile.mkdtemp()) / f"b{i}.js"
            f.write_text(b)
            r = subprocess.run([node, "--check", str(f)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr[:300])


class SendButtonGating(Base):
    def make_run(self, task, results=True, sent=False):
        d = self.runs / f"{task}-20261203-100000"
        d.mkdir()
        st = {"status": "done", "plan": {"task_id": task, "env": "staging", "cases": [{"id": "TC1"}]},
              "results": {"TC1": {"verdict": "PASS"}} if results else {}}
        if sent:
            st["tracker_comment"] = {"tracker": "jira", "issue": task, "id": "1"}
        (d / "state.json").write_text(json.dumps(st))
        return d

    def start_send(self, d):
        started = []

        class FakeJob:
            def __init__(self, args):
                started.append(args)
                self.id, self.proc = "j1", mock.Mock(poll=lambda: 0)

            def info(self, since=0):
                return {"id": "j1"}
        with mock.patch.object(S, "Job", FakeJob), mock.patch.object(S, "JOBS", {}):
            code, text = self.call("POST", "/api/start", {"send": d.name})
        return code, json.loads(text), started

    def test_summary_tells_the_page_when_to_show_the_button(self):
        d = self.make_run("DEMO-7")
        s = json.loads(self.call("GET", "/api/runs")[1])[0]
        self.assertEqual((s["tracker"], s["sent"], s["can_send_jira"], s["jira_allow_post"]),
                         ("jira", False, False, False))
        r = self.make_run(186160)
        self.assertEqual(S.run_summary(r)["tracker"], "redmine")
        self.assertFalse(S.run_summary(r)["can_send_jira"])

    def test_refused_while_switch_off(self):
        code, r, started = self.start_send(self.make_run("DEMO-7"))
        self.assertEqual(code, 403)
        self.assertIn("turned off", r["error"])
        self.assertEqual(started, [])

    def test_allowed_when_on_starts_the_gated_bugs_post(self):
        self.put({"jira.allow_post": True})
        d = self.make_run("DEMO-7")
        code, r, started = self.start_send(d)
        self.assertEqual(code, 200, r)
        self.assertEqual(started, [["bugs", str(d), "--post"]])      # cmd_send_jira asks via the redmine_post gate

    def test_not_for_redmine_runs_nor_twice_nor_without_results(self):
        self.put({"jira.allow_post": True})
        self.assertEqual(self.start_send(self.make_run(186160))[0], 400)
        self.assertEqual(self.start_send(self.make_run("DEMO-8", sent=True))[0], 409)
        self.assertEqual(self.start_send(self.make_run("DEMO-9", results=False))[0], 400)

    def test_send_needs_json_from_this_page(self):
        self.put({"jira.allow_post": True})
        d = self.make_run("DEMO-7")
        self.assertEqual(self.call("POST", "/api/start", {"send": d.name}, headers={"Origin": "http://evil.test"})[0], 403)

    def test_new_run_box_accepts_jira_keys(self):
        started = []

        class FakeJob:
            def __init__(self, args):
                started.append(args)
                self.id, self.proc = "j1", mock.Mock(poll=lambda: 0)

            def info(self, since=0):
                return {}
        with mock.patch.object(S, "Job", FakeJob), mock.patch.object(S, "JOBS", {}):
            self.assertEqual(self.call("POST", "/api/start", {"task": "demo-7", "env": "staging"})[0], 200)
            self.assertEqual(self.call("POST", "/api/start", {"task": "186160"})[0], 200)
            self.assertEqual(self.call("POST", "/api/start", {"task": "abc"})[0], 400)
        self.assertEqual(started[0][:2], ["test", "DEMO-7"])
        self.assertEqual(started[1][:2], ["test", "186160"])


if __name__ == "__main__":
    unittest.main()
