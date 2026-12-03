"""The pack's own knowledge base, written by every run: packs/<slug>/learned.md.

Fixed code (not the model) records how a tester actually reached a screen, built from the action log, and what
discovery found. Later cases in the same run and every later run read it back, so a route is found once.
Record ids (order numbers, record= values) are stripped: records change, routes don't."""
from __future__ import annotations

import logging
import re
from datetime import date
from pathlib import Path

from . import lessons

log = logging.getLogger(__name__)

HEADER = ("# What the agent learned\n\nWritten by the agent after each run (routes, recipes, how the app behaves, and where it got stuck).\n"
          "Edit or delete freely; wrong lines are worse than none.\n")
_NAV_TOOLS = {"browser_navigate", "browser_click", "browser_select_option"}


def path_for(pack_root) -> Path | None:
    return Path(pack_root) / "learned.md" if pack_root else None


def scrub(text: str) -> str:
    t = re.sub(r"\[?ref=?[a-z]?\d+\]?", "", text or "")
    t = re.sub(r"(record|id|order_id|invoice_id)=[^&\s]+", r"\1=<id>", t, flags=re.I)
    t = re.sub(r"/\d{2,}(?=/|$|\?)", "/<id>", t)
    t = re.sub(r"\b[A-Z]{1,3}\d{3,}\b", "<a record>", t)
    t = re.sub(r"\b(?=[A-Z0-9-]*\d)(?=[A-Z0-9-]*[A-Z])[A-Z0-9-]{9,}\b|\b\d{7,}\b", "<a number>", t)   # tracking / order numbers
    t = re.sub(r"https?://[^/\s]+", "", t)      # host differs per env; keep the path
    return re.sub(r"\s+", " ", t).strip()


def route_from_actions(actions: list[dict], app: str, limit: int = 8, changes: bool = False) -> list[str]:
    """Navigation the tester did on this app before its first data-changing step, as readable hops.
    With changes=True the whole procedure, data-changing clicks included (a recipe that worked)."""
    hops: list[str] = []
    for a in actions:
        if a.get("app") != app:
            continue
        if a.get("approval") in ("approved", "pre_approved") and not changes:
            break
        tool, args = a.get("tool"), a.get("args") or {}
        if (a.get("outcome") or "ok") != "ok" and not str(a.get("outcome", "")).startswith("ok"):
            continue
        if tool == "browser_navigate" and args.get("url"):
            hop = f"open {scrub(args['url']) or '/'}"
        elif tool == "browser_click" and (args.get("element") or args.get("name")):
            hop = f"click '{scrub(args.get('element') or args.get('name'))}'"
        elif tool == "browser_select_option" and args.get("element"):
            vals = args.get("values")
            hop = f"choose {scrub(', '.join(map(str, vals)))!r} in '{scrub(args['element'])}'" if changes and vals \
                else f"choose in '{scrub(args['element'])}'"
        elif tool == "run_helper" and args.get("name"):
            hop = f"run helper {args['name']}"
        else:
            continue
        if hop and (not hops or hops[-1] != hop):
            hops.append(hop)
    return hops[-limit:]


