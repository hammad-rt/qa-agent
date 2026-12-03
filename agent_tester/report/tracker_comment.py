"""One plain-text results comment for a tracker issue, built from the run folder only and redacted."""
from __future__ import annotations

from collections import Counter

from .. import redact
from . import bug_drafts as B
from .. import case_queue as CQ

ORDER = ("PASS", "FAIL", "PARTIAL", "BLOCKED", "NOT VERIFIED", "NOT VERIFIED (cache)", "NOT TESTED", "SKIPPED", "AGENT INCOMPLETE")


def results_comment(state, max_cases: int = 60) -> str:
    plan = state.plan
    results = state.data.get("results") or {}
    titles = {c.id: c.title for c in (plan.cases if plan else [])}
    counts = Counter(r.get("verdict", "?") for r in results.values())
    head = [f"QA agent results for {plan.task_id if plan else '?'}"
            f" (environment: {state.data.get('env') or (plan.env if plan else '?')}, run {state.dir.name})"]
    summary = ", ".join(f"{counts[v]} {v}" for v in ORDER if counts.get(v))
    others = ", ".join(f"{n} {v}" for v, n in counts.items() if v not in ORDER)
    head.append(f"{len(results)} case(s): " + (", ".join(x for x in (summary, others) if x) or "none run yet"))
    lines = ["", "Cases:"]
    for cid, r in list(results.items())[:max_cases]:
        line = f"- {cid} {titles.get(cid, '')}: {r.get('verdict', '?')}".replace("  ", " ")
        tried = CQ.attempts_line(state, cid)
        if tried:
            n = len([a for a in CQ.attempts_for(state, cid) if a.get("verdict")])
            line += f" (attempt {n} of {n}; {tried})" + (f" {CQ.flaky_note(state, cid)}" if CQ.flaky(state, cid) else "")
        if r.get("verdict") != "PASS" and (r.get("actual") or r.get("note")):
            line += f" ({(r.get('actual') or r.get('note') or '').strip()[:200]})"
        lines.append(line)
    if len(results) > max_cases:
        lines.append(f"- ... {len(results) - max_cases} more in the run report")
    drafts = B.load(state.dir)
    if drafts["drafts"] or drafts["still_present"]:
        lines += ["", "Possible bugs (drafts, not filed):"]
        lines += [f"- [{d['severity']}] {d['title']}" for d in drafts["drafts"]]
        lines += [f"- known bug {b['n']} still present ({', '.join(b['cases'])})" for b in drafts["still_present"]]
    return redact.for_user("\n".join(head + lines))
