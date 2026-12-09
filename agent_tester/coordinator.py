"""Fixed-code coordinator: runs one case at a time, hands app turns to testers, sends evidence to the judge.

Testers and the judge are injected callables so this file has no LLM dependency:
  tester(app, brief: dict, state: RunState) -> StepResult
  judge(brief: dict, actions: list[dict], results: list[StepResult], state: RunState) -> CaseResult
"""
from __future__ import annotations

from .reliability import is_retryable

import logging
import re
from datetime import date

from typing import Callable

from .models import CaseResult, PlannedCase, StepResult, TestPlan
from .plan_checks import execution_order
from .run_state import RunState

log = logging.getLogger(__name__)

Tester = Callable[[str, dict, RunState], StepResult]
Judge = Callable[[dict, list, list, RunState], CaseResult]


def model_outage_pause(state, label: str) -> None:
    """The model server dropped: wait for it (LLM_OUTAGE_WAIT, default 300 s) with a visible paused state and a
    heartbeat in the checkpoints. Returns when it answers; if it stays down the run is paused (resumable) and
    RunPaused is raised, instead of the case being marked AGENT INCOMPLETE."""
    import os
    budget = int(float(os.environ.get("LLM_OUTAGE_WAIT", "300") or 0))
    state.checkpoint(f"paused: model server unreachable ({label}); waiting up to {budget}s for it", status="paused")
    last = [0.0]

    def tick(waited, _max):
        if waited - last[0] >= 60:                # one line a minute, not one per probe
            last[0] = waited
            state.checkpoint(f"paused: model server still unreachable after {int(waited)}s ({label})")

    from . import reliability
    if reliability.wait_for_model(on_tick=tick, wake=_outage_guidance_poll(state, label)):
        state.checkpoint(f"model server is back ({label}); continuing", status="running")
        return
    state.checkpoint(f"paused: model server stayed unreachable ({label}); resume the run when it is back", status="paused")
    raise RunPaused(f"the model server stayed unreachable for {budget}s ({label})")


def _outage_guidance_poll(state, label: str):
    """wake() for the outage wait: True when a guidance note arrived that was not there when the wait began. The
    note stays queued (it goes to the first model call after the server is back); it is marked as waiting on the
    model server and the run page gets a line, and the server is probed right away."""
    from . import guidance as G
    run_dir = getattr(state, "dir", None)
    if run_dir is None:
        return None
    seen = {r["id"] for r in G.rows(run_dir)}

    def poll() -> bool:
        new = [r for r in G.rows(run_dir) if r["id"] not in seen]
        if not new:
            return False
        notes = (G.read_state(run_dir).get("notes")) or {}
        for r in new:
            seen.add(r["id"])
            if (notes.get(r["id"]) or {}).get("status") in ("delivered", "applied"):
                continue
            G.mark(state, r["id"], waiting_on="the model server")
        state.checkpoint(f"paused: guidance received while the model server is unreachable ({label}); it goes to "
                         "the first model call after the server is back")
        return True
    return poll


class RunPaused(RuntimeError):
    """LLM or browser kept failing; state is checkpointed and `resume` continues from here."""


def app_turns(case: PlannedCase) -> list[tuple[str, list[int]]]:
    """Group consecutive steps by app: [('portal',[0,1]), ('crm',[2]), ('portal',[3])]."""
    turns: list[tuple[str, list[int]]] = []
    for i, s in enumerate(case.steps):
        app = s.app or "none"
        if turns and turns[-1][0] == app:
            turns[-1][1].append(i)
        else:
            turns.append((app, [i]))
    return turns


def brief_for(plan: TestPlan, case: PlannedCase, steps: list[int], state: RunState) -> dict:
    """What a tester or the judge sees: the case, its steps, values so far. Never another agent's reasoning."""
    return {
        "task_id": plan.task_id, "env": plan.env, "case_id": case.id, "title": case.title,
        "type": case.type.value, "area": case.area, "expected": case.expected, "preconditions": case.preconditions,
        "generated": case.generated, "expected_source": case.expected_source,
        "evidence_required": case.evidence_required, "values_to_record": case.values_to_record,
        "steps": [{"n": i + 1, **case.steps[i].model_dump(mode="json")} for i in steps],
        "values_so_far": {k: v["value"] if isinstance(v, dict) else v for k, v in state.values.items()},
        "requirements": {r.key: {"value": r.value, "secret_env": r.secret_env} for r in plan.requirements},
    }


MAX_CONTINUATIONS = 2


