"""Guidance notes from the web page: ids, delivery status, one drain function.

The page appends a note (with an id) to run_dir/guidance.jsonl. The run process is the only writer of
run_dir/guidance_state.json, which maps note id -> status; the page reads it with the run detail and shows each note's
state. Statuses: queued (not read yet), delivered (a model call has it), held (names a case that has not run yet),
applied (it went with a redo of its case), waiting_on says what the agent is blocked on.
Guidance is advice only: approvals, production rules and the read-the-page rule still apply.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import uuid
from datetime import datetime
from pathlib import Path

STATE_FILE = "guidance_state.json"
ROWS_FILE = "guidance.jsonl"
STATUSES = ("queued", "delivered", "held", "applied")


def new_id() -> str:
    return "g" + uuid.uuid4().hex[:8]


def rows(run_dir: Path) -> list[dict]:
    """Every note, with an id (legacy notes without one get n<line>). A half-written last line is skipped."""
    f = Path(run_dir) / ROWS_FILE
    try:
        text = f.read_text()
    except OSError:
        return []
    out = []
    for i, line in enumerate(text.splitlines()):
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if isinstance(r, dict):
            r.setdefault("id", f"n{i}")
            r["_idx"] = i
            out.append(r)
    return out


def read_state(run_dir: Path) -> dict:
    try:
        d = json.loads((Path(run_dir) / STATE_FILE).read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_state(run_dir: Path, data: dict) -> None:
    p = Path(run_dir) / STATE_FILE
    try:
        fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=".gs")
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.replace(tmp, p)                       # the page never sees a half-written file
    except OSError:
        pass


def mark(state, note_id: str, **fields) -> None:
    """Set status fields on a note. Writes only when something changed."""
    d = read_state(state.dir)
    notes = d.setdefault("notes", {})
    cur = notes.get(note_id) or {}
    new = {**cur, **{k: v for k, v in fields.items() if v is not None}}
    if new == cur:
        return
    notes[note_id] = new
    _write_state(state.dir, d)


def note_waiting(state, why: str | None) -> None:
    """Say what the agent is blocked on ('your answer to a prompt', 'the model server'), or clear it with None."""
    d = read_state(state.dir)
    if (d.get("waiting_on") or None) == (why or None):
        return
    if why:
        d["waiting_on"] = why
    else:
        d.pop("waiting_on", None)
    _write_state(state.dir, d)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def live_for(state, case_id: str) -> list[str]:
    """Notes delivered to this case so far; every later turn of the same case keeps them."""
    return list(((getattr(state, "data", None) or {}).get("case_guidance_live") or {}).get(case_id) or [])


def keep_for_case(state, case_id: str, texts: list[str]) -> None:
    data = getattr(state, "data", None)
    if not isinstance(data, dict) or not texts:
        return
    cur = data.setdefault("case_guidance_live", {}).setdefault(case_id, [])
    cur.extend(t for t in texts if t not in cur)


def drain(session) -> tuple[list[dict], bool]:
    """New notes for the session's case, in file order. Returns (notes, from_earlier).

    A note is skipped when this session has it, when it was used by a redo, when it is held for a pending redo of
    another case, or when it names other cases (those are marked held until their case runs). Every pick is recorded
    in the sidecar with case and step. The caller adds the notes to the model's view.
    """
    from .agents.tester import _guide_fits
    state, case = session.state, getattr(session, "case_id", "") or ""
    first_poll = not getattr(session, "_guide_polled", False)
    session._guide_polled = True
    delivered = set(getattr(session, "_guide_delivered", set()) or [])
    data = getattr(state, "data", None)
    data = data if isinstance(data, dict) else {}
    done = set(data.get("guidance_redo_done") or [])
    st = (read_state(state.dir).get("notes")) or {}
    held = set()
    try:
        from .guidance_redo import held_for_redo
        plan = getattr(state, "plan", None)
        if plan is not None:
            held = held_for_redo(state, plan, case)
    except Exception:  # noqa: BLE001
        pass
    new, earlier = [], False
    for r in rows(state.dir):
        i, nid = r["_idx"], r["id"]
        if i in done:
            if (st.get(nid) or {}).get("status") != "applied":
                mark(state, nid, status="applied", waiting_on="")
            continue
        if i in delivered:
            continue
        cur = st.get(nid) or {}
        if cur.get("status") == "delivered" and cur.get("case_id") == case and first_poll:
            delivered.add(i)                       # already in this case's kept notes (system instruction)
            continue
        if i in held:
            mark(state, nid, status="held", waiting_on="a redo of another case")
            continue
        if not _guide_fits(r, case, state):
            if cur.get("status") not in ("delivered", "applied"):   # a note already delivered to its case keeps that status
                mark(state, nid, status="held", waiting_on="the case it names")
            continue
        new.append(r)
        delivered.add(i)
        if first_poll:
            earlier = True                         # typed before this session started: may be for an earlier case
    session._guide_delivered = delivered
    for r in new:
        mark(state, r["id"], status="delivered", case_id=case, step=getattr(session, "current_step", None),
             delivered_at=_now(), waiting_on="")
    return new, earlier


def message(new: list[dict], earlier: bool, read_only: bool = False) -> str | None:
    lines = "\n".join(f"- {str(r.get('text', '')).strip()}" for r in new if str(r.get("text", "")).strip())
    if not lines:
        return None
    old = (" Earlier notes may have been meant for an earlier case; use them only where they fit.") if earlier else ""
    ro = ""
    if read_only:
        ro = ("\nThis turn is READ-ONLY (it only looks). If the guidance asks you to create, change or pay for "
              "something, don't keep searching: finish now saying so, and the next turn, which may change data, "
              "will follow it.")
    return ("GUIDANCE FROM THE USER (the person running this test; it is advice, it does not lift approvals, "
            f"production rules or the read-the-page rule).{old}\n{lines}{ro}")


def view(run_dir: Path) -> dict:
    """What the page shows: each note with its status, and what the agent is waiting on."""
    st = read_state(run_dir)
    notes = st.get("notes") or {}
    out = []
    for r in rows(run_dir)[-30:]:
        s = notes.get(r["id"]) or {}
        out.append({"id": r["id"], "text": str(r.get("text", ""))[:300], "at": r.get("at"),
                    "status": s.get("status") or "queued", "case_id": s.get("case_id"), "step": s.get("step"),
                    "delivered_at": s.get("delivered_at"), "waiting_on": s.get("waiting_on") or ""})
    return {"notes": out, "waiting_on": st.get("waiting_on") or ""}