def _sections(text: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    cur = None
    for line in text.splitlines():
        if line.startswith("## "):
            cur = line[3:].strip()
            out.setdefault(cur, [])
        elif cur and line.startswith("- "):
            out[cur].append(line[2:].strip())
    return out


def _words(s: str) -> set[str]:
    return {w for w in re.split(r"[^a-z0-9]+", (s or "").lower()) if len(w) > 2}


_STUCK = re.compile(r"^\s*(?:stuck|dead[- ]end)\b", re.I)
CONFLICT_NOTE = " (conflicts with another lesson from a different environment or deploy; verify before relying on it)"


def is_stuck_line(line: str) -> bool:
    """Old poisoned lines ("Stuck (loop): ..."): never a recipe, never a reason to skip discovery."""
    return bool(_STUCK.match(line or ""))


def read(pack_root, area: str | None, app: str, title: str = "", steps: list[str] | None = None,
         skipped: list[str] | None = None) -> list[str]:
    """Lines for this area/app. Stuck lines and retired lines are never returned. When `steps` is given, a tagged
    line is used only if its step words overlap the case's by >= 0.5; the others are appended to `skipped`.
    Tags are stripped from what is returned; a line in conflict with another environment's lesson carries a note."""
    p = path_for(pack_root)
    if not p or not p.is_file():
        return []
    want = _words(f"{area or ''} {title}")
    case_kw = lessons.key_words(list(steps or []) + [title]) if steps is not None else None
    out = []
    for key, lines in _sections(p.read_text()).items():
        k_area, _, k_app = key.rpartition(":")
        if k_app != app:
            continue
        if k_area == (area or "general") or (want & _words(k_area)):
            for ln in lines:
                tags = lessons.parse_tags(ln)
                if is_stuck_line(ln) or "retired" in tags:
                    continue
                if case_kw is not None and tags.get("steps") and \
                        lessons.overlap(tags["steps"].split(), case_kw) < 0.5:
                    if skipped is not None:
                        skipped.append(lessons.strip_tags(ln))
                    continue
                clean = lessons.strip_tags(ln)
                out.append(clean + CONFLICT_NOTE if "conflict" in tags else clean)
    return out


_DATE_TAIL = re.compile(r"\s*\(\d{4}-\d\d-\d\d.*?\)$")


def _body(x: str) -> str:
    return _DATE_TAIL.sub("", lessons.strip_tags(x)).strip()


def add(pack_root, area: str | None, app: str, line: str) -> bool:
    """Append one line under '## <area>:<app>'. Skips near-duplicates and anything shaped like a credential, host,
    e-mail or record number (never saved). Returns True if written."""
    p = path_for(pack_root)
    line = (line or "").strip().replace("\n", " ")
    if not p or not line:
        return False
    why = lessons.refuse_reason(line)
    if why:
        log.warning("learned.md: refused to save a line that contains %s", why)
        return False
    text = p.read_text() if p.is_file() else HEADER
    key = f"{area or 'general'}:{app}"
    secs = _sections(text)
    body = _body(line)
    if any(_body(x) == body for x in secs.get(key, [])):
        return False
    text, line = _settle_contradictions(text, secs.get(key, []), line)
    entry = f"- {line}"
    if f"## {key}\n" in text:
        text = text.replace(f"## {key}\n", f"## {key}\n{entry}\n", 1)
    else:
        text = text.rstrip("\n") + f"\n\n## {key}\n{entry}\n"
    p.write_text(text)
    return True


def _settle_contradictions(text: str, existing: list[str], new: str) -> tuple[str, str]:
    """A new Behaviour line that says the opposite of an old one. Both seen on the same environment label and
    deploy check: the old one is retired (tagged, not deleted). Otherwise both are kept and flagged."""
    if not new.startswith(BEHAVIOUR_PREFIX):
        return text, new
    pn = lessons.parse_tags(new)
    for old in existing:
        if not old.startswith(BEHAVIOUR_PREFIX) or "retired" in lessons.parse_tags(old) or not lessons.contradicts(old, new):
            continue
        po = lessons.parse_tags(old)
        if lessons.same_conditions(po, pn):
            text = text.replace(f"- {old}", f"- {old} [retired: replaced by run {pn.get('run', '?')}]", 1)
        else:
            if "conflict" not in po:
                text = text.replace(f"- {old}", f"- {old} [conflict: other environment or deploy]", 1)
            if "conflict" not in lessons.parse_tags(new):
                new = f"{new} [conflict: other environment or deploy]"
    return text, new


def _with_tags(body: str, tags: str) -> str:
    return f"{body} {tags}" if tags else body


def record_route(pack_root, area, app, case_id, verdict, actions, tags: str = "") -> str | None:
    hops = route_from_actions(actions, app)
    if not hops:
        return None
    line = _with_tags("Route: " + " -> ".join(hops), tags) + f" ({date.today().isoformat()}, {case_id} {verdict})"
    return line if add(pack_root, area, app, line) else None


BEHAVIOUR_PREFIX = "Behaviour: "


def record_behaviour(pack_root, area, app, text: str, case_id: str, tags: str = "") -> str | None:
    """How the app reacts (silent rejects, new tabs, values that need a reload). Written next to the routes so
    later cases read it before they start. Record ids are stripped like routes."""
    body = scrub(text)[:600]
    if len(body) < 12:
        return None
    line = _with_tags(f"{BEHAVIOUR_PREFIX}{body}", tags) + f" ({date.today().isoformat()}, {case_id})"
    return line if add(pack_root, area, app, line) else None


def record_recipe(pack_root, area, app, what: str, actions: list[dict], tags: str = "") -> str | None:
    """A procedure that worked end to end (e.g. creating test data), data-changing steps included, so the next
    case or run follows it instead of working it out again."""
    hops = route_from_actions(actions, app, limit=30, changes=True)
    if len(hops) < 2:
        return None
    line = _with_tags(f"Recipe ({scrub(what)}): " + " -> ".join(hops), tags) + f" ({date.today().isoformat()})"
    return line if add(pack_root, area, app, line) else None

def stuck_note(case_id: str, why: str, notes: str, actions: list[dict] | None = None, app: str = "") -> str:
    """What a stuck, looped or blocked turn hit, for THIS RUN only (state.json, a redo reads it as "already
    tried"). It is never written to the pack: a stuck or failed run teaches the pack nothing, so no dead ends
    and no half-routes reach learned.md. Record ids are stripped."""
    hops = route_from_actions(actions or [], app, limit=12, changes=True) if app else []
    tried: list[str] = []
    for a in reversed(actions or []):
        if a.get("tool") == "explore":
            tried = [scrub(str(t)) for t in (a.get("args") or {}).get("tried") or [] if t][:8]
            break
    parts = [f"{case_id}: {scrub(why or 'stopped').strip()[:120]}"]
    if hops:
        parts.append("reached " + " -> ".join(hops[-8:]))
    if tried:
        parts.append("already tried: " + "; ".join(tried))
    note = scrub((notes or "").strip())[:280]
    if note:
        parts.append("note: " + note)
    return ". ".join(parts)
