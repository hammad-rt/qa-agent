"""Start-time health check: model, env match, warnings, override, and a local HTTP stub."""
from __future__ import annotations

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agent_tester.models import PlannedCase, Step, TestPlan
from agent_tester.preflight import health as H
from agent_tester.run_state import RunState


class FakePack:
    slug = "demo"
    apps = {
        "web": {
            "label": "Web",
            "envs": {
                "staging": "http://web.example.test:8100/",
                "preprod": "http://web.example.test:8200/",
                "prod": "http://web.example.test:443/",
            },
            "login_path": "/login",
        }
    }
    config = {
        "error_markers": ["maintenance window"],
        "target_env_hint": {"fields": ["Environment", "Target environment"]},
        "manual_login_apps": [],
    }

    def url(self, app, env):
        return self.apps.get(app, {}).get("envs", {}).get(env)


def plan(env="staging", task_id=1):
    return TestPlan(task_id=task_id, env=env, cases=[
        PlannedCase(id="TC1", title="t", steps=[Step(text="open")])
    ])


def settings(model="http://llm.example.test", redmine="http://tracker.example.test", **kw):
    return SimpleNamespace(llm_base_url=model, llm_api_key="none", llm_model="demo",
                           redmine_url=redmine, redmine_api_key="",
                           jira_url=kw.get("jira_url", ""), jira_api_token="")


class FakeGet:
    """URL -> Probe map. Missing URLs are recorded and return a 200 by default."""

    def __init__(self, mapping=None, default=None):
        self.mapping = dict(mapping or {})
        self.calls = []
        self.default = default if default is not None else H.Probe(200, "ok", None)

    def __call__(self, url, timeout=10, headers=None):
        self.calls.append(url)
        if url in self.mapping:
            v = self.mapping[url]
            return v if isinstance(v, H.Probe) else H.Probe(*v)
        for key, v in self.mapping.items():
            if key.endswith("*") and url.startswith(key[:-1]):
                return v if isinstance(v, H.Probe) else H.Probe(*v)
        return self.default


