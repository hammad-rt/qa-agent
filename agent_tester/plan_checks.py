"""Deterministic plan validation before the approval gate (tech spec section 5)."""
from __future__ import annotations

import re

from .models import CaseType, Step, TestPlan


def check_plan(plan: TestPlan, pack=None) -> list[str]:
    issues: list[str] = []
    ids = {c.id for c in plan.cases}

    # dependencies exist and have no cycles
    graph = {c.id: [d for d in c.depends_on] for c in plan.cases}
    for c in plan.cases:
        for d in c.depends_on:
            if d not in ids:
                issues.append(f"{c.id}: depends on unknown case {d}")
    state: dict[str, int] = {}

    def visit(n, path):
        if state.get(n) == 1:
            issues.append(f"dependency cycle: {' -> '.join(path + [n])}")
            return
        if state.get(n) == 2:
            return
        state[n] = 1
        for m in graph.get(n, []):
            if m in graph:
                visit(m, path + [n])
        state[n] = 2

    for n in graph:
        visit(n, [])

    for c in plan.cases:
        for i, s in enumerate(c.steps):
            if plan.env == "prod" and s.changes_data and not s.needs_approval:
                issues.append(f"{c.id} step {i+1}: changes prod data without approval")
            if (s.changes_data or s.costs_money) and not (s.needs_approval or s.action_type):
                issues.append(f"{c.id} step {i+1}: changes data/money but has no approval or action type")
            if s.inferred and not (s.inferred_reason and s.inferred_source):
                issues.append(f"{c.id} step {i+1}: inferred step without reason and source")
        if c.type == CaseType.ADMIN_CONFIG and not _restored_later(plan, c):
            issues.append(f"{c.id}: admin case has no restore step (in it or in a later case)")
        if c.generated and not c.skip_reason and not c.expected.strip() and not c.open_question:
            issues.append(f"{c.id}: generated case has no expected result and no question for the user")
        if c.generated and c.expected.strip() and not c.expected_source:
            issues.append(f"{c.id}: generated case does not say where its expected result comes from")
        if c.type == CaseType.NOT_UI and not c.skip_reason:
            issues.append(f"{c.id}: non-UI case needs a skip_reason")

    # irreversible steps last on each record, across the whole run order
    order = execution_order(plan) if not any("cycle" in i for i in issues) else [c.id for c in plan.cases]
    by_id = {c.id: c for c in plan.cases}
    seq = [(cid, i, s) for cid in order for i, s in enumerate(by_id[cid].steps)]
    for k, (cid, i, s) in enumerate(seq):
        if s.irreversible and s.record:
            later = [(c2, j) for c2, j, s2 in seq[k + 1:] if s2.record == s.record]
            if later:
                c2, j = later[0]
                issues.append(f"{cid} step {i+1}: irreversible on {s.record} but {c2} step {j+1} uses it later (use a fresh record or reorder)")

    if pack is not None:
        for c in plan.cases:
            for i, s in enumerate(c.steps):
                named = actionable_apps_in_text(s.text, pack)
                if len(named) > 1:
                    issues.append(
                        f"{c.id} step {i+1}: names more than one app ({', '.join(named)}); "
                        "split it so each surface is its own step")

    for r in plan.requirements:
        if r.status != "resolved" and not r.question:
            issues.append(f"requirement {r.key}: not resolved and no question for the user")
    return issues


def _restored_later(plan: TestPlan, case) -> bool:
    try:
        order = execution_order(plan)
    except RecursionError:
        order = [c.id for c in plan.cases]
    by_id = {c.id: c for c in plan.cases}
    later = order[order.index(case.id):] if case.id in order else [case.id]
    return any(s.restores for cid in later for s in by_id[cid].steps)


def autofix(plan: TestPlan, preapprovable: list[str] | None = None, pack=None) -> TestPlan:
    """Fixed-code repairs the planner often misses:
    - settings changed but never restored: one labelled restore step after the last case that changes settings;
    - pre-approvals limited to what the pack allows (always-ask / prod-blocked actions stay out)."""
    plan = plan.model_copy(deep=True)
    if preapprovable is not None:
        plan.preapprovable_actions = [a for a in plan.preapprovable_actions if a in preapprovable]
    order = execution_order(plan)
    by_id = {c.id: c for c in plan.cases}
    changers = [cid for cid in order
                if by_id[cid].type == CaseType.ADMIN_CONFIG or any(s.action_type == "change_settings" for s in by_id[cid].steps)]
    if changers and not any(s.restores for cid in order[order.index(changers[0]):] for s in by_id[cid].steps):
        last = by_id[changers[-1]]
        apps = [s.app for cid in changers for s in by_id[cid].steps if s.changes_data and s.app not in ("none", "redmine")]
        app = apps[-1] if apps else (last.steps[-1].app if last.steps else "none")
        last.steps.append(Step(
            text="Put every setting changed in this run back to its recorded original value, re-read it and call record_restored",
            app=app, changes_data=True, action_type="change_settings", restores=True, inferred=True,
            inferred_reason="settings changed by the run must be restored", inferred_source="core rule"))
    return split_multi_app_steps(plan, pack)


