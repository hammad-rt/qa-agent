"""Model factory and a small helper to run one ADK agent turn. ADK is imported lazily so the
deterministic core works (and is tested) without it."""
from __future__ import annotations

import asyncio
import json
import re
import uuid

from ..config import Settings, job_model

_sem: asyncio.Semaphore | None = None


class LLMOutputError(RuntimeError):
    """The model kept returning output that could not be parsed or validated."""


def _int(v, default: int) -> int:
    try:
        return max(0, int(str(v).strip()))
    except (TypeError, ValueError):
        return default


def no_retry_policy():
    """LiteLLM's async retry wrapper retries any error when num_retries is set, including a 400 (bad request) or a
    401 (bad key) that can never succeed. A retry_policy with 0 retries for those fails them fast; every other error
    (429, 5xx, timeouts, connection) has no policy entry and keeps num_retries."""
    from litellm.types.router import RetryPolicy
    return RetryPolicy(BadRequestErrorRetries=0, AuthenticationErrorRetries=0)


PLANNER_TIMEOUT_S = 90           # one planner/reviewer call; a healthy plan answers well inside this


def timeout_s(job: str = "tester") -> int:
    """Seconds one model call may wait for the server before it fails (0 = no limit). The planner and reviewer use
    llm.planner_timeout_s (default 90); every other job uses llm.timeout_s (default 0: the tester is unchanged)."""
    from ..user_settings import get
    if job == "planner":
        return _int(get("LLM_PLANNER_TIMEOUT_S", str(PLANNER_TIMEOUT_S)), PLANNER_TIMEOUT_S)
    return _int(get("LLM_TIMEOUT_S", "0"), 0)


def model(settings: Settings, json_mode: bool = False, max_tokens: int | None = None, job: str = "tester"):
    """json_mode asks the server for a syntactically valid JSON object (vLLM supports it). LLM_JSON_MODE=0 turns it off.
    The planner job fails fast: a per-call timeout and no retries inside LiteLLM or the OpenAI client (each hides
    more requests: 20 against one 504 before), so a dead gateway costs 2 requests; reliability.with_retries makes
    the one retry, with a pause."""
    from google.adk.models.lite_llm import LiteLlm
    from ..user_settings import get
    extra = {"max_tokens": max_tokens or int(get("LLM_MAX_TOKENS", "8192"))}   # the server's default is only 512
    if json_mode and get("LLM_JSON_MODE", "1") != "0":
        extra["response_format"] = {"type": "json_object"}
    nr = _int(get("LLM_NUM_RETRIES", "2"), 2)      # LiteLLM -> OpenAI client retries (connection, 429, 5xx) for short blips
    fast = job == "planner"
    if fast:
        nr = 0
        extra["max_retries"] = 0                    # the OpenAI client's own hidden retries (2 by default) multiply requests
    if nr > 0:
        extra["num_retries"] = nr
        extra["retry_policy"] = no_retry_policy()
    t = timeout_s(job)
    if t > 0:
        extra["timeout"] = t
    from ..redact import effective_api_key
    base, name, key = job_model(settings, job)
    # Placeholder keys (none/null/empty) become a dummy — vLLM often needs no real key.
    return LiteLlm(model=f"openai/{name}", api_base=base, api_key=effective_api_key(key), **extra)


def llm_call_cap(requested: int | None = None) -> int:
    """Model calls one run_agent invocation may make (ADK RunConfig.max_llm_calls). ADK_MAX_LLM_CALLS (a positive
    number) overrides everything, since an explicit RunConfig value would otherwise hide it; then the caller's cap,
    then 500. Always a positive number so the limit is enforced."""
    import os
    for v in (os.environ.get("ADK_MAX_LLM_CALLS"), requested):
        try:
            if v is not None and int(v) > 0:
                return int(v)
        except (TypeError, ValueError):
            continue
    return 500


def llm_limit_in(e: BaseException) -> bool:
    """True when ADK's LlmCallsLimitExceededError is anywhere in the exception chain (anyio may wrap it)."""
    try:
        from google.adk.agents.invocation_context import LlmCallsLimitExceededError as L
    except ImportError:  # pragma: no cover
        return False
    seen, stack = set(), [e]
    while stack:
        x = stack.pop()
        if x is None or id(x) in seen:
            continue
        seen.add(id(x))
        if isinstance(x, L):
            return True
        stack += [x.__cause__, x.__context__, *getattr(x, "exceptions", ())]
    return False


