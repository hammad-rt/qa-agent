"""Compact the tester's older turns once the prompt is large, without losing anything.

What it does, only above a token threshold (default 40,000 of the model's 65,536):
- long older model notes and older non-browser tool results are replaced in the request by a one-line stub that
  names an id; the full original text is written first to runs/<run>/history_archive/<case>.jsonl,
- older page reads that prune_history already drops get the same kind of stub with an id,
- the model can call recall_history(id) to read any original back in full (or search by words),
- the case ledger (case_ledger.py) carries the facts: steps, values, notes, errors, evidence, current URL.

It edits only the request the model sees. state.json, trace.jsonl, the action log, values, evidence and reports are
never touched, and the first message (the brief), the last TESTER_KEEP_RECENT_EVENTS messages, the instructions and
the tool list are left exactly as they are, so vLLM's prefix cache keeps matching up to the newest stubbed message.
Once the threshold has been crossed in a session, older messages stay stubbed (no flip-flopping).

Flags: TESTER_COMPACT (default on; needs TESTER_CASE_LEDGER), TESTER_COMPACT_THRESHOLD_TOKENS (40000),
TESTER_KEEP_RECENT_EVENTS (12), TESTER_CHARS_PER_TOKEN (3.5, the estimate used for the threshold).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

from . import case_ledger as CL

MIN_CHARS = 400            # shorter results/notes are not worth a stub
RECALL_CHARS = 12000       # one recall_history call returns at most this much; offset reads the rest
PAGE_STUB = "[older page read removed to save space; take a new browser_snapshot if you need the page"
RESULT_STUB = "[earlier tool result shortened to save space"
NOTE_STUB = "[an earlier note of yours was shortened to save space"


def _flag(name: str, default: str = "1") -> bool:
    return os.environ.get(name, default).strip().lower() not in ("0", "false", "no", "off")


def enabled() -> bool:
    return _flag("TESTER_COMPACT") and CL.enabled()


def _int(name: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(name, default)))
    except ValueError:
        return default


def threshold_tokens() -> int:
    return _int("TESTER_COMPACT_THRESHOLD_TOKENS", 40000)


def keep_recent() -> int:
    return _int("TESTER_KEEP_RECENT_EVENTS", 12)


def chars_per_token() -> float:
    try:
        return max(1.0, float(os.environ.get("TESTER_CHARS_PER_TOKEN", "3.5")))
    except ValueError:
        return 3.5


def _digest(text: str) -> str:
    return hashlib.sha1(text.encode()).hexdigest()[:8]


def response_text(resp) -> str:
    """The text of a tool response: the plain string when there is one, else its JSON."""
    if isinstance(resp, dict) and set(resp) == {"result"} and isinstance(resp["result"], str):
        return resp["result"]
    try:
        return json.dumps(resp, default=str)
    except (TypeError, ValueError):
        return str(resp)


def estimate_tokens(llm_request, extra_chars: int = 0) -> int:
    """Characters / TESTER_CHARS_PER_TOKEN over instructions, tool schemas and every message. An estimate on
    purpose: it needs no tokenizer download and no call to the model server."""
    n = extra_chars
    cfg = getattr(llm_request, "config", None)
    si = getattr(cfg, "system_instruction", None)
    n += len(si if isinstance(si, str) else json.dumps(si, default=str)) if si else 0
    for tool in (getattr(cfg, "tools", None) or []):
        try:
            n += len(tool.model_dump_json(exclude_none=True))
        except Exception:  # noqa: BLE001
            n += len(str(tool))
    for c in getattr(llm_request, "contents", None) or []:
        for p in getattr(c, "parts", None) or []:
            if getattr(p, "text", None):
                n += len(p.text)
            fc, fr = getattr(p, "function_call", None), getattr(p, "function_response", None)
            if fc is not None:
                n += len(json.dumps({"name": fc.name, "args": dict(fc.args or {})}, default=str))
            if fr is not None:
                n += len(response_text(fr.response))
    return int(n / chars_per_token())


class Archive:
    """Full originals of everything shortened in the request, one JSONL file per case, append-only."""

    def __init__(self, run_dir, case_id: str):
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(case_id)) or "case"
        self.path = Path(run_dir) / "history_archive" / f"{safe}.jsonl"
        self._ids: set[str] | None = None

    def _load(self) -> set[str]:
        if self._ids is None:
            self._ids = set(r["id"] for r in self.rows())
        return self._ids

    def rows(self) -> list[dict]:
        out = []
        try:
            for line in self.path.read_text().splitlines():
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
        except OSError:
            pass
        return out

    def put(self, kind: str, name: str, text: str) -> str:
        """Save the original (secrets masked like everything else that is stored) and return its id."""
        from ..redact import redact, scrub_secrets
        text = scrub_secrets(redact(text))
        rid = {"page": "p", "result": "r", "note": "m"}.get(kind, "x") + _digest(text)
        if rid not in self._load():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a") as f:
                f.write(json.dumps({"id": rid, "kind": kind, "name": name, "chars": len(text), "text": text}) + "\n")
            self._ids.add(rid)
        return rid

    def get(self, rid: str) -> dict | None:
        return next((r for r in self.rows() if r["id"] == rid), None)


def recall(archive: Archive, id: str = "", query: str = "", offset: int = 0) -> dict:
    """What the model gets back from recall_history: the original by id, or the best matches for some words."""
    rid = re.sub(r"[^A-Za-z0-9]", "", str(id or "").replace("recall_history", ""))
    if rid:
        r = archive.get(rid)
        if not r:
            return {"error": f"no saved text with id {rid}; ids look like p1a2b3c4d (see the shortened messages)"}
        off = max(0, int(offset or 0))
        text = r["text"][off: off + RECALL_CHARS]
        end = off + len(text)
        out = {"id": rid, "kind": r["kind"], "tool": r["name"], "chars": r["chars"], "offset": off, "text": text}
        if end < r["chars"]:
            out["more"] = f"{r['chars'] - end} more characters: call recall_history(id=\"{rid}\", offset={end})"
        return out
    words = {w for w in re.findall(r"[a-z0-9]{3,}", str(query or "").lower())}
    if not words:
        return {"error": "give an id (e.g. p1a2b3c4d) or some words to search for"}
    scored = []
    for r in archive.rows():
        hits = len(words & set(re.findall(r"[a-z0-9]{3,}", r["text"].lower())))
        if hits:
            scored.append((-hits, r))
    scored.sort(key=lambda t: t[0])
    return {"matches": [{"id": r["id"], "kind": r["kind"], "tool": r["name"], "chars": r["chars"],
                         "preview": " ".join(r["text"].split())[:200]} for _, r in scored[:5]],
            "next": "call recall_history(id=...) with an id above for the full text"}


def page_stub(rid: str) -> str:
    return f"{PAGE_STUB}; recall_history(\"{rid}\") returns it in full]"


def _is_stub(text) -> bool:
    return isinstance(text, str) and text.startswith(("[older page read removed", RESULT_STUB, NOTE_STUB))


def _candidates(contents, keep: int):
    """(part, kind, name) for the older long model notes and non-browser results. The first message (the brief)
    and the last `keep` messages are never candidates."""
    older = contents[1: max(1, len(contents) - keep)] if len(contents) > keep + 1 else []
    for c in older:
        role = getattr(c, "role", None)
        for p in getattr(c, "parts", None) or []:
            fr = getattr(p, "function_response", None)
            if fr is not None:
                name = getattr(fr, "name", "") or ""
                text = response_text(fr.response)
                if not name.startswith("browser_") and not _is_stub(text) and len(text) >= MIN_CHARS:
                    yield p, "result", name
            elif role == "model" and getattr(p, "text", None) and not _is_stub(p.text) and len(p.text) >= MIN_CHARS \
                    and not getattr(p, "function_call", None):
                yield p, "note", "model"


def compact(contents, archive: Archive, keep: int) -> list[dict]:
    """Stub every older long note/result in `contents` (in place), saving the originals first. Returns what was
    shortened: [{id, kind, name, chars}]. Deterministic: the same text always gets the same id and stub."""
    done = []
    for p, kind, name in list(_candidates(contents, keep)):
        if kind == "result":
            text = response_text(p.function_response.response)
            rid = archive.put("result", name, text)
            stub = (f"{RESULT_STUB} ({len(text)} characters); recall_history(\"{rid}\") returns it in full]")
            p.function_response.response = {"result": stub}
        else:
            text = p.text
            rid = archive.put("note", name, text)
            stub = f"{NOTE_STUB} ({len(text)} characters); recall_history(\"{rid}\") returns it in full]"
            p.text = stub
        done.append({"id": rid, "kind": kind, "name": name, "chars": len(text), "stub": stub})
    return done


def prune_pages(contents, keep: int, archive: Archive) -> int:
    """Like tester.prune_history, but each dropped page read is saved first and its stub names an id, so
    recall_history can return the page as it was. Returns how many were dropped."""
    refs = []
    for c in contents:
        for p in (getattr(c, "parts", None) or []):
            fr = getattr(p, "function_response", None)
            if fr is not None and (getattr(fr, "name", "") or "").startswith("browser_"):
                refs.append(fr)
    dropped = 0
    for fr in refs[:-keep] if keep > 0 else refs:
        text = response_text(fr.response)
        if text.startswith(PAGE_STUB[:24]) or text.startswith(DROPPED_PLAIN):
            continue
        if len(text) < MIN_CHARS:                    # nothing worth saving: the plain one-liner as before
            fr.response = {"result": DROPPED_PLAIN}
        else:
            fr.response = {"result": page_stub(archive.put("page", fr.name, text))}
        dropped += 1
    return dropped


DROPPED_PLAIN = PAGE_STUB + "]"
