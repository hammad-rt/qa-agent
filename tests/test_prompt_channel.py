"""PR 1: prompts reach the web UI from terminal runs, never block the event loop, pause the case clock,
wake on guidance, and evidence names are attempt-aware and never overwritten."""
from __future__ import annotations

import asyncio
import io
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agent_tester import auto, prompt_channel as pc
from agent_tester.agents.tester import TesterSession
from agent_tester.config import ROOT
from agent_tester.preflight.pack_loader import load_pack
from agent_tester.run_state import RunState
from agent_tester.tools.policy import from_pack
from agent_tester.tools.screenshots import Evidence, free_name

PACK = ROOT / "packs" / "savostore"


class Base(unittest.TestCase):
    """A run folder, a quiet console (a pipe nobody writes to) and a fast poll."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "run"
        self.dir.mkdir()
        r, self.w = os.pipe()
        self.stdin = os.fdopen(r)
        self.patches = [mock.patch("sys.stdin", self.stdin), mock.patch.object(pc, "POLL", 0.02),
                        mock.patch.dict(os.environ, {"QA_WEB": "0"})]
        for p in self.patches:
            p.start()
        pc._stdin_buf = b""
        pc.set_run_dir(self.dir)

    def tearDown(self):
        pc.set_run_dir(None)
        for p in self.patches:
            p.stop()
        for f in (self.w,):
            try:
                os.close(f)
            except OSError:
                pass
        self.stdin.close()
        self.tmp.cleanup()

    def web_answers(self, text, delay=0.0):
        """What the web server does: wait for the card, then answer it through the file."""
        def go():
            for _ in range(500):
                q = pc.pending(self.dir)
                if q:
                    time.sleep(delay)
                    return pc.submit_answer(self.dir, q["id"], text)
                time.sleep(0.01)
        t = threading.Thread(target=go)
        t.start()
        return t


class ChannelFiles(Base):
    def test_terminal_prompt_is_announced_and_answered_through_the_web_file(self):
        t = self.web_answers("s3cret-pw")
        out = auto.ask_line("Password? ", secret=True)
        t.join()
        self.assertEqual(out, "s3cret-pw")
        self.assertIsNone(pc.pending(self.dir), "card must disappear once answered")
        self.assertFalse((self.dir / pc.ANSWER_FILE).exists(), "answer file is deleted after it is read")

    def test_announced_card_has_prompt_and_secret_flag_but_no_answer(self):
        seen = {}

        def look():
            for _ in range(500):
                q = pc.pending(self.dir)
                if q:
                    seen.update(q)
                    pc.submit_answer(self.dir, q["id"], "x")
                    return
                time.sleep(0.01)
        t = threading.Thread(target=look)
        t.start()
        auto.ask_line("Re-enter the password: ", secret=True)
        t.join()
        self.assertEqual((seen["prompt"], seen["secret"]), ("Re-enter the password:", True))
        self.assertNotIn("text", seen)

    def test_answer_file_is_private_and_matched_by_id(self):
        pid = pc.announce(self.dir, "q", True)
        self.assertFalse(pc.submit_answer(self.dir, "wrong-id", "nope"))
        self.assertTrue(pc.submit_answer(self.dir, pid, "pw"))
        self.assertEqual((self.dir / pc.ANSWER_FILE).stat().st_mode & 0o777, 0o600)
        self.assertIsNone(pc._take_answer(self.dir, "other"))
        self.assertEqual(pc._take_answer(self.dir, pid), "pw")

    def test_console_answer_wins_and_withdraws_the_card(self):
        os.write(self.w, b"from console\n")
        self.assertEqual(auto.ask_line("Name? "), "from console")
        self.assertIsNone(pc.pending(self.dir))

    def test_first_answer_wins_when_both_arrive(self):
        os.write(self.w, b"console\n")
        # the web answer for a *later* prompt must not leak into this one or the next
        out = auto.ask_line("a? ")
        self.assertEqual(out, "console")
        self.assertFalse((self.dir / pc.ANSWER_FILE).exists())

    def test_several_piped_lines_are_not_lost_between_prompts(self):
        os.write(self.w, b"one\ntwo\n")
        self.assertEqual(auto.ask_line("a? "), "one")
        self.assertEqual(auto.ask_line("b? "), "two")

    def test_closed_console_does_not_stop_a_web_answer(self):
        os.close(self.w)                       # EOF on stdin, like a detached terminal
        self.w = os.open(os.devnull, os.O_RDONLY)
        t = self.web_answers("web")
        self.assertEqual(auto.ask_line("q? "), "web")
        t.join()

    def test_cancel_ends_the_wait(self):
        ev = threading.Event()
        threading.Timer(0.1, ev.set).start()
        with self.assertRaises(InterruptedError):
            auto.ask_line("q? ", cancel=ev)
        self.assertIsNone(pc.pending(self.dir))

    def test_without_a_run_folder_nothing_is_written(self):
        pc.set_run_dir(None)
        os.write(self.w, b"x\n")
        with mock.patch("builtins.input", return_value="plain") as m:
            self.assertEqual(auto.ask_line("q? "), "plain")     # unchanged console-only path
        m.assert_called_once()
        self.assertEqual(list(self.dir.iterdir()), [])


class AuditFixes(Base):
    def test_unanswered_question_times_out_like_enter(self):
        t0 = time.time()
        got = asyncio.run(
            pc.ask_async("q? ", ask_fn=lambda p, s, c: auto.ask_line(p, s, cancel=c), timeout=0.3))
        self.assertEqual(got, "")
        self.assertLess(time.time() - t0, 3)
        self.assertIsNone(pc.pending(self.dir))                  # the card is withdrawn

    def test_clear_files_removes_question_and_unread_answer(self):
        pid = pc.announce(self.dir, "pw?", True)
        self.assertTrue(pc.submit_answer(self.dir, pid, "s3cret"))
        pc.clear_files(self.dir)
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_answer_file_is_private(self):
        pid = pc.announce(self.dir, "pw?", True)
        pc.submit_answer(self.dir, pid, "s3cret")
        self.assertEqual((self.dir / pc.ANSWER_FILE).stat().st_mode & 0o777, 0o600)


class OffTheEventLoop(Base):
    def test_waiting_for_an_answer_does_not_block_the_loop(self):
        ticks = []

        async def heartbeat():
            while True:
                ticks.append(time.monotonic())
                await asyncio.sleep(0.01)

        async def go():
            hb = asyncio.ensure_future(heartbeat())
            t = self.web_answers("late", delay=0.5)
            out = await auto.ask_line_async("q? ", True)
            hb.cancel()
            t.join()
            return out
        self.assertEqual(asyncio.run(go()), "late")
        gaps = [b - a for a, b in zip(ticks, ticks[1:])]
        self.assertGreater(len(ticks), 20, "heartbeat must keep running during the wait")
        self.assertLess(max(gaps), 0.2, f"event loop stalled for {max(gaps):.2f}s")

    def test_guidance_wakes_the_wait_and_withdraws_the_prompt(self):
        notes = iter([None, None, "use the admin account"])

        async def go():
            return await auto.ask_line_async("q? ", True, guidance=lambda: next(notes, None))
        out = asyncio.run(self._run_with_fast_poll(go))
        self.assertEqual(out, {"status": "interrupted_by_guidance", "guidance": "use the admin account"})
        self.assertIsNone(pc.pending(self.dir), "the withdrawn question must not stay on the page")

    async def _run_with_fast_poll(self, go):
        orig = pc.ask_async

        async def fast(prompt, secret=False, guidance=None, poll=0.5, ask_fn=None):
            return await orig(prompt, secret, guidance, poll=0.02, ask_fn=ask_fn)
        with mock.patch.object(pc, "ask_async", fast):
            return await go()

    def test_stop_cancels_the_wait_without_leaving_a_reader(self):
        async def go():
            task = asyncio.ensure_future(auto.ask_line_async("q? "))
            await asyncio.sleep(0.15)
            self.assertIsNotNone(pc.pending(self.dir))
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await asyncio.sleep(0.15)
        asyncio.run(go())
        self.assertIsNone(pc.pending(self.dir))

    def test_sliced_wait_returns_when_guidance_arrives(self):
        calls, notes = [], iter([None, "note"])

        async def call(step):
            calls.append(step)

        out = asyncio.run(pc.sliced_wait(9, call, guidance=lambda: next(notes, None), slice_s=2.0))
        self.assertEqual(out["status"], "interrupted_by_guidance")
        self.assertEqual(out["guidance"], "note")
        self.assertEqual(calls, [2.0, 2.0])             # stopped after 2 slices, not the full 9 s

    def test_sliced_wait_runs_the_full_time_without_guidance(self):
        calls = []

        async def call(step):
            calls.append(step)
        out = asyncio.run(pc.sliced_wait(5, call, guidance=lambda: None, slice_s=2.0))
        self.assertEqual(out, {"status": "ok", "waited": 5.0})
        self.assertEqual(calls, [2.0, 2.0, 1.0])


def make_session(base: Path, case="TC3") -> TesterSession:
    state = RunState(base / "run")
    pack = load_pack(PACK)
    policy = from_pack(pack, "staging", approver=lambda *a: True)
    brief = {"case_id": case, "area": "x", "steps": [], "requirements": {}}
    return TesterSession("portal", brief, state, policy, Evidence(state.dir), max_calls=30, max_minutes=15)


class SessionWaits(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = make_session(Path(self.tmp.name))
        self.run = self.s.state.dir
        r, self.w = os.pipe()
        self.stdin = os.fdopen(r)
        self.patches = [mock.patch("sys.stdin", self.stdin), mock.patch.object(pc, "POLL", 0.02),
                        mock.patch.dict(os.environ, {"QA_WEB": "0", "QA_INTERACTIVE": "1"})]
        for p in self.patches:
            p.start()
        pc._stdin_buf = b""
        pc.set_run_dir(self.run)

    def tearDown(self):
        pc.set_run_dir(None)
        for p in self.patches:
            p.stop()
        os.close(self.w)
        self.stdin.close()
        self.tmp.cleanup()

    def note(self, text):
        with open(self.run / "guidance.jsonl", "a") as f:
            f.write(json.dumps({"text": text}) + "\n")

    def web_answers(self, text, delay=0.0):
        def go():
            for _ in range(800):
                q = pc.pending(self.run)
                if q:
                    time.sleep(delay)
                    return pc.submit_answer(self.run, q["id"], text)
                time.sleep(0.01)
        t = threading.Thread(target=go)
        t.start()
        return t

    def test_case_deadline_pauses_while_a_prompt_waits(self):
        before = self.s.deadline

        async def go():
            t = self.web_answers("ok", delay=0.4)
            r = await TesterSession.wait_for_user(self.s, "q? ")
            t.join()
            return r
        self.assertEqual(asyncio.run(go()), "ok")
        self.assertGreaterEqual(self.s.deadline - before, 0.35, "deadline must move by the time spent waiting")
        self.assertGreaterEqual(self.s.paused_seconds, 0.35)

    def test_deadline_moves_even_when_the_wait_is_cancelled(self):
        before = self.s.deadline

        async def go():
            task = asyncio.ensure_future(TesterSession.wait_for_user(self.s, "q? "))
            await asyncio.sleep(0.3)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        asyncio.run(go())
        self.assertGreaterEqual(self.s.deadline - before, 0.25)

    def test_ask_user_tool_is_async(self):
        tools = {f.__name__: f for f in self.s.tools()}
        self.assertTrue(asyncio.iscoroutinefunction(tools["ask_user"]),
                        "ADK runs a sync tool on the event loop thread; ask_user must be async")

    def test_before_tool_async_slices_a_long_browser_wait_and_stops_on_guidance(self):
        calls = []

        class Tool:
            name = "browser_wait_for"

            async def run_async(self, args, tool_context):
                calls.append(args["time"])
                if len(calls) == 2:
                    self.outer.note("switch to the CRM")
                return {"content": [{"text": "waited"}]}
        t = Tool()
        t.outer = self
        toolset = mock.Mock()
        toolset.get_tools = mock.AsyncMock(return_value=[t])
        self.s.toolset = toolset
        out = asyncio.run(self.s.before_tool_async(t, {"time": 30}, object()))
        self.assertEqual(out["status"], "interrupted_by_guidance")
        self.assertIn("switch to the CRM", out["guidance"])
        self.assertEqual(calls, [2.0, 2.0], "30 s wait must run in 2 s slices and stop at the note")

    def test_short_or_text_waits_are_left_to_the_browser(self):
        tool = SimpleNamespace(name="browser_wait_for")
        self.assertIsNone(asyncio.run(self.s.before_tool_async(tool, {"time": 1}, None)))
        self.assertIsNone(asyncio.run(self.s.before_tool_async(tool, {"time": 20, "text": "Saved"}, None)))

    # ---- end to end: a fake terminal run -------------------------------------------------------
    def test_e2e_web_answer_unblocks_the_run_and_guidance_is_delivered_during_the_wait(self):
        tools = {f.__name__: f for f in self.s.tools()}
        ticks, log = [], []

        async def heartbeat():
            while True:
                ticks.append(time.monotonic())
                await asyncio.sleep(0.01)

        async def web_ui():
            """The browser: a card shows up, the user types a guidance note, later answers the card."""
            for _ in range(500):
                if pc.pending(self.run):
                    break
                await asyncio.sleep(0.01)
            log.append(("card", pc.pending(self.run)["prompt"]))
            self.note("use the admin account for the CRM")           # POST /api/runs/<run>/guide
            log.append("note typed")

        async def run():
            hb = asyncio.ensure_future(heartbeat())
            ui = asyncio.ensure_future(web_ui())
            orig = pc.ask_async

            async def fast(prompt, secret=False, guidance=None, poll=0.5, ask_fn=None):
                return await orig(prompt, secret, guidance, poll=0.02, ask_fn=ask_fn)
            with mock.patch.object(pc, "ask_async", fast):
                first = await tools["ask_user"]("Which menu is meant?")     # the agent asks
                await ui
                log.append(("first", first))
                t = self.web_answers("Settings menu", delay=0.3)               # now the user answers on the web
                second = await tools["ask_user"]("Which menu is meant?")
                t.join()
            hb.cancel()
            return first, second
        first, second = asyncio.run(run())
        self.assertEqual(first["status"], "interrupted_by_guidance")
        self.assertIn("use the admin account for the CRM", first["guidance"])
        self.assertEqual(second["answer"], "Settings menu", "the web-file answer unblocked the run")
        self.assertIsNone(pc.pending(self.run))
        self.assertIn("use the admin account for the CRM", "\n".join(self.s._guidance_notes))
        gaps = [b - a for a, b in zip(ticks, ticks[1:])]
        self.assertLess(max(gaps), 0.25, "the event loop must keep running during both waits")
        ck = " ".join(c["label"] for c in self.s.state.data.get("checkpoints", []))
        self.assertIn("guidance from the user delivered", ck)

    def test_e2e_login_reprompt_through_the_web_file(self):
        from agent_tester.helpers.core import login_form
        env_name = "QA_TEST_PW_ENV"
        acct = {"password_env": env_name, "username": "editor"}
        ctx = SimpleNamespace(account=lambda a: acct, app="crm",
                              ask=lambda p, s=False: TesterSession.wait_for_user(self.s, p, s))
        attempts = []

        async def fake_attempt(browser, ctx_, account, path):
            attempts.append(os.environ.get(env_name))
            if len(attempts) == 1:
                raise login_form.LoginRejected("login failed; the form just stayed")
            return {"values": {"logged_in": "yes"}}
        with mock.patch.object(login_form, "_attempt", fake_attempt), \
                mock.patch("agent_tester.config.write_env_secret"), \
                mock.patch.dict(os.environ, {env_name: "old"}):
            async def go():
                t = self.web_answers("new-pw", delay=0.2)
                r = await login_form.run(None, ctx, "editor")
                t.join()
                return r
            out = asyncio.run(go())
        self.assertEqual(out["values"]["logged_in"], "yes")
        self.assertEqual(attempts, ["old", "new-pw"])
        self.assertNotIn("new-pw", json.dumps(self.s.state.data, default=str), "the password never reaches run state")

    def test_login_reprompt_returns_interrupted_when_guidance_arrives(self):
        from agent_tester.helpers.core import login_form
        acct = {"password_env": "QA_TEST_PW_ENV", "username": "editor"}
        ctx = SimpleNamespace(account=lambda a: acct, app="crm",
                              ask=lambda p, s=False: TesterSession.wait_for_user(self.s, p, s))

        async def fake_attempt(*a):
            raise login_form.LoginRejected("login failed")
        orig = pc.ask_async

        async def fast(prompt, secret=False, guidance=None, poll=0.5, ask_fn=None):
            return await orig(prompt, secret, guidance, poll=0.02, ask_fn=ask_fn)
        threading.Timer(0.2, self.note, ["captcha is up, use the manual login"]).start()
        with mock.patch.object(login_form, "_attempt", fake_attempt), mock.patch.object(pc, "ask_async", fast):
            out = asyncio.run(login_form.run(None, ctx, "editor"))
        self.assertEqual(out["status"], "interrupted_by_guidance")
        self.assertIn("captcha", out["guidance"])
        self.assertIsNone(pc.pending(self.run))


class ServerSide(unittest.TestCase):
    def test_cli_prompt_only_for_a_live_terminal_run(self):
        from agent_tester.web import server
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            pc.announce(d, "Password? ", True)
            with mock.patch.object(server, "_cli_on", return_value=False):
                self.assertIsNone(server.cli_prompt(d))
            with mock.patch.object(server, "_cli_on", return_value=True):
                q = server.cli_prompt(d)
            self.assertEqual((q["prompt"], q["secret"]), ("Password?", True))

    def test_run_detail_carries_the_prompt(self):
        from agent_tester.web import server
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            pc.announce(d, "Q? ", False)
            with mock.patch.object(server, "_cli_on", return_value=True):
                self.assertEqual(server.run_detail(d)["prompt"]["prompt"], "Q?")

    def test_job_feed_clears_pending_on_withdraw_marker(self):
        from agent_tester.web import server
        j = server.Job.__new__(server.Job)
        j.lock, j.out, j._buf, j.pending = threading.Lock(), "", "", None
        j._feed(auto.ASK_MARK + json.dumps({"prompt": "pw?", "secret": True}) + "\n")
        self.assertEqual(j.pending["prompt"], "pw?")
        j._feed(auto.ASK_END[:4])
        self.assertIsNotNone(j.pending)                  # a partial marker is held, not shown
        j._feed(auto.ASK_END[4:] + "after\n")
        self.assertIsNone(j.pending)
        self.assertTrue(j.out.endswith("after\n"))
        self.assertNotIn("\x1e", j.out)

    def test_web_mode_stdin_prompt_uses_marker_and_is_cancellable(self):
        r, w = os.pipe()
        out = io.StringIO()
        with mock.patch("sys.stdin", os.fdopen(r)), mock.patch("sys.stdout", out), \
                mock.patch.dict(os.environ, {"QA_WEB": "1"}), mock.patch.object(pc, "POLL", 0.02):
            pc._stdin_buf = b""
            os.write(w, b"typed\n")
            self.assertEqual(auto.ask_line("Name? "), "typed")
            ev = threading.Event()
            threading.Timer(0.1, ev.set).start()
            with self.assertRaises(InterruptedError):
                auto.ask_line("Name? ", cancel=ev)
        os.close(w)
        self.assertIn(auto.ASK_MARK, out.getvalue())
        self.assertIn(auto.ASK_END, out.getvalue())


class EvidenceNames(unittest.TestCase):
    def test_attempt_one_names_are_unchanged(self):
        with tempfile.TemporaryDirectory() as t:
            ev = Evidence(Path(t))
            png, txt = ev.paths("TC3", "Edit Tracking")
            self.assertEqual((png.name, txt.name), ("tc3-01-edit-tracking.png", "tc3-01-edit-tracking.txt"))

    def test_attempt_tag_from_attempt_two(self):
        with tempfile.TemporaryDirectory() as t:
            ev = Evidence(Path(t))
            ev.paths("TC3", "a")
            png, _ = ev.paths("TC3", "a", attempt=2)
            self.assertEqual(png.name, "tc3-a2-01-a.png")
            self.assertEqual(ev.paths("TC3", "b", attempt=2)[0].name, "tc3-a2-02-b.png")

    def test_new_process_continues_after_existing_files(self):
        with tempfile.TemporaryDirectory() as t:
            ev = Evidence(Path(t))
            for _ in range(3):
                png, txt = ev.paths("TC1", "x")
                png.write_bytes(b"1")
            (Path(t) / "snapshots" / "tc1-07-y.txt").write_text("s")      # a later snapshot, no png
            ev2 = Evidence(Path(t))                                        # resume / rerun: counters start fresh
            self.assertEqual(ev2.paths("TC1", "z")[0].name, "tc1-08-z.png")
            self.assertEqual(ev2.paths("TC1", "z", attempt=2)[0].name, "tc1-a2-01-z.png")

    def test_attempt_of_the_session_comes_from_state(self):
        with tempfile.TemporaryDirectory() as t:
            s = make_session(Path(t), "TC3")
            self.assertEqual(TesterSession._attempt(s), 1)
            s.state.data["case_attempts"] = {"TC3": 2}
            self.assertEqual(TesterSession._attempt(s), 2)
            out = {f.__name__: f for f in s.tools()}["evidence_name"]("redo")
            self.assertTrue(Path(out["filename"]).name.startswith("tc3-a2-01-"))

    def test_login_screenshots_are_numbered_and_never_overwritten(self):
        with tempfile.TemporaryDirectory() as t:
            prefix = t + "/"
            first = free_name(prefix, "login-crm-editor", always_number=True)
            self.assertTrue(first.endswith("login-crm-editor-1.png"))
            Path(first).write_bytes(b"1")
            second = free_name(prefix, "login-crm-editor", always_number=True)
            self.assertTrue(second.endswith("login-crm-editor-2.png"))
            Path(second).write_bytes(b"2")
            self.assertEqual(Path(first).read_bytes(), b"1")
            self.assertTrue(free_name(prefix, "form").endswith("form.png"))
            Path(prefix + "form.png").write_bytes(b"1")
            self.assertTrue(free_name(prefix, "form").endswith("form-2.png"))

    def test_login_helper_uses_a_fresh_name_each_attempt(self):
        from agent_tester.helpers.core import login_form
        self.assertIn("free_name", Path(login_form.__file__).read_text())


class NoBlockingInputOnPromptPaths(unittest.TestCase):
    def test_prompt_paths_have_no_bare_input_getpass_or_sync_ask_in_async_code(self):
        import inspect
        from agent_tester.helpers.core import login_form
        from agent_tester.agents import tester
        src = inspect.getsource(login_form)
        self.assertNotIn("secret_input(", src)
        self.assertNotIn("getpass", src)
        run_src = inspect.getsource(login_form.run)
        self.assertIn("ask_line_async", run_src)
        ml = inspect.getsource(tester.manual_login)
        self.assertNotIn("= input_fn(", ml)
        self.assertIn("_ask_input", ml)


if __name__ == "__main__":
    unittest.main()
