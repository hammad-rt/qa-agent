"""Automatic mode (default): runs need no answers from a person except CAPTCHA / manual logins.
Set QA_INTERACTIVE=1 to get the old prompts (plan gate, approvals, questions)."""
from __future__ import annotations

import json
import os
import sys

ASK_MARK = "\x1eASK "   # web UI: a line starting with this is a question waiting for an answer on stdin
ASK_END = "\x1eASKEND\n"  # web UI: the last question was withdrawn (a guidance note ended the wait)


def web_mode() -> bool:
    return os.environ.get("QA_WEB") == "1"


def ask_line(prompt: str = "", secret: bool = False, cancel=None) -> str:
    """Read one answer. Under the web UI, announce the question on its own marker line (with whether it is a
    secret) and read a plain line from stdin, so the browser always knows exactly what is being asked.
    In a terminal run (run folder known) the question is also announced in the run folder, so the web UI shows
    it as a card; the console and the web are both polled and the first answer wins. `cancel` (a
    threading.Event) ends the wait early with InterruptedError."""
    from . import prompt_channel as pc
    if web_mode():
        try:
            return pc.ask_blocking(prompt, secret, cancel, web_marker=True)
        except EOFError:
            raise EOFError("no answer (the web UI closed the run)") from None
    if pc.run_dir() is not None or cancel is not None:
        return pc.ask_blocking(prompt, secret, cancel)
    if secret:
        import getpass
        return getpass.getpass(prompt)
    return input(prompt)


async def ask_line_async(prompt: str = "", secret: bool = False, guidance=None):
    """ask_line without blocking the event loop. Returns the answer, or {"status": "interrupted_by_guidance",
    "guidance": note} when `guidance()` produced a note first."""
    from . import prompt_channel as pc
    return await pc.ask_async(prompt, secret, guidance, ask_fn=lambda p, s, c: ask_line(p, s, cancel=c))


def secret_input(prompt: str = "") -> str:
    return ask_line(prompt, secret=True)


def is_auto() -> bool:
    return os.environ.get("QA_INTERACTIVE", "").strip().lower() not in ("1", "true", "yes")


def prompter(default: str = "", out=print):
    """input() replacement: in automatic mode prints the prompt and answers `default`."""
    def ask(prompt: str = "") -> str:
        if not is_auto():
            return ask_line(prompt)
        out(f"{prompt}{default}  (automatic)")
        return default
    return ask
