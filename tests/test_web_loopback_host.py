"""DNS rebinding: every request on every method must be addressed to this computer (Host 127.x, localhost or [::1]),
unless the server was started with an explicit non-loopback --host. Real ThreadingHTTPServer, temp runs/packs."""
import http.client
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from agent_tester.web import server as S


class Base(unittest.TestCase):
    any_host = False

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.runs = Path(t.name) / "runs"
        (self.runs / "r1").mkdir(parents=True)
        (self.runs / "r1" / "report.md").write_text("secret report\n")
        self.calls = []
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(S, "RUNS", self.runs).start()
        mock.patch.object(S, "JOBS", {}).start()
        mock.patch.object(S, "memory_change", side_effect=lambda *a: self.calls.append("memory") or {"ok": True}).start()
        mock.patch.object(S, "memory_list", side_effect=lambda: self.calls.append("memory_list") or []).start()
        mock.patch.object(S.settings_api, "save_settings", side_effect=lambda *a: self.calls.append("save") or {}).start()
        mock.patch.object(S.settings_api, "get_settings", side_effect=lambda: {"values": {}}).start()
        mock.patch.object(S.jira_oauth.FLOW, "start", side_effect=lambda *a, **k: self.calls.append("oauth") or "http://x").start()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), S.Handler)
        self.srv.any_host = self.any_host
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.port = self.srv.server_address[1]

    def call(self, method, path, body=None, host=None, origin="same", hosts=None):
        """Raw request so Host can be anything (or missing / repeated). origin="same" means Origin = http://<host>."""
        host = host or f"127.0.0.1:{self.port}"
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            c.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            for h in (hosts if hosts is not None else [host]):
                c.putheader("Host", h)
            data = b""
            if body is not None:
                data = json.dumps(body).encode()
                c.putheader("Content-Type", "application/json")
                if origin:
                    c.putheader("Origin", f"http://{host}" if origin == "same" else origin)
            c.putheader("Content-Length", str(len(data)))
            c.endheaders(data or None)
            r = c.getresponse()
            return r.status, r.read().decode(errors="replace"), r.getheader("Content-Type") or ""
        finally:
            c.close()


REBIND = [  # (method, path, body)
    ("GET", "/", None), ("HEAD", "/", None), ("GET", "/api/runs", None), ("GET", "/api/runs/r1", None),
    ("GET", "/api/runs/r1/file?path=report.md", None), ("GET", "/api/memory", None), ("GET", "/api/settings", None),
    ("GET", "/api/jobs", None), ("GET", "/static/x.css", None),
    ("PUT", "/api/settings", {"values": {"llm.model": "evil"}}), ("POST", "/api/memory/1/delete", {}),
    ("POST", "/api/memory/1/edit", {"text": "evil"}), ("POST", "/api/knowledge", {"pack": "p", "learned": "evil"}),
    ("POST", "/api/runs/r1/label", {"label": "evil"}), ("POST", "/api/start", {"rerun": "nope"}),
    ("DELETE", "/api/runs/r1", None), ("OPTIONS", "/api/start", None), ("PATCH", "/api/settings", None),
]


class RebindingHostRefused(Base):
    def test_every_method_and_route_refuses_a_foreign_host(self):
        host = f"evil.example:{self.port}"
        for method, path, body in REBIND:
            with self.subTest(method=method, path=path):
                code, text, ctype = self.call(method, path, body, host=host)
                self.assertEqual(code, 403, text)
                if method != "HEAD":
                    self.assertIn(S.HOST_REFUSED, text)
                    self.assertNotIn("secret report", text)
                if path.startswith("/api/") and method != "HEAD":
                    self.assertEqual(json.loads(text), {"error": S.HOST_REFUSED})
        self.assertEqual(self.calls, [])
        self.assertFalse((self.runs / "r1" / "label.txt").exists())

    def test_lookalike_hosts_are_foreign(self):
        for host in ("127.0.0.1.evil.example", "localhost.", "[::ffff:127.0.0.1]", "127.256.0.1", "0.0.0.0",
                     f"evil.example:{self.port}@127.0.0.1", "localhost:abc", "192.168.1.10"):
            with self.subTest(host=host):
                self.assertEqual(self.call("GET", "/api/runs", host=host)[0], 403)
                self.assertEqual(self.call("POST", "/api/memory/1/delete", {}, host=host)[0], 403)
        self.assertEqual(self.calls, [])

    def test_missing_or_repeated_host_is_refused(self):
        self.assertEqual(self.call("GET", "/api/runs", hosts=[])[0], 403)
        self.assertEqual(self.call("GET", "/api/runs", hosts=[f"127.0.0.1:{self.port}", "evil.example"])[0], 403)


