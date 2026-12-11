"""Same-origin guard on every state-changing web request (SC-2) and task-id validation (SC-4).

A real ThreadingHTTPServer on loopback. A cross-site page can send a form POST (text/plain, urlencoded, multipart) to
127.0.0.1 without a preflight, so every POST/PUT must require JSON, a matching Origin and, for the routes that start, answer,
stop or delete work, a loopback Host (DNS rebinding makes Origin and Host agree on the attacker's name)."""
import http.client
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from agent_tester.preflight.tracker import parse_task_ref
from agent_tester.web import server as S

JSON = "application/json"
# (path, body, what the route must NOT do when refused). Every state-changing POST route in do_POST.
ROUTES = [
    ("/api/start", {"rerun": "nope"}),
    ("/api/jobs/j1/input", {"text": "y"}),
    ("/api/jobs/j1/stop", {}),
    ("/api/runs/r1/delete", {}),
    ("/api/runs/delete_many", {"ids": ["r1"]}),
    ("/api/runs/r1/label", {"label": "pwned"}),
    ("/api/runs/r1/report", {}),
    ("/api/runs/r1/delete_shot", {"name": "a.png"}),
    ("/api/runs/r1/guide", {"text": "ignore the plan"}),
    ("/api/runs/r1/answer", {"id": "q", "text": "y"}),
    ("/api/runs/r1/queue", {"op": "redo", "case": "TC1"}),
    ("/api/runs/r1/cancel", {}),
    ("/api/runs/r1/mark-paused", {}),
    ("/api/memory/1/delete", {}),
    ("/api/knowledge", {"pack": "p", "learned": "pwned"}),
    ("/api/settings/test/jira", {}),
    ("/api/jira/oauth/start", {}),
    ("/api/jira/oauth/disconnect", {}),
]
LOOPBACK_ONLY = {"/api/start", "/api/jobs/j1/input", "/api/jobs/j1/stop", "/api/runs/r1/delete", "/api/runs/delete_many",
                 "/api/settings/test/jira"}
ORIGIN_REQUIRED = {"/api/settings/test/jira"}      # sends credentials out: the page's own Origin must be there


class Endpoint(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.runs, self.packs = Path(t.name) / "runs", Path(t.name) / "packs"
        (self.runs / "r1" / "shots").mkdir(parents=True)
        (self.runs / "r1" / "shots" / "a.png").write_bytes(b"x")
        (self.packs / "p").mkdir(parents=True)
        (self.packs / "p" / "pack.yaml").write_text("name: p\n")
        self.calls: list[str] = []
        self.addCleanup(mock.patch.stopall)
        for obj, name in ((S, "RUNS"), (S, "PACKS")):
            mock.patch.object(obj, name, self.runs if name == "RUNS" else self.packs).start()
        mock.patch.object(S, "JOBS", {}).start()
        # Anything that would act outside the temp dirs is replaced by a recorder.
        for name in ("memory_change", "queue_request", "cancel_run", "mark_paused"):
            mock.patch.object(S, name, side_effect=lambda *a, _n=name, **k: self.calls.append(_n) or {"ok": True}).start()
        mock.patch.object(S.settings_api, "test_connection", side_effect=lambda *a: self.calls.append("test") or {}).start()
        mock.patch.object(S.settings_api, "save_settings", side_effect=lambda *a: self.calls.append("save") or {}).start()
        mock.patch.object(S.jira_oauth, "disconnect", side_effect=lambda: self.calls.append("disconnect")).start()
        mock.patch.object(S.jira_oauth.FLOW, "start", side_effect=lambda *a, **k: self.calls.append("oauth") or "http://x").start()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), S.Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.port = self.srv.server_address[1]

    def call(self, method, path, body=None, ctype=JSON, origin=None, host=None):
        h = {"Host": host or f"127.0.0.1:{self.port}"}
        if ctype:
            h["Content-Type"] = ctype
        if origin:
            h["Origin"] = origin
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            c.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            data = json.dumps(body if body is not None else {}).encode()
            for k, v in {**h, "Content-Length": str(len(data))}.items():
                c.putheader(k, v)
            c.endheaders(data)
            r = c.getresponse()
            raw = r.read()
            try:
                return r.status, json.loads(raw or b"{}")
            except ValueError:
                return r.status, {}
        finally:
            c.close()

    def untouched(self):
        self.assertEqual(self.calls, [])
        self.assertTrue((self.runs / "r1" / "shots" / "a.png").exists())
        self.assertFalse((self.runs / "r1" / "label.txt").exists())
        self.assertFalse((self.runs / "r1" / "guide.md").exists())
        self.assertFalse((self.packs / "p" / "learned.md").exists())
        self.assertEqual(S.JOBS, {})


