"""The plan as the web UI shows it at the plan gate: one entry per test case, in a fixed, bounded shape.

The run's state.json holds the drafted plan as plan_draft from the moment it is drafted (so the cards show while the
requirement questions are open and at the approval gate), and as plan once the questions are answered. The page should
not depend on every field of a model-drafted plan being the right type. This turns the plan into plain lists and
strings (text capped, wrong types dropped) and leaves out anything that is not meant to be read at the gate. It is
app-agnostic: it never looks at what an app, a record or an environment is, and it carries no credentials.
"""
from __future__ import annotations

MAX_CASES = 200
MAX_STEPS = 200
MAX_ITEMS = 50
MAX_TEXT = 2000
STEP_FLAGS = ("inferred", "changes_data", "costs_money", "irreversible", "needs_approval")


def _txt(v, limit: int = MAX_TEXT) -> str:
    if v is None or isinstance(v, (dict, list, tuple, set)):
        return ""
    s = str(v).strip()
    return s if len(s) <= limit else s[:limit - 1] + "\u2026"


def _texts(v, limit: int = MAX_TEXT) -> list[str]:
    if isinstance(v, (str, int)) and not isinstance(v, bool):
        v = [v]
    if not isinstance(v, (list, tuple)):
        return []
    return [t for t in (_txt(x, limit) for x in v[:MAX_ITEMS]) if t]


def _step(s) -> dict | None:
    if isinstance(s, str):
        s = {"text": s}
    if not isinstance(s, dict):
        return None
    text = _txt(s.get("text"))
    if not text:
        return None
    out = {"text": text, "app": _txt(s.get("app"), 80)}
    out.update({k: True for k in STEP_FLAGS if s.get(k) is True})
    if out.get("inferred") and _txt(s.get("inferred_reason")):
        out["inferred_reason"] = _txt(s.get("inferred_reason"), 400)
    return out


def _case(c) -> dict | None:
    if not isinstance(c, dict) or not _txt(c.get("id"), 80):
        return None
    steps = [x for x in (_step(s) for s in (c.get("steps") if isinstance(c.get("steps"), list) else [])[:MAX_STEPS]) if x]
    out = {"id": _txt(c.get("id"), 80), "title": _txt(c.get("title"), 400) or _txt(c.get("id"), 80),
           "type": _txt(c.get("type"), 40), "steps": steps, "expected": _txt(c.get("expected")),
           "expected_source": _txt(c.get("expected_source"), 400), "open_question": _txt(c.get("open_question"), 600),
           "preconditions": _texts(c.get("preconditions")), "depends_on": _texts(c.get("depends_on"), 80),
           "conflicts": _texts(c.get("conflicts")), "skip_reason": _txt(c.get("skip_reason"), 400),
           "generated": c.get("generated") is True}
    # The plan model has no priority or tags today. A plan that carries them (a pack or a later planner) shows them.
    for k in ("priority", "area"):
        if _txt(c.get(k), 40):
            out[k] = _txt(c.get(k), 40)
    if _texts(c.get("tags"), 40):
        out["tags"] = _texts(c.get("tags"), 40)
    return out


def plan_gate_view(plan) -> dict | None:
    """The drafted plan for the gate card list, or None when there is nothing to list (no plan, or no readable case):
    the page then keeps showing the plain console text only."""
    if not isinstance(plan, dict) or not isinstance(plan.get("cases"), list):
        return None
    cases = [x for x in (_case(c) for c in plan["cases"][:MAX_CASES]) if x]
    if not cases:
        return None
    return {"task": _txt(plan.get("task_id"), 80), "env": _txt(plan.get("env"), 40),
            "generated": plan.get("cases_source") == "generated", "cases": cases, "total": len(plan["cases"]),
            "global_conflicts": _texts(plan.get("global_conflicts")), "data_to_create": _texts(plan.get("data_to_create")),
            "preapprovable_actions": _texts(plan.get("preapprovable_actions"), 80)}


def gate_plan_view(state) -> dict | None:
    """The cards for a run's state.json while it waits at the requirement questions or the plan gate: the newest draft
    (plan_draft), else the saved plan. Read-only: nothing here writes state, and a draft that is not a readable plan
    falls back to the saved plan or to None."""
    if not isinstance(state, dict):
        return None
    return plan_gate_view(state.get("plan_draft")) or plan_gate_view(state.get("plan"))
