"""Case ledger: a code-built, never-dropped record of what one test case has done so far.

It is derived from what fixed code already records (action_log, state.values, the StepResult), never from the
model's own words, so it cannot invent or lose anything. The tester sees it as one trailing message on every model
call (after the history), so the static prefix (instructions, tools, the first brief) stays identical for vLLM's
prefix cache. Nothing here edits state.json or trace.jsonl contents; it only reads them.

Flag: TESTER_CASE_LEDGER (default on). 0 = no ledger message, behaviour as before.
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime

ITEM_CHARS = 300          # one ledger line is trimmed to this; the full original stays in state.json / the action log
HEADER = ("CASE LEDGER (kept by code from this case's real tool calls; it is always complete and current. Older "
          "turns of this conversation may be shortened: where you see recall_history(\"<id>\"), calling it returns "
          "the full original text.)")


def enabled() -> bool:
    return os.environ.get("TESTER_CASE_LEDGER", "1").strip().lower() not in ("0", "false", "no", "off")


def _t(x, n: int = ITEM_CHARS) -> str:
    s = " ".join(str(x if x is not None else "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _actions(state, case_id: str) -> list[dict]:
    fn = getattr(state, "actions_for", None)
    if callable(fn):
        try:
            return list(fn(case_id))
        except Exception:  # noqa: BLE001
            return []
    return []


def build(state, case_id: str, brief: dict | None = None, result=None, page_url: str = "",
          recallable: list | None = None) -> dict:
    """Plain-data ledger for one case (all turns of it, so a continuation turn sees earlier turns too)."""
    acts = _actions(state, case_id)
    steps: dict[int, dict] = {}
    notes, questions, approvals, problems = [], [], [], []
    for a in acts:
        tool, args = a.get("tool"), a.get("args") or {}
        if tool == "mark_step":
            n = a.get("plan_step") if a.get("plan_step") is not None else args.get("n")
            steps[n] = {"n": n, "deviation": a.get("deviation") or "", "inferred": bool(a.get("inferred")),
                        "reason": args.get("reason") or ""}
        elif tool == "note_behaviour":
            notes.append(_t(args.get("text")))
        elif tool == "ask_user":
            questions.append({"q": _t(args.get("question")), "a": _t(args.get("answer")) or "(no answer)"})
        elif tool == "request_approval" or a.get("approval") in ("approved", "pre_approved", "denied", "held"):
            approvals.append({"what": _t(args.get("description") or tool), "how": a.get("approval"),
                              "outcome": _t(a.get("outcome")) if a.get("outcome") not in (None, "ok") else ""})
        if str(a.get("outcome") or "").startswith("error") or tool in ("not_found", "xsrf_detected"):
            problems.append({"tool": tool, "step": a.get("plan_step"), "outcome": _t(a.get("outcome"))})
    values = {}
    sv = getattr(state, "values", None)
    for k, v in (sv.items() if isinstance(sv, dict) else []):
        src = str(v.get("source", "")) if isinstance(v, dict) else ""
        if src.startswith(f"{case_id}/"):
            values[k] = v.get("value") if isinstance(v, dict) else v
    for k, v in (getattr(result, "values", None) or {}).items():
        values.setdefault(k, v)
    total = [s.get("n") for s in (brief or {}).get("steps") or [] if isinstance(s, dict) and s.get("n") is not None]
    done = sorted(n for n in steps if n is not None)
    evidence = list(getattr(result, "screenshots", None) or []) + list(getattr(result, "snapshots", None) or [])
    return {"case_id": case_id, "page_url": page_url or "", "steps_done": [steps[n] for n in done],
            "steps_remaining": [n for n in total if n not in steps], "values": values, "behaviours": notes,
            "questions": questions, "approvals": approvals, "problems": problems, "evidence": evidence,
            "recallable": list(recallable or [])}


def render(led: dict, keep_emails: tuple = ()) -> str:
    """Deterministic text for the model: the same ledger always renders to the same string."""
    lines = [HEADER, f"case {led.get('case_id', '')}"]
    if led.get("page_url"):
        lines.append(f"current page: {_t(led['page_url'], 400)}")
    if led["steps_done"]:
        lines.append("steps done:")
        for s in led["steps_done"]:
            extra = " | ".join(x for x in (("INFERRED: " + _t(s["reason"])) if s["inferred"] else "",
                                           ("deviation: " + _t(s["deviation"])) if s["deviation"] else "") if x)
            lines.append(f"- step {s['n']}" + (f" ({extra})" if extra else ""))
    if led["steps_remaining"]:
        lines.append("steps still to do: " + ", ".join(str(n) for n in led["steps_remaining"]))
    if led["values"]:
        lines.append("values recorded:")
        lines += [f"- {k} = {_t(v)}" for k, v in sorted(led["values"].items())]
    if led["behaviours"]:
        lines.append("behaviour you noted:")
        lines += [f"- {b}" for b in led["behaviours"]]
    if led["questions"]:
        lines.append("questions asked:")
        lines += [f"- {q['q']} -> {q['a']}" for q in led["questions"]]
    if led["approvals"]:
        lines.append("approvals and holds:")
        lines += [f"- {a['what']}: {a['how']}" + (f" ({a['outcome']})" if a["outcome"] else "") for a in led["approvals"]]
    if led["problems"]:
        lines.append("errors and blockers seen:")
        lines += [f"- {p['tool']} (step {p['step']}): {p['outcome']}" for p in led["problems"]]
    if led["evidence"]:
        lines.append("evidence saved: " + ", ".join(led["evidence"]))
    rec = led.get("recallable") or []
    if rec:
        lines.append("shortened earlier in this case (full original: recall_history(\"<id>\")):")
        lines += [f"- {r['id']} {r['name']} ({r['chars']} characters)" for r in rec[-20:]]
        if len(rec) > 20:
            lines.append(f"- {len(rec) - 20} older ones: recall_history(query=\"<words>\") finds them")
    from ..redact import redact, scrub_secrets
    return scrub_secrets(redact("\n".join(lines), keep_emails=keep_emails))


def digest(text: str) -> str:
    return hashlib.sha1(text.encode()).hexdigest()[:12]


def has_content(led: dict) -> bool:
    return any(led.get(k) for k in ("steps_done", "values", "behaviours", "questions", "approvals", "problems",
                                    "evidence", "page_url"))


def trace_event(state, rec: dict) -> None:
    """One line in trace.jsonl for the live web view. Never raises: the ledger must not break a run."""
    try:
        d = getattr(state, "dir", None)
        if d is None:
            return
        from ..redact import redact, scrub_secrets
        rec = {"at": datetime.now().isoformat(timespec="seconds"), **rec}
        sub = rec.get(rec.get("author")) if isinstance(rec.get(rec.get("author")), dict) else {}
        if sub.get("case_id"):
            rec["case_id"] = sub["case_id"]          # the web view groups lines by case_id
        with open(os.path.join(str(d), "trace.jsonl"), "a") as f:
            f.write(scrub_secrets(redact(json.dumps(rec, default=str))) + "\n")
    except Exception:  # noqa: BLE001
        pass