def _maybe_continue(app, brief, sr, state, tester, log_mark):
    """A long flow that ran out of budget while still finishing steps gets a continuation turn with a fresh budget,
    starting from the steps it reached. Not after a loop, not without progress, and never after a turn that already
    changed data (that could repeat the change)."""
    n = 0
    while (sr.limit_hit and not sr.needs_login and not getattr(sr, "loop", False) and sr.steps_done
           and n < MAX_CONTINUATIONS):
        total = len(brief.get("steps") or [])
        if total and len(set(sr.steps_done)) >= total:
            break
        changed = [a for a in state.data["action_log"][log_mark:]
                   if a.get("approval") in ("approved", "pre_approved")]
        if changed:
            break
        n += 1
        done_before = set(sr.steps_done)
        nb = dict(brief)
        nb["continue_from"] = {"steps_done": sorted(done_before), "notes": sr.notes}
        state.checkpoint(f"{brief['case_id']} ({app}) ran out of budget after step(s) {sorted(done_before)}; "
                         f"continuing (turn {n + 1})")
        log_mark = len(state.data["action_log"])
        nxt = tester(app, nb, state)
        nxt.steps_done = sorted(done_before | set(nxt.steps_done))
        nxt.values = {**sr.values, **nxt.values}
        nxt.screenshots = sr.screenshots + [x for x in nxt.screenshots if x not in sr.screenshots]
        nxt.snapshots = sr.snapshots + [x for x in nxt.snapshots if x not in sr.snapshots]
        if set(nxt.steps_done) == done_before and nxt.limit_hit:
            return nxt                              # no new progress: stop continuing
        sr = nxt
    return sr


def discovery_key(area: str | None, app: str) -> str:
    return f"{area or 'general'}:{app}"


def recipes_covering(memory, area: str | None, app: str) -> list[str]:
    """Active/proposed recipe texts that cover this case area (and a light app recall fallback)."""
    if memory is None:
        return []
    areas = [area] if area else None
    rows = memory.preload(areas)
    texts = [r["text"] for r in rows if r.get("kind") == "recipe" and r.get("text")]
    if texts:
        return texts
    q = " ".join(x for x in (area, app) if x).strip()
    if not q:
        return []
    return [r["text"] for r in memory.recall(q, k=5) if r.get("kind") == "recipe" and r.get("text")]


DISCOVERY_TRIES = 2
_NO_PROGRESS = re.compile(r"maximum repeated|did not respond|no screens were mapped|unable to|could not reach|stuck",
                          re.I)


def ensure_discovery(plan, case, app: str, state, testers: dict, memory) -> dict:
    """If memory has no recipe for this area/app, run a bounded discovery pass once per area:app this run.
    Returns {source, recipes, notes} stored under state.data['discovery'][key]."""
    key = discovery_key(case.area, app)
    store = state.data.setdefault("discovery", {})
    if key in store:
        return store[key]
    from . import learned
    skipped: list[str] = []
    pack_routes = learned.read(state.data.get("pack_root"), case.area, app, case.title or "",
                               steps=[st.text for st in case.steps], skipped=skipped)
    if skipped:
        state.checkpoint(f"lesson skipped: steps no longer match ({len(skipped)} line(s) for {key})")
    recipes = pack_routes + recipes_covering(memory, case.area, app)
    if memory is None and not recipes:
        entry = {"source": "no_memory", "recipes": [], "notes": ""}
        store[key] = entry
        state.save()
        return entry
    if recipes:
        entry = {"source": "pack" if pack_routes else "memory", "recipes": recipes, "notes": ""}
        store[key] = entry
        state.save()
        state.checkpoint(f"discovery skipped for {key}: memory has {len(recipes)} recipe(s)")
        return entry
    tester = testers.get(app)
    if tester is None:
        entry = {"source": "skipped", "recipes": [], "notes": f"no tester for {app}"}
        store[key] = entry
        state.save()
        return entry
    from .models import Step
    goal = case.title or case.id
    disco_case_id = f"DISCO-{case.area or app}"
    steps = [Step(
        text=(f"Map how to reach the screens/actions needed for: {goal}. "
              "Note menu labels, URLs and search paths. Do not change data, settings, or pay."),
        app=app)]
    pseudo = PlannedCase(id=disco_case_id, title=f"discover UI for {case.area or app}",
                         area=case.area, steps=steps, type=case.type)
    brief = brief_for(plan, pseudo, [0], state)
    brief["discovery"] = True
    brief["read_only"] = True
    brief["max_tool_calls"] = 30
    brief["discovery_goal"] = goal
    notes, blocked = "", False
    try:
        sr = tester(app, brief, state)
        notes = (sr.notes or "").strip()
        if sr.needs_login:
            blocked = True
            notes = (notes + f"\nBLOCKED: login needs a person ({sr.needs_login})").strip()
    except Exception as e:  # noqa: BLE001
        notes = f"discovery failed: {type(e).__name__}: {e}"
        state.data.setdefault("notes", []).append(notes)
    # Collect recipes proposed during this run for the area (status proposed)
    proposed = []
    if memory is not None:
        try:
            for r in memory.store.query(memory.scopes, ["recipe"], statuses=("proposed", "active"),
                                        areas=[case.area] if case.area else None):
                if r.get("text"):
                    proposed.append(r["text"])
        except Exception:  # noqa: BLE001
            pass
    entry = {"source": "discovery", "recipes": proposed, "notes": notes, "blocked": blocked}
    useful = bool(proposed) or bool(notes and not blocked and not notes.startswith("discovery failed")
                                    and not _NO_PROGRESS.search(notes))
    tries = state.data.setdefault("discovery_tries", {})
    tries[key] = tries.get(key, 0) + 1
    if useful:
        store[key] = entry
        if notes:
            learned.add(state.data.get("pack_root"), case.area, app,
                        f"Discovery: {learned.scrub(notes)[:500]} ({date.today().isoformat()})")
    elif tries[key] >= DISCOVERY_TRIES:
        state.save()
        raise RunPaused(f"Discovery for {key} found no way to the screen after {tries[key]} tries "
                        f"({notes[:300] or 'no notes'}). Sort out the login, or add a route under '## {key}' in "
                        f"the pack's learned.md, then resume.")
    state.save()
    ddir = state.dir / "discovery"
    ddir.mkdir(parents=True, exist_ok=True)
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in (case.area or app))
    (ddir / f"{safe}.md").write_text(
        f"# Discovery {key}\n\nsource: discovery\n\n## Notes\n{notes}\n\n## Recipes\n"
        + "\n".join(f"- {r}" for r in proposed) + "\n")
    state.checkpoint(f"discovery done for {key}" + (" (blocked)" if blocked else ""))
    return entry


