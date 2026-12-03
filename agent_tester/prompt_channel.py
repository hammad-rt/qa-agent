"""Prompts a run waits on, answerable from the console or the web UI (first answer wins), without blocking
the asyncio event loop.

A terminal run (`python -m agent_tester test ...`) announces its question in runs/<run>/prompt.json and also
prints it on the console. The web server (which already finds terminal runs through run.pid) shows that file
as a card and writes the answer to runs/<run>/prompt_answer.json (mode 0600, matched by the prompt id, deleted
once read). Runs started from the web UI keep their stdin pipe (ASK marker, see auto.py).

Everything here is app-agnostic. The blocking read lives in a worker thread that polls, so it can always be
cancelled (a guidance note arrived, the case was stopped) and never leaves a stray reader on stdin.
"""
from __future__ import annotations

import asyncio
import json
import os
import select
import sys
import threading
import time
import uuid
from pathlib import Path

PROMPT_FILE = "prompt.json"
ANSWER_FILE = "prompt_answer.json"
POLL = 0.2                      # seconds between checks of the console and the answer file
INTERRUPTED = "interrupted_by_guidance"
MAX_WAIT = float(os.environ.get("QA_PROMPT_WAIT_S") or 1800)   # one question never holds a case longer than this


def prompt_wait_limit() -> float:
    try:
        return float(os.environ.get("QA_PROMPT_WAIT_S") or MAX_WAIT)
    except ValueError:
        return MAX_WAIT


def clear_files(d) -> None:
    """Remove the question and any unread answer (a typed password may be in it). Called when a run ends."""
    if not d:
        return
    for name in (PROMPT_FILE, ANSWER_FILE):
        try:
            (Path(d) / name).unlink()
        except OSError:
            pass

_run_dir: Path | None = None
_stdin_buf = b""             # console bytes read but not yet used as an answer


def set_run_dir(path) -> None:
    """The run folder prompts are announced in (None = console only). Set by the coordinator with run.pid."""
    global _run_dir
    _run_dir = Path(path) if path else None


def run_dir() -> Path | None:
    return _run_dir


def _write_json(path: Path, obj: dict, mode: int = 0o644) -> None:
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def announce(d: Path, prompt: str, secret: bool) -> str:
    """Write the question for the web UI. Returns its id."""
    pid = uuid.uuid4().hex[:8]
    _write_json(d / PROMPT_FILE, {"id": pid, "prompt": prompt.strip(), "secret": bool(secret),
                                  "at": time.time(), "pid": os.getpid()})
    try:
        (d / ANSWER_FILE).unlink()       # an old answer must never satisfy a new question
    except OSError:
        pass
    return pid


def withdraw(d: Path, pid: str) -> None:
    """Remove the question (and any unread answer) once it is answered or cancelled."""
    for name in (PROMPT_FILE, ANSWER_FILE):
        p = d / name
        try:
            if name == ANSWER_FILE or json.loads(p.read_text()).get("id") == pid:
                p.unlink()
        except (OSError, ValueError):
            pass


def pending(d: Path) -> dict | None:
    """The question this run is waiting on, for the web server (None when there is none)."""
    try:
        q = json.loads((d / PROMPT_FILE).read_text())
    except (OSError, ValueError):
        return None
    return {"id": q.get("id"), "prompt": str(q.get("prompt", "")), "secret": bool(q.get("secret"))} \
        if q.get("id") else None


def submit_answer(d: Path, pid: str, text: str) -> bool:
    """Web side: store an answer for the prompt with this id. False when that prompt is no longer waiting."""
    q = pending(d)
    if not q or q["id"] != pid:
        return False
    _write_json(d / ANSWER_FILE, {"id": pid, "text": str(text)}, mode=0o600)
    return True


def _take_answer(d: Path, pid: str) -> str | None:
    p = d / ANSWER_FILE
    try:
        row = json.loads(p.read_text())
    except (OSError, ValueError):
        return None
    if row.get("id") != pid:
        return None
    try:
        p.unlink()
    except OSError:
        pass
    return str(row.get("text", ""))


class _Console:
    """Cancellable line reader on stdin: select() with a short timeout instead of a blocking read."""

    def __init__(self, secret: bool):
        self.secret, self._old = secret, None
        self.dead = False
        try:
            self.fd = sys.stdin.fileno()
        except (AttributeError, ValueError, OSError):
            self.fd = None            # not a real file (tests): reads never block
        if secret and self.fd is not None and os.isatty(self.fd):
            try:
                import termios
                self._old = termios.tcgetattr(self.fd)
                new = termios.tcgetattr(self.fd)
                new[3] &= ~termios.ECHO
                termios.tcsetattr(self.fd, termios.TCSADRAIN, new)
            except Exception:  # noqa: BLE001  no tty control: the line is simply echoed
                self._old = None

    def line(self) -> str | None:
        """A finished line, or None while there is nothing yet. Raises EOFError at end of input.
        Reads the file descriptor itself into a buffer shared by all prompts, so several answers piped in at once
        are not lost between prompts."""
        global _stdin_buf
        if self.dead:
            return None
        if self.fd is None:                      # not a real file (tests): reads never block
            s = sys.stdin.readline()
            if s == "":
                self.dead = True
                raise EOFError("no answer (the console input closed)")
            return s.rstrip("\r\n")
        while b"\n" not in _stdin_buf:
            try:
                ready, _, _ = select.select([self.fd], [], [], 0)
            except (OSError, ValueError):
                ready = [self.fd]
            if not ready:
                return None
            chunk = os.read(self.fd, 4096)
            if not chunk:
                self.dead = True
                if _stdin_buf:                   # a last line with no newline
                    line, _stdin_buf = _stdin_buf, b""
                    return line.decode("utf-8", "replace").rstrip("\r")
                raise EOFError("no answer (the console input closed)")
            _stdin_buf += chunk
        line, _stdin_buf = _stdin_buf.split(b"\n", 1)
        return line.decode("utf-8", "replace").rstrip("\r")

    def close(self):
        if self._old is not None:
            try:
                import termios
                termios.tcsetattr(self.fd, termios.TCSADRAIN, self._old)
                sys.stdout.write("\n")
            except Exception:  # noqa: BLE001
                pass