class HealthUnits(unittest.TestCase):
    def test_model_down_is_a_block(self):
        get = FakeGet({"http://llm.example.test/models": H.Probe(None, "", "unreachable (ConnectionError)")})
        found = H.run_health(settings(), FakePack(), plan(), get=get,
                             model_urls=[("http://llm.example.test", "")],
                             ticket={"text": "", "fields": {}})
        hard = H.blocks(found)
        self.assertTrue(hard)
        self.assertTrue(any(f.kind == "model" for f in hard))
        self.assertIn("unreachable", hard[0].text)

    def test_env_mismatch_is_a_block(self):
        get = FakeGet()
        ticket = {"text": "Please test on pre-prod at http://web.example.test:8200/", "fields": {}}
        found = H.run_health(settings(), FakePack(), plan("staging"), get=get,
                             model_urls=[("http://llm.example.test", "")], ticket=ticket)
        hard = [f for f in H.blocks(found) if f.kind == "env"]
        self.assertEqual(len(hard), 1, found)
        self.assertIn("preprod", hard[0].text)
        self.assertIn("staging", hard[0].text)
        self.assertNotIn("rolustech", hard[0].text.lower())

    def test_env_from_named_field(self):
        ticket = {"text": "", "fields": {"Environment": "pre-prod"}}
        named, ev = H.ticket_target_env(FakePack(), ticket)
        self.assertEqual(named, ["preprod"])
        self.assertIn("Environment", ev)

    def test_matching_env_is_not_a_block(self):
        get = FakeGet()
        ticket = {"text": "test on staging", "fields": {}}
        found = H.run_health(settings(), FakePack(), plan("staging"), get=get,
                             model_urls=[("http://llm.example.test", "")], ticket=ticket)
        self.assertFalse([f for f in H.blocks(found) if f.kind == "env"], found)

    def test_env_word_only_is_a_warning(self):
        # "live", "local", "production" show up in ticket text all the time; a word alone never stops a run.
        get = FakeGet()
        ticket = {"text": "Live shipping rates fail in production for local pickup", "fields": {}}
        found = H.run_health(settings(), FakePack(), plan("staging"), get=get,
                             model_urls=[("http://llm.example.test", "")], ticket=ticket)
        env = [f for f in found if f.kind == "env"]
        self.assertTrue(env, found)
        self.assertFalse([f for f in env if f.severity == "block"], env)

    def test_env_named_with_run_env_is_a_warning(self):
        get = FakeGet()
        ticket = {"text": "Works on http://web.example.test:8200/ , test on staging", "fields": {}}
        found = H.run_health(settings(), FakePack(), plan("staging"), get=get,
                             model_urls=[("http://llm.example.test", "")], ticket=ticket)
        self.assertFalse([f for f in H.blocks(found) if f.kind == "env"], found)

    def test_env_field_mismatch_blocks(self):
        get = FakeGet()
        ticket = {"text": "", "fields": {"Environment": "pre-prod"}}
        found = H.run_health(settings(), FakePack(), plan("staging"), get=get,
                             model_urls=[("http://llm.example.test", "")], ticket=ticket)
        self.assertTrue([f for f in H.blocks(found) if f.kind == "env"], found)

    def test_models_endpoint_missing_is_a_warning(self):
        # LiteLLM's openai/ route only calls /chat/completions; a gateway without /models is not "down".
        for code in (404, 405, 501):
            get = FakeGet({"http://llm.example.test/models": H.Probe(code, "", None)})
            found = H.run_health(settings(), FakePack(), plan(), get=get,
                                 model_urls=[("http://llm.example.test", "")], ticket={})
            self.assertFalse([f for f in H.blocks(found) if f.kind == "model"], (code, found))

    def test_models_401_blocks(self):
        get = FakeGet({"http://llm.example.test/models": H.Probe(401, "", None)})
        found = H.run_health(settings(), FakePack(), plan(), get=get,
                             model_urls=[("http://llm.example.test", "")], ticket={})
        self.assertTrue([f for f in H.blocks(found) if f.kind == "model"], found)

    def test_vision_only_model_down_is_a_warning(self):
        env = {"LLM_VISION_BASE_URL": "http://vision.example.test/v1"}
        get = FakeGet({"http://vision.example.test/v1/models": H.Probe(None, "", "unreachable (ConnectionError)")})
        with mock.patch("agent_tester.user_settings.get", side_effect=lambda k, d=None: env.get(k, d)):
            targets = H._model_targets(settings())
            found = H.run_health(settings(), FakePack(), plan(), get=get, ticket={})
        self.assertIn(("http://vision.example.test/v1", "none", False), targets)
        self.assertIn(("http://llm.example.test", "none", True), targets)
        self.assertFalse([f for f in H.blocks(found) if f.kind == "model"], found)
        self.assertTrue([f for f in found if f.kind == "model" and f.severity == "warn"], found)

    def test_url_credentials_never_shown(self):
        get = FakeGet({"http://u:p4ss@llm.example.test/models": H.Probe(None, "", "unreachable (X)")})
        found = H.run_health(settings(), FakePack(), plan(), get=get,
                             model_urls=[("http://u:p4ss@llm.example.test", "")], ticket={})
        self.assertNotIn("p4ss", " ".join(f.text + f.target for f in found))

    def test_hung_probe_has_a_deadline(self):
        import time as _t

        def slow(url, timeout=10, headers=None):
            if url.endswith("/models"):
                _t.sleep(3)
            return H.Probe(200, "ok", None)
        t0 = _t.monotonic()
        found = H.run_health(settings(), FakePack(), plan(), get=slow, timeout=0.2,
                             model_urls=[("http://llm.example.test", "")], ticket={})
        self.assertLess(_t.monotonic() - t0, 2.5)
        self.assertTrue([f for f in H.blocks(found) if f.kind == "model"], found)

    def test_ambiguous_shared_host_does_not_block(self):
        # same host, no port in the ticket: more than one pack env matches; do not guess.
        ticket = {"text": "see web.example.test for the build", "fields": {}}
        named, ev = H.ticket_target_env(FakePack(), ticket)
        self.assertEqual(named, [])
        self.assertIn("more than one", ev)

    def test_deploy_not_confirmed_when_pack_has_no_probe(self):
        get = FakeGet()
        found = H.run_health(settings(), FakePack(), plan(), get=get,
                             model_urls=[("http://llm.example.test", "")],
                             ticket={"text": "", "fields": {}})
        deploy = [f for f in found if f.kind == "deploy"]
        self.assertEqual(len(deploy), 1)
        self.assertEqual(deploy[0].severity, "warn")
        self.assertEqual(deploy[0].text, "deploy not confirmed")

    def test_deploy_probe_matches(self):
        pack = FakePack()
        pack.config = {**pack.config, "deploy_probe": {
            "app": "web", "path": "/build.txt", "regex": r"build:([0-9a-f]+)"}}
        get = FakeGet({
            "http://web.example.test:8100/build.txt": H.Probe(200, "build:abc123", None),
        })
        found = H.run_health(settings(), pack, plan(), get=get,
                             model_urls=[("http://llm.example.test", "")],
                             ticket={"text": "", "fields": {}})
        deploy = [f for f in found if f.kind == "deploy"]
        self.assertEqual(deploy[0].severity, "ok")
        self.assertIn("matched", deploy[0].text)

    def test_error_marker_is_a_warning(self):
        get = FakeGet({"http://web.example.test:8100/": H.Probe(200, "Bad Gateway from proxy", None)})
        found = H.run_health(settings(), FakePack(), plan(), get=get,
                             model_urls=[("http://llm.example.test", "")],
                             ticket={"text": "", "fields": {}})
        warns = [f for f in H.warnings(found) if "bad gateway" in f.text.lower()]
        self.assertTrue(warns, found)

    def test_core_has_no_hard_coded_hosts(self):
        src = Path(H.__file__).read_text()
        for needle in ("staging5", "westeros", "rolustech", ":4220", ":44360", ":4225", "savostore.com", "savo.store"):
            self.assertNotIn(needle, src)

    def test_ticket_from_redmine_custom_fields(self):
        issue = {"subject": "Fix", "description": "please test",
                 "custom_fields": [{"id": 8, "name": "Environment", "value": "staging"}]}
        bundle = SimpleNamespace(issue=issue, test_case_task=None, parent=None,
                                 all_text=lambda: "Fix\n\nplease test")
        t = H.ticket_from_bundle(bundle)
        self.assertEqual(t["fields"]["Environment"], "staging")
        self.assertIn("please test", t["text"])