_ADMIN_DEEPLINK = "module=Administration&action="
_ADMIN_DEEPLINK_WARN = (
    "WARNING: do not browser_navigate to SuiteCRM module=Administration&action=… URLs "
    "(XSRF / missing referer); use the menu labels in the recipe instead."
)


def _has_admin_deeplink(texts) -> bool:
    return any(_ADMIN_DEEPLINK in (t or "") for t in texts)


def inject_discovery(brief: dict, entry: dict, tried: list[str] | None = None) -> dict:
    """`tried`: what earlier turns of THIS case in THIS run hit (state only, never the pack); it goes into the
    notes, not into recipes, so it can neither look like a route nor switch discovery off."""
    brief = dict(brief)
    recipes = list(entry.get("recipes") or [])
    notes = entry.get("notes") or ""
    if tried:
        notes = (notes + "\n" if notes else "") + "Already tried in this run (do not repeat; pick another way):\n" \
            + "\n".join(f"- {t}" for t in tried[-3:])
    brief["recipes"] = recipes
    brief["discovery_notes"] = notes
    # Soft-sanitize: keep recipe text intact for memory diffs; warn this run's brief only.
    if _has_admin_deeplink(recipes) or _ADMIN_DEEPLINK in notes:
        if _ADMIN_DEEPLINK_WARN not in notes:
            brief["discovery_notes"] = (notes + "\n" if notes else "") + _ADMIN_DEEPLINK_WARN
    return brief


def read_snapshot(plan: TestPlan, state: RunState, testers: dict[str, Tester], label: str) -> dict:
    """Baseline (before the first case) or final (after the last) read-only values (tech spec section 8)."""
    if not plan.baseline_steps or state.data.get(label):
        return state.data.get(label, {})
    pseudo = PlannedCase(id=label.upper(), title=f"{label} values", steps=plan.baseline_steps)
    got: dict = {}
    for app, steps in app_turns(pseudo):
        if app in ("none", "redmine") or app not in testers:
            continue
        brief = brief_for(plan, pseudo, steps, state)
        brief["read_only"] = True
        try:
            sr = testers[app](app, brief, state)
            got.update(sr.values)
        except Exception as e:  # noqa: BLE001
            state.data["notes"].append(f"{label} read on {app} failed: {e}")
    state.data[label] = got
    state.checkpoint(f"{label} values recorded ({len(got)})")
    return got


def restore_pass(plan: TestPlan, state: RunState, testers: dict[str, Tester], unrestored: list[dict]) -> list[dict]:
    """After the cases: put back settings that were changed but not restored and verified (even when a case
    failed or stopped early). Each change still goes through the approval gate. Returns what is still unrestored."""
    from .ledger import Ledger
    from .models import Step
    steps = [Step(text=f"Set '{u['setting']}' back to {u['original']!r}, re-read it, then call "
                       f"record_restored('{u['setting']}', <value read>, verified=true)",
                  app=u["app"], changes_data=True, action_type="change_settings", restores=True)
             for u in unrestored]
    pseudo = PlannedCase(id="RESTORE", title="restore settings changed by this run", steps=steps)
    for app, idx in app_turns(pseudo):
        if app not in testers:
            state.data["notes"].append(f"restore on {app}: no tester for this app")
            continue
        try:
            testers[app](app, brief_for(plan, pseudo, idx, state), state)
        except Exception as e:  # noqa: BLE001
            state.data["notes"].append(f"restore on {app} failed: {type(e).__name__}: {e}")
    state.checkpoint("restore pass done")
    return Ledger(state).unrestored()


