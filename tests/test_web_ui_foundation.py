"""PR-4 UI foundation: the Astryx theme route, in-app dialogs instead of native ones, plain API errors, a11y hooks."""
import re
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from agent_tester.web import server as S

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "agent_tester" / "web"
INDEX = (WEB / "index.html").read_text()
SCRIPTS = "\n".join(re.findall(r"<script>(.*?)</script>", INDEX, re.S))


class StaticRoute(unittest.TestCase):
    def setUp(self):
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), S.Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def get(self, path):
        try:
            with urllib.request.urlopen(self.base + path, timeout=10) as r:
                return r.status, r.headers.get("Content-Type"), r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers.get("Content-Type"), e.read()

    def test_theme_css_is_served(self):
        code, ctype, body = self.get("/static/astryx-theme.css")
        self.assertEqual(code, 200)
        self.assertTrue(ctype.startswith("text/css"))
        self.assertIn(b'[data-astryx-theme="neutral"]', body)
        self.assertIn(b"--color-background-body", body)

    def test_only_allowlisted_files(self):
        for path in ("/static/server.py", "/static/../server.py", "/static/%2e%2e%2fserver.py", "/static/ASTRYX-LICENSE",
                     "/static/astryx-theme.css/x", "/static/"):
            code, _ctype, body = self.get(path)
            self.assertEqual(code, 404, path)
            self.assertNotIn(b"def serve", body)


class Theme(unittest.TestCase):
    def test_tokens_only_theme_and_license(self):
        self.assertIn('<html lang="en" data-astryx-theme="neutral" data-theme="dark">', INDEX)
        self.assertIn('<link rel="stylesheet" href="/static/astryx-theme.css">', INDEX)
        self.assertIn("MIT License", (WEB / "static" / "ASTRYX-LICENSE").read_text())
        self.assertIn("Meta Platforms", (WEB / "static" / "ASTRYX-LICENSE").read_text())
        self.assertNotRegex(INDEX, r"<script[^>]+src=")          # no bundle, no CDN, no React
        # every app colour has a fallback, so the page still reads if the theme file fails to load
        for var in ("--bg:var(--color-background-body,", "--text:var(--color-text-primary,", "--bad:var(--color-text-red,"):
            self.assertIn(var, INDEX)

    def test_mobile_inputs_and_targets(self):
        self.assertRegex(INDEX, r"@media \(max-width:1023px\)\{[^@]*input,select,textarea\{font-size:16px\}")
        self.assertIn("@media (max-width:1023px),(pointer:coarse)", INDEX)
        self.assertNotIn("max-height:45vh", INDEX)                   # UI-01: the capped sidebar is gone


class Dialogs(unittest.TestCase):
    def test_no_native_alert_confirm_prompt(self):
        self.assertEqual(re.findall(r"(?<![\w.$])(?:window\.)?(alert|confirm|prompt)\(", SCRIPTS), [])
        for needle in ('<dialog id="dlg"', "confirmDialog(", "promptDialog(", "toast(", 'id="toasts"'):
            self.assertIn(needle, INDEX)

    def test_already_answered_is_quiet(self):
        self.assertIn("Already answered.", SCRIPTS)


class ApiErrors(unittest.TestCase):
    def test_api_checks_content_type_and_status(self):
        self.assertIn("async function apiRead(r)", SCRIPTS)
        self.assertIn("Server returned ${r.status}", SCRIPTS)
        self.assertIn("not JSON", SCRIPTS)
        self.assertIn("Lost contact with the qa-agent server, retrying", INDEX)
        self.assertIn("its reply had no job id", SCRIPTS)            # /api/start without an id is an error
        self.assertIn("function setShape(d)", SCRIPTS)               # settings replies need their groups
        self.assertIn("The tracker sent back an empty ticket", SCRIPTS)

    def test_every_post_sends_json(self):
        # the same-origin guard refuses anything that is not application/json
        self.assertNotIn("fetch(p,b?{method:'POST'}", SCRIPTS)
        self.assertEqual(len(re.findall(r"\bfetch\(", SCRIPTS)), 1)  # one fetch, inside apiFetch


class A11y(unittest.TestCase):
    def test_landmarks_tabs_zoom(self):
        self.assertIn('class="skip" href="#mainContent"', INDEX)
        self.assertIn('<header class="topbar">', INDEX)
        self.assertIn('<nav class="topnav" aria-label="Main">', INDEX)
        self.assertEqual(INDEX.count('role="tabpanel"'), 5)   # Knowledge and Memory became views in PR 6
        self.assertEqual(INDEX.count('role="tab" aria-controls='), 5)
        self.assertIn("ArrowRight", SCRIPTS)
        self.assertIn('<dialog id="zoom"', INDEX)
        self.assertIn('class="thumb"', SCRIPTS)
        self.assertIn('<div class="case"><h3>', SCRIPTS)


if __name__ == "__main__":
    unittest.main()
