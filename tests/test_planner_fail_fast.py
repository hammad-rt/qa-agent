"""PR-2: the planner fails fast and says what is happening.

Everything here runs against a stand-in model server on 127.0.0.1 (a thread in this process) or against mocks:
no real model, no network. Counts are of requests that reached the stand-in server."""
import asyncio
import contextlib
import io
import json
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import test_jira_e2e as JE
from agent_tester import main as M
from agent_tester import reliability, user_settings as U
from agent_tester.agents import llm
from agent_tester.models import TestPlan
from agent_tester.run_state import RunState
from agent_tester.web import server as W

PLAN = {"task_id": 1, "cases": []}


def reply(content: str) -> bytes:
    return json.dumps({"id": "x", "object": "chat.completion", "created": 0, "model": "fake", "choices": [
        {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}).encode()


class Fake:
    """A stand-in OpenAI-style server. mode: '504' (gateway time-out at once), 'slow' (answers after `delay`),
    'empty' ({} always), 'empty_json_mode' ({} only when response_format is set; else a plan), 'plan'."""

    def __init__(self, mode: str, delay: float = 0.0):
        self.mode, self.delay, self.bodies, self.lock = mode, delay, [], threading.Lock()
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                with outer.lock:
                    outer.bodies.append(body)
                code, payload = 200, b""
                if outer.mode == "504":
                    code, payload = 504, b"<html><body><h1>504 Gateway Time-out</h1></body></html>"
                elif outer.mode == "slow":
                    time.sleep(outer.delay)
                    payload = reply(json.dumps(PLAN))
                elif outer.mode == "empty" or (outer.mode == "empty_json_mode" and "response_format" in body):
                    payload = reply("{}")
                else:
                    payload = reply(json.dumps(PLAN))
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", "text/html" if code != 200 else "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                except OSError:
                    pass                    # the client gave up first (that is the point of the slow test)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.settings = SimpleNamespace(llm_base_url=f"http://127.0.0.1:{self.srv.server_address[1]}/v1",
                                        llm_model="fake", llm_api_key="none", llm_max_concurrency=2)

    @property
    def count(self) -> int:
        return len(self.bodies)

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def planner_agent(settings, json_mode=True):
    from google.adk.agents import LlmAgent
    return LlmAgent(name="planner", model=llm.model(settings, json_mode=json_mode, job="planner"),
                    instruction=lambda _ctx: "plan it")


def fast_retry():
    """with_retries without its 2 s backoff, so the tests stay quick."""
    real = reliability.with_retries

    async def quick(fn, **kw):
        async def nap(_):
            return None
        return await real(fn, sleep=nap, **kw)
    return mock.patch("agent_tester.reliability.with_retries", quick)


class AgainstAFakeServer(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {"QA_AGENT_SETTINGS": "off", "LLM_OUTAGE_WAIT": "0"}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for k in ("LLM_NUM_RETRIES", "LLM_TIMEOUT_S", "LLM_PLANNER_TIMEOUT_S", "LLM_JSON_MODE"):
            os.environ.pop(k, None)
        self.fakes = []
        self.addCleanup(lambda: [f.close() for f in self.fakes])

    def fake(self, mode, delay=0.0):
        f = Fake(mode, delay)
        self.fakes.append(f)
        return f

    def run_json(self, fake, validate=TestPlan.model_validate, trace=None, plain=True, attempts=3):
        s = fake.settings
        kw = {"plain_agent": (lambda: planner_agent(s, json_mode=False))} if plain else {}
        out = io.StringIO()
        with fast_retry(), contextlib.redirect_stdout(out):
            try:
                res = asyncio.run(llm.run_json(planner_agent(s), "plan it", s, validate=validate, label="planner",
                                               trace_path=trace, call_attempts=2, attempts=attempts,
                                               status=lambda n, m: f"Planning #1: attempt {n} of {m}", **kw))
            except Exception as e:  # noqa: BLE001
                res = e
        return res, out.getvalue()

    # --- PL-5: a dead gateway costs a few requests, not twenty
    def test_a_504_is_retried_a_bounded_number_of_times(self):
        f = self.fake("504")
        t0 = time.time()
        res, _ = self.run_json(f)
        self.assertIsInstance(res, Exception)
        self.assertEqual(reliability.model_server_problem(res)["kind"], "timeout")      # LiteLLM reports a 504 as a Timeout
        self.assertEqual(f.count, 2, "one try and one retry, nothing hidden underneath")
        self.assertLess(time.time() - t0, 30)

    def test_a_silent_server_hits_the_timeout_and_gives_up_inside_the_budget(self):
        f = self.fake("slow", delay=12)
        with mock.patch.dict(os.environ, {"LLM_PLANNER_TIMEOUT_S": "1"}):
            t0 = time.time()
            res, _ = self.run_json(f)
            took = time.time() - t0
        self.assertIsInstance(res, Exception)
        self.assertEqual(reliability.model_server_problem(res)["kind"], "timeout")
        self.assertEqual(f.count, 2)
        self.assertLess(took, 10, "two waits of 1 s plus overhead, not the server's 12 s")

    def test_the_planner_agent_carries_the_timeout_and_no_hidden_retries(self):
        f = self.fake("plan")
        with mock.patch.dict(os.environ, {"LLM_PLANNER_TIMEOUT_S": "7", "LLM_NUM_RETRIES": "5"}):
            kw = llm.model(f.settings, json_mode=True, job="planner")._additional_args
        self.assertEqual(kw["timeout"], 7)
        self.assertEqual(kw["max_retries"], 0)
        self.assertNotIn("num_retries", kw)                                   # whatever LLM_NUM_RETRIES says
        self.assertNotIn("retry_policy", kw)

    # --- PL-6/PL-7: {} then exactly one retry without JSON mode
    def test_empty_object_is_followed_by_exactly_one_retry_without_json_mode(self):
        f = self.fake("empty_json_mode")
        with tempfile.TemporaryDirectory() as d:
            trace = Path(d) / "trace.jsonl"
            res, out = self.run_json(f, trace=trace)
            notes = [json.loads(x) for x in trace.read_text().splitlines() if '"kind"' in x]
        self.assertIsInstance(res, TestPlan)
        self.assertEqual(f.count, 2)
        self.assertIn("response_format", f.bodies[0])
        self.assertNotIn("response_format", f.bodies[1])
        self.assertEqual([(n["author"], n["kind"]) for n in notes], [("planner", "empty"), ("planner", "draft")])
        self.assertTrue(notes[0]["retry"])
        self.assertIn("attempt 1 of 3", out)
        self.assertIn("attempt 2 of 3", out)

    def test_two_empty_replies_stop_without_a_third_try(self):
        f = self.fake("empty")
        with tempfile.TemporaryDirectory() as d:
            trace = Path(d) / "trace.jsonl"
            res, out = self.run_json(f, trace=trace)
            notes = [json.loads(x) for x in trace.read_text().splitlines() if '"kind"' in x]
        self.assertIsInstance(res, llm.LLMOutputError)
        self.assertEqual(f.count, 2)
        self.assertNotIn("attempt 3", out)
        self.assertEqual([n["kind"] for n in notes], ["empty", "empty"])
        self.assertEqual([n["retry"] for n in notes], [True, False])
        self.assertIn("2 times", str(res))

    def test_without_a_plain_agent_the_old_three_tries_stay(self):
        f = self.fake("empty")
        res, _ = self.run_json(f, plain=False)
        self.assertIsInstance(res, llm.LLMOutputError)
        self.assertEqual(f.count, 3)

    def test_the_tester_is_not_cut_off_unless_a_timeout_is_set(self):
        f = self.fake("plan")
        kw = llm.model(f.settings, job="tester")._additional_args
        self.assertNotIn("timeout", kw)
        self.assertNotIn("max_retries", kw)
        self.assertEqual(kw["num_retries"], 2)
        with mock.patch.dict(os.environ, {"LLM_TIMEOUT_S": "300"}):
            self.assertEqual(llm.model(f.settings, job="tester")._additional_args["timeout"], 300)
            self.assertEqual(llm.model(f.settings, job="judge")._additional_args["timeout"], 300)
            self.assertEqual(llm.model(f.settings, job="planner")._additional_args["timeout"], 90)


class RunJsonWithMocks(unittest.TestCase):
    def run_with(self, replies, plain=True, validate=TestPlan.model_validate, label="planner"):
        agents, texts = [], []

        async def fake(agent, prompt, settings, **kw):
            agents.append(agent)
            texts.append(prompt)
            return replies.pop(0)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(llm, "run_agent", fake), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            trace = Path(d) / "trace.jsonl"
            try:
                res = asyncio.run(llm.run_json("JSON-AGENT", "p", None, validate=validate, label=label,
                                               trace_path=trace, status=lambda n, m: f"try {n}/{m}",
                                               **({"plain_agent": lambda: "PLAIN-AGENT"} if plain else {})))
            except llm.LLMOutputError as e:
                res = e
            notes = [json.loads(x) for x in trace.read_text().splitlines()] if trace.exists() else []
        return res, agents, texts, notes, out.getvalue()

    def test_plain_agent_is_used_after_the_empty_reply_only(self):
        res, agents, texts, notes, out = self.run_with(["{}", json.dumps(PLAN)])
        self.assertIsInstance(res, TestPlan)
        self.assertEqual(agents, ["JSON-AGENT", "PLAIN-AGENT"])
        self.assertIn("empty object", texts[1])
        self.assertEqual(out.splitlines(), ["try 1/3", "try 2/3"])

    def test_invalid_reply_keeps_the_json_agent_and_is_noted_as_invalid(self):
        res, agents, _, notes, _ = self.run_with(["{not json", json.dumps(PLAN)])
        self.assertIsInstance(res, TestPlan)
        self.assertEqual(agents, ["JSON-AGENT", "JSON-AGENT"])
        self.assertEqual([n["kind"] for n in notes], ["invalid", "draft"])

    def test_an_empty_then_an_invalid_reply_may_still_use_the_third_try(self):
        res, agents, _, notes, _ = self.run_with(["{}", "nope", json.dumps(PLAN)])
        self.assertIsInstance(res, TestPlan)
        self.assertEqual([n["kind"] for n in notes], ["empty", "invalid", "draft"])
        self.assertEqual(agents, ["JSON-AGENT", "PLAIN-AGENT", "PLAIN-AGENT"])

    def test_only_the_planner_leaves_kind_notes(self):
        _, _, _, notes, _ = self.run_with(['{"ok": true}'], plain=False, validate=None, label="reviewer")
        self.assertEqual(notes, [])
        _, _, _, notes, _ = self.run_with([json.dumps(PLAN)], plain=False, label="judge")
        self.assertEqual(notes, [])

    def test_a_note_never_holds_a_secret(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "t.jsonl"
            llm.trace_note(p, "planner", "draft", attempt=1)
            self.assertEqual(set(json.loads(p.read_text())), {"at", "author", "kind", "attempt"})
            llm.trace_note(Path(d) / "no" / "such" / "dir" / "t.jsonl", "planner", "draft")     # never raises
            llm.trace_note(None, "planner", "draft")


class Settings(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {"QA_AGENT_SETTINGS": str(Path(self.tmp.name) / "s.json")})
        env.start()
        self.addCleanup(env.stop)

    def test_defaults_and_validation(self):
        self.assertEqual(U.BY_KEY["llm.planner_timeout_s"].default, 90)
        self.assertEqual(U.BY_KEY["llm.timeout_s"].default, 0)
        self.assertEqual(llm.timeout_s("planner"), 90)
        self.assertEqual(llm.timeout_s("tester"), 0)
        for bad in (5, 9, -1, "abc"):
            with self.assertRaises(U.SettingsError, msg=bad):
                U.save({"llm.planner_timeout_s": bad})
        U.save({"llm.planner_timeout_s": 45, "llm.timeout_s": 600})
        self.assertEqual(llm.timeout_s("planner"), 45)
        self.assertEqual(llm.timeout_s("judge"), 600)
        U.save({"llm.planner_timeout_s": 0})
        self.assertEqual(llm.timeout_s("planner"), 0)              # 0 means no limit

    def test_the_settings_page_lists_both_fields_under_the_model_sections(self):
        keys = {f["key"] for g in U.public_view()["groups"] for f in g["fields"]}
        self.assertTrue({"llm.timeout_s", "llm.planner_timeout_s"} <= keys)
        page = (Path(W.__file__).parent / "index.html").read_text()
        self.assertIn("/^llm\\.(planner|tester|judge|vision)_/", page)   # planner_timeout_s lands in Per-job models


class PlainErrors(unittest.TestCase):
    def litellm_timeout(self, text="Timeout Error: OpenAIException - Error code: 504"):
        import litellm
        return litellm.Timeout(message=text, model="m", llm_provider="openai")

    def test_a_504_reads_as_one_plain_sentence(self):
        msg = M.friendly_error(self.litellm_timeout(), 90)
        self.assertEqual(msg, "The model server did not answer (504 from the gateway).")
        for raw in ("litellm", "OpenAIException", "Retried", "Traceback"):
            self.assertNotIn(raw, msg)

    def test_a_client_side_timeout_has_no_gateway_code(self):
        self.assertEqual(M.friendly_error(self.litellm_timeout("Request timed out. timeout value=90"), 90),
                         "The model server did not answer within 90s.")
        self.assertEqual(M.friendly_error(self.litellm_timeout("Request timed out.")),
                         "The model server did not answer in time.")

    def test_other_model_errors_and_wrapped_errors(self):
        import litellm
        e = litellm.AuthenticationError(message="401 bad key", llm_provider="openai", model="m")
        self.assertIn("refused the request (401)", M.friendly_error(e))
        e = litellm.ServiceUnavailableError(message="503 overloaded", llm_provider="openai", model="m")
        self.assertEqual(M.friendly_error(e), "The model server is not available right now (503 from the gateway).")
        group = RuntimeError("wrapper")
        group.__cause__ = self.litellm_timeout()
        self.assertIn("did not answer", M.friendly_error(group, 30))      # found through the cause chain
        self.assertTrue(M.friendly_error(ValueError("x")).startswith("Something went wrong"))
        bad = litellm.BadRequestError(message="maximum context length is 500 tokens; you asked for 5040",
                                      model="m", llm_provider="openai")
        self.assertEqual(reliability.model_server_problem(bad), {
            "kind": "error", "code": "", "detail": "maximum context length is 500 tokens; you asked for 5040"})
        self.assertEqual(M.friendly_error(bad), "The model server returned an error: maximum context length is "
                                               "500 tokens; you asked for 5040")
        self.assertIsNone(reliability.model_server_problem(KeyError("503")))   # only LiteLLM/OpenAI errors count

    def test_planning_stops_cleanly_on_a_model_server_failure(self):
        class T(JE.JiraEndToEnd):
            def runTest(self):
                pass
        t = T()
        t.setUp()
        try:
            async def down(*a, **k):
                raise self.litellm_timeout()
            with mock.patch("agent_tester.agents.planner.plan_task", down), \
                    mock.patch("agent_tester.gate.plan_gate", lambda *a, **k: (True, [])), \
                    mock.patch("agent_tester.main.model_fingerprint", lambda s: {}), \
                    mock.patch.dict(os.environ, {"QA_AGENT_SETTINGS": "off"}), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                rc = M.cmd_test(t.settings, JE.KEY, None, "staging", False)
            text = out.getvalue()
            self.assertEqual(rc, 4)
            self.assertIn("Planning stopped: The model server did not answer (504 from the gateway).", text)
            self.assertIn("Start the test again when the model server is back.", text)
            self.assertNotIn("litellm", text.lower())
            run = next(t.settings.runs_dir.glob(f"{JE.KEY}-*"))
            st = RunState(run)
            self.assertEqual(st.data["status"], "blocked")
            self.assertEqual(st.data["env"], "staging")                  # known from the start of the run
            self.assertIn("did not answer", st.data["checkpoints"][-1]["label"])
            self.assertFalse(any(c["label"].startswith("plan drafted") for c in st.data["checkpoints"]))
            s = W.run_summary(run)
            self.assertEqual(s["env"], "staging")
            self.assertIsNone(s["phase"])                                # no plan, not running
        finally:
            t.tearDown() if hasattr(t, "tearDown") else None


class RunSummary(unittest.TestCase):
    def summary(self, st, live=False):
        with tempfile.TemporaryDirectory() as d:
            run = Path(d) / "186160-20261209-100000"
            run.mkdir()
            (run / "state.json").write_text(json.dumps(st))
            with mock.patch.object(W, "_live", lambda _d: live), mock.patch.object(W, "_job_on", lambda _n: live):
                return W.run_summary(run)

    PLAN = {"task_id": 186160, "env": "staging", "cases": [{"id": "TC1", "title": "t", "steps": []}]}

    def test_env_comes_from_the_state_until_a_plan_exists(self):
        self.assertEqual(self.summary({"status": "new", "env": "staging", "checkpoints": []}, live=True)["env"], "staging")
        self.assertEqual(self.summary({"status": "new", "env": "pre-prod", "plan": self.PLAN})["env"], "staging")
        self.assertIsNone(self.summary({"status": "new"})["env"])

    def test_phase_follows_the_run(self):
        ph = lambda st, live=False: self.summary(st, live)["phase"]             # noqa: E731
        self.assertEqual(ph({"status": "new", "env": "staging"}, True), "planning")
        self.assertEqual(ph({"status": "new", "plan": self.PLAN}, True), "plan_gate")
        self.assertEqual(ph({"status": "running", "plan": self.PLAN, "approved": True}, True), "testing")
        self.assertEqual(ph({"status": "stopped", "plan": self.PLAN}), "stopped_at_gate")
        self.assertEqual(ph({"status": "new", "plan": self.PLAN}), "stopped_at_gate")
        self.assertEqual(ph({"status": "blocked", "plan": self.PLAN}), "stopped_at_gate")
        self.assertIsNone(ph({"status": "dry_run", "plan": self.PLAN}))         # a plan-only run is not "stopped"
        self.assertIsNone(ph({"status": "blocked", "env": "staging"}))          # planning failed: no plan to stop at
        self.assertIsNone(ph({"status": "finished", "plan": self.PLAN, "approved": True}))
        self.assertEqual(W.run_phase({}, True), "fetching")

    def test_the_gate_checkpoint_marks_the_gate_before_the_plan_is_saved(self):
        mark = [{"at": "x", "label": "plan drafted: waiting at the plan gate"}]
        ph = lambda st, live=False: self.summary(st, live)["phase"]             # noqa: E731
        self.assertEqual(ph({"status": "new", "checkpoints": mark}, True), "plan_gate")
        self.assertEqual(ph({"status": "new", "checkpoints": mark}), "stopped_at_gate")   # stopped while answering questions
        self.assertEqual(ph({"status": "new", "checkpoints": [{"at": "x", "label": "something else"}]}, True), "planning")
        self.assertIsNone(ph({"status": "new", "checkpoints": [{"at": "x", "label": "something else"}]}))


class Page(unittest.TestCase):
    page = (Path(W.__file__).parent / "index.html").read_text()

    def test_an_empty_reply_is_never_labelled_as_a_drafted_plan(self):
        i = self.page.index("if(a=='planner'||a=='reviewer')")
        block = self.page[i:self.page.index("if(a=='judge')", i)]
        self.assertIn("e.kind=='empty'", block)
        self.assertIn("Empty reply", block)
        # "Drafted the plan" only for kind=draft, or for a raw reply that parsed as a non-empty object
        for line in block.split("Drafted the plan")[:-1]:
            self.assertRegex(line[-80:], r"(e\.kind=='draft'\?'|j\?')$")

    def test_the_pill_and_title_use_the_phase_and_the_env_when_known(self):
        self.assertIn("stLabel(s.status,s.phase)", self.page)
        self.assertIn("stLabel(r.status,r.phase)", self.page)
        self.assertIn("stopped at the plan gate", self.page)
        self.assertIn("if(!e.kind&&!e.text)return", self.page)               # a model error event is not a reply
        self.assertIn("${s.env?' on '+esc(s.env):''}", self.page)
        self.assertNotIn("on ${esc(s.env||'')}", self.page)

    def test_the_planning_line_gets_a_status_strip_with_stop(self):
        self.assertIn('id="planStrip"', self.page)
        self.assertIn("(Planning|Reviewing the plan) #", self.page)
        self.assertIn("onclick=\"stopJob()\">Stop</button></div><div class=\"mute\">Agent console", self.page)


if __name__ == "__main__":
    unittest.main()