def run_plan(plan: TestPlan, state: RunState, *args, **kwargs) -> dict[str, CaseResult]:
    """Runs the plan with run.pid in the run folder, so the web UI can tell a terminal run is live
    (and offer its guide box)."""
    import os
    pidf = state.dir / "run.pid"
    try:
        pidf.write_text(f"{os.getpid()}\n")
    except OSError:
        pass
    from .logsetup import RunErrors
    from . import prompt_channel
    prompt_channel.clear_files(state.dir)       # leftovers of a crashed earlier process
    prompt_channel.set_run_dir(state.dir)       # prompts of this run also reach the web UI as cards
    try:
        with RunErrors(state.dir):
            return _run_plan(plan, state, *args, **kwargs)
    finally:
        prompt_channel.clear_files(state.dir)       # no question or typed answer (maybe a password) outlives the run
        prompt_channel.set_run_dir(None)
        try:
            if pidf.read_text().strip() == str(os.getpid()):
                pidf.unlink()
        except OSError:
            pass


def _run_plan(plan: TestPlan, state: RunState, testers: dict[str, Tester], judge: Judge,
             on_case_done: Callable[[CaseResult], None] | None = None, max_retries: int = 1,
             manual_login: Callable[[str, str], bool] | None = None,
             manual_login_apps: list[str] | None = None, memory=None,
             data_prep: list[dict] | None = None) -> dict[str, CaseResult]:
    state.checkpoint("run started", status="running")
    if memory is not None:
        from .lessons import provenance
        memory.context = provenance(state)
    read_snapshot(plan, state, testers, "baseline")
    by_id = {c.id: c for c in plan.cases}
    from . import case_queue as CQ
    from .guidance_redo import report_undelivered
    CQ.ensure(state, plan)
    while True:
        CQ.absorb(state, plan)                            # web requests and "redo TC3" notes become queue entries
        entry = CQ.next_entry(state)
        if entry is None:
            break
        cid = entry["case_id"]
        case = by_id[cid]
        CQ.start(state, entry)
        from .agents.llm import TRACE_CASE
        from .data_prep import ensure_data, after_case
        tok = TRACE_CASE.set(cid)
        try:
            resumed = bool(entry.get("paused"))
            result = None if (case.skip_reason or resumed) else ensure_data(plan, case, state, testers, data_prep or [])
            if result is None:
                result = _run_case(plan, case, state, testers, judge, max_retries, manual_login,
                                   manual_login_apps, memory=memory, entry=entry)
                if not isinstance(result, CQ.CasePaused):
                    after_case(case, state, data_prep or [], result)
        except BaseException:                             # crash, Ctrl-C or RunPaused: the entry goes back in the queue
            CQ.requeue_running(state)
            raise
        finally:
            TRACE_CASE.reset(tok)
        if isinstance(result, CQ.CasePaused):
            CQ.pause(state, entry, result)                # parked at a step boundary: no verdict, not skipped
            continue
        _mark_reproduced(state, result)
        state.set_result(result)
        CQ.finish(state, entry, result)
        if on_case_done:
            on_case_done(result)
    report_undelivered(state, plan)
    read_snapshot(plan, state, testers, "final")
    if CQ.all_ended(state):
        state.checkpoint("run finished", status="finished")
    else:                                                 # never "finished" while a case is queued or paused
        state.checkpoint("run stopped with cases still queued or paused; resume continues them", status="paused")
    return {cid: state.result(cid) for cid in execution_order(plan)}


def _mark_reproduced(state, result: CaseResult) -> None:
    """A FAIL that an earlier attempt of the same case in this run also produced (same words in `actual`)."""
    if result.verdict != "FAIL":
        return
    from .lessons import key_words, overlap
    for old in (state.data.get("previous_attempts") or {}).get(result.case_id, []):
        if old.get("verdict") == "FAIL" and overlap(key_words(old.get("actual")), key_words(result.actual)) >= 0.5:
            result.reproduced = True
            return