async def run_agent(agent, prompt: str, settings: Settings, state: dict | None = None, app_name: str = "qa-agent",
                    trace_path=None, retry: bool = False, follow_up=None, max_follow_ups: int = 2,
                    max_llm_calls: int | None = None, retry_attempts: int | None = None) -> str:
    """Run one agent to completion and return its final text. retry=True only for agents without side
    effects (planner, reviewer, judge); testers are never replayed automatically. retry_attempts caps the tries
    (default: with_retries' own)."""
    if retry:
        from ..reliability import with_retries
        kw = {"attempts": retry_attempts} if retry_attempts else {}
        return await with_retries(lambda: run_agent(agent, prompt, settings, state, app_name, trace_path, False), **kw)
    global _sem
    from google.adk.agents.run_config import RunConfig
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService
    from google.genai import types

    if _sem is None:
        _sem = asyncio.Semaphore(settings.llm_max_concurrency)
    svc = InMemorySessionService()
    sid = uuid.uuid4().hex
    await svc.create_session(app_name=app_name, user_id="qa", session_id=sid, state=state or {})
    runner = Runner(agent=agent, app_name=app_name, session_service=svc)
    final = ""
    cfg = RunConfig(max_llm_calls=llm_call_cap(max_llm_calls))     # always explicit, never ADK's silent default
    msg, left = prompt, max_follow_ups
    async with _sem:
        while msg:
            async for ev in runner.run_async(user_id="qa", session_id=sid,
                                             new_message=types.Content(role="user", parts=[types.Part(text=msg)]),
                                             run_config=cfg):
                if trace_path:
                    _trace(trace_path, ev)
                if ev.content and ev.content.parts:
                    text = "".join(p.text or "" for p in ev.content.parts if getattr(p, "text", None))
                    if text and ev.is_final_response():
                        final = text
            # follow_up(final) -> a message to continue the same session (history kept), or None to stop.
            msg = follow_up(final) if (follow_up and left > 0) else None
            left -= 1
    return final


def extract_json(text: str) -> dict:
    """Models sometimes wrap JSON in prose or fences, or slip a comma; take the first JSON object and
    repair the common slips (missing comma between items, trailing comma, comments)."""
    text = text or ""
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S)
    raw = m.group(1) if m else text[text.find("{"): text.rfind("}") + 1]
    if not raw:
        raise json.JSONDecodeError("no JSON object in the reply", text, 0)
    try:
        return json.loads(raw)
    except json.JSONDecodeError as first:
        try:
            return json.loads(repair_json(raw))
        except json.JSONDecodeError:
            raise first


def _cut_off(raw: str) -> bool:
    t = (raw or "").rstrip().rstrip("`").rstrip()
    return bool(t) and t.count("{") > t.count("}")


_END = r'(?:"|\d|true|false|null|\]|\})'


def repair_json(raw: str) -> str:
    s = re.sub(r"^\s*//.*$", "", raw, flags=re.M)                       # line comments
    s = re.sub(r",(\s*[\]}])", r"\1", s)                                # trailing commas
    s = re.sub(rf"({_END})(\s*\n\s*)(?=[\"{{\[])", r"\1,\2", s)          # missing comma at a line break
    s = re.sub(r'(\}|\])(\s*)(?=\{)', r"\1,\2", s)                      # }{ or ]{ on one line
    return s


