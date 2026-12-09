"""Reliability helpers: LLM retries with backoff, one-run-at-a-time lock, disk check, run retention."""
from __future__ import annotations

import asyncio
import fcntl
import os
import random
import shutil
import time
from pathlib import Path

RETRYABLE_HINTS = ("timeout", "timed out", "connection", "502", "503", "504", "429", "rate limit", "overloaded",
                   "temporarily", "reset by peer", "server disconnected")


def is_retryable(e: BaseException) -> bool:
    msg = f"{type(e).__name__} {e}".lower()
    return isinstance(e, (TimeoutError, ConnectionError, asyncio.TimeoutError)) or any(h in msg for h in RETRYABLE_HINTS)


def _chain(e: BaseException):
    """e and everything it was raised from or grouped with (anyio and ADK wrap errors)."""
    seen, stack = set(), [e]
    while stack:
        x = stack.pop(0)
        if x is None or id(x) in seen:
            continue
        seen.add(id(x))
        yield x
        stack += [x.__cause__, x.__context__, *getattr(x, "exceptions", ())]


def model_server_problem(e: BaseException) -> dict | None:
    """Tell a model-server failure (LiteLLM / OpenAI client errors) from any other error. Returns
    {"kind": "timeout" | "unavailable" | "busy" | "refused" | "unreachable" | "error", "code": "504" or ""} or None."""
    import re
    for x in _chain(e):
        if type(x).__module__.split(".")[0] not in ("litellm", "openai"):
            continue
        name, msg = type(x).__name__, str(x)
        code = str(getattr(x, "status_code", "") or "")
        if code not in ("401", "403", "429", "500", "502", "503", "504"):
            # only a status the error text states ("Error code: 504", "504 Gateway Time-out"), not any number in it
            m = re.search(r"(?:error code:?|status(?: code)?:?)\s*(401|403|429|500|502|503|504)\b"
                          r"|\b(502|503|504) (?:bad gateway|service unavailable|gateway time-?out)", msg, re.I)
            code = (m.group(1) or m.group(2)) if m else ""
        if name in ("Timeout", "APITimeoutError", "ReadTimeout") or code == "504":
            return {"kind": "timeout", "code": code}
        if name in ("AuthenticationError", "PermissionDeniedError") or code in ("401", "403"):
            return {"kind": "refused", "code": code}
        if name == "RateLimitError" or code == "429":
            return {"kind": "busy", "code": code}
        if name in ("InternalServerError", "ServiceUnavailableError", "BadGatewayError") or code in ("500", "502", "503"):
            return {"kind": "unavailable", "code": code}
        if name in ("APIConnectionError", "ConnectError", "APIConnectionError"):
            return {"kind": "unreachable", "code": ""}
        first = (msg.strip().splitlines() or [""])[0]
        first = re.sub(r"^(?:litellm\.\w+:\s*)?(?:\w*Exception\s*-\s*)?", "", first)
        return {"kind": "error", "code": code, "detail": first[:200]}
    return None


def model_server_text(problem: dict, timeout_s: int | float | None = None) -> str:
    """One plain sentence for a model_server_problem (no exception class names, no LiteLLM text)."""
    kind, code = problem["kind"], problem.get("code") or ""
    via = f" ({code} from the gateway)" if code else ""
    if kind == "timeout":
        if code:                                  # the gateway answered 504 itself: our own limit is not what ran out
            return f"The model server did not answer{via}."
        return f"The model server did not answer within {int(timeout_s)}s." if timeout_s \
            else "The model server did not answer in time."
    if kind == "unavailable":
        return f"The model server is not available right now{via}."
    if kind == "busy":
        return f"The model server is busy and asked the agent to slow down{' (' + code + ')' if code else ''}."
    if kind == "refused":
        return f"The model server refused the request{' (' + code + ')' if code else ''}. Check the API key in Settings."
    if kind == "unreachable":
        return "Couldn't connect to the model server. Check the network or VPN and try again."
    detail = (problem.get("detail") or "").strip()
    return "The model server returned an error" + (f": {detail}" if detail else ".")


