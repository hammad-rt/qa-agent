"""Case ledger: built by code from real records, appended as the last model message, never edits state."""
import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as N
from unittest import mock

from google.genai import types

from agent_tester.agents import case_ledger as CL
from agent_tester.agents import tester as T
from agent_tester.models import StepResult
from agent_tester.run_state import RunState
from agent_tester.tools import values as V


def make_state():
    st = RunState(Path(tempfile.mkdtemp()))
    st.log_action(case_id="TC1", app="portal", tool="mark_step", args={"n": 1, "reason": ""}, plan_step=1)
    st.log_action(case_id="TC1", app="portal", tool="mark_step", args={"n": 2, "reason": "needed login first"},
                  plan_step=2, inferred=True, deviation="button was named Save order")
    st.log_action(case_id="TC1", app="portal", tool="note_behaviour", args={"text": "Save shows no message"})
    st.log_action(case_id="TC1", app="portal", tool="ask_user", args={"question": "Which menu?", "answer": "Orders"})
    st.log_action(case_id="TC1", app="portal", tool="request_approval",
                  args={"action_type": "change_settings", "description": "set threshold"}, approval="approved")
    e = st.log_action(case_id="TC1", app="portal", tool="browser_click", args={"element": "Save"}, plan_step=2)
    st.set_outcome(e.seq, "error: timed out on a read-only field")
    st.log_action(case_id="TC2", app="portal", tool="mark_step", args={"n": 1}, plan_step=1)
    V.record(st.values, "balance", 60.0, source="TC1/portal: read")
    V.record(st.values, "other_case_value", 5, source="TC2/portal: read")
    return st


def session(st, **kw):
    brief = {"case_id": "TC1", "steps": [{"n": 1}, {"n": 2}, {"n": 3}]}
    d = dict(state=st, case_id="TC1", app="portal", current_step=2, brief=brief,
             result=StepResult(case_id="TC1", app="portal", screenshots=["TC1-01-shot.png"]),
             page_url="https://shop.example/orders", keep_emails=())
    d.update(kw)
    return N(**d)


def fr(name, text):
    return types.Content(role="user", parts=[types.Part(function_response=types.FunctionResponse(
        name=name, response={"result": text}))])


class Build(unittest.TestCase):
    def test_ledger_holds_everything_recorded_for_this_case(self):
        st = make_state()
        led = CL.build(st, "TC1", {"steps": [{"n": 1}, {"n": 2}, {"n": 3}]},
                       StepResult(case_id="TC1", app="portal", screenshots=["a.png"], snapshots=["a.txt"]),
                       "https://shop.example/orders")
        text = CL.render(led)
        for want in ("step 1", "step 2", "INFERRED: needed login first", "button was named Save order",
                     "steps still to do: 3", "balance = 60.0", "Save shows no message", "Which menu? -> Orders",
                     "set threshold: approved", "timed out on a read-only field", "a.png", "a.txt",
                     "https://shop.example/orders"):
            self.assertIn(want, text)
        self.assertNotIn("other_case_value", text)        # another case's values stay out
        self.assertEqual(text, CL.render(CL.build(st, "TC1", {"steps": [{"n": 1}, {"n": 2}, {"n": 3}]},
                                                  StepResult(case_id="TC1", app="portal", screenshots=["a.png"],
                                                             snapshots=["a.txt"]), "https://shop.example/orders")))

    def test_continuation_turn_sees_the_earlier_turn(self):
        st = make_state()                                  # actions of an earlier turn are in the action log
        led = CL.build(st, "TC1", {"steps": [{"n": 1}, {"n": 2}, {"n": 3}]}, None, "")
        self.assertEqual([s["n"] for s in led["steps_done"]], [1, 2])

    def test_secrets_are_masked(self):
        st = RunState(Path(tempfile.mkdtemp()))
        st.log_action(case_id="TC1", app="portal", tool="note_behaviour", args={"text": "password: hunter2xyz"})
        text = CL.render(CL.build(st, "TC1", None, None, ""))
        self.assertNotIn("hunter2xyz", text)

    def test_empty_ledger_has_no_content(self):
        st = RunState(Path(tempfile.mkdtemp()))
        self.assertFalse(CL.has_content(CL.build(st, "TC1", None, None, "")))