async def run_json(agent, prompt: str, settings: Settings, *, validate=None, label: str = "llm",
                   raw_dir=None, trace_path=None, attempts: int = 3, call_attempts: int | None = None,
                   plain_agent=None, status=None):
    """Run an agent that must answer with JSON. On a parse or validation error the raw reply is saved
    (masked) and the model is asked to correct it, up to `attempts` times. Returns validate(data) or data.

    plain_agent (a function returning the same agent without JSON mode) switches on the fail-fast rules for an empty
    `{}` reply: the first one is followed by exactly one retry on the plain agent, a second one stops at once (a third
    try of the same shape would only cost another wait). status(n, attempts) is printed before each try; call_attempts
    caps the transport retries inside one try. For label "planner" every try also leaves a trace record
    {"author": "planner", "kind": "empty" | "draft" | "invalid"} so the run page can say what the reply was."""
    from pydantic import ValidationError

    from ..redact import redact, scrub_secrets
    ask, last_err, empties, tries, current = prompt, "", 0, 0, agent
    for n in range(1, attempts + 1):
        tries = n
        if status:
            print(status(n, attempts), flush=True)
        raw = await run_agent(current, ask, settings, trace_path=trace_path, retry=True, retry_attempts=call_attempts)
        kind = "invalid"
        try:
            data = extract_json(raw)
            if data == {} and validate:
                kind = "empty"
                raise ValueError("the reply was an empty object {}; fill in every field of the schema")
            out = validate(data) if validate else data
            if label == "planner":
                trace_note(trace_path, label, "draft", attempt=n, of=attempts)
            return out
        except (json.JSONDecodeError, ValidationError, ValueError, TypeError) as e:
            last_err = str(e).splitlines()[0][:300] if isinstance(e, json.JSONDecodeError) else str(e)[:1500]
            if isinstance(e, json.JSONDecodeError) and _cut_off(raw):
                last_err += " - the reply looks cut off; keep it shorter (short step texts, no extra fields)"
            gives_up = kind == "empty" and plain_agent is not None and empties + 1 >= 2
            if label == "planner":
                trace_note(trace_path, label, kind, attempt=n, of=attempts, retry=n < attempts and not gives_up)
            if raw_dir:
                from pathlib import Path
                Path(raw_dir).mkdir(parents=True, exist_ok=True)
                (Path(raw_dir) / f"{label}_raw_{n}.txt").write_text(scrub_secrets(redact(raw or "")))
            if kind == "empty" and plain_agent is not None:
                empties += 1
                if gives_up:
                    break                       # {} twice, once without JSON mode: asking again changes nothing
                current = plain_agent()         # some servers answer {} to any prompt while response_format is set
            ask = (f"{prompt}\n\nYour previous reply could not be used: {last_err}\n"
                   f"Previous reply:\n{(raw or '')[:20000]}\n\nReply again with ONLY the corrected JSON object, nothing else.")
    where = f" Raw replies are in {raw_dir}." if raw_dir else ""
    times = f"{tries} times" if tries > 1 else "once"
    raise LLMOutputError(f"{label}: the model returned unusable JSON {times} ({last_err}).{where}")


def trace_note(path, author: str, kind: str, **extra) -> None:
    """One line in trace.jsonl about what a model reply turned out to be (the raw reply is its own line). Never raises."""
    if not path:
        return
    try:
        from datetime import datetime

        from ..redact import redact, scrub_secrets
        rec = {"at": datetime.now().isoformat(timespec="seconds"), "author": author, "kind": kind, **extra}
        with open(path, "a") as f:
            f.write(scrub_secrets(redact(json.dumps(rec, default=str))) + "\n")
    except Exception:  # noqa: BLE001 - a note must never break a run
        pass


import contextvars

TRACE_CASE: contextvars.ContextVar[str | None] = contextvars.ContextVar("TRACE_CASE", default=None)


def _trace(path, ev) -> None:
    """Append a masked one-line summary of an ADK event to trace.jsonl."""
    from datetime import datetime

    from ..redact import redact, scrub_secrets
    rec = {"at": datetime.now().isoformat(timespec="seconds"), "author": getattr(ev, "author", None)}
    if TRACE_CASE.get():
        rec["case_id"] = TRACE_CASE.get()           # the web UI groups steps by this, not by guessing the order
    parts = (ev.content.parts if ev.content and ev.content.parts else [])
    calls = [{"name": p.function_call.name, "args": dict(p.function_call.args or {})} for p in parts if getattr(p, "function_call", None)]
    resps = [p.function_response.name for p in parts if getattr(p, "function_response", None)]
    text = "".join(p.text or "" for p in parts if getattr(p, "text", None))
    if calls:
        rec["calls"] = calls
    if resps:
        rec["responses"] = resps
    from ..usage_log import usage_of
    u = usage_of(ev)
    if u:
        rec["usage"] = u
    if text:
        rec["text"] = text if len(text) <= 8000 else text[:8000] + " …[cut: over 8000 characters]"
    line = scrub_secrets(redact(json.dumps(rec, default=str)))
    with open(path, "a") as f:
        f.write(line + "\n")
