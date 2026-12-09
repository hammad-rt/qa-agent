"""PR 8: model retries, model-outage pause, orphaned runs, token usage logging."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agent_tester import coordinator as C
from agent_tester.coordinator import RunPaused, run_plan
from agent_tester.models import CaseResult, PlannedCase, Step, TestPlan
from agent_tester.reliability import wait_for_model
from agent_tester.run_state import RunState
from agent_tester.usage_log import summarize, usage_of
from agent_tester.web import server as W


def ev(role="model", um=None, partial=False, text="hi", author="tester"):
    parts = [SimpleNamespace(text=text, function_call=None, function_response=None)]
    return SimpleNamespace(author=author, content=SimpleNamespace(role=role, parts=parts), usage_metadata=um,
                           partial=partial)


class Retries(unittest.TestCase):
    def mk(self, env):
        from agent_tester.agents.llm import model
        from agent_tester.config import Settings
        with mock.patch.dict(os.environ, env, clear=False):
            return model(Settings.load())._additional_args

    def test_default_two(self):
        os.environ.pop("LLM_NUM_RETRIES", None)
        self.assertEqual(self.mk({})["num_retries"], 2)

    def test_env_override_and_off(self):
        self.assertEqual(self.mk({"LLM_NUM_RETRIES": "4"})["num_retries"], 4)
        self.assertNotIn("num_retries", self.mk({"LLM_NUM_RETRIES": "0"}))
        self.assertEqual(self.mk({"LLM_NUM_RETRIES": "abc"})["num_retries"], 2)

    def test_tick_called_and_errors_ignored(self):
        ticks = []

        def tick(w, m):
            ticks.append(w)
            raise RuntimeError("ui broke")
        self.assertFalse(wait_for_model(20, 10, sleep=lambda s: None, probe=lambda: False, on_tick=tick))
        self.assertEqual(ticks, [0.0, 10.0])


class Usage(unittest.TestCase):
    def test_usage_present_missing_and_other(self):
        um = SimpleNamespace(prompt_token_count=10, candidates_token_count=5, total_token_count=0,
                             cached_content_token_count=3)
        self.assertEqual(usage_of(ev(um=um)), {"prompt": 10, "completion": 5, "total": 15, "cached": 3})
        self.assertEqual(usage_of(ev()), {"missing": True})            # server returned no usage: handled
        self.assertIsNone(usage_of(ev(role="user")))                    # tool result / user turn
        self.assertIsNone(usage_of(ev(partial=True)))
        um2 = SimpleNamespace(prompt_token_count=None, candidates_token_count=None, total_token_count=None,
                              cached_content_token_count=None)
        self.assertEqual(usage_of(ev(um=um2)), {"prompt": 0, "completion": 0, "total": 0})

    def test_trace_and_summary(self):
        from agent_tester.agents.llm import _trace
        um = SimpleNamespace(prompt_token_count=7, candidates_token_count=2, total_token_count=9,
                             cached_content_token_count=None)
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "trace.jsonl"
            _trace(p, ev(um=um))
            _trace(p, ev())
            _trace(p, ev(role="user"))
            with p.open("a") as f:
                f.write("not json\n")
            s = summarize(p)
            self.assertEqual((s["calls"], s["with_usage"], s["prompt"], s["completion"], s["total"]), (2, 1, 7, 2, 9))
            self.assertEqual(summarize(Path(t) / "none.jsonl")["calls"], 0)


class OutagePause(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = RunState(Path(self.tmp.name) / "run")

    def tearDown(self):
        self.tmp.cleanup()

    def plan(self):
        return TestPlan(task_id=1, cases=[PlannedCase(id="TC1", title="t", steps=[Step(text="x", app="portal")])])

    def test_back_in_time_replays_the_turn(self):
        calls = {"n": 0}

        def tester(app, brief, state):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ConnectionError("dns failure")
            from agent_tester.models import StepResult
            return StepResult(case_id=brief["case_id"], app=app, steps_done=[0])
        with mock.patch("agent_tester.reliability.wait_for_model", return_value=True):
            res = run_plan(self.plan(), self.state, {"portal": tester},
                           lambda b, a, r, s: CaseResult(case_id=b["case_id"], verdict="PASS"))
        self.assertEqual(res["TC1"].verdict, "PASS")
        self.assertEqual(calls["n"], 2)
        labels = [c["label"] for c in self.state.data["checkpoints"]]
        self.assertTrue(any(l.startswith("paused: model server unreachable") for l in labels))
        self.assertTrue(any("model server is back" in l for l in labels))
        self.assertNotEqual(self.state.data["status"], "paused")

    def test_still_down_pauses_the_run_not_the_case(self):
        def tester(app, brief, state):
            raise ConnectionError("dns failure")
        with mock.patch("agent_tester.reliability.wait_for_model", return_value=False):
            with self.assertRaises(RunPaused):
                run_plan(self.plan(), self.state, {"portal": tester}, lambda *a: None)
        self.assertEqual(self.state.data["status"], "paused")
        self.assertEqual(self.state.data["results"], {})
        self.assertIn("stayed unreachable", self.state.data["checkpoints"][-1]["label"])

    def test_judge_outage_keeps_the_evidence_and_does_not_replay(self):
        from agent_tester.models import StepResult

        def tester(app, brief, state):
            return StepResult(case_id=brief["case_id"], app=app, steps_done=[0], screenshots=["tc1-1.png"])

        def judge(b, a, r, s):
            raise ConnectionError("model down")
        with mock.patch("agent_tester.reliability.wait_for_model", return_value=False):
            res = run_plan(self.plan(), self.state, {"portal": tester}, judge)
        self.assertEqual(res["TC1"].verdict, "BLOCKED")                      # an outage, not a crash
        self.assertEqual(res["TC1"].evidence, ["tc1-1.png"])                  # the testing done is kept
        self.assertIn("not judged", res["TC1"].note)

    def test_outage_after_an_earlier_turn_changed_data_keeps_the_case(self):
        from agent_tester.models import StepResult
        plan = TestPlan(task_id=1, cases=[PlannedCase(id="TC1", title="t", steps=[
            Step(text="save on portal", app="portal"), Step(text="check crm", app="crm")])])

        def portal(app, brief, state):
            state.log_action(case_id="TC1", app=app, tool="browser_click", args={}, approval="approved")
            return StepResult(case_id="TC1", app=app, steps_done=[1], screenshots=["saved.png"])

        def crm(app, brief, state):
            raise ConnectionError("dns failure")
        with mock.patch("agent_tester.reliability.wait_for_model", return_value=False):
            res = run_plan(plan, self.state, {"portal": portal, "crm": crm}, lambda *a: None)
        self.assertEqual(res["TC1"].verdict, "BLOCKED")                   # not paused: a resume would save again
        self.assertEqual(res["TC1"].evidence, ["saved.png"])
        self.assertIn("already changed data", res["TC1"].note)

    def test_heartbeat_once_a_minute(self):
        def fake_wait(on_tick=None, **k):
            for w in (0.0, 10.0, 60.0, 70.0, 120.0):
                on_tick(w, 300)
            return True
        with mock.patch("agent_tester.reliability.wait_for_model", fake_wait):
            C.model_outage_pause(self.state, "TC1")
        still = [c for c in self.state.data["checkpoints"] if "still unreachable after" in c["label"]]
        self.assertEqual(len(still), 2)           # 60 s and 120 s; 0 s is covered by the first line


class Orphans(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name) / "185929-x"
        self.d.mkdir()
        (self.d / "state.json").write_text(json.dumps({
            "status": "running", "checkpoints": [], "plan": {"task_id": 185929, "cases": [{"id": "TC1"}]},
            "results": {}}))
        (self.d / "run.pid").write_text("999999\n")          # dead pid

    def tearDown(self):
        self.tmp.cleanup()

    def test_dead_pid_is_orphaned(self):
        s = W.run_summary(self.d)
        self.assertEqual((s["status"], s["external"]), ("orphaned", False))
        self.assertTrue(W._orphaned(self.d))

    def test_live_pid_stays_running_and_external(self):
        with mock.patch.object(W, "_cli_on", return_value=True):
            s = W.run_summary(self.d)
            self.assertEqual((s["status"], s["external"]), ("running", True))
            self.assertEqual(W.mark_paused(self.d)["status"], 409)

    def test_mark_paused_then_resumable(self):
        self.assertEqual(W.mark_paused(self.d), {"ok": True})
        st = json.loads((self.d / "state.json").read_text())
        self.assertEqual(st["status"], "paused")
        self.assertIn("orphaned", st["checkpoints"][-1]["label"])
        self.assertTrue((self.d / "run.pid").exists())               # left alone: a dead pid reads as not live
        self.assertEqual(W.run_summary(self.d)["status"], "paused")
        self.assertEqual(W.mark_paused(self.d)["status"], 409)      # no longer running

    def test_finished_run_is_not_orphaned(self):
        st = json.loads((self.d / "state.json").read_text())
        st["status"] = "done"
        (self.d / "state.json").write_text(json.dumps(st))
        self.assertEqual(W.run_summary(self.d)["status"], "done")

    def test_cancel_only_signals_agent_tester(self):
        with mock.patch.object(W.os, "kill") as k:
            self.assertEqual(W.cancel_run(self.d)["status"], 409)      # dead pid: nothing signalled
            k.assert_not_called()
            with mock.patch.object(W, "_agent_run_pid", return_value=999999):
                self.assertEqual(W.cancel_run(self.d), {"ok": True})
            k.assert_called_once_with(999999, W.signal.SIGINT)

    def test_run_pid_must_be_an_agent_tester_run_process(self):
        import subprocess
        import sys
        import time
        (self.d / "run.pid").write_text(f"{os.getpid()}\n")
        self.assertIsNone(W._agent_run_pid(self.d))                    # never this server / this process
        procs = {}
        for name, argv in (("other", ["-c", "import time;time.sleep(20)", "agent_tester"]),
                           ("web", ["-c", "import time;time.sleep(20)", "-m", "agent_tester", "web"]),
                           ("run", ["-c", "import time;time.sleep(20)", "-m", "agent_tester", "--headed", "test"])):
            procs[name] = subprocess.Popen([sys.executable, *argv])
        try:
            for name, pr in procs.items():
                for _ in range(100):                                   # wait until exec has replaced the cmdline
                    if b"time.sleep" in Path(f"/proc/{pr.pid}/cmdline").read_bytes():
                        break
                    time.sleep(0.02)
                (self.d / "run.pid").write_text(f"{pr.pid}\n")
                self.assertEqual(W._agent_run_pid(self.d), pr.pid if name == "run" else None, name)
        finally:
            for pr in procs.values():
                pr.kill()
                pr.wait()

    def test_mark_paused_refuses_while_a_run_holds_the_lock(self):
        with mock.patch.object(W, "_run_lock_free", return_value=False):
            self.assertEqual(W.mark_paused(self.d)["status"], 409)
        with mock.patch.object(W, "_run_lock_free", side_effect=[True, False]):   # a resume started in between
            self.assertEqual(W.mark_paused(self.d)["status"], 409)
        self.assertEqual(json.loads((self.d / "state.json").read_text())["status"], "running")

    def test_detail_has_usage(self):
        (self.d / "trace.jsonl").write_text(json.dumps({"usage": {"prompt": 3, "completion": 1, "total": 4}}) + "\n")
        self.assertEqual(W.run_detail(self.d)["usage"]["total"], 4)


if __name__ == "__main__":
    unittest.main()


class HttpE2E(unittest.TestCase):
    """The real handler over a socket: list shows orphaned, mark-paused works, cancel refuses a dead pid."""

    def test_orphan_round_trip(self):
        import threading
        import urllib.error
        import urllib.request
        from http.server import ThreadingHTTPServer
        with tempfile.TemporaryDirectory() as t:
            runs = Path(t)
            d = runs / "185929-x"
            d.mkdir()
            (d / "state.json").write_text(json.dumps({"status": "running", "checkpoints": [],
                                                      "plan": {"task_id": 185929, "cases": []}, "results": {}}))
            (d / "run.pid").write_text("999999\n")
            with mock.patch.object(W, "RUNS", runs):
                srv = ThreadingHTTPServer(("127.0.0.1", 0), W.Handler)
                threading.Thread(target=srv.serve_forever, daemon=True).start()
                base = f"http://127.0.0.1:{srv.server_address[1]}"

                def call(path, body=None, ctype="application/json"):
                    req = urllib.request.Request(base + path, data=json.dumps(body).encode() if body is not None else None,
                                                 headers={"Content-Type": ctype} if body is not None else {})
                    try:
                        with urllib.request.urlopen(req, timeout=10) as r:
                            return r.status, json.loads(r.read())
                    except urllib.error.HTTPError as e:
                        return e.code, json.loads(e.read())
                try:
                    code, detail = call("/api/runs/185929-x")
                    self.assertEqual(detail["summary"]["status"], "orphaned")
                    self.assertEqual(call("/api/runs/185929-x/cancel", {})[0], 409)
                    self.assertEqual(call("/api/runs/185929-x/mark-paused", {}, "text/plain")[0], 403)
                    req = urllib.request.Request(base + "/api/runs/185929-x/cancel", data=b"{}", headers={
                        "Content-Type": "application/json", "Host": "evil.example:8765"})   # DNS-rebinding page
                    with self.assertRaises(urllib.error.HTTPError) as cm:
                        urllib.request.urlopen(req, timeout=10)
                    self.assertEqual(cm.exception.code, 403)
                    self.assertEqual(call("/api/runs/185929-x/mark-paused", {})[0], 200)
                    self.assertEqual(call("/api/runs/185929-x")[1]["summary"]["status"], "paused")
                    self.assertEqual(call("/api/runs/185929-x/mark-paused", {})[0], 409)
                finally:
                    srv.shutdown()
                    srv.server_close()