def blocked_turn_result(case_id: str, expected: str, app: str, sr: StepResult,
                        results: list[StepResult]) -> CaseResult | None:
    """A tester turn that reports a missing control or data (finish(missing_control=...) or notes starting
    "BLOCKED:") ends the case as BLOCKED with that reason. ``results`` already holds ``sr``.
    Shared with evals/loop_replay so the replay harness asserts the real mapping, not a copy."""
    notes = (sr.notes or "").strip()
    missing = (getattr(sr, "missing_control", "") or "").strip()
    if not (notes.upper().startswith("BLOCKED:") or missing):
        return None
    reason = notes[8:].strip() if notes.upper().startswith("BLOCKED:") else notes
    if missing and missing.lower() not in reason.lower():
        reason = f"{reason} (missing: {missing})".strip() if reason else f"missing: {missing}"
    return CaseResult(case_id=case_id, verdict="BLOCKED", expected=expected,
                      values={k: v for r in results for k, v in r.values.items()},
                      evidence=[s for r in results for s in r.screenshots],
                      note=f"{app}: {reason}")


def last_step_reached(results: list[StepResult]) -> int | None:
    done = [n for r in results for n in (r.steps_done or [])]
    return max(done) if done else None


def stopped_turn_result(case_id: str, expected: str, app: str, sr: StepResult,
                        results: list[StepResult], case: PlannedCase | None = None) -> tuple[CaseResult, str] | None:
    """Map a stuck or limit-hit tester turn to its case result, or None when the turn ended normally
    (then the judge decides). Code writes the status from state, not the judge: STUCK (reported as NOT VERIFIED
    with a "STUCK at step N" note) naming the last step reached. BLOCKED comes from blocked_turn_result first.
    AGENT INCOMPLETE is kept for real crashes. A paused turn (a requested redo) has no result here: the case queue
    keeps it as paused, never as a verdict. Returns (result, why); ``why`` is empty when nothing should be
    learned. Shared with evals/loop_replay."""
    if getattr(sr, "paused", False) or not (sr.stuck or sr.limit_hit):
        return None
    values = {k: v for r in results for k, v in r.values.items()}
    evidence = [s for r in results for s in r.screenshots]
    why = ("kept repeating the same action without progress" if getattr(sr, "loop", False)
           else "hit the step/time limit" if sr.limit_hit else "got stuck")
    n = last_step_reached(results)
    text = ""
    if n is not None and case is not None and 0 < n <= len(case.steps):
        text = f" ({case.steps[n - 1].text[:80]})"
    where = f"at step {n}{text}" if n is not None else "before step 1"
    return CaseResult(case_id=case_id, verdict="NOT VERIFIED", expected=expected, values=values,
                      evidence=evidence,
                      note=f"STUCK {where}: tester on {app} {why}: {sr.notes}".strip()), why


def required_steps(case: PlannedCase) -> list[int]:
    """1-based plan steps a tester turn has to perform (steps for no app or Redmine are not browser work)."""
    return [i + 1 for app, steps in app_turns(case) if app not in ("none", "redmine") for i in steps]


def _stop_comment(judge, plan, case, state, results, why: str, note: str) -> str:
    """Best-effort one-paragraph reading of the evidence for a stopped case. The status stays the code's; a judge
    failure or odd output never changes it (QA_STUCK_TO_JUDGE=0 turns this off)."""
    import os
    if judge is None or os.environ.get("QA_STUCK_TO_JUDGE", "1") == "0":
        return ""
    try:
        fb = brief_for(plan, case, list(range(len(case.steps))), state)
        fb["stop_reason"] = note[:600]
        fb["required_steps"] = required_steps(case)
        r = judge(fb, state.actions_for(case.id), results, state)
        return (r.actual or r.note or "").strip()[:600]
    except Exception as e:  # noqa: BLE001
        log.warning("%s: judge comment on a stopped case failed: %s", case.id, e)
        return ""


