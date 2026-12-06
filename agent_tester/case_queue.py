"""The case queue: the code, not the model or the page text, owns what runs next.

state.data["queue"] is a list of entries, one per attempt of a case:
  {id, case_id, attempt, kind: normal|redo, status: queued|running|paused|done|skipped, mode, reason,
   requested_by: plan|ui|text, request_id, at, account, guidance, paused, pause_requested, pause_denied}
Entries are never deleted. A redo adds an entry (TC3 #2); it never edits the earlier attempt. state.data["results"]
keeps holding the latest finished attempt, so reports, bug drafts and the Jira comment read it unchanged, and
state.data["attempts"][case_id] keeps every attempt's verdict (start, end, evidence).

The web page never writes state.json (the run process does). It appends requests to runs/<run>/queue_requests.jsonl
and the run process absorbs them at its next poll:
  {rid, op: redo|undo|account, case, mode: after_current|now, reason, target, app, account, at}
Text such as "redo TC3" is only a fallback: it becomes a queued redo shown with an Undo, never a silent reorder.

Core code: nothing here knows an app. An account switch is for one attempt only (it lives on that entry and is never
copied to a later entry, learned.md, memory or settings).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

REQUESTS_FILE = "queue_requests.jsonl"
MODES = ("after_current", "now")
_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")
FAILED = ("FAIL",)                    # an earlier attempt with these verdicts makes a later PASS "flaky"
ENDED = ("done", "skipped")


@dataclass
class CasePaused:
    """What _run_case returns when a case was paused at a step boundary (not a verdict, not skipped)."""
    turn: int                                   # index of the app turn that was cut
    partial: object                             # that turn's StepResult so far (paused=True)
    results: list = field(default_factory=list) # StepResults of the app turns already finished


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _data(state) -> dict:
    return state.data


def entries(state) -> list[dict]:
    return _data(state).setdefault("queue", [])


def _log(state, line: str) -> None:
    """Checkpoint + progress.log, best effort (the queue must never fail a run)."""
    try:
        state.checkpoint(line)
        with (state.dir / "progress.log").open("a") as f:
            f.write(f"{_now()} {line}\n")
    except Exception:  # noqa: BLE001
        pass


def _entry(state, case_id: str, attempt: int, kind: str, status: str = "queued", **kw) -> dict:
    n = _data(state).get("queue_seq", 0) + 1
    _data(state)["queue_seq"] = n
    e = {"id": f"q{n}", "case_id": case_id, "attempt": attempt, "kind": kind, "status": status, "mode": None,
         "reason": "", "requested_by": "plan", "request_id": None, "at": _now(), "account": None, "guidance": []}
    e.update(kw)
    return e


def ensure(state, plan) -> list[dict]:
    """Build the queue on first use and reconcile it on resume or in-place reruns.
    Old runs (no queue) are derived from results + previous_attempts."""
    from .plan_checks import execution_order
    q = entries(state)
    results = _data(state).get("results") or {}
    prev = _data(state).get("previous_attempts") or {}
    order = execution_order(plan)
    if not q:
        for cid in order:
            n = len(prev.get(cid, []))                         # earlier attempts of an old run, oldest first
            for i in range(n):
                q.append(_entry(state, cid, i + 1, "redo" if i else "normal", "done"))
            if results.get(cid):
                q.append(_entry(state, cid, n + 1, "redo" if n else "normal", "done"))
            else:
                q.append(_entry(state, cid, n + 1, "redo" if n else "normal"))
    else:
        requeue_running(state, save=False)                     # a crash left it running: start the case again
        have = {e["case_id"] for e in q}
        for cid in order:
            if cid not in have:
                q.append(_entry(state, cid, 1, "normal"))
        for cid in order:                                      # reopened outside the queue (rerun in place)
            mine = [e for e in q if e["case_id"] == cid]
            if mine and all(e["status"] in ENDED for e in mine) and not results.get(cid) \
                    and any(e["status"] == "done" for e in mine):
                q.append(_entry(state, cid, len(mine) + 1, "redo", requested_by="plan", reason="rerun"))
    state.save()
    return q


def requeue_running(state, save: bool = True) -> int:
    """A crash (or Ctrl-C) while a case ran: put its entry back in the queue (paused if it had a pause point),
    so the run never shows a case as running when nothing runs it. Returns how many entries were put back."""
    n = 0
    for e in entries(state):
        if e["status"] == "running":
            e["status"] = "paused" if e.get("paused") else "queued"
            e["interrupted"] = True
            for a in (_data(state).get("attempts") or {}).get(e["case_id"], []):
                if a.get("queue_id") == e["id"] and a.get("status") == "running":
                    a["status"] = e["status"]
            n += 1
    if n and save:
        state.save()
    return n


def running_entry(state, case_id: str | None = None) -> dict | None:
    for e in entries(state):
        if e["status"] == "running" and (case_id is None or e["case_id"] == case_id):
            return e
    return None


def next_entry(state) -> dict | None:
    for e in entries(state):
        if e["status"] in ("queued", "paused"):
            return e
    return None


def all_ended(state) -> bool:
    return all(e["status"] in ENDED for e in entries(state))


# ---- attempts -------------------------------------------------------------------------------------------
def attempts_for(state, case_id: str) -> list[dict]:
    """Every attempt of a case, oldest first. Old runs are derived from previous_attempts + results."""
    got = (_data(state).get("attempts") or {}).get(case_id)
    if got:
        return got
    out = []
    for i, r in enumerate((_data(state).get("previous_attempts") or {}).get(case_id, []), 1):
        out.append({"n": i, "status": "done", "verdict": r.get("verdict"), "note": r.get("note"),
                    "evidence": list(r.get("evidence") or [])})
    cur = (_data(state).get("results") or {}).get(case_id)
    if cur:
        out.append({"n": len(out) + 1, "status": "done", "verdict": cur.get("verdict"), "note": cur.get("note"),
                    "evidence": list(cur.get("evidence") or [])})
    return out


def flaky(state, case_id: str) -> bool:
    """An earlier attempt failed and the latest passed: not a quiet PASS."""
    a = [x for x in attempts_for(state, case_id) if x.get("verdict")]
    return len(a) > 1 and a[-1]["verdict"] == "PASS" and any(x["verdict"] in FAILED for x in a[:-1])


def flaky_note(state, case_id: str) -> str:
    a = [x for x in attempts_for(state, case_id) if x.get("verdict")]
    bad = [x["n"] for x in a[:-1] if x["verdict"] in FAILED]
    return f"FLAKY: failed on attempt {', '.join(map(str, bad))}, passed on attempt {a[-1]['n']}" if flaky(state, case_id) else ""


def attempts_line(state, case_id: str) -> str:
    a = [x for x in attempts_for(state, case_id) if x.get("verdict")]
    if len(a) < 2:
        return ""
    return ", ".join(f"#{x['n']} {x['verdict']}" for x in a)


def previous_failed_attempt(state, case_id: str) -> dict | None:
    """The newest earlier attempt that did not pass, for linking from a bug draft of the latest attempt."""
    a = [x for x in attempts_for(state, case_id) if x.get("verdict")]
    for x in reversed(a[:-1]):
        if x["verdict"] != "PASS":
            return x
    return None


# ---- running an entry -----------------------------------------------------------------------------------
def start(state, entry: dict) -> None:
    d = _data(state)
    d.setdefault("case_attempts", {})[entry["case_id"]] = entry["attempt"]
    resumed = entry["status"] == "paused"
    entry["status"] = "running"
    if not resumed and d["results"].get(entry["case_id"]):
        state.reopen_cases([entry["case_id"]])                 # old result -> previous_attempts, old actions stop counting
    lst = d.setdefault("attempts", {}).setdefault(entry["case_id"], [])
    if not any(a.get("queue_id") == entry["id"] for a in lst):
        lst.append({"n": entry["attempt"], "queue_id": entry["id"], "kind": entry["kind"], "status": "running",
                    "started_at": _now(), "finished_at": None, "verdict": None, "note": None, "evidence": [],
                    "requested_by": entry["requested_by"], "reason": entry.get("reason") or "",
                    "account_switched": bool(entry.get("account"))})
    else:
        for a in lst:
            if a.get("queue_id") == entry["id"]:
                a["status"] = "running"
    if entry.get("interrupted"):
        entry.pop("interrupted", None)
    d["status"] = "running"
    state.save()


def finish(state, entry: dict, result) -> None:
    entry["status"] = "done"
    entry["paused"] = None
    entry["pause_requested"] = None
    for a in (_data(state).get("attempts") or {}).get(entry["case_id"], []):
        if a.get("queue_id") == entry["id"]:
            a.update(status="done", finished_at=_now(), verdict=result.verdict, note=result.note,
                     evidence=list(result.evidence or []))
    state.save()


def pause(state, entry: dict, cp: CasePaused) -> None:
    """Park a running case at a step boundary: it keeps its steps and continues later. Not a result, not skipped."""
    part = cp.partial
    entry["paused"] = {"turn": cp.turn, "partial": part.model_dump(mode="json"),
                       "results": [r.model_dump(mode="json") for r in cp.results]}
    entry["status"] = "paused"
    req = entry.get("pause_requested") or {}
    entry["pause_requested"] = None
    for a in (_data(state).get("attempts") or {}).get(entry["case_id"], []):
        if a.get("queue_id") == entry["id"]:
            a["status"] = "paused"
    q = entries(state)                       # it continues after the redo(s) that asked for the pause
    q.remove(entry)
    j = next((i for i, e in enumerate(q) if e["id"] == (req.get("after") or "")), None)
    if j is None:
        j = 0
        while j < len(q) and q[j]["status"] in ENDED:
            j += 1
        while j < len(q) and q[j]["kind"] == "redo" and q[j]["status"] == "queued":
            j += 1
    else:
        j += 1
    q.insert(j, entry)
    _log(state, f"{entry['case_id']} paused after step(s) {sorted(part.steps_done)} so a requested redo can run first; "
                "it continues from there afterwards")
    state.save()


def pause_request(state, case_id: str) -> dict | None:
    e = running_entry(state, case_id)
    return (e or {}).get("pause_requested") or None


def deny_pause(state, entry: dict, why: str) -> None:
    entry["pause_requested"] = None
    entry["pause_denied"] = why
    _log(state, f"{entry['case_id']}: the redo asked for a pause now, but {why}; the redo runs after this case instead")
    state.save()


# ---- requests -------------------------------------------------------------------------------------------
def add_request(run_dir: Path, op: str, **kw) -> dict:
    """Web side: append one request. Returns it (with its rid). No state.json write here."""
    import secrets
    row = {"rid": "r" + secrets.token_hex(4), "op": op, "at": _now(), **kw}
    with (Path(run_dir) / REQUESTS_FILE).open("a") as f:
        f.write(json.dumps(row) + "\n")
    return row


def _requests(run_dir: Path) -> list[dict]:
    f = Path(run_dir) / REQUESTS_FILE
    if not f.exists():
        return []
    rows = []
    text = f.read_text()
    if text and not text.endswith("\n"):
        text = text[:text.rfind("\n") + 1]            # the page is mid-write: read that last line next time
    for line in text.splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            rows.append({})
    return rows


def pending_requests(state) -> list[dict]:
    seen = _data(state).get("queue_requests_seen", 0)
    return [r for r in _requests(state.dir)[seen:] if r]


def _reject(state, row: dict, why: str) -> None:
    _data(state).setdefault("queue_log", []).append({"rid": row.get("rid"), "op": row.get("op"), "case": row.get("case"),
                                                     "ok": False, "why": why, "at": _now()})
    _log(state, f"queue request {row.get('op')} {row.get('case') or row.get('target') or ''} not applied: {why}")


def _accept(state, row: dict, what: str) -> None:
    _data(state).setdefault("queue_log", []).append({"rid": row.get("rid"), "op": row.get("op"), "case": row.get("case"),
                                                     "ok": True, "what": what, "at": _now()})


def _insert_group(state, ids: list[str], make) -> list[dict]:
    """Insert one queued redo entry per id right after the running entry (or after the last finished case when
    nothing runs), behind redo entries already waiting there, so requests keep their order."""
    q = entries(state)
    run = next((i for i, e in enumerate(q) if e["status"] == "running"), None)
    if run is None:
        first = next((i for i, e in enumerate(q) if e["status"] in ("queued", "paused")), None)
        run = (first - 1) if first is not None else len(q) - 1
    j = run + 1
    while j < len(q) and q[j]["kind"] == "redo" and q[j]["status"] == "queued":
        j += 1
    new = [make(cid) for cid in ids]
    q[j:j] = new
    return new


def request_redo(state, plan, case: str, mode: str = "after_current", reason: str = "", requested_by: str = "ui",
                 request_id: str | None = None, account: dict | None = None, guidance: list[str] | None = None,
                 row: dict | None = None) -> list[dict]:
    """Queue a redo of one finished case plus every case that depends on it. Idempotent per case."""
    from .guidance_redo import dependents
    row = row or {"rid": request_id, "op": "redo", "case": case}
    ids = {c.id for c in plan.cases}
    if case not in ids:
        _reject(state, row, f"{case} is not in this plan")
        return []
    mode = mode if mode in MODES else "after_current"
    q = entries(state)
    mine = [e for e in q if e["case_id"] == case]
    if any(e["status"] in ("queued", "paused") and e["kind"] == "redo" for e in mine):
        _reject(state, row, f"a redo of {case} is already queued")      # idempotent: one entry per request
        return []
    if any(e["status"] == "running" for e in mine):
        _reject(state, row, f"{case} is running now; wait for its result, then redo it")
        return []
    if not any(e["status"] == "done" for e in mine):
        _reject(state, row, f"{case} has not run yet")
        return []
    roots = dependents(plan, [case])
    if mode == "now" and any(e["status"] == "running" and e["case_id"] in roots for e in q):
        mode = "after_current"                           # the running case depends on this one: pausing it is no use
    todo = []
    for cid in roots:
        m = [e for e in q if e["case_id"] == cid]
        if any(e["status"] in ("queued", "paused", "running") for e in m) and cid != case:
            continue                                   # not run yet, or already coming
        if not any(e["status"] == "done" for e in m):
            continue
        todo.append(cid)
    if not todo:
        _reject(state, row, f"nothing to redo for {case}")
        return []

    def make(cid):
        att = sum(1 for e in q if e["case_id"] == cid) + 1
        return _entry(state, cid, att, "redo", mode=mode, reason=reason or f"redo of {case}",
                      requested_by=requested_by, request_id=request_id or row.get("rid"),
                      account=(account if cid == case else None), guidance=list(guidance or []))
    new = _insert_group(state, todo, make)
    run = running_entry(state)
    if mode == "now" and run is not None and not any(e["case_id"] == run["case_id"] for e in new):
        run["pause_requested"] = {"request_id": request_id or row.get("rid"), "at": _now(),
                                  "after": new[-1]["id"], "case": case}
        line = (f"queued: redo {', '.join(e['case_id'] for e in new)} now; {run['case_id']} pauses at its next step boundary "
                "and continues afterwards")
    else:
        line = f"queued: redo {', '.join(e['case_id'] for e in new)}" + (" (after the running case)" if run else "")
    _accept(state, row, line)
    _log(state, line)
    state.data.setdefault("notes", []).append(line)
    state.save()
    return new


def _find(state, row: dict) -> list[dict]:
    t = str(row.get("target") or "")
    return [e for e in entries(state) if t and t in (e["id"], e.get("request_id"))]


def absorb(state, plan) -> int:
    """Apply web requests and infer redos from guidance text. Called by the coordinator between cases and by the
    running tester session at every guidance poll. Returns how many things changed."""
    d = _data(state)
    changed = 0
    if not entries(state):
        ensure(state, plan)
    rows = _requests(state.dir)
    seen = d.get("queue_requests_seen", 0)
    if len(rows) > seen:
        d["queue_requests_seen"] = len(rows)
        for row in rows[seen:]:
            op = row.get("op")
            changed += 1
            if op == "redo":
                acct = _account(row)
                if row.get("account") and not acct:
                    _reject(state, row, "that account name is not valid")
                    continue
                request_redo(state, plan, str(row.get("case") or ""), str(row.get("mode") or "after_current"),
                             str(row.get("reason") or "")[:200], "ui", row.get("rid"), acct, row=row)
            elif op == "undo":
                undo(state, row)
            elif op == "account":
                set_account(state, row)
            else:
                _reject(state, row, "unknown request")
        state.save()
    try:
        from .guidance_redo import infer_redo
        got = infer_redo(state, plan)
    except Exception:  # noqa: BLE001  inference must never break a run
        got = 0
    return changed + got


def _account(row: dict) -> dict | None:
    app, acct = str(row.get("app") or ""), str(row.get("account") or "")
    if _NAME.match(app) and _NAME.match(acct):
        return {"app": app, "account": acct}
    return None


def undo(state, row: dict) -> None:
    """Take back a queued request (the page's Undo, also for a misread text note)."""
    hit = _find(state, row)
    if not hit:
        _reject(state, row, "nothing to undo")
        return
    undone = []
    for e in hit:
        if e["status"] != "queued":
            continue
        e["status"] = "skipped"
        e["reason"] = "undone by the user"
        e["guidance"] = []
        undone.append(e["case_id"])
    if not undone:
        _reject(state, row, "it has already started")
        return
    run = running_entry(state)
    if run and run.get("pause_requested") and not any(
            e["status"] == "queued" and e["id"] == run["pause_requested"].get("after") for e in entries(state)):
        run["pause_requested"] = None                          # nothing left to pause for
    _accept(state, row, f"undone: redo {', '.join(undone)}")
    _log(state, f"redo {', '.join(undone)} undone by the user")


def set_account(state, row: dict) -> None:
    """Use another account for one queued attempt. Never carried to later attempts and never saved anywhere."""
    hit = _find(state, row)
    if not hit:
        _reject(state, row, "no such queue entry")
        return
    e = hit[0]
    if e["status"] != "queued":
        _reject(state, row, "an account can only be switched before the attempt starts")
        return
    if row.get("account") in ("", None):
        e["account"] = None
        _accept(state, row, f"{e['case_id']} #{e['attempt']}: plan account")
        return
    acct = _account(row)
    if not acct:
        _reject(state, row, "that account name is not valid")
        return
    e["account"] = acct
    _accept(state, row, f"{e['case_id']} #{e['attempt']}: account {acct['account']} on {acct['app']}, this attempt only")
    _log(state, f"{e['case_id']} #{e['attempt']} will use account {acct['account']} on {acct['app']} (this attempt only)")


# ---- what the page shows --------------------------------------------------------------------------------
def view(state) -> dict:
    """Small, id-and-status-only view of the queue for the web page (no guidance text, no paused blobs)."""
    q = [{k: e.get(k) for k in ("id", "case_id", "attempt", "kind", "status", "mode", "reason", "requested_by",
                                "request_id", "account")} | {
        "paused_at": (e.get("paused") or {}).get("partial", {}).get("steps_done"),
        "pause_requested": bool(e.get("pause_requested")), "pause_denied": e.get("pause_denied"),
        "inferred": e.get("requested_by") == "text"} for e in entries(state)]
    return {"entries": q, "log": (_data(state).get("queue_log") or [])[-8:],
            "pending": [{"rid": r.get("rid"), "op": r.get("op"), "case": r.get("case")} for r in pending_requests(state)],
            "attempts": {cid: [{k: a.get(k) for k in ("n", "status", "verdict", "started_at", "finished_at",
                                                      "account_switched")} for a in lst]
                         for cid, lst in (_data(state).get("attempts") or {}).items()},
            "flaky": [cid for cid in (_data(state).get("attempts") or {}) if flaky(state, cid)]}