def execution_order(plan: TestPlan) -> list[str]:
    """Topological order that keeps the planner's order where possible."""
    done, out = set(), []
    by_id = {c.id: c for c in plan.cases}

    def add(cid, guard=()):
        if cid in done or cid in guard or cid not in by_id:
            return
        for d in by_id[cid].depends_on:
            add(d, guard + (cid,))
        done.add(cid)
        out.append(cid)

    for c in plan.cases:
        add(c.id)
    return out


# --- Multi-app steps ---------------------------------------------------------
# Pack-driven: app keys, labels and aliases come from pack.apps. Core never
# hard-codes a product name. A step whose text names more than one pack app is
# split into one step per app (in the order named) so each surface gets its own
# tester turn.

_PARENS = re.compile(r"\(([^)]+)\)")
_CONJ = re.compile(r"(?i)^\s*(?:,|/|&|and|or|plus|then)\s+(?:(?:on|in|the)\s+)?$")
_TRAIL = re.compile(r"\s+[A-Za-z][\w\-]*")
_CONJ_WORD = re.compile(r"(?i)^(and|or|plus|then|on|in|the|with|vs|versus)$")
# A mention is a passing reference (not a surface to visit) when it follows one of these.
_REF_PREFIX = re.compile(
    r"(?i)(?:as\s+(?:set|configured|shown|displayed|defined|recorded|"
    r"saved|entered|listed|specified|written|provided)|"
    r"according\s+to|copied\s+from|taken\s+from|pulled\s+from|"
    r"same\s+as(?:\s+(?:in|on|the))*|like(?:\s+(?:in|on))?)\s+"
    r"(?:(?:in|on|from|the)\s+)*$"
)
# Same phrases, but at the start of the leftover text so a trailing-word
# swallow (meant for "CRM Detail") does not eat "as set in ...".
_REF_START = re.compile(
    r"(?i)\s*(?:as\s+(?:set|configured|shown|displayed|defined|recorded|"
    r"saved|entered|listed|specified|written|provided)|"
    r"according\s+to|copied\s+from|taken\s+from|pulled\s+from|"
    r"same\s+as|like(?:\s+(?:in|on))?)\b"
)


def pack_apps(pack) -> dict:
    """App key -> spec dict from a Pack, a namespace with .apps, or a raw apps mapping."""
    if pack is None:
        return {}
    apps = getattr(pack, "apps", None)
    if callable(apps):
        apps = apps()
    if isinstance(apps, dict) and apps:
        return apps
    cfg = getattr(pack, "config", None)
    if isinstance(cfg, dict) and cfg.get("apps"):
        return cfg["apps"]
    if isinstance(pack, dict):
        return pack.get("apps") or pack
    return {}


def app_phrases(key: str, spec) -> list[str]:
    """Unique phrases that refer to this app, longest first, from key / label / aliases."""
    spec = spec if isinstance(spec, dict) else {}
    phrases = [key]
    label = str(spec.get("label") or "").strip()
    if label:
        phrases.append(label)
        phrases.extend(p.strip() for p in _PARENS.findall(label) if p.strip())
        stripped = " ".join(_PARENS.sub(" ", label).split())
        if stripped:
            phrases.append(stripped)
    aliases = spec.get("aliases") or []
    if isinstance(aliases, str):
        aliases = [aliases]
    phrases.extend(str(a).strip() for a in aliases if a)
    out, seen = [], set()
    for p in phrases:
        p = " ".join(str(p).split())
        if len(p) < 2:
            continue
        k = p.lower()
        if k not in seen:
            seen.add(k)
            out.append(p)
    out.sort(key=len, reverse=True)
    return out


def _mention_index(pack):
    items = []
    for key, spec in pack_apps(pack).items():
        for ph in app_phrases(key, spec):
            items.append((ph, key))
    if not items:
        return None, {}
    items.sort(key=lambda x: len(x[0]), reverse=True)
    lookup = {ph.lower(): key for ph, key in items}
    alt = "|".join(re.escape(ph) for ph, _ in items)
    pat = re.compile(rf"(?i)(?<!\w)(?:{alt})(?!\w)")
    return pat, lookup