class ApplyHealth(unittest.TestCase):
    def _state(self):
        import tempfile, shutil
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        st = RunState.new(d, 1)
        st.set_plan(plan())
        return st

    def test_stop_on_model_down(self):
        st = self._state()
        get = FakeGet({"http://127.0.0.1:9/models": H.Probe(None, "", "unreachable (ConnectionError)")})
        buf = []
        rc = H.apply_health(settings(model="http://127.0.0.1:9"), FakePack(), plan(), st,
                            ticket={"text": "", "fields": {}}, get=get, out=buf.append,
                            model_urls=[("http://127.0.0.1:9", "")])
        self.assertEqual(rc, 2)
        self.assertEqual(st.data["status"], "preflight_blocked")
        self.assertTrue(st.data["preflight"]["blocked"])
        self.assertIn("did not start", "\n".join(buf))
        self.assertIn("unreachable", "\n".join(buf))

    def test_stop_on_env_mismatch(self):
        st = self._state()
        get = FakeGet()
        ticket = {"text": "Target: http://web.example.test:8200/", "fields": {}}
        rc = H.apply_health(settings(), FakePack(), plan("staging"), st, ticket=ticket,
                            get=get, out=lambda *a: None, model_urls=[("http://llm.example.test", "")])
        self.assertEqual(rc, 2)
        kinds = [f["kind"] for f in st.data["preflight"]["findings"] if f["severity"] == "block"]
        self.assertIn("env", kinds)

    def test_proceed_when_ok(self):
        st = self._state()
        get = FakeGet()
        ticket = {"text": "staging", "fields": {}}
        rc = H.apply_health(settings(), FakePack(), plan("staging"), st, ticket=ticket,
                            get=get, out=lambda *a: None, model_urls=[("http://llm.example.test", "")])
        self.assertIsNone(rc)
        self.assertFalse(st.data["preflight"]["blocked"])
        self.assertNotEqual(st.data.get("status"), "preflight_blocked")

    def test_override_continues_despite_blocks(self):
        st = self._state()
        get = FakeGet({"http://llm.example.test/models": H.Probe(None, "", "unreachable (ConnectionError)")})
        buf = []
        rc = H.apply_health(settings(), FakePack(), plan(), st, ticket={"text": "", "fields": {}},
                            get=get, out=buf.append, run_anyway=True,
                            model_urls=[("http://llm.example.test", "")])
        self.assertIsNone(rc)
        self.assertTrue(st.data["preflight"]["overridden"])
        self.assertFalse(st.data["preflight"]["blocked"])
        self.assertIn("run-anyway", "\n".join(buf).lower())

    def test_skip_preflight(self):
        st = self._state()
        rc = H.apply_health(settings(), FakePack(), plan(), st, skip=True, out=lambda *a: None,
                            get=FakeGet(default=H.Probe(None, "", "should not be called")))
        self.assertIsNone(rc)
        self.assertTrue(st.data["preflight"]["skipped"])