def ask_blocking(prompt: str, secret: bool = False, cancel: threading.Event | None = None,
                 web_marker: bool = False) -> str:
    """Wait for one answer from the console or (terminal runs) the web UI, whichever comes first.
    Meant for a worker thread; raises CancelledError-like `InterruptedError` when `cancel` is set."""
    d = _run_dir
    pid = announce(d, prompt, secret) if (d and not web_marker) else None
    if web_marker:        # started from the web UI: it reads this marker line and answers on our stdin pipe
        from .auto import ASK_MARK
        sys.stdout.write(ASK_MARK + json.dumps({"prompt": prompt.strip(), "secret": bool(secret)}) + "\n")
    else:
        sys.stdout.write(prompt)
    sys.stdout.flush()
    con = _Console(secret and not web_marker)
    try:
        while True:
            if cancel is not None and cancel.is_set():
                raise InterruptedError("prompt cancelled")
            if pid:
                got = _take_answer(d, pid)
                if got is not None:
                    sys.stdout.write("\n(answered in the web UI)\n")
                    return got
            try:
                line = con.line()
            except EOFError:
                if not pid:
                    raise
                line = None            # console closed: the web UI can still answer
            if line is not None:
                return line
            time.sleep(POLL if (pid or con.fd is not None) else 0)
    except InterruptedError:
        if web_marker:    # tell the web UI the question is gone, or a late answer would feed the next prompt
            from .auto import ASK_END
            sys.stdout.write(ASK_END)
            sys.stdout.flush()
        raise
    finally:
        con.close()
        if pid:
            withdraw(d, pid)


async def ask_async(prompt: str, secret: bool = False, guidance=None, poll: float = 0.5, ask_fn=None,
                    timeout: float | None = None) -> str | dict:
    """Await an answer without blocking the event loop. `guidance` is an optional callable returning a new note
    (or None); when a note arrives first the wait is dropped and {"status": "interrupted_by_guidance",
    "guidance": note} is returned instead of the answer. Stop (CancelledError) is a separate path. After `timeout`
    seconds (default QA_PROMPT_WAIT_S, 30 min) nobody answered: the question is withdrawn and "" is returned,
    the same as pressing Enter, so a case cannot wait for ever."""
    limit = prompt_wait_limit() if timeout is None else timeout
    cancel = threading.Event()
    fn = ask_fn or ask_blocking
    answer = asyncio.ensure_future(asyncio.to_thread(fn, prompt, secret, cancel))
    watcher = asyncio.ensure_future(_watch(guidance, poll)) if guidance else None
    try:
        waiting = {answer} | ({watcher} if watcher else set())
        done, _ = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED, timeout=limit or None)
        if not done:                       # nobody answered in time
            cancel.set()
            try:
                await answer
            except (InterruptedError, EOFError):
                pass
            return ""
        if answer in done:
            return answer.result()
        note = watcher.result()
        cancel.set()                       # the worker thread sees this within one poll and withdraws the prompt
        try:
            await answer
        except (InterruptedError, EOFError):
            pass
        return {"status": INTERRUPTED, "guidance": note}
    except asyncio.CancelledError:
        cancel.set()                       # Stop: the thread ends by itself; its InterruptedError is not an error
        answer.add_done_callback(lambda f: f.cancelled() or f.exception())
        raise
    finally:
        if watcher and not watcher.done():
            watcher.cancel()


async def _watch(guidance, poll: float):
    while True:
        await asyncio.sleep(poll)
        note = guidance()
        if note:
            return note


async def sliced_wait(seconds: float, call, guidance=None, slice_s: float = 2.0) -> dict:
    """A long fixed wait done in short slices so a guidance note can end it. `call(seconds)` performs one slice
    (e.g. the browser's own wait). Returns {"status": "ok", "waited": s} or the interrupted dict."""
    waited, left = 0.0, float(seconds)
    while left > 0:
        step = min(slice_s, left)
        await call(step)
        waited += step
        left -= step
        note = guidance() if guidance and left > 0 else None
        if note:
            return {"status": INTERRUPTED, "guidance": note, "waited": waited}
    return {"status": "ok", "waited": waited}
