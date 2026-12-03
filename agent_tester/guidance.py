"""Guidance notes: ids, delivery status and what the agent is waiting on.

The web page appends notes to runs/<run>/guidance.jsonl (a note's id is its line number, "g<idx>"). The run process
alone writes runs/<run>/guidance_state.json, so the page can show the real state of every note instead of "Sent":

  {"notes": {"3": {"status": "delivered", "case_id": "TC3", "step": 2, "at": "...", "detail": "delivered to TC3 ..."}},
   "waiting_on": "your answer to a prompt" | "the model server" | null}

status: queued (default, no entry) | delivered | held (names another case, waits for it) | redo (went to a redo).
A delivered note is also kept for the whole case in state.data["case_guidance_live"][case_id], so every model call of
that case, in any later turn, sees it in a pinned "Active guidance" block that compaction cannot remove.
Core code: nothing here knows an app.
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

SIDECAR = "guidance_state.json"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def load(run_dir) -> dict:
    try:
        d = json.loads((Path(run_dir) / SIDECAR).read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(run_dir, data: dict) -> None:
    f = Path(run_dir) / SIDECAR
    tmp = f.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(data))
        os.replace(tmp, f)
    except OSError:                       # status is a courtesy; it must never fail a run
        pass


def mark(run_dir, idx: int, status: str, detail: str = "", **kw) -> None:
    """Record a note's state (run process only). A delivered or redo note is never downgraded to held."""
    data = load(run_dir)
    notes = data.setdefault("notes", {})
    cur = notes.get(str(idx)) or {}
    if status == "held" and cur.get("status") in ("delivered", "redo"):
        return
    notes[str(idx)] = {**cur, "status": status, "detail": detail, "at": _now(), **kw}
    _save(run_dir, data)


def note_waiting(run_dir, what: str | None) -> None:
    """Say what the agent is waiting on right now (None clears it), so the page can explain a slow delivery."""
    data = load(run_dir)
    if (data.get("waiting_on") or None) == what:
        return
    data["waiting_on"] = what
    _save(run_dir, data)


def status_of(run_dir, idx: int) -> str:
    return (load(run_dir).get("notes", {}).get(str(idx)) or {}).get("status", "queued")


def rows(run_dir) -> list[dict]:
    f = Path(run_dir) / "guidance.jsonl"
    out = []
    try:
        for line in f.read_text().splitlines():
            if line.strip():
                try:
                    out.append(json.loads(line))
                except ValueError:
                    out.append({})
    except OSError:
        pass
    return out


def view(run_dir) -> dict:
    """What the page shows: every note with its state, plus what the agent is waiting on."""
    side = load(run_dir)
    notes = side.get("notes") or {}
    out = []
    for i, r in enumerate(rows(run_dir)):
        if not r.get("text"):
            continue
        s = notes.get(str(i)) or {}
        out.append({"id": f"g{i}", "idx": i, "text": str(r.get("text"))[:300], "at": r.get("at"),
                    "status": s.get("status", "queued"), "detail": s.get("detail", ""), "case_id": s.get("case_id"),
                    "delivered_at": s.get("at") if s.get("status") == "delivered" else None, "step": s.get("step")})
    return {"notes": out, "waiting_on": side.get("waiting_on")}


# ---- the pinned block ----------------------------------------------------------------------------------
def _store(state, create: bool = True) -> dict:
    """state.data["case_guidance_live"] (saved with the run); a bare stand-in state keeps it on itself."""
    data = getattr(state, "data", None)
    if isinstance(data, dict):
        return data.setdefault("case_guidance_live", {}) if create else data.get("case_guidance_live") or {}
    if not hasattr(state, "_case_guidance_live") and create:
        state._case_guidance_live = {}
    return getattr(state, "_case_guidance_live", {})


def keep_for_case(state, case_id: str, idx: int, text: str) -> None:
    live = _store(state).setdefault(case_id, [])
    if not any(x.get("idx") == idx for x in live):
        live.append({"idx": idx, "text": text})


def live_for_case(state, case_id: str) -> list[dict]:
    return list(_store(state, create=False).get(case_id) or [])


def active_block(state, case_id: str, read_only: bool = False) -> str:
    """The pinned text added to the end of every model request of this case, after compaction."""
    live = live_for_case(state, case_id)
    if not live:
        return ""
    lines = "\n".join(f"- {str(x.get('text', '')).strip()}" for x in live if str(x.get("text", "")).strip())
    if not lines:
        return ""
    ro = ("\nThis turn is READ-ONLY (it only looks). If a note asks you to create, change or pay for something, "
          "finish now saying so; the next turn, which may change data, will follow it." if read_only else "")
    return ("ACTIVE GUIDANCE FROM THE USER for this case (still in force; it is advice, it does not lift approvals, "
            f"production rules or the read-the-page rule):\n{lines}\n"
            f"Apply it now, in your current step, and keep following it.{ro}")
