"""Run list: only a live run blocks Delete, and every card shows when the run started.

A run that died early (for example on a DNS error before planning) keeps status "new" in state.json with no checkpoint.
It must be deletable from the run menu and its card must still show a time, while a run with a live process keeps
Delete disabled (with a visible reason) and the server keeps refusing to delete it.
"""
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from agent_tester.web import server as S

ROOT = Path(__file__).resolve().parents[1]
INDEX = (ROOT / "agent_tester" / "web" / "index.html").read_text()


def _js_fn(name: str) -> str:
    """The source of a top-level function in index.html: from 'function name(' to the line before the next top-level statement."""
    start = INDEX.index(f"\nfunction {name}(") + 1
    nxt = re.compile(r"\n(?:function |// |let |const |document\.|async function )").search(INDEX, start + 1)
    return INDEX[start:nxt.start() if nxt else len(INDEX)]


def _node(js: str):
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node not installed")
    r = subprocess.run([node, "-e", js], capture_output=True, text=True, timeout=30, env={"TZ": "UTC"})
    if r.returncode != 0:
        raise AssertionError(r.stderr[:500])
    return json.loads(r.stdout)


STUBS = ("const esc=s=>String(s??'').replace(/[&<>\"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',\"'\":'&#39;'}[c]));"
         "const ic=()=>'';const stLabel=(s)=>s;const progress=()=>'';const pills=()=>'';let sel=new Set();let cur=null;")


class RunCardJs(unittest.TestCase):
    def run_js(self, rows):
        js = STUBS + _js_fn("runActive") + _js_fn("runWhen") + _js_fn("runCardHtml") + (
            "const rows=" + json.dumps(rows) + ";"
            "console.log(JSON.stringify(rows.map(r=>({active:runActive(r),when:runWhen(r),html:runCardHtml(r)}))))")
        return _node(js)

    def base(self, **k):
        r = {"id": "186160-20261217-182815", "task": 186160, "status": "new", "phase": None, "env": "staging", "cases": 0,
             "done": 0, "counts": {}, "current": None, "started": None, "mtime": 1797000000.0, "label": ""}
        r.update(k)
        return r

    def test_only_running_blocks_delete(self):
        rows = [self.base(status=s) for s in ("new", "planning", "stuck", "paused", "done", "orphaned", "running")]
        out = self.run_js(rows)
        self.assertEqual([o["active"] for o in out], [False] * 6 + [True])
        for o in out[:6]:
            self.assertRegex(o["html"], r'aria-label="Delete run" onclick="[^"]*delRun\(')
            self.assertNotIn("(running)", o["html"])
        live = out[6]["html"]
        self.assertIn('disabled title="Can\'t delete while this run is running"', live)
        self.assertIn('<span class="dhint" aria-hidden="true">(running)</span>', live)
        self.assertNotIn("delRun(", live)

    def test_card_time_falls_back_and_never_dangles(self):
        rows = [self.base(started="2026-12-17T18:28:30"),             # checkpoint
                self.base(),                                          # folder name
                self.base(id="odd-name", mtime=0.0),                  # mtime (UTC here)
                self.base(id="odd-name", mtime=None)]                 # nothing known
        out = self.run_js(rows)
        self.assertEqual([o["when"] for o in out], ["2026-12-17 18:28:30", "2026-12-17 18:28:15", "1970-01-01 00:00:00", ""])
        for o in out[:3]:
            self.assertIn(" · " + o["when"] + "</div>", o["html"])
        self.assertIn("staging · 0/0 cases</div>", out[3]["html"])
        for o in out:
            self.assertNotRegex(o["html"], r" · </div>")


class DeleteRoutes(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.runs = self.dir / "runs"
        self.runs.mkdir()
        p = mock.patch.object(S, "RUNS", self.runs)
        p.start()
        self.addCleanup(p.stop)
        j = mock.patch.object(S, "JOBS", {})
        j.start()
        self.addCleanup(j.stop)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), S.Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def call(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"} if data is not None else {})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode() or "{}")

    def dead_new_run(self, name="186160-20261217-182815"):
        d = self.runs / name
        d.mkdir()
        (d / "state.json").write_text(json.dumps({"status": "new", "env": "staging"}))
        return d

    def live_run(self, name="186160-20261217-183000"):
        """A run started in a terminal: run.pid names a process whose command line has agent_tester in it."""
        d = self.dead_new_run(name)
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "agent_tester"])
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        (d / "run.pid").write_text(str(proc.pid))
        for _ in range(50):                       # /proc cmdline is there once exec is done
            if S._cli_on(d):
                break
            time.sleep(0.05)
        return d

    def test_dead_new_run_lists_as_new_with_mtime_and_deletes(self):
        d = self.dead_new_run()
        code, rows = self.call("GET", "/api/runs")
        self.assertEqual(code, 200)
        row = next(r for r in rows if r["id"] == d.name)
        self.assertEqual((row["status"], row["started"], row["cases"]), ("new", None, 0))
        self.assertIsInstance(row["mtime"], float)
        code, body = self.call("POST", f"/api/runs/{d.name}/delete", {})
        self.assertEqual((code, body), (200, {"ok": True}))
        self.assertFalse(d.exists())

    def test_live_run_reports_running_and_refuses_delete(self):
        d = self.live_run()
        row = next(r for r in self.call("GET", "/api/runs")[1] if r["id"] == d.name)
        self.assertEqual(row["status"], "running")       # what runActive() keys on
        code, body = self.call("POST", f"/api/runs/{d.name}/delete", {})
        self.assertEqual(code, 409)
        self.assertIn("still going", body["error"])
        self.assertTrue(d.exists())

    def test_delete_many_takes_dead_new_and_skips_live(self):
        dead, live = self.dead_new_run(), self.live_run()
        code, body = self.call("POST", "/api/runs/delete_many", {"ids": [dead.name, live.name]})
        self.assertEqual(code, 200)
        self.assertEqual((body["deleted"], body["skipped"]), ([dead.name], [live.name]))
        self.assertFalse(dead.exists())
        self.assertTrue(live.exists())


if __name__ == "__main__":
    unittest.main()