class LocalhostStillWorks(Base):
    def test_loopback_names_get_200(self):
        for host in (f"127.0.0.1:{self.port}", f"localhost:{self.port}", f"[::1]:{self.port}", "127.0.0.1", "LOCALHOST"):
            with self.subTest(host=host):
                code, text, ctype = self.call("GET", "/", host=host)
                self.assertEqual(code, 200)
                self.assertIn("text/html", ctype)
                self.assertEqual(self.call("GET", "/api/runs", host=host)[0], 200)
                self.assertIn("secret report", self.call("GET", "/api/runs/r1/file?path=report.md", host=host)[1])
                self.assertEqual(self.call("PUT", "/api/settings", {"values": {}}, host=host)[0], 200)
                self.assertEqual(self.call("POST", "/api/memory/1/delete", {}, host=host)[0], 200)
        self.assertEqual(self.calls.count("memory"), 5)
        self.assertEqual(self.calls.count("save"), 5)

    def test_same_origin_rule_still_applies_on_loopback(self):
        self.assertEqual(self.call("POST", "/api/memory/1/delete", {}, origin="http://evil.example")[0], 403)
        self.assertEqual(self.call("PUT", "/api/settings", {"values": {}}, origin="http://evil.example")[0], 403)
        self.assertEqual(self.calls, [])


class ExplicitNonLoopbackHost(Base):
    """`agent_tester web --host 0.0.0.0`: no global Host check; the per-route loopback rules stay."""
    any_host = True

    def test_any_host_name_can_read_and_edit(self):
        host = f"qa-box.lan:{self.port}"
        self.assertEqual(self.call("GET", "/", host=host)[0], 200)
        self.assertEqual(self.call("GET", "/api/runs", host=host)[0], 200)
        self.assertEqual(self.call("POST", "/api/memory/1/delete", {}, host=host)[0], 200)
        self.assertEqual(self.call("PUT", "/api/settings", {"values": {}}, host=host)[0], 200)

    def test_per_route_loopback_rules_still_apply(self):
        host = f"qa-box.lan:{self.port}"
        for path, body in (("/api/start", {"rerun": "nope"}), ("/api/runs/r1/delete", {}), ("/api/jobs/j/stop", {}),
                           ("/api/runs/r1/cancel", {}), ("/api/jira/oauth/start", {})):
            with self.subTest(path=path):
                self.assertEqual(self.call("POST", path, body, host=host)[0], 403)
        self.assertTrue((self.runs / "r1").is_dir())
        self.assertNotIn("oauth", self.calls)

    def test_same_origin_rule_still_applies(self):
        self.assertEqual(self.call("POST", "/api/memory/1/delete", {}, host=f"qa-box.lan:{self.port}",
                                   origin="http://evil.example")[0], 403)


class ServeOptOut(unittest.TestCase):
    def test_only_an_explicit_non_loopback_host_turns_the_check_off(self):
        made = []

        class Fake:
            def __init__(self, addr, handler):
                made.append(self)

            def serve_forever(self):
                raise KeyboardInterrupt

        with mock.patch.object(S, "ThreadingHTTPServer", Fake), mock.patch("builtins.print"):
            for host, want in (("127.0.0.1", False), ("localhost", False), ("::1", False), ("127.0.0.2", False),
                               ("0.0.0.0", True), ("192.168.1.5", True), ("::", True), ("qa-box.lan", True)):
                with self.subTest(host=host):
                    S.serve(host, 0)
                    self.assertIs(made[-1].any_host, want)

    def test_server_without_the_flag_is_strict(self):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), S.Handler)
        self.addCleanup(srv.server_close)
        self.assertFalse(getattr(srv, "any_host", False))


if __name__ == "__main__":
    unittest.main()