def _run_case(plan, case, state, testers, judge, max_retries, manual_login=None,
              manual_login_apps=None, memory=None, entry=None):
    """One attempt of a case. Returns its CaseResult, or a case_queue.CasePaused when a "now" redo parked it at a
    step boundary (it continues later from the steps it finished)."""
    from . import case_queue as CQ
    if case.skip_reason:
        return CaseResult(case_id=case.id, verdict="SKIPPED", expected=case.expected, note=case.skip_reason)
    for dep in case.depends_on:
        r = state.result(dep)
        if r is None:
            return CaseResult(case_id=case.id, verdict="BLOCKED", expected=case.expected,
                              note=f"depends on {dep} (not run)")
        if r.verdict in ("PASS", "PARTIAL"):
            continue
        # A known open bug that is still present is recorded as FAIL, but it must not stop the rest of the
        # suite: later cases still need to run (especially on staging after a deploy).
        if r.verdict == "FAIL" and r.known_bug:
            state.checkpoint(f"{case.id}: {dep} failed with known bug {r.known_bug} still present; continuing")
            continue
        return CaseResult(case_id=case.id, verdict="BLOCKED", expected=case.expected,
                          note=f"depends on {dep} ({r.verdict})")
    # M-Pesa only when the case asks for it AND a phone is provided; otherwise SKIPPED with reason.
    from .data_prep import case_calls_for_mpesa, mpesa_gate
    if case_calls_for_mpesa(case):
        why = mpesa_gate(case=case, state=state)
        if why:
            return CaseResult(case_id=case.id, verdict="SKIPPED", expected=case.expected, note=why)
    results: list[StepResult] = []
    entry = entry or {}
    override = entry.get("account") or None           # another account for this one attempt; never learned or saved
    resume = entry.get("paused") or None              # a case parked by a "now" redo continues from its steps
    if resume:
        results = [StepResult.model_validate(r) for r in resume["results"]]
    turn_marks: list[tuple[str, list[int], int, int]] = []     # (app, step idx, log start, log end) per tester turn
    if not resume:                                    # notes of an earlier, unfinished attempt never reach a later PASS
        (state.data.get("pending_behaviour") or {}).pop(case.id, None)
    case_mark = len(state.data["action_log"])                   # where this case's actions start
    for turn_i, (app, steps) in enumerate(app_turns(case)):
        if resume and turn_i < resume["turn"]:
            continue                                  # finished before the pause
        if app in ("none", "redmine"):
            continue
        tester = testers.get(app)
        if tester is None:
            return CaseResult(case_id=case.id, verdict="BLOCKED", expected=case.expected, note=f"no tester for app '{app}'")
        disco = ensure_discovery(plan, case, app, state, testers, memory)
        brief = inject_discovery(brief_for(plan, case, steps, state), disco,
                                 tried=(state.data.get("already_tried") or {}).get(case.id))
        extra = entry.get("guidance")                 # notes that came with this redo, kept for the attempt
        if extra:
            brief["redo_guidance"] = list(extra)
        if override and override.get("app") == app:
            brief["account_override"] = override["account"]
        before = None
        if resume and turn_i == resume["turn"]:
            before = StepResult.model_validate(resume["partial"])
            brief["continue_from"] = {"steps_done": sorted(before.steps_done), "notes": before.notes}
        attempt = outages = 0
        while True:
            log_mark = len(state.data["action_log"])
            try:
                sr = tester(app, brief, state)
                break
            except RunPaused:
                raise
            except Exception as e:                    # noqa: BLE001  model/browser hiccup
                attempt += 1
                changed = [a for a in state.data["action_log"][log_mark:] if a.get("approval") in ("approved", "pre_approved")]
                outage = is_retryable(e) and not changed and outages < 3
                if outage:                            # model server dropped: wait for it, then replay this turn
                    outages += 1
                    attempt -= 1
                    from . import guidance as _G
                    _G.note_waiting(state, "the model server (your note is read at the first call after it returns)")
                    try:
                        model_outage_pause(state, f"{case.id} ({app})")
                    except RunPaused:
                        earlier = [a for a in state.data["action_log"][case_mark:log_mark]
                                   if a.get("case_id") == case.id and a.get("approval") in ("approved", "pre_approved")]
                        if not earlier:
                            raise                     # nothing changed yet: resume replays the case safely
                        # an earlier turn of this case changed data: a resume would repeat it, so keep the evidence
                        # An outage is the environment, not a crash of the agent: BLOCKED with the reason.
                        return CaseResult(case_id=case.id, verdict="BLOCKED", expected=case.expected,
                                          values={k: v for r in results for k, v in r.values.items()},
                                          evidence=[s for r in results for s in r.screenshots],
                                          note=f"the model server stayed unreachable during {app}; an earlier step "
                                               "already changed data, so the case was not replayed: check the record")
                    finally:
                        _G.note_waiting(state, None)
                    continue
                if changed or attempt > max_retries:  # never replay a turn that changed data; mark the case and go on
                    state.checkpoint(f"{case.id} ({app}) failed: {type(e).__name__}: {e}")
                    # A model-server outage is the environment (BLOCKED); anything else is a real crash.
                    down = is_retryable(e)
                    return CaseResult(case_id=case.id, verdict="BLOCKED" if down else "AGENT INCOMPLETE",
                                      expected=case.expected,
                                      values={k: v for r in results for k, v in r.values.items()},
                                      evidence=[s for r in results for s in r.screenshots],
                                      note=(f"the model server was unreachable during {app}: {type(e).__name__}: {str(e)[:200]}"
                                            if down else f"tester on {app} crashed: {type(e).__name__}: {str(e)[:200]}")
                                           + ("; it had already changed data, check the record" if changed else ""))
        sr = _maybe_continue(app, brief, sr, state, tester, log_mark)
        if before is not None:                        # merge with what the paused turn had already done
            sr.steps_done = sorted(set(before.steps_done) | set(sr.steps_done))
            sr.values = {**before.values, **sr.values}
            sr.screenshots = before.screenshots + [x for x in sr.screenshots if x not in before.screenshots]
            sr.snapshots = before.snapshots + [x for x in sr.snapshots if x not in before.snapshots]
        if getattr(sr, "paused", False):              # not a verdict: the case goes back into the queue
            return CQ.CasePaused(turn=turn_i, partial=sr, results=list(results))
        if sr.needs_login:
            done = state.data.setdefault("manual_logins", {})
            retries = state.data.setdefault("manual_login_retries", {})
            # Mid-run offer only for pack-listed CAPTCHA apps (e.g. portal), not CRM password failures.
            allowed = set(manual_login_apps or [])
            if manual_login is not None and app in allowed:
                # One mid-run re-offer per app if an earlier login did not stick; then BLOCKED.
                offer = False
                if not done.get(app):
                    offer = True
                elif retries.get(app, 0) < 1:
                    print(f"\nThe {app} session did not stick after the earlier login "
                          f"(CAPTCHA or login page again). Please log in once more "
                          f"(only one retry allowed per app this run).")
                    retries[app] = retries.get(app, 0) + 1
                    done[app] = False
                    state.save()
                    offer = True
                if offer and manual_login(app, sr.needs_login):
                    done[app] = True
                    state.save()
                    state.checkpoint(f"manual login on {app} done; retrying {case.id}")
                    try:
                        sr = tester(app, brief, state)
                    except RunPaused:
                        raise
                    except Exception as e:                # noqa: BLE001
                        sr.notes = f"retry after manual login failed: {type(e).__name__}: {e}"
            if sr.needs_login:
                return CaseResult(case_id=case.id, verdict="BLOCKED", expected=case.expected,
                                  values={k: v for r in results for k, v in r.values.items()},
                                  evidence=[s for r in results for s in r.screenshots],
                                  note=f"login on {app} needs a person (CAPTCHA or robot check): {sr.needs_login}")
        results.append(sr)
        turn_marks.append((app, steps, log_mark, len(state.data["action_log"])))
        result = blocked_turn_result(case.id, case.expected, app, sr, results)
        if result is not None:
            if not override:
                _learn_failure(case, app, state, log_mark, "blocked", sr.notes or "")
            return result
        for k, v in sr.values.items():
            state.values.setdefault(k, {"value": v, "source": f"{case.id}/{app}"})
        stopped = stopped_turn_result(case.id, case.expected, app, sr, results, case)
        if stopped is not None:
            result, why = stopped
            if why and not override:
                _learn_failure(case, app, state, log_mark, why, sr.notes or "")
            if why:
                comment = _stop_comment(judge, plan, case, state, results, why, result.note or "")
                if comment:
                    result.actual = comment
            return result
    full_brief = brief_for(plan, case, list(range(len(case.steps))), state)
    full_brief["required_steps"] = required_steps(case)
    try:
        for left in range(2, -1, -1):
            try:
                result = judge(full_brief, state.actions_for(case.id), results, state)
                break
            except Exception as e:                # noqa: BLE001
                if left and is_retryable(e):      # model server dropped: wait for it and ask the judge again
                    from . import guidance as _G
                    _G.note_waiting(state, "the model server (your note is read at the first call after it returns)")
                    try:
                        model_outage_pause(state, f"{case.id}: judge")
                    except RunPaused as rp:       # the testing is done: keep its evidence, don't replay it on resume
                        # The judge model was unreachable: BLOCKED (environment), evidence kept, not a crash.
                        return CaseResult(case_id=case.id, verdict="BLOCKED", expected=case.expected,
                                          values={k: v for r in results for k, v in r.values.items()},
                                          evidence=[s for r in results for s in r.screenshots],
                                          note=f"not judged, the judge model was unreachable: {rp}. The steps ran and "
                                               "their evidence is kept; rerun this case to get a verdict")
                    finally:
                        _G.note_waiting(state, None)
                    continue
                raise
    except RunPaused:
        raise
    except Exception as e:                        # noqa: BLE001  judge output unusable; keep the run going
        # Unusable judge output is not an app result and not an agent crash: the evidence stays, the outcome is open.
        return CaseResult(case_id=case.id, verdict="NOT VERIFIED", expected=case.expected,
                          values={k: v for r in results for k, v in r.values.items()},
                          evidence=[s for r in results for s in r.screenshots],
                          note=f"the judge could not decide: {type(e).__name__}: {str(e)[:300]}")
    if override:                                      # one attempt on another account: nothing from it is learned
        (state.data.get("pending_behaviour") or {}).pop(case.id, None)
        result.note = (result.note + " " if result.note else "") + f"(this attempt ran as {override['account']} on {override['app']})"
    else:
        if memory is not None and result.verdict in ("PASS", "PARTIAL"):
            _propose_success_recipe(memory, case, state)
        _learn_pass(case, result, state, turn_marks)
        _learn_outcome(case, result, state)
    return result


