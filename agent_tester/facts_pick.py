"""Pick the facts.md sections that matter for one case, so the tester follows the pack's rules even when the
plan was written before those rules were added (old plans, resumed runs)."""
from __future__ import annotations

import json
import re

ALWAYS = re.compile(r"business rules|payments", re.I)
_STOP = set("this that with from have must will when then only each case order step steps page into after before "
            "should shows show they them than over under same does make been were what your".split())


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z][a-z0-9&]{3,}", text.lower()) if w not in _STOP}


def sections(facts: str) -> list[tuple[str, str]]:
    out = []
    for part in re.split(r"\n(?=## )", facts or ""):
        part = part.strip()
        if part.startswith("## "):
            head = part.splitlines()[0][3:].strip()
            out.append((head, part))
    return out


def brief_text(brief: dict) -> str:
    keys = ("title", "area", "expected", "preconditions", "steps")
    return " ".join(json.dumps(brief.get(k), default=str) for k in keys if brief.get(k))


def relevant(facts: str, text: str, limit: int = 9000) -> str:
    """Sections ranked by word overlap with the case text, 'always' sections first, until limit characters."""
    want = _words(text)
    scored = []
    for i, (head, body) in enumerate(sections(facts)):
        hits = len(want & _words(body)) + 3 * len(want & _words(head))
        if ALWAYS.search(head):
            hits += 1000
        if hits >= 3:
            scored.append((-hits, i, body))
    picked, used = [], 0
    for _, i, body in sorted(scored):
        if used + len(body) > limit:
            continue
        picked.append((i, body))
        used += len(body)
    return "\n\n".join(b for _, b in sorted(picked))


def safety_rules_text(pack) -> str:
    """Always-on pack safety rules (generic). Empty when the pack has none."""
    items = (getattr(pack, "config", None) or {}).get("safety_rules") or []
    lines = []
    for item in items:
        text = item.get("text") if isinstance(item, dict) else str(item or "")
        if text:
            lines.append(f"- {text}")
    return "\n".join(lines)


def checklists(text: str, case_text: str, limit: int = 3000) -> str:
    """Core QA checklists (core/qa-checklists.md) that fit one case: a section is picked when a word on its
    'Triggers:' line appears in the case text. Most hits first, up to `limit` characters, whole sections only."""
    want = {w.lower() for w in re.findall(r"[A-Za-z][A-Za-z0-9&-]{1,}", case_text or "")}
    low = (case_text or "").lower()
    scored = []
    for i, (head, body) in enumerate(sections(text)):
        m = re.search(r"^Triggers:\s*(.+)$", body, re.M)
        if not m:
            continue
        hits = sum(1 for t in (x.strip().lower() for x in m.group(1).split(",")) if t and (
            (" " in t and t in low) or t in want))
        if hits:
            scored.append((-hits, i, re.sub(r"^Triggers:.*\n?", "", body, count=1, flags=re.M).strip()))
    picked, used = [], 0
    for _, i, body in sorted(scored):
        if used + len(body) > limit:
            continue
        picked.append((i, body))
        used += len(body)
    return "\n\n".join(b for _, b in sorted(picked))


def core_checklists(case_text: str, limit: int = 3000) -> str:
    """The checklists for this case, or "" when off (TESTER_CHECKLISTS=0) or the file is missing."""
    import os
    from pathlib import Path
    if os.environ.get("TESTER_CHECKLISTS", "1").strip().lower() in ("0", "false", "no", "off"):
        return ""
    try:
        text = (Path(__file__).resolve().parents[1] / "core" / "qa-checklists.md").read_text()
    except OSError:
        return ""
    return checklists(text, case_text, limit)
