"""Rules for what may be saved as a lesson, and how a saved lesson is tied to the run that proved it.

App-agnostic: no pack names, hosts or accounts here.
  * refuse_reason(): credential, host, e-mail and record-id shapes are never saved (learned.md, memory,
    learned_logins.json).
  * align_path(): a turn's actions split per plan step; only the clean steps before the first divergence
    are kept (a stuck or detouring stretch never becomes a route).
  * provenance / tags: every saved line says which run, ticket, environment label and deploy check it came from.
  * contradicts(): two lessons about the same thing that say opposite things; the newer confirmed one may
    retire the older only when both were seen on the same environment label and deploy check.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date

# ---- 1. what must never be saved ------------------------------------------------------------------------
_TLD = r"(?:com|net|org|io|dev|biz|info|local|internal|example|localhost|cloud|pk|ke)"
_SHAPES = [
    ("an e-mail address", re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")),
    ("a URL with a host", re.compile(r"\b(?:https?|ftp)://[^\s/'\"<>]+", re.I)),
    ("a host name", re.compile(rf"\b(?:[a-z0-9-]+\.)+{_TLD}\b(?::\d+)?", re.I)),
    ("an IP address or host:port", re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b|\blocalhost:\d+\b", re.I)),
    ("a record or order number", re.compile(r"\b[A-Z]{1,3}\d{3,}\b")),
    ("a credential", re.compile(r"(?:pass(?:word|wd)?|pwd|secret|api[_-]?key|token|bearer|authorization)\s*[:=]\s*(?=\S*[\d!@#$%^&*_-])\S{6,}", re.I)),
    ("a credential", re.compile(r"\b(?:sk|pk|ghp|gho|xox[bap])[-_][A-Za-z0-9_-]{12,}")),
    ("a long secret-like string", re.compile(r"\b(?=[A-Za-z0-9+/_-]*\d)(?=[A-Za-z0-9+/_-]*[A-Za-z])[A-Za-z0-9+/_-]{32,}\b")),
]


def refuse_reason(text: str) -> str | None:
    """Why this text must not be saved (None = fine). Checks shapes, never knows the real secrets."""
    t = text or ""
    for why, rx in _SHAPES:
        if rx.search(t):
            return why
    return None


# ---- 2. key words, tags, provenance ---------------------------------------------------------------------
_STOP = {"the", "and", "for", "with", "that", "this", "from", "then", "when", "are", "was", "not", "but", "into",
         "page", "step", "check", "open", "click", "button", "link", "order", "verify", "see", "its", "has", "have"}


def key_words(texts, limit: int | None = None) -> list[str]:
    seen: list[str] = []
    for t in ([texts] if isinstance(texts, str) else list(texts or [])):
        for w in re.split(r"[^a-z0-9]+", (t or "").lower()):
            if len(w) > 2 and w not in _STOP and not w.isdigit() and w not in seen:
                seen.append(w)
    return seen[:limit] if limit else seen


def overlap(a, b) -> float:
    """Shared share of the smaller word set (a stored tag keeps only ~12 words, so Jaccard would undershoot)."""
    x, y = set(a), set(b)
    return len(x & y) / min(len(x), len(y)) if x and y else 0.0


_TAG = re.compile(r"\s*\[(steps|reached|env|deploy|run|ticket|retired|conflict): ([^\]]*)\]")


def strip_tags(line: str) -> str:
    return _TAG.sub("", line or "")


def parse_tags(line: str) -> dict[str, str]:
    return {k: v for k, v in _TAG.findall(line or "")}


def provenance(state, case_id: str | None = None) -> dict:
    """Run, ticket, environment label (staging/preprod/...: never a host) and deploy check, read from run state."""
    d = getattr(state, "data", None) or {}
    plan = d.get("plan") or {}
    run = getattr(getattr(state, "dir", None), "name", "") or ""
    deploy = "unknown"
    pf = d.get("preflight") or {}
    fs = [f for f in (pf.get("findings") or []) if f.get("kind") == "deploy"]
    if fs:
        deploy = "confirmed" if all(f.get("severity") == "ok" for f in fs) else "unconfirmed"
    cache = (d.get("results") or {}).get(case_id or "", {}) if case_id else {}
    if str((cache or {}).get("verdict", "")).startswith("NOT VERIFIED (cache)"):
        deploy = "unconfirmed"
    return {"run": run, "ticket": str(plan.get("task_id") or ""), "env": str(plan.get("env") or "unknown"),
            "deploy": deploy, "date": date.today().isoformat()}


def tag_string(prov: dict | None, steps: list[str] | None = None, reached: tuple[int, int] | None = None) -> str:
    out = []
    if steps:
        out.append(f"[steps: {' '.join(key_words(steps, 12))}]")
    if reached:
        out.append(f"[reached: {reached[0]}/{reached[1]}]")
    if prov:
        for k in ("env", "deploy", "run", "ticket"):
            if prov.get(k):
                out.append(f"[{k}: {prov[k]}]")
    return " ".join(out)


def same_conditions(a: dict, b: dict) -> bool:
    """Both items were seen on the same environment label and deploy check, and neither is unknown."""
    ea, eb, da, db = a.get("env"), b.get("env"), a.get("deploy"), b.get("deploy")
    if not ea or not eb or ea == "unknown" or eb == "unknown":
        return False
    return ea == eb and da == db and da in ("confirmed", "unconfirmed") and db in ("confirmed", "unconfirmed")


# ---- 3. contradicting lessons ---------------------------------------------------------------------------
_NEG = re.compile(r"\b(?:not|no|never|cannot|can't|doesn't|does not|without|none|isn't|only after)\b", re.I)
_OPPOSITES = [("live", "reload"), ("accepts", "rejects"), ("enabled", "disabled"), ("editable", "read-only"),
              ("shows", "hides"), ("allowed", "blocked"), ("updates", "stays"), ("visible", "hidden"),
              ("before", "after")]


def contradicts(a: str, b: str) -> bool:
    """Same subject (high word overlap) with opposite polarity: a negation on one side only, or an opposite
    pair split between them. Deliberately cautious: when unsure it says no, and nothing is retired."""
    wa, wb = key_words(strip_tags(a)), key_words(strip_tags(b))
    if overlap(wa, wb) < 0.5 or strip_tags(a).strip() == strip_tags(b).strip():
        return False
    la, lb = strip_tags(a).lower(), strip_tags(b).lower()
    if bool(_NEG.search(la)) != bool(_NEG.search(lb)):
        return True
    return any((x in la and y in lb and x not in lb and y not in la) or (y in la and x in lb and y not in lb and x not in la)
              for x, y in _OPPOSITES)


# ---- 4. a turn's path, cut where it diverged -------------------------------------------------------------
_DIRTY_OUTCOMES = {"stop", "explore", "404", "xsrf"}


@dataclass
class Aligned:
    actions: list[dict] = field(default_factory=list)     # actions of the clean steps only
    reached: int = 0                                      # clean steps counted from the first of the turn
    total: int = 0
    diverged_at: int | None = None                        # 1-based plan step number of the first unclean step
    why: str = ""                                         # built by code, kept in the run only

    @property
    def full(self) -> bool:
        return self.total > 0 and self.reached == self.total and self.diverged_at is None


def _dirty(a: dict) -> str:
    out = str(a.get("outcome") or "ok")
    if a.get("tool") == "explore" or out == "explore":
        return "explored because the path was unclear"
    if out in _DIRTY_OUTCOMES:
        return {"stop": "the loop guard stopped it", "404": "a page was not found", "xsrf": "an XSRF page appeared"}.get(out, out)
    if a.get("approval") == "denied":
        return "an action was denied (wrong app or not allowed)"
    if out != "ok" and not out.startswith("ok") and not out.startswith("user guidance"):
        return "an action returned an error"
    return ""


def align_path(step_numbers: list[int], acts: list[dict]) -> Aligned:
    """Split a turn's actions at its mark_step rows (actions for step k run up to and including mark_step(k);
    plan_step on the rows is off by one, so it is not used). A step is clean when it was marked done without a
    deviation or inference and none of its actions were a stop, explore, error, not-found, XSRF or denial.
    Keeps the actions of the clean steps before the first unclean one."""
    res = Aligned(total=len(step_numbers))
    seg: list[dict] = []
    marks: dict[int, tuple[list[dict], dict]] = {}
    for a in acts:
        seg.append(a)
        if a.get("tool") == "mark_step":
            n = (a.get("args") or {}).get("n")
            if isinstance(n, int) and n not in marks:
                marks[n] = (seg, a)
            seg = []
    tail = seg
    kept: list[dict] = []
    for n in step_numbers:
        if n not in marks:
            res.diverged_at = n
            res.why = "step not reached before the turn ended" + (f" ({_dirty_first(tail)})" if _dirty_first(tail) else "")
            break
        sgm, row = marks[n]
        bad = row.get("deviation") or row.get("inferred")
        why = "marked with a deviation or inferred" if bad else _dirty_first(sgm)
        if why:
            res.diverged_at, res.why = n, why
            break
        kept += [a for a in sgm if a.get("tool") != "mark_step"]
        res.reached += 1
    res.actions = kept
    return res


def _dirty_first(acts: list[dict]) -> str:
    for a in acts:
        w = _dirty(a)
        if w:
            return w
    return ""
