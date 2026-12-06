"""Run-page 'Send results to Jira' button and the new-run KEY-123 input, over a real local HTTP server.

No external network. Jira writes are never made; the send path is asserted through the existing gated
`bugs --post` job (cmd_send_jira asks via the redmine_post gate). One-comment-after-approval is covered
in test_jira_e2e; this file covers button visibility and routing.
"""
import json
import os
import shutil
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

ROOT = Path(__file__).resolve().parents[1]
INDEX = (ROOT / "agent_tester" / "web" / "index.html").read_text()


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

    def make_run(self, task, results=True, sent=False, folder=None):
        d = self.runs / (folder or f"{task}-20261203-100000")
        d.mkdir()
        st = {"status": "done", "plan": {"task_id": task, "env": "staging", "cases": [{"id": "TC1"}]},
              "results": {"TC1": {"verdict": "PASS"}} if results else {}}
        if sent:
            st["tracker_comment"] = {"tracker": "jira", "issue": task, "id": "1"}
        (d / "state.json").write_text(json.dumps(st))
        return d

    def summary(self, name=None):
        rows = json.loads(self.call("GET", "/api/runs")[1])
        if name is None:
            return rows
        return next(r for r in rows if r["id"] == name)

    def start_send(self, d):
        started = []

        class FakeJob:
            def __init__(self, args):
                started.append(args)
                self.id, self.proc = "j1", mock.Mock(poll=lambda: 0)

            def info(self, since=0):
                return {"id": "j1", "args": self.args if hasattr(self, "args") else started[-1],
                        "run_dir": d.name}

            @property
            def args(self):
                return started[-1]
        with mock.patch.object(S, "Job", FakeJob), mock.patch.object(S, "JOBS", {}):
            code, text = self.call("POST", "/api/start", {"send": d.name})
        return code, json.loads(text), started


class PageChrome(unittest.TestCase):
    def test_new_run_accepts_jira_keys_and_send_button_is_gated_in_js(self):
        self.assertIn('placeholder="Redmine # or Jira KEY-123"', INDEX)
        self.assertIn('id="source"', INDEX)
        self.assertIn('aria-label="Ticket source"', INDEX)
        self.assertNotIn('inputmode="numeric"', INDEX)
        self.assertIn('id="jiraSendBtn"', INDEX)
        self.assertIn("Send results to Jira", INDEX)
        self.assertIn("sendJira()", INDEX)
        self.assertIn("{send:cur}", INDEX)
        self.assertIn("s.can_send_jira", INDEX)
        self.assertIn("$('#jiraSendBtn').style.display=(s.can_send_jira&&!(job&&job.running))?'':'none'", INDEX)
        # hidden until refresh() turns it on
        self.assertIn('id="jiraSendBtn" onclick="sendJira()" style="display:none"', INDEX)

    def test_redmine_posting_ui_is_unchanged(self):
        # No new Redmine send control, and existing run actions stay in place.
        self.assertIn('id="resumeBtn"', INDEX)
        self.assertNotIn("Send results to Redmine", INDEX)


class ButtonGating(Base):
    def test_hidden_when_flag_is_off(self):
        d = self.make_run("DEMO-7")
        s = self.summary(d.name)
        self.assertEqual(s["tracker"], "jira")
        self.assertFalse(s["jira_allow_post"])
        self.assertFalse(s["can_send_jira"])
        self.assertFalse(s["sent"])

    def test_hidden_on_a_redmine_run_even_when_flag_is_on(self):
        self.put({"jira.allow_post": True})
        d = self.make_run(186160)
        s = self.summary(d.name)
        self.assertEqual(s["tracker"], "redmine")
        self.assertTrue(s["jira_allow_post"])
        self.assertFalse(s["can_send_jira"])

    def test_shown_for_jira_run_when_flag_is_on(self):
        self.put({"jira.allow_post": True})
        d = self.make_run("ABC-123")
        s = self.summary(d.name)
        self.assertEqual(s["tracker"], "jira")
        self.assertTrue(s["jira_allow_post"])
        self.assertTrue(s["can_send_jira"])

    def test_folder_key_without_plan_task_is_still_jira_but_no_results(self):
        # A Jira folder name is enough to mark the tracker; no results means the button stays hidden.
        self.put({"jira.allow_post": True})
        d = self.runs / "KEY-123-20261203-101010"
        d.mkdir()
        (d / "state.json").write_text(json.dumps({"status": "paused"}))
        s = self.summary(d.name)
        self.assertEqual((s["task"], s["tracker"]), ("KEY-123", "jira"))
        self.assertFalse(s["can_send_jira"])

    def test_hidden_after_send_and_without_results(self):
        self.put({"jira.allow_post": True})
        sent = self.make_run("DEMO-8", sent=True)
        empty = self.make_run("DEMO-9", results=False, folder="DEMO-9-20261203-100001")
        self.assertFalse(self.summary(sent.name)["can_send_jira"])
        self.assertTrue(self.summary(sent.name)["sent"])
        self.assertFalse(self.summary(empty.name)["can_send_jira"])

    def test_page_is_served_with_the_button_and_placeholder(self):
        code, html = self.call("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn("Send results to Jira", html)
        self.assertIn("Redmine # or Jira KEY-123", html)
        self.assertNotIn('inputmode="numeric"', html)


class SendAndRouting(Base):
    def test_one_send_starts_the_gated_path_second_is_refused(self):
        self.put({"jira.allow_post": True})
        d = self.make_run("ABC-123")
        code, r, started = self.start_send(d)
        self.assertEqual(code, 200, r)
        self.assertEqual(started, [["bugs", str(d), "--post"]])
        # mark as already sent the way cmd_send_jira would
        st = json.loads((d / "state.json").read_text())
        st["tracker_comment"] = {"tracker": "jira", "issue": "ABC-123", "id": "10001"}
        (d / "state.json").write_text(json.dumps(st))
        code, r, started2 = self.start_send(d)
        self.assertEqual(code, 409)
        self.assertIn("already sent", r["error"])
        self.assertEqual(started2, [])

    def test_send_refused_while_flag_off_and_for_redmine(self):
        jira = self.make_run("ABC-123")
        code, r, started = self.start_send(jira)
        self.assertEqual(code, 403)
        self.assertIn("turned off", r["error"])
        self.assertEqual(started, [])
        self.put({"jira.allow_post": True})
        redmine = self.make_run(186160, folder="186160-20261203-100001")
        code, r, started = self.start_send(redmine)
        self.assertEqual(code, 400)
        self.assertIn("only Jira", r["error"])
        self.assertEqual(started, [])

    def test_key_123_routes_to_jira_and_digits_to_redmine(self):
        started = []

        class FakeJob:
            def __init__(self, args):
                started.append(args)
                self.id, self.proc = "j1", mock.Mock(poll=lambda: 0)

            def info(self, since=0):
                return {"id": "j1", "args": started[-1]}
        with mock.patch.object(S, "Job", FakeJob), mock.patch.object(S, "JOBS", {}):
            self.assertEqual(self.call("POST", "/api/start", {"task": "ABC-123", "env": "staging"})[0], 200)
            self.assertEqual(self.call("POST", "/api/start", {"task": "186160", "env": "staging"})[0], 200)
            self.assertEqual(self.call("POST", "/api/start", {"task": "not a key"})[0], 400)
        self.assertEqual(started[0][:3], ["test", "ABC-123", "--env"])
        self.assertEqual(started[1][:3], ["test", "186160", "--env"])


if __name__ == "__main__":
    unittest.main()
