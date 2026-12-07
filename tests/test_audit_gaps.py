"""Audit gaps after the loop PRs: outage wait wakes on guidance, no LiteLLM retries for 400/401, cached usage
totals, web approve settles contradicting memories, login field labels with '?' or '*'."""
import asyncio
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")      # no network fetch when litellm is imported

from agent_tester import coordinator as C
from agent_tester.reliability import wait_for_model
from agent_tester.run_state import RunState


class OutageWaitWakesOnGuidance(unittest.TestCase):
    def test_wake_probes_at_once(self):
        probes, slept = [], []
        polls = iter([False, True])

        def probe():
            probes.append(sum(slept))
            return len(probes) == 2
        self.assertTrue(wait_for_model(60, 10, sleep=slept.append, probe=probe, wake=lambda: next(polls), slice_s=2))
        self.assertEqual(slept, [2, 2])           # second slice woke it: probed after 4 s, not 10 s
        self.assertEqual(probes, [0, 4])

    def test_no_wake_keeps_the_interval_and_budget(self):
        slept = []
        self.assertFalse(wait_for_model(20, 10, sleep=slept.append, probe=lambda: False, wake=lambda: False, slice_s=4))
        self.assertEqual(sum(slept), 20)

    def test_broken_wake_never_stops_the_wait(self):
        def bad():
            raise RuntimeError("poll broke")
        seq = iter([False, True])
        self.assertTrue(wait_for_model(60, 10, sleep=lambda s: None, probe=lambda: next(seq), wake=bad))

    def test_pause_passes_a_guidance_poll_that_marks_the_note(self):
        with tempfile.TemporaryDirectory() as t:
            state = RunState(Path(t) / "run")
            (state.dir / "guidance.jsonl").write_text(json.dumps({"id": "gold", "text": "old"}) + "\n")
            woke = []

            def fake_wait(on_tick=None, wake=None, **k):
                woke.append(wake())                       # nothing new yet
                with (state.dir / "guidance.jsonl").open("a") as f:
                    f.write(json.dumps({"id": "gnew", "text": "use the second account"}) + "\n")
                woke.append(wake())                       # the new note wakes the wait
                woke.append(wake())                       # and only once
                return True
            with mock.patch("agent_tester.reliability.wait_for_model", fake_wait):
                C.model_outage_pause(state, "TC1 (portal)")
            self.assertEqual(woke, [False, True, False])
            from agent_tester import guidance as G
            notes = G.read_state(state.dir).get("notes") or {}
            self.assertEqual(notes["gnew"].get("waiting_on"), "the model server")
            self.assertNotIn("status", notes["gnew"])     # still queued: the first call after recovery gets it
            self.assertNotIn("gold", notes)
            labels = [c["label"] for c in state.data["checkpoints"]]
            self.assertTrue(any("guidance received while the model server is unreachable" in l for l in labels))


class _Srv(BaseHTTPRequestHandler):
    code = 400
    hits = 0

    def do_POST(self):  # noqa: N802
        type(self).hits += 1
        n = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(n)
        body = json.dumps({"error": {"message": "fake", "type": "x"}}).encode()
        self.send_response(type(self).code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class NoRetryOn400Or401(unittest.TestCase):
    def setUp(self):
        try:
            import litellm  # noqa: F401
        except ImportError:  # pragma: no cover
            self.skipTest("litellm not installed")
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), _Srv)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def hits_for(self, code: int) -> int:
        import litellm
        from agent_tester.agents.llm import no_retry_policy
        _Srv.code, _Srv.hits = code, 0

        async def go():
            await litellm.acompletion(model="openai/fake", api_base=f"http://127.0.0.1:{self.srv.server_port}/v1",
                                      api_key="dummy", messages=[{"role": "user", "content": "hi"}], max_retries=0,
                                      num_retries=2, retry_policy=no_retry_policy())
        with self.assertRaises(Exception):
            asyncio.run(go())
        return _Srv.hits

    def test_400_and_401_fail_fast(self):
        self.assertEqual(self.hits_for(400), 1)
        self.assertEqual(self.hits_for(401), 1)

    def test_503_still_retried(self):
        self.assertGreater(self.hits_for(503), 1)

    def test_model_sets_the_policy_only_with_retries(self):
        from agent_tester.agents.llm import model
        from agent_tester.config import Settings
        with mock.patch.dict(os.environ, {"LLM_NUM_RETRIES": "2"}):
            args = model(Settings.load())._additional_args
        pol = args["retry_policy"]
        self.assertEqual((args["num_retries"], pol.BadRequestErrorRetries, pol.AuthenticationErrorRetries), (2, 0, 0))
        self.assertIsNone(pol.RateLimitErrorRetries)
        with mock.patch.dict(os.environ, {"LLM_NUM_RETRIES": "0"}):
            self.assertNotIn("retry_policy", model(Settings.load())._additional_args)