def _handler(routes):
    class Hdl(BaseHTTPRequestHandler):
        def do_GET(self):
            status, body = routes.get(self.path, (404, b"no"))
            data = body if isinstance(body, bytes) else str(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass
    return Hdl


class LiveHttpStub(unittest.TestCase):
    """End-to-end against a local HTTP server (no real hosts, no secrets)."""

    def setUp(self):
        import tempfile, shutil
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.httpd = None

    def start(self, routes):
        httpd = HTTPServer(("127.0.0.1", 0), _handler(routes))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        def _stop():
            httpd.shutdown()
            httpd.server_close()
        self.addCleanup(_stop)
        self.httpd = httpd
        return f"http://127.0.0.1:{httpd.server_address[1]}"

    def pack_for(self, base, other=None):
        pack = FakePack()
        pack.apps = {"web": {"label": "Web", "envs": {"staging": base + "/",
                                                      "preprod": (other or "http://127.0.0.1:9") + "/"},
                             "login_path": "/login"}}
        pack.config = {"target_env_hint": {"fields": ["Environment"]}, "manual_login_apps": []}
        return pack

    def _apply(self, base, pack, env="staging", ticket=None, run_anyway=False, model_base=None, **kw):
        st = RunState.new(self.tmp, 1)
        st.set_plan(plan(env))
        model = model_base or base
        return H.apply_health(settings(model=model, redmine=base), pack, plan(env), st,
                              ticket=ticket or {"text": "", "fields": {}},
                              run_anyway=run_anyway, out=lambda *a: None,
                              model_urls=[(model, "")], timeout=1, **kw), st

    def test_e2e_model_down_stops(self):
        # A closed port: connection refused. No server is started for the model.
        pack = self.pack_for("http://127.0.0.1:9")
        rc, st = self._apply("http://127.0.0.1:9", pack, model_base="http://127.0.0.1:1")
        self.assertEqual(rc, 2)
        self.assertEqual(st.data["status"], "preflight_blocked")
        texts = " ".join(f["text"] for f in st.data["preflight"]["findings"] if f["severity"] == "block")
        self.assertIn("unreachable", texts)

    def test_e2e_env_mismatch_stops(self):
        base = self.start({"/models": (200, '{"data":[]}'), "/": (200, "ok"), "/login": (200, "login"),
                           "/users/current.json": (200, "{}")})
        other = self.start({"/": (200, "preprod")})
        pack = self.pack_for(base, other)
        ticket = {"text": f"Please use {other}/ for this ticket", "fields": {}}
        rc, st = self._apply(base, pack, ticket=ticket)
        self.assertEqual(rc, 2)
        kinds = [f["kind"] for f in st.data["preflight"]["findings"] if f["severity"] == "block"]
        self.assertIn("env", kinds)

    def test_e2e_all_ok_proceeds(self):
        base = self.start({"/models": (200, '{"data":[]}'), "/": (200, "ok"), "/login": (200, "login"),
                           "/users/current.json": (200, "{}")})
        pack = self.pack_for(base)
        ticket = {"text": "staging", "fields": {"Environment": "staging"}}
        rc, st = self._apply(base, pack, ticket=ticket)
        self.assertIsNone(rc)
        self.assertFalse(st.data["preflight"]["blocked"])

    def test_e2e_override_starts_anyway(self):
        pack = self.pack_for("http://127.0.0.1:9")
        rc, st = self._apply("http://127.0.0.1:9", pack, model_base="http://127.0.0.1:1", run_anyway=True)
        self.assertIsNone(rc)
        self.assertTrue(st.data["preflight"]["overridden"])


class Wiring(unittest.TestCase):
    def test_cli_flags_exist(self):
        import io
        from agent_tester.main import _main
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf), mock.patch("sys.stderr", buf):
            with self.assertRaises(SystemExit) as cm:
                _main(["test", "--help"])
        self.assertEqual(cm.exception.code, 0)
        text = buf.getvalue()
        self.assertIn("--skip-preflight", text)
        self.assertIn("--run-anyway", text)

    def test_run_detail_includes_preflight(self):
        import tempfile, shutil
        from agent_tester.web import server as W
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        run = d / "1-x"
        run.mkdir()
        (run / "state.json").write_text(json.dumps({
            "status": "preflight_blocked",
            "plan": {"task_id": 1, "env": "staging", "cases": []},
            "preflight": {"blocked": True, "findings": [
                {"kind": "model", "target": "x", "severity": "block", "text": "model down"}]},
        }))
        with mock.patch.object(W, "RUNS", d):
            detail = W.run_detail(run)
        self.assertTrue(detail["preflight"]["blocked"])
        self.assertEqual(detail["summary"]["status"], "preflight_blocked")

    def _exec_env(self):
        import tempfile, shutil
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        st = RunState.new(d, 1)
        st.set_plan(plan())
        pack = SimpleNamespace(apps={"web": {}}, config={}, root=d, slug="demo")
        return d, st, SimpleNamespace(runs_dir=d), pack

    def test_execute_stops_on_block_before_any_case(self):
        from agent_tester import main as M
        d, st, sett, pack = self._exec_env()
        with mock.patch("agent_tester.preflight.health.apply_health", return_value=2) as ah, \
                mock.patch("agent_tester.agents.tester.make_tester") as mt:
            rc = M._execute(sett, pack, plan(), st, None, None)
        self.assertEqual(rc, 2)
        ah.assert_called_once()
        mt.assert_not_called()

    def test_execute_checks_health_only_under_the_run_lock(self):
        # A second process resuming a live run must not rewrite its state.json with preflight data.
        from agent_tester import main as M
        from agent_tester.reliability import RunLock
        d, st, sett, pack = self._exec_env()
        with RunLock(d / ".run.lock"), \
                mock.patch("agent_tester.preflight.health.apply_health", return_value=None) as ah:
            rc = M._execute(sett, pack, plan(), st, None, None)
        self.assertEqual(rc, 5)
        ah.assert_not_called()


if __name__ == "__main__":
    unittest.main()