class InTheRequest(unittest.TestCase):
    def test_ledger_is_the_last_message_before_guidance_and_state_is_untouched(self):
        st = make_state()
        before = copy.deepcopy(st.data)
        req = N(contents=[types.Content(role="user", parts=[types.Part(text="Your steps")]), fr("mark_step", "ok")])
        sess = session(st)
        T.TesterSession.before_model(sess, None, req)
        self.assertEqual(len(req.contents), 3)
        self.assertIn("CASE LEDGER", req.contents[-1].parts[0].text)
        self.assertEqual(req.contents[0].parts[0].text, "Your steps")      # static prefix untouched
        after = copy.deepcopy(st.data)
        after.pop("case_ledgers", None)
        self.assertEqual(before, after)                    # nothing recorded was changed or lost

    def test_first_message_of_a_turn_is_not_followed_by_a_second_user_turn(self):
        st = make_state()
        first = types.Content(role="user", parts=[types.Part(text="Your steps")])
        req = N(contents=[first])
        T.TesterSession.before_model(session(st), None, req)
        self.assertEqual(len(req.contents), 1)                       # joined, not a second user message
        self.assertEqual(len(first.parts), 1)                        # the original object is not edited
        self.assertEqual(req.contents[0].parts[0].text, "Your steps")
        self.assertIn("CASE LEDGER", req.contents[0].parts[1].text)

    def test_ledger_and_guidance_share_one_last_message(self):
        st = make_state()
        (st.dir / "guidance.jsonl").write_text(json.dumps({"text": "use the X button"}) + "\n")
        req = N(contents=[types.Content(role="user", parts=[types.Part(text="Your steps")]), fr("mark_step", "ok")])
        T.TesterSession.before_model(session(st), None, req)
        self.assertEqual(len(req.contents), 3)
        txt = req.contents[-1].parts[0].text
        self.assertTrue(txt.index("CASE LEDGER") < txt.index("use the X button"))
        self.assertTrue(txt.rstrip().endswith("keep following it."))   # guidance stays the last thing said

    def test_off_means_identical_to_before(self):
        st = make_state()
        req = N(contents=[types.Content(role="user", parts=[types.Part(text="Your steps")]), fr("mark_step", "ok")])
        with mock.patch.dict(os.environ, {"TESTER_CASE_LEDGER": "0"}):
            T.TesterSession.before_model(session(st), None, req)
        self.assertEqual(len(req.contents), 2)
        self.assertNotIn("case_ledgers", st.data)

    def test_live_view_line_written_only_when_ledger_changes(self):
        st = make_state()
        sess = session(st)
        for _ in range(3):
            T.TesterSession.before_model(sess, None, N(contents=[]))
        rows = [json.loads(l) for l in (st.dir / "trace.jsonl").read_text().splitlines()]
        self.assertEqual(len([r for r in rows if r.get("author") == "ledger"]), 1)
        st.log_action(case_id="TC1", app="portal", tool="mark_step", args={"n": 3}, plan_step=3)
        T.TesterSession.before_model(sess, None, N(contents=[]))
        rows = [json.loads(l) for l in (st.dir / "trace.jsonl").read_text().splitlines()]
        self.assertEqual(len([r for r in rows if r.get("author") == "ledger"]), 2)

    def test_a_ledger_problem_never_breaks_the_model_call(self):
        st = make_state()
        with mock.patch.object(CL, "build", side_effect=RuntimeError("boom")), self.assertLogs(T.log, "WARNING"):
            T.TesterSession.before_model(session(st), None, N(contents=[]))      # must not raise

    def test_minimal_session_object_still_works(self):
        d = Path(tempfile.mkdtemp())
        st = N(dir=d, log_action=lambda **k: None, checkpoint=lambda *a, **k: None)
        T.TesterSession.before_model(N(state=st, case_id="B1", app="portal", current_step=2), None, N(contents=[]))


if __name__ == "__main__":
    unittest.main()
