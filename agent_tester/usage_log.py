"""Token usage per model call, taken from ADK events (LiteLLM maps the server's `usage` to
`usage_metadata` only when the server returned one; a vLLM/Gemma server may not). A call without usage is
logged as {"missing": true} so a run answers whether the server reports tokens. Nothing here depends on it."""
from __future__ import annotations

import json
from pathlib import Path


def _num(v) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def usage_of(ev) -> dict | None:
    """{"prompt","completion","total","cached"} for a model-response event, {"missing": True} for a model
    response that carried no usage, None for events that are not model responses (tool results, user turns)."""
    um = getattr(ev, "usage_metadata", None)
    if um is not None:
        out = {"prompt": _num(getattr(um, "prompt_token_count", 0)),
               "completion": _num(getattr(um, "candidates_token_count", 0)),
               "total": _num(getattr(um, "total_token_count", 0))}
        cached = _num(getattr(um, "cached_content_token_count", 0))
        if cached:
            out["cached"] = cached
        if not out["total"]:
            out["total"] = out["prompt"] + out["completion"]
        return out
    content = getattr(ev, "content", None)
    if getattr(content, "role", None) == "model" and not getattr(ev, "partial", False):
        return {"missing": True}
    return None


def summarize(trace_path) -> dict:
    """Totals over trace.jsonl: model calls, calls that reported usage, and token sums."""
    tot = {"calls": 0, "with_usage": 0, "prompt": 0, "completion": 0, "total": 0, "cached": 0}
    try:
        lines = Path(trace_path).read_text(errors="replace").splitlines()
    except OSError:
        return tot
    for ln in lines:
        try:
            u = (json.loads(ln) or {}).get("usage")
        except (json.JSONDecodeError, AttributeError):
            continue
        if not isinstance(u, dict):
            continue
        tot["calls"] += 1
        if u.get("missing"):
            continue
        tot["with_usage"] += 1
        for k in ("prompt", "completion", "total", "cached"):
            tot[k] += _num(u.get(k))
    return tot