def _mentions(text: str, pack) -> list[tuple[int, int, str, str]]:
    pat, lookup = _mention_index(pack)
    if not pat or not text:
        return []
    found = []
    for m in pat.finditer(text):
        app = lookup.get(m.group(0).lower())
        if not app:
            continue
        end = m.end()
        while True:
            trail = _TRAIL.match(text, end)
            if not trail:
                break
            if _REF_START.match(text, end):
                break
            word = trail.group(0).strip()
            if _CONJ_WORD.match(word) or lookup.get(word.lower()) or pat.match(text, trail.start()):
                break
            # Don't swallow a following app mention (pattern may start after spaces).
            skip = trail.start()
            while skip < len(text) and text[skip].isspace():
                skip += 1
            if skip < len(text) and pat.match(text, skip):
                break
            end = trail.end()
        found.append((m.start(), end, app, text[m.start():end]))
    cleaned = []
    for span in found:
        if cleaned and span[0] < cleaned[-1][1]:
            continue
        cleaned.append(span)
    return cleaned


def _is_passing(text: str, start: int) -> bool:
    """True when the mention at start is a reference such as 'as set in CRM', not a surface to visit."""
    return bool(_REF_PREFIX.search(text[:start]))


def named_apps_in_text(text: str, pack) -> list[str]:
    """Pack app keys mentioned in text, in the order they appear, each once."""
    out, seen = [], set()
    for _, _, app, _ in _mentions(text or "", pack):
        if app not in seen:
            seen.add(app)
            out.append(app)
    return out


def actionable_apps_in_text(text: str, pack) -> list[str]:
    """Pack app keys named as surfaces to visit, in order, each once.

    Passing references such as 'as set in CRM' are ignored so a portal-only step
    is not split just because it cites the other app.
    """
    out, seen = [], set()
    for start, _, app, _ in _mentions(text or "", pack):
        if _is_passing(text or "", start):
            continue
        if app not in seen:
            seen.add(app)
            out.append(app)
    return out


def _groups(mentions, text: str):
    if not mentions:
        return []
    groups = [[mentions[0]]]
    for span in mentions[1:]:
        prev = groups[-1][-1]
        mid = text[prev[1]:span[0]]
        if _CONJ.fullmatch(mid):
            groups[-1].append(span)
        else:
            groups.append([span])
    return groups


def _tidy(text: str) -> str:
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" +([,.;:])", r"\1", text)
    text = re.sub(r"(?i)\s+(and|or|plus|then|with)\s*([,.;:]?)$", r"\2", text)
    text = re.sub(r"(?i)\s+(and|or|plus|then)\s+(on|in)\s*([,.;:]?)$", r"\3", text)
    return text.strip(" ,;/&")


def text_for_app(text: str, app: str, pack) -> str:
    """Rewrite a mixed step so it only names this app, keeping the original wording where possible.

    Passing references to other apps (for example 'as set in CRM') are left in place.
    """
    mentions = _mentions(text, pack)
    if not mentions:
        return text
    replacements = []
    for g in _groups(mentions, text):
        start, end = g[0][0], g[-1][1]
        if not any(not _is_passing(text, s[0]) for s in g):
            continue  # the whole group is a passing reference; keep it
        mine = next((s[3] for s in g if s[2] == app and not _is_passing(text, s[0])), None)
        if mine is not None:
            replacements.append((start, end, mine))
        else:
            replacements.append((start, end, ""))
    out = text
    for start, end, piece in reversed(replacements):
        out = out[:start] + piece + out[end:]
    return _tidy(out) or _tidy(text) or text


def apps_for_step(step: Step, pack) -> list[str]:
    """Apps this step should visit, in named order. Passing references do not count."""
    return actionable_apps_in_text(step.text, pack)


def split_multi_app_steps(plan: TestPlan, pack=None, skip_case_ids=None) -> TestPlan:
    """Replace any step that names two or more pack apps with one step per app, in the order named.

    Cases in skip_case_ids are left unchanged (resume of a run that already has results
    for those cases, so step numbers in the log and the report stay aligned).
    """
    if pack is None or not pack_apps(pack):
        return plan
    skip = set(skip_case_ids or ())
    plan = plan.model_copy(deep=True)
    for case in plan.cases:
        if case.id in skip:
            continue
        new_steps = []
        for step in case.steps:
            apps = apps_for_step(step, pack)
            if len(apps) < 2:
                new_steps.append(step)
                continue
            for i, app in enumerate(apps):
                data = step.model_dump()
                data["app"] = app
                data["text"] = text_for_app(step.text, app, pack)
                if i > 0:
                    data["inferred"] = True
                    data["inferred_reason"] = "step names two apps"
                    data["inferred_source"] = "plan check"
                new_steps.append(Step.model_validate(data))
        case.steps = new_steps
    return plan