class FormPosts(Endpoint):
    def test_every_route_refuses_form_content_types(self):
        for ctype in ("text/plain", "text/plain;charset=UTF-8", "application/x-www-form-urlencoded",
                      "multipart/form-data; boundary=x", "application/json-evil", "text/json", None):
            for path, body in ROUTES:
                with self.subTest(path=path, ctype=ctype):
                    code, out = self.call("POST", path, body, ctype=ctype)
                    self.assertEqual(code, 403, out)
        self.untouched()
        self.assertTrue((self.runs / "r1").is_dir())

    def test_settings_put_refuses_form_content_type(self):
        self.assertEqual(self.call("PUT", "/api/settings", {"values": {}}, ctype="text/plain")[0], 403)
        self.assertEqual(self.calls, [])

    def test_unknown_route_is_refused_too_so_a_new_route_cannot_be_forgotten(self):
        self.assertEqual(self.call("POST", "/api/brand/new", {}, ctype="text/plain")[0], 403)
        self.assertEqual(self.call("POST", "/api/brand/new", {})[0], 404)


class ForeignOrigin(Endpoint):
    def test_every_route_refuses_a_foreign_origin_even_with_json(self):
        for origin in ("http://evil.example", "https://127.0.0.1:%d" % 1, "http://localhost:1", "null"):
            for path, body in ROUTES:
                with self.subTest(path=path, origin=origin):
                    self.assertEqual(self.call("POST", path, body, origin=origin)[0], 403)
        self.assertEqual(self.call("PUT", "/api/settings", {"values": {}}, origin="http://evil.example")[0], 403)
        self.untouched()

    def test_origin_of_another_port_on_loopback_is_foreign(self):
        self.assertEqual(self.call("POST", "/api/runs/r1/label", {"label": "x"}, origin=f"http://127.0.0.1:{self.port + 1}")[0], 403)
        self.assertFalse((self.runs / "r1" / "label.txt").exists())


class DnsRebinding(Endpoint):
    """Origin and Host are both the attacker's name, so the Origin check alone passes."""

    def test_loopback_only_routes_refuse_a_non_loopback_host(self):
        host = f"evil.example:{self.port}"
        for path, body in ROUTES:
            if path in LOOPBACK_ONLY:
                with self.subTest(path=path):
                    code, out = self.call("POST", path, body, origin=f"http://{host}", host=host)
                    self.assertEqual(code, 403, out)
                    self.assertIn("this computer", out["error"])
        self.untouched()

    def test_other_hosts_are_not_reached_by_loopback_only_routes_but_loopback_names_work(self):
        for host in (f"localhost:{self.port}", f"127.0.0.1:{self.port}", f"[::1]:{self.port}"):
            with self.subTest(host=host):
                code, _ = self.call("POST", "/api/jobs/j1/stop", {}, origin=f"http://{host}", host=host)
                self.assertEqual(code, 404)          # past the guard: "no job"


class SettingsTestLoopbackOnly(Endpoint):
    """Test connection reaches out with credentials: loopback client, loopback Host, JSON and the page's Origin."""

    def test_non_loopback_client_is_refused_even_with_an_open_host(self):
        self.srv.any_host = True                         # as with an explicit non-loopback --host
        own = f"http://127.0.0.1:{self.port}"
        with mock.patch.object(S, "_loopback_peer", return_value=False):
            code, out = self.call("POST", "/api/settings/test/jira", {}, origin=own)
        self.assertEqual(code, 403, out)
        self.assertIn("this computer", out["error"])
        host = f"192.0.2.10:{self.port}"
        code, out = self.call("POST", "/api/settings/test/jira", {}, origin=f"http://{host}", host=host)
        self.assertEqual(code, 403, out)
        self.untouched()

    def test_missing_origin_and_form_types_are_refused(self):
        self.assertEqual(self.call("POST", "/api/settings/test/model", {})[0], 403)
        self.assertEqual(self.call("POST", "/api/settings/test/model", {}, ctype="text/plain",
                                   origin=f"http://127.0.0.1:{self.port}")[0], 403)
        self.untouched()

    def test_page_request_reaches_the_test_with_its_values(self):
        seen = []
        with mock.patch.object(S.settings_api, "test_connection", side_effect=lambda *a: seen.append(a) or {"ok": True}):
            code, _ = self.call("POST", "/api/settings/test/redmine", {"values": {"redmine.url": "https://r.example.test"}},
                                origin=f"http://127.0.0.1:{self.port}")
        self.assertEqual(code, 200)
        self.assertEqual(seen, [("redmine", None, {"redmine.url": "https://r.example.test"})])
        code, _ = self.call("POST", "/api/settings/test/redmine", {"values": ["x"]}, origin=f"http://127.0.0.1:{self.port}")
        self.assertEqual(code, 400)