import logging

log = logging.getLogger(__name__)


def _learn_pass(case, result, state, turn_marks) -> None:
    """Only a PASSED case teaches the pack a route. Each tester turn's actions are cut at the first step that did
    not go cleanly (explore, loop stop, error, denial, deviation); the clean steps before it are saved with
    provenance tags. A stuck, failed, blocked or unverified case writes nothing to learned.md."""
    from . import learned, lessons
    pending = (state.data.get("pending_behaviour") or {}).pop(case.id, [])
    if result.verdict != "PASS":
        return
    try:
        prov = lessons.provenance(state, case.id)
        for pb in pending:          # note_behaviour calls of a case that passed
            learned.record_behaviour(state.data.get("pack_root"), pb.get("area"), pb.get("app"), pb["text"], case.id,
                                     lessons.tag_string(prov, steps=[st.text for st in case.steps]))
        for app, steps, lo, hi in turn_marks:
            acts = [a for a in state.data["action_log"][lo:hi] if a.get("case_id") == case.id]
            al = lessons.align_path([i + 1 for i in steps], acts)
            if not al.actions or not al.reached:
                continue
            kept = [case.steps[i].text for i in steps[:al.reached]]
            tags = lessons.tag_string(prov, steps=kept, reached=(al.reached, al.total))
            line = learned.record_route(state.data.get("pack_root"), case.area, app, case.id, "PASS", al.actions, tags)
            if line:
                entry = state.data.setdefault("discovery", {}).setdefault(
                    discovery_key(case.area, app), {"source": "run", "recipes": [], "notes": ""})
                entry.setdefault("recipes", []).insert(0, lessons.strip_tags(line))
                state.data.setdefault("notes", []).append(
                    f"saved route for {case.area or app} from {case.id} (reached {al.reached}/{al.total}"
                    + (f"; cut at step {al.diverged_at}: {al.why}" if al.diverged_at else "") + ")")
                state.save()
    except Exception as e:  # noqa: BLE001  learning must never fail a case
        log.warning("saving the route of %s failed: %s", case.id, e)


