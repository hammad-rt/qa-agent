"""Detect 'redo these cases' notes from the web UI guidance feed and re-queue them.

Deterministic (no LLM): multilingual-tolerant redo regex + case ids from _guide_targets.
Each guidance note is acted on at most once. Undelivered notes are listed at run end.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

# redo / rerun / retest / again / encore / nochmal / de nuevo / di nuovo / opnieuw / ...
_REDO_INTENT = re.compile(
    r"(?i)\b("
    r"re\s*-?\s*do|redo|re\s*-?\s*run|rerun|re\s*-?\s*test|retest|"
    r"again|once\s+more|one\s+more\s+time|"
    r"encore|nochmal|erneut|de\s+nuevo|otra\s+vez|di\s+nuovo|opnieuw|weer|"
    r"reessayer|r[eé]essayer|recommence|"
    r"from\s+the\s+start|start\s+over"
    r")\b"
)


def _rows(run_dir: Path) -> list[dict]:
    f = run_dir / "guidance.jsonl"
    if not f.exists():
        return []
    try:
        return [json.loads(l) for l in f.read_text().splitlines() if l.strip()]
    except (OSError, ValueError):
        return []


def guide_targets(text: str, plan) -> set[str]:
    """Case ids named in the note (same idea as tester._guide_targets).

    "TC3", "tc3" and "TC 3" all match the id TC3.
    """
    ids = [c.id for c in (plan.cases if plan else [])]
    found = set()
    for i in ids:
        parts = re.match(r"^([A-Za-z]+)(\d+)$", i)
        if parts:
            pat = rf"(?<![A-Za-z0-9]){re.escape(parts.group(1))}\s*{parts.group(2)}(?![A-Za-z0-9])"
        else:
            pat = rf"(?<![A-Za-z0-9]){re.escape(i)}(?![A-Za-z0-9])"
        if re.search(pat, text or "", re.I):
            found.add(i)
    return found


def is_redo_intent(text: str) -> bool:
    return bool(_REDO_INTENT.search(text or ""))


def redo_progress_line(cases: list[str]) -> str:
    """Console / progress.log line when a redo is requested mid-run."""
    return f"Redo of {', '.join(cases)} requested by guidance; it runs next"


def announce_pending_redo(state, hit: dict) -> None:
    """Write the redo progress line once per note. Safe if state has no data/save."""
    data = getattr(state, "data", None)
    if not isinstance(data, dict):
        return
    announced = data.setdefault("guidance_redo_announced", [])
    idx = hit["note_idx"]
    if idx in announced:
        return
    announced.append(idx)
    line = redo_progress_line(hit.get("cases") or [])
    data.setdefault("notes", []).append(line)
    try:
        with (state.dir / "progress.log").open("a") as f:
            from datetime import datetime
            f.write(f"{datetime.now().isoformat(timespec='seconds')} {line}\n")
    except OSError:
        pass
    checkpoint = getattr(state, "checkpoint", None)
    if callable(checkpoint):
        checkpoint(line)
    save = getattr(state, "save", None)
    if callable(save):
        save()


def finished_ids(state) -> set[str]:
    data = getattr(state, "data", None) or {}
    return set((data.get("results") or {}).keys())


def dependents(plan, roots: list[str]) -> list[str]:
    """roots plus every case that (transitively) depends_on them, in a stable order."""
    by_id = {c.id: c for c in plan.cases}
    want = set(roots)
    changed = True
    while changed:
        changed = False
        for c in plan.cases:
            if c.id in want:
                continue
            if any(d in want for d in (c.depends_on or [])):
                want.add(c.id)
                changed = True
    # Preserve plan order among selected.
    return [c.id for c in plan.cases if c.id in want]



def _note_time(row: dict):
    at = str(row.get("at") or "").strip()
    if not at:
        return None
    try:
        from datetime import datetime
        return datetime.fromisoformat(at)
    except ValueError:
        return None


def accompanying_notes(state, plan, hit: dict, window_sec: int = 120) -> list[tuple[int, str]]:
    """Other notes in the same batch as a redo note: untargeted, or naming only the redo cases.

    Neighbours immediately before/after the redo note, or within `window_sec` of its timestamp
    (when present). A note that names a different case, or a redo of a different case, ends the walk.
    """
    rows = _rows(state.dir)
    data = getattr(state, "data", None) or {}
    done = set(data.get("guidance_redo_done") or [])
    idx = hit["note_idx"]
    cases = {c.upper() for c in (hit.get("cases") or [])}
    if idx >= len(rows):
        return []
    hit_ts = _note_time(rows[idx])

    def ok(i: int, row: dict) -> bool:
        if i in done or i == idx:
            return False
        text = str(row.get("text") or "").strip()
        if not text:
            return False
        targets = {t.upper() for t in guide_targets(text, plan)}
        if not targets or not targets <= cases:
            return False          # a note joins a redo batch only when it names the redo case; the rest go to the live case
        return True

    def take(i: int, row: dict) -> bool:
        if not ok(i, row):
            return False
        ts = _note_time(row)
        if hit_ts and ts and abs((hit_ts - ts).total_seconds()) > window_sec:
            return False
        return True

    left = []
    i = idx - 1
    while i >= 0 and take(i, rows[i]):
        left.append((i, str(rows[i].get("text") or "").strip()))
        i -= 1
    left.reverse()
    right = []
    i = idx + 1
    while i < len(rows) and take(i, rows[i]):
        right.append((i, str(rows[i].get("text") or "").strip()))
        i += 1
    return left + right


def held_for_redo(state, plan, case_id: str) -> set[int]:
    """Note indexes held for a pending redo of another case (not delivered to the case running now)."""
    hit = pending_redo(state, plan)
    if not hit:
        return set()
    cases = {c.upper() for c in (hit.get("cases") or [])}
    if (case_id or "").upper() in cases:
        return set()
    held = {hit["note_idx"]}
    held.update(i for i, _ in accompanying_notes(state, plan, hit))
    return held


def pending_redo(state, plan) -> dict | None:
    """If a new guidance note asks to redo finished cases, return {note_idx, text, cases}.

    A note must carry a redo verb ("TC3 was fine" does not queue anything). Notes already consumed (state.data['guidance_redo_done']) are skipped.
    """
    rows = _rows(state.dir)
    data = getattr(state, "data", None) or {}
    done = set(data.get("guidance_redo_done") or [])
    finished = finished_ids(state)
    for i, row in enumerate(rows):
        if i in done:
            continue
        text = str(row.get("text") or "").strip()
        if not text:
            continue
        targets = {t for t in guide_targets(text, plan)}
        if not targets:
            continue
        finished_targets = sorted(t for t in targets if t in finished)
        if not finished_targets:
            continue  # still waiting for those cases to run (held by _guide_fits)
        if is_redo_intent(text):
            return {"note_idx": i, "text": text, "cases": finished_targets, "all_targets": sorted(targets)}
    return None


def infer_redo(state, plan) -> int:
    """Text fallback for the Redo button: a note such as "redo TC3" becomes a queued redo (shown as
    "queued: redo TC3" with an Undo), never a silent reorder. The note and its batch go to the redo's own guidance.
    Each note is acted on once. Returns how many redo requests were made."""
    from . import case_queue as CQ
    hit = pending_redo(state, plan)
    if hit is None:
        return 0
    announce_pending_redo(state, hit)
    done = state.data.setdefault("guidance_redo_done", [])
    done.append(hit["note_idx"])
    batch = accompanying_notes(state, plan, hit)
    for i, _ in batch:
        if i not in done:
            done.append(i)
    texts = [hit["text"]] + [txt for _, txt in batch if txt and txt != hit["text"]]
    try:
        from . import guidance as G
        by_idx = {r["_idx"]: r["id"] for r in G.rows(state.dir)}
        for i in [hit["note_idx"]] + [i for i, _ in batch]:
            if i in by_idx:
                G.mark(state, by_idx[i], status="applied", case_id=hit["cases"][0],
                       waiting_on="")      # shown as "applied to the redo of TC3"
    except Exception:  # noqa: BLE001  the status line is a courtesy; the redo must still be queued
        pass
    got = 0
    for cid in hit["cases"]:
        if CQ.request_redo(state, plan, cid, "after_current", f"asked in a note: {hit['text'][:80]}", "text",
                           guidance=texts, row={"rid": f"note{hit['note_idx']}", "op": "redo", "case": cid}):
            got += 1
    state.data.setdefault("redos", []).append({"note_idx": hit["note_idx"], "text": hit["text"], "cases": hit["cases"]})
    state.save()
    return got


def undelivered_guidance(state, plan) -> list[dict]:
    """Notes that named cases which never ran again (or never matched a live session)."""
    rows = _rows(state.dir)
    redo_done = set(state.data.get("guidance_redo_done") or [])
    # Notes delivered into a tester session are tracked loosely via action_log tool=guidance.
    delivered_texts = set()
    for a in state.data.get("action_log") or []:
        if a.get("tool") == "guidance":
            delivered_texts.add(str((a.get("outcome") or ""))[:80])
    out = []
    finished = finished_ids(state)
    for i, row in enumerate(rows):
        text = str(row.get("text") or "").strip()
        if not text:
            continue
        targets = guide_targets(text, plan)
        if i in redo_done:
            continue
        if is_redo_intent(text) and targets:
            out.append({"note_idx": i, "text": text, "targets": sorted(targets),
                        "why": "redo-intent note was never consumed"})
            continue
        if targets and targets <= finished:
            # Named finished cases but we never treated it as redo and no session claimed it.
            out.append({"note_idx": i, "text": text, "targets": sorted(targets),
                        "why": "named finished cases but was never delivered or redone"})
        elif targets and not (targets & finished) and not any(
                state.result(t) is None for t in targets):
            out.append({"note_idx": i, "text": text, "targets": sorted(targets),
                        "why": "targets never ran"})
    return out


def report_undelivered(state, plan) -> None:
    left = undelivered_guidance(state, plan)
    if not left:
        return
    lines = [f"Undelivered guidance ({len(left)}):"]
    for u in left:
        lines.append(f"  - [{', '.join(u['targets']) or '?'}] {u['text'][:160]} ({u['why']})")
    msg = "\n".join(lines)
    state.data.setdefault("notes", []).append(msg)
    try:
        with (state.dir / "progress.log").open("a") as f:
            from datetime import datetime
            f.write(f"{datetime.now().isoformat(timespec='seconds')} {msg}\n")
    except OSError:
        pass
    state.checkpoint(f"undelivered guidance: {len(left)} note(s)")
    state.save()
