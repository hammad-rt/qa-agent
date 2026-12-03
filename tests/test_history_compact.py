"""History compaction: older long turns are shortened only above a token threshold, nothing recorded is lost,
and recall_history returns every original."""
import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as N
from unittest import mock

from google.genai import types

from agent_tester.agents import history_compact as HC
from agent_tester.agents import tester as T
from agent_tester.agents.tester import TesterSession
from agent_tester.config import ROOT
from agent_tester.models import StepResult
from agent_tester.preflight.pack_loader import load_pack
from agent_tester.run_state import RunState
from agent_tester.tools import values as V
from agent_tester.tools.policy import from_pack
from agent_tester.tools.screenshots import Evidence

PACK = ROOT / "packs" / "savostore"
LONG = lambda tag, n=900: (tag + " ") * (n // (len(tag) + 1))      # noqa: E731


def fr(name, text):
    return types.Content(role="user", parts=[types.Part(function_response=types.FunctionResponse(
        name=name, response={"result": text}))])


def call(name, **args):
    return types.Content(role="model", parts=[types.Part(function_call=types.FunctionCall(name=name, args=args))])


def note(text):
    return types.Content(role="model", parts=[types.Part(text=text)])


def history():
    """A brief, then 30 messages: long notes, long tool results, browser pages, short results."""
    h = [types.Content(role="user", parts=[types.Part(text="Your steps: TC1")])]
    for i in range(6):
        h += [note(LONG(f"thought{i}")), call("lookup_docs", question=f"q{i}"), fr("lookup_docs", LONG(f"docs{i}")),
              call("browser_snapshot"), fr("browser_snapshot", LONG(f"page{i}", 2000)),
              call("mark_step", n=i), fr("mark_step", "ok")]
    return h


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = RunState(Path(self.tmp.name) / "run")
        pack = load_pack(PACK)
        self.policy = from_pack(pack, "staging", approver=lambda a, r, d: False)
        self.brief = {"case_id": "TC1", "requirements": {}, "steps": [{"n": i} for i in range(8)]}
        self.s = TesterSession("portal", self.brief, self.state, self.policy, Evidence(self.state.dir),
                               max_calls=50, max_minutes=5)
        for i in range(6):
            self.state.log_action(case_id="TC1", app="portal", tool="mark_step", args={"n": i}, plan_step=i,
                                  deviation="renamed button" if i == 2 else None)
        self.state.log_action(case_id="TC1", app="portal", tool="note_behaviour",
                              args={"text": "Save shows no message (bug-like)"})
        V.record(self.state.values, "balance_after", 60.0, source="TC1/portal: read")
        self.s.result.screenshots.append("TC1-01-proof.png")
        self.s.page_url = "https://shop.example/orders"
        self.env = mock.patch.dict(os.environ, {"TESTER_COMPACT_THRESHOLD_TOKENS": "2000",
                                                "TESTER_KEEP_RECENT_EVENTS": "6"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def run_model(self, contents=None):
        req = N(contents=contents if contents is not None else history(), config=None)
        TesterSession.before_model(self.s, None, req)
        return req

    def texts(self, req):
        out = []
        for c in req.contents:
            for p in c.parts or []:
                if p.text:
                    out.append(p.text)
                if p.function_response:
                    out.append(HC.response_text(p.function_response.response))
        return out


class Threshold(Case):
    def test_estimate_is_chars_over_3_5(self):
        req = N(contents=[types.Content(role="user", parts=[types.Part(text="x" * 3500)])], config=None)
        self.assertEqual(HC.estimate_tokens(req), 1000)

    def test_below_the_threshold_nothing_is_shortened(self):
        with mock.patch.dict(os.environ, {"TESTER_COMPACT_THRESHOLD_TOKENS": "40000"}):
            req = self.run_model([note(LONG("thought0")), fr("lookup_docs", LONG("docs0")), fr("mark_step", "ok")])
        t = self.texts(req)
        self.assertTrue(any(x.startswith("thought0") for x in t))
        self.assertTrue(any(x.startswith("docs0") for x in t))
        self.assertFalse(any("shortened to save space" in x for x in t))
        self.assertFalse(self.state.data.get("compactions"))

    def test_default_threshold_is_40000(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TESTER_COMPACT_THRESHOLD_TOKENS", None)
            self.assertEqual(HC.threshold_tokens(), 40000)

    def test_above_it_older_long_turns_are_shortened_but_brief_and_recent_tail_stay(self):
        orig = history()
        req = self.run_model(orig)
        t = self.texts(req)
        self.assertEqual(req.contents[0].parts[0].text, "Your steps: TC1")
        self.assertTrue(any("shortened to save space" in x and "recall_history" in x for x in t))
        tail = req.contents[-7:-1]                    # the last 6 real messages are untouched (ledger is the last)
        self.assertFalse(any("shortened to save space" in x for c in tail for p in c.parts
                             for x in [p.text or (p.function_response and HC.response_text(p.function_response.response)) or ""]))
        self.assertEqual(len(self.state.data["compactions"]), 1)
        ev = self.state.data["compactions"][0]
        self.assertGreater(ev["tokens_before"], ev["tokens_after"])
        self.assertIn("CASE LEDGER", ev["prompt"])


class Nothing_is_lost(Case):
    def test_protected_behaviour_state_ledger_and_every_original(self):
        before = copy.deepcopy(self.state.data)
        orig = history()
        orig_texts = [x for x in self.texts(N(contents=copy.deepcopy(orig)))]
        req = self.run_model(orig)
        after = copy.deepcopy(self.state.data)
        for k in ("compactions", "case_ledgers", "checkpoints"):
            after.pop(k, None), before.pop(k, None)
        self.assertEqual(before, after)                                    # action log, values, notes, results intact
        led = self.texts(req)[-1]
        for want in ("step 0", "step 5", "renamed button", "balance_after = 60.0", "Save shows no message (bug-like)",
                     "TC1-01-proof.png", "https://shop.example/orders", "steps still to do: 6, 7"):
            self.assertIn(want, led)
        arch = HC.Archive(self.state.dir, "TC1")
        saved = {r["text"] for r in arch.rows()}
        shortened = [x for x in orig_texts if x not in self.texts(req)]
        self.assertTrue(shortened)
        for x in shortened:                                                # every changed message is recoverable
            self.assertIn(x, saved)
        for r in arch.rows():                                              # and recall returns it exactly
            self.assertEqual(HC.recall(arch, id=r["id"])["text"], r["text"][:HC.RECALL_CHARS])

    def test_dropped_page_reads_are_recallable(self):
        req = self.run_model()
        pages = [x for x in self.texts(req) if x.startswith("[older page read removed") and "recall_history" in x]
        self.assertTrue(pages)
        rid = pages[0].split('recall_history("')[1].split('"')[0]
        got = HC.recall(HC.Archive(self.state.dir, "TC1"), id=rid)
        self.assertTrue(got["text"].startswith("page0 "))

    def test_recall_tool_search_and_paging(self):
        self.run_model()
        arch = HC.Archive(self.state.dir, "TC1")
        hit = HC.recall(arch, query="docs3 documentation")
        self.assertTrue(any("docs3" in m["preview"] for m in hit["matches"]))
        big = arch.put("page", "browser_snapshot", "z" * 30000)
        first = HC.recall(arch, id=big)
        self.assertEqual(len(first["text"]), HC.RECALL_CHARS)
        self.assertIn("offset=", first["more"])
        rest = HC.recall(arch, id=big, offset=HC.RECALL_CHARS)
        self.assertEqual(len(first["text"]) + len(rest["text"]) + len(HC.recall(arch, id=big, offset=2 * HC.RECALL_CHARS)["text"]), 30000)
        self.assertIn("error", HC.recall(arch, id="pdeadbeef"))

    def test_secrets_are_masked_in_the_archive(self):
        with mock.patch.dict(os.environ, {"TESTER_COMPACT_THRESHOLD_TOKENS": "100"}):
            h = history()
            h[2] = fr("lookup_docs", "password: hunter2xyz " + LONG("docs"))
            self.run_model(h)
        self.assertNotIn("hunter2xyz", (self.state.dir / "history_archive" / "TC1.jsonl").read_text())

    def test_the_ledger_lists_what_was_shortened_so_a_later_turn_can_recall_it(self):
        req = self.run_model()
        led = self.texts(req)[-1]
        self.assertIn("shortened earlier in this case", led)
        rid = HC.Archive(self.state.dir, "TC1").rows()[0]["id"]
        rid_result = next(r["id"] for r in HC.Archive(self.state.dir, "TC1").rows() if r["kind"] != "page")
        self.assertIn(rid_result, led)


class Stability(Case):
    def test_once_engaged_older_stay_shortened_and_one_event_only(self):
        req1 = self.run_model()
        t1 = self.texts(req1)
        with mock.patch.dict(os.environ, {"TESTER_COMPACT_THRESHOLD_TOKENS": "999999"}):    # now far under the threshold
            req2 = self.run_model(history())                    # ADK rebuilds the request from the session each call
        t2 = self.texts(req2)
        self.assertEqual(t1[:-1], t2[:-1])                      # same stubs, same text: the prefix does not change
        self.assertEqual(len(self.state.data["compactions"]), 1)

    def test_a_fresh_copy_each_call_gives_identical_output(self):
        a = self.texts(self.run_model(history()))
        b = self.texts(self.run_model(history()))
        self.assertEqual(a, b)

    def test_trace_line_for_the_live_view(self):
        self.run_model()
        rows = [json.loads(l) for l in (self.state.dir / "trace.jsonl").read_text().splitlines()]
        ev = [r for r in rows if r.get("author") == "compaction"]
        self.assertEqual(len(ev), 1)
        c = ev[0]["compaction"]
        self.assertEqual(c["case_id"], "TC1")
        self.assertIn("CASE LEDGER", c["prompt"])
        self.assertIn("recall_history", c["stub_example"])
        self.assertTrue(c["items"])


class Switches(Case):
    def test_off_behaves_like_before(self):
        with mock.patch.dict(os.environ, {"TESTER_COMPACT": "0"}):
            req = self.run_model()
            t = self.texts(req)
            names = [f.__name__ for f in TesterSession.tools(self.s)]
        self.assertFalse(any("shortened to save space" in x for x in t))
        self.assertIn(T.DROPPED, t)                                        # the plain one-liner, as before
        self.assertFalse((self.state.dir / "history_archive").exists())
        self.assertNotIn("recall_history", names)
        self.assertFalse(self.state.data.get("compactions"))
        self.assertIn("CASE LEDGER", t[-1])                                # the ledger flag is separate

    def test_ledger_off_turns_everything_off(self):
        with mock.patch.dict(os.environ, {"TESTER_CASE_LEDGER": "0"}):
            req = self.run_model()
            names = [f.__name__ for f in TesterSession.tools(self.s)]
        self.assertFalse(any("CASE LEDGER" in x for x in self.texts(req)))
        self.assertNotIn("recall_history", names)

    def test_tool_is_there_by_default_and_free(self):
        names = [f.__name__ for f in TesterSession.tools(self.s)]
        self.assertIn("recall_history", names)
        self.assertIn("recall_history", T.FREE_TOOLS)

    def test_a_failure_while_saving_never_breaks_the_call(self):
        with mock.patch.object(HC.Archive, "put", side_effect=OSError("disk full")), self.assertLogs(T.log, "WARNING"):
            self.run_model()


if __name__ == "__main__":
    unittest.main()