async def with_retries(fn, *, attempts: int = 4, base: float = 2.0, cap: float = 30.0, sleep=asyncio.sleep, on_retry=None):
    """Call an async fn; retry retryable errors with exponential backoff and jitter."""
    for i in range(attempts):
        try:
            return await fn()
        except Exception as e:  # noqa: BLE001
            if i == attempts - 1 or not is_retryable(e):
                raise
            delay = min(cap, base * 2 ** i) * (0.8 + 0.4 * random.random())
            if on_retry:
                on_retry(i + 1, e, delay)
            await sleep(delay)


def wait_for_model(max_wait: float | None = None, every: float = 10.0, sleep=time.sleep, probe=None, on_tick=None,
                   wake=None, slice_s: float = 2.0) -> bool:
    """After a connection error, wait until the model server answers again (LLM_OUTAGE_WAIT seconds, default 300).
    Returns True once it answers, False if it stayed down. on_tick(waited, max_wait) runs before each sleep
    (a heartbeat for the run page); an error in it never stops the wait. wake() is polled every slice_s seconds
    while sleeping, like every other wait: when it returns true (a guidance note arrived) the server is probed
    at once instead of after the rest of the interval."""
    max_wait = float(os.environ.get("LLM_OUTAGE_WAIT", "300")) if max_wait is None else max_wait
    if probe is None:
        def probe():
            import urllib.request
            from .config import Settings
            st = Settings.load()
            req = urllib.request.Request(st.llm_base_url.rstrip("/") + "/models",
                                         headers={"Authorization": f"Bearer {st.llm_api_key}"})
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status == 200
    waited = 0.0
    while True:
        try:
            if probe():
                return True
        except Exception:  # noqa: BLE001
            pass
        if waited >= max_wait:
            return False
        if on_tick:
            try:
                on_tick(waited, max_wait)
            except Exception:  # noqa: BLE001
                pass
        if wake is None:
            sleep(every)
            waited += every
            continue
        left = every
        while left > 0:
            step = min(slice_s, left)
            sleep(step)
            waited += step
            left -= step
            try:
                if wake():
                    break
            except Exception:  # noqa: BLE001  a broken poll never stops the wait
                pass


class RunLocked(RuntimeError):
    pass


class RunLock:
    """Only one run at a time (tech spec section 9). Uses an flock so a crashed run never leaves it stuck."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.fh = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(self.path, "a+")
        try:
            fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.fh.seek(0)
            who = self.fh.read().strip()
            self.fh.close()
            raise RunLocked(f"another run is in progress ({who or 'unknown'})")
        self.fh.seek(0)
        self.fh.truncate()
        self.fh.write(f"pid {os.getpid()} since {time.strftime('%Y-%m-%d %H:%M:%S')}")
        self.fh.flush()
        return self

    def __exit__(self, *exc):
        try:
            fcntl.flock(self.fh, fcntl.LOCK_UN)
        finally:
            self.fh.close()
        return False


def free_gb(path: Path) -> float:
    return shutil.disk_usage(path).free / 1e9


def apply_retention(runs_dir: Path, keep: int = 5, days: int = 14, now: float | None = None) -> list[Path]:
    """Keep the last `keep` runs or `days` days, whichever is fewer. Older runs keep only
    state.json and report.* (tech spec section 10). Returns the runs that were trimmed."""
    now = now or time.time()
    runs = sorted([p for p in Path(runs_dir).glob("*/") if (p / "state.json").exists()],
                  key=lambda p: p.stat().st_mtime, reverse=True)
    trimmed = []
    for i, run in enumerate(runs):
        recent = (now - run.stat().st_mtime) < days * 86400
        if i < keep and recent:
            continue
        changed = False
        for item in run.iterdir():
            if item.name == "state.json" or item.name.startswith("report."):
                continue
            shutil.rmtree(item) if item.is_dir() else item.unlink()
            changed = True
        if changed:
            trimmed.append(run)
    return trimmed