class UsageSummaryCache(unittest.TestCase):
    def test_reread_only_when_trace_changes(self):
        from agent_tester.web import server as W
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "trace.jsonl"
            p.write_text(json.dumps({"usage": {"prompt": 3, "completion": 1, "total": 4}}) + "\n")
            with mock.patch("agent_tester.usage_log.summarize", wraps=__import__("agent_tester.usage_log", fromlist=["x"]).summarize) as s:
                a = W.usage_summary(p)
                b = W.usage_summary(p)
                self.assertEqual(s.call_count, 1)
                self.assertEqual(a, b)
                b["total"] = 999                          # callers get a copy
                self.assertEqual(W.usage_summary(p)["total"], 4)
                with p.open("a") as f:
                    f.write(json.dumps({"usage": {"prompt": 2, "completion": 2, "total": 4}}) + "\n")
                self.assertEqual(W.usage_summary(p)["total"], 8)
                self.assertEqual(s.call_count, 2)
            self.assertEqual(W.usage_summary(Path(t) / "none.jsonl")["calls"], 0)


class WebApproveSettles(unittest.TestCase):
    def test_web_approve_retires_the_contradicted_fact(self):
        from agent_tester.memory.service import Memory
        from agent_tester.memory.store import MemoryStore
        from agent_tester.web import server as W
        with tempfile.TemporaryDirectory() as t:
            db = Path(t) / "m.db"
            mem = Memory(MemoryStore(db, None), "x")
            mem.context = {"env": "staging", "deploy": "confirmed"}
            a = mem.propose("lesson", "Protection cost updates live while typing the parcel value", area="p")
            mem.approve([a])
            b = mem.propose("lesson", "Protection cost does not update live while typing the parcel value only after reload",
                            area="p")
            mem.store.close()
            with mock.patch.dict(os.environ, {"MEMORY_DB": str(db)}):
                self.assertEqual(W.memory_change(b, "approve"), {"ok": True})
            s = MemoryStore(db, None)
            try:
                self.assertEqual((s.get(a)["status"], s.get(b)["status"]), ("retired", "active"))
            finally:
                s.close()


class LoginFieldLabels(unittest.TestCase):
    def test_question_mark_and_required_star_allowed(self):
        from agent_tester.helpers.core.login_form import _field_names_only as ok
        for v in ("?", "Username?", "Password *", "login[username]", "j_password", "ctl00_Main_txtUser"):
            self.assertTrue(ok({"user": v}), v)

    def test_login_shaped_values_still_refused(self):
        from agent_tester.helpers.core.login_form import _field_names_only as ok
        for v in ("someone@example.com?", "staging.example.com?", "10.0.0.1?", "#123456?", "Order 123456",
                  "SO12345?", "abcd1234EFGH5678?", "password=Abc123!xyz", "a" * 61):
            self.assertFalse(ok({"user": v}), v)
        self.assertFalse(ok({"user": "Example-user?"}, {"example-user"}))   # a username this run knows


if __name__ == "__main__":
    unittest.main()