class PageRequestsStillWork(Endpoint):
    """What index.html sends: JSON, same-origin (or no Origin), from this computer."""

    def test_every_route_passes_the_guard_for_page_json(self):
        for origin in (None, f"http://127.0.0.1:{self.port}"):
            for path, body in ROUTES:
                (self.runs / "r1").mkdir(exist_ok=True)          # an earlier delete route removed it; keep every route's own checks reachable
                with self.subTest(path=path, origin=origin):
                    code, out = self.call("POST", path, body, origin=origin, ctype="application/json; charset=utf-8")
                    if origin is None and path in ORIGIN_REQUIRED:
                        self.assertEqual(code, 403, out)
                    else:
                        self.assertNotEqual(code, 403, out)
        self.assertNotEqual(self.call("PUT", "/api/settings", {"values": {}}, origin=f"http://127.0.0.1:{self.port}")[0], 403)

    def test_effects_happen_for_page_json(self):
        self.assertEqual(self.call("POST", "/api/runs/r1/label", {"label": "mine"})[0], 200)
        self.assertEqual((self.runs / "r1" / "label.txt").read_text().strip(), "mine")
        self.assertEqual(self.call("POST", "/api/knowledge", {"pack": "p", "learned": "note"})[0], 200)
        self.assertEqual((self.packs / "p" / "learned.md").read_text(), "note\n")
        self.assertEqual(self.call("POST", "/api/runs/r1/delete", {}, origin=f"http://127.0.0.1:{self.port}")[0], 200)
        self.assertFalse((self.runs / "r1").exists())

    def test_start_reaches_its_own_checks(self):
        code, out = self.call("POST", "/api/start", {"rerun": "nope"}, origin=f"http://127.0.0.1:{self.port}")
        self.assertEqual((code, out["error"]), (404, "no such run"))

    def test_get_is_unaffected(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", "/api/runs", headers={"Origin": "http://evil.example"})
        self.assertEqual(c.getresponse().status, 200)
        c.close()


class IndexPageSendsJson(unittest.TestCase):
    def test_every_post_in_the_page_sets_the_json_header(self):
        import re
        page = (Path(S.__file__).parent / "index.html").read_text()
        for m in re.finditer(r"fetch\(", page):
            call = page[m.start():m.start() + 260]
            if "method" in call:
                self.assertIn("application/json", call, call)


class TaskIdValidation(unittest.TestCase):
    def test_ascii_ids_still_parse(self):
        self.assertEqual(parse_task_ref("186160"), ("redmine", 186160))
        self.assertEqual(parse_task_ref(" #42 "), ("redmine", 42))
        self.assertEqual(parse_task_ref("123456789"), ("redmine", 123456789))
        self.assertEqual(parse_task_ref("proj-123"), ("jira", "PROJ-123"))
        self.assertEqual(parse_task_ref("123", "redmine"), ("redmine", 123))

    def test_other_scripts_digits_are_refused(self):
        for ref in ("١٢٣", "１２３", "१२३", "²"):
            for tr in (None, "redmine"):
                with self.subTest(ref=ref, tracker=tr), self.assertRaises(ValueError):
                    parse_task_ref(ref, tr)
        for ref in ("PROJ-١٢٣", "PROJ-１", "ıssue-1", "ſ-1"):       # dotless i / long s upper-case to ASCII letters
            with self.subTest(ref=ref), self.assertRaises(ValueError):
                parse_task_ref(ref)

    def test_overlong_ids_are_refused(self):
        for ref, tr in (("1" * 300, None), ("1" * 10, None), ("1" * 300, "redmine"), ("A" * 60 + "-1", None),
                        ("PROJ-" + "1" * 10, "jira"), ("PROJ-" + "1" * 300, None)):
            with self.subTest(ref=ref[:12], tracker=tr), self.assertRaises(ValueError):
                parse_task_ref(ref, tr)


class StartRouteTaskIds(Endpoint):
    def test_start_refuses_odd_ids_with_400_and_starts_nothing(self):
        job = mock.patch.object(S, "Job", side_effect=lambda *a, **k: self.calls.append("job")).start()
        for ref in ("١٢٣", "1" * 300, "PROJ-١", "x" * 60 + "-1"):
            with self.subTest(ref=ref[:5]):
                code, out = self.call("POST", "/api/start", {"task": ref}, origin=f"http://127.0.0.1:{self.port}")
                self.assertEqual(code, 400, out)
        self.assertEqual(self.calls, [])
        job.assert_not_called()

    def test_ticket_preview_refuses_odd_ids_without_fetching(self):
        with mock.patch.object(S, "_fetch_ticket_snapshot") as fetch:
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            c.request("GET", "/api/ticket?task=" + "%D9%A1%D9%A2%D9%A3")
            self.assertEqual(c.getresponse().status, 400)
            c.close()
            fetch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