def _learn_failure(case, app, state, log_mark, why: str, notes: str) -> None:
    """A stuck, looped or blocked turn is remembered for THIS RUN only (state.json, shown to a redo of the same
    case as "already tried"). Nothing goes to the pack: no dead ends, no half routes."""
    from . import learned
    try:
        acts = [a for a in state.data["action_log"][log_mark:] if a.get("case_id") == case.id]
        note = learned.stuck_note(case.id, why, notes, acts, app)
        state.data.setdefault("already_tried", {}).setdefault(case.id, []).append(note)
        state.save()
    except Exception as e:  # noqa: BLE001
        log.warning("noting the stuck turn of %s failed: %s", case.id, e)


def _learn_outcome(case, result, state) -> None:
    """Fixed code keeps what the app did for a PASSED case, so later runs expect it. A FAIL is a finding for the
    bug draft (and memory, once reproduced), not a lesson about how the app behaves."""
    from . import learned, lessons
    try:
        if result.verdict != "PASS" or not (result.actual or "").strip():
            return
        apps = [s.app for s in case.steps if s.app not in ("none", "redmine")]
        if not apps:
            return
        text = f"{case.title}: {result.actual}"
        tags = lessons.tag_string(lessons.provenance(state, case.id), steps=[st.text for st in case.steps])
        if learned.record_behaviour(state.data.get("pack_root"), case.area, apps[-1], text, case.id, tags):
            state.data.setdefault("notes", []).append(f"saved behaviour for {case.area or apps[-1]} from {case.id}")
            state.save()
    except Exception as e:  # noqa: BLE001
        log.warning("saving the behaviour of %s failed: %s", case.id, e)


def _propose_success_recipe(memory, case, state) -> None:
    """If discovery found a path and nothing was proposed yet, propose a recipe from discovery notes."""
    apps = {s.app for s in case.steps if s.app not in ("none", "redmine")}
    for app in apps:
        entry = (state.data.get("discovery") or {}).get(discovery_key(case.area, app)) or {}
        if entry.get("source") != "discovery":
            continue
        if entry.get("recipes"):
            continue
        notes = (entry.get("notes") or "").strip()
        if not notes or notes.startswith("discovery failed") or entry.get("blocked"):
            continue
        text = f"when working on {case.area or app} ({case.title}): {notes[:400]}"
        try:
            memory.propose("recipe", text, area=case.area, evidence=f"{state.dir.name}/{case.id}")
            state.data.setdefault("notes", []).append(f"proposed recipe from discovery for {case.area or app}")
            state.save()
        except Exception:  # noqa: BLE001
            pass
