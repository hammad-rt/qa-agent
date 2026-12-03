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
        h = {"Content-Type": ctype, **(headers or {})} if data is not None else (headers or {})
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
