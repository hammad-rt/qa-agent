"""Replay a recorded tester tool sequence through a real TesterSession (no LLM, no browser).

The scripted model yields the recorded (tool, args) calls in order. Observations come from
the fixture's snapshots. TesterSession.before_tool / after_tool / _budget_check run for
real, so the idle-read guard, explore nudge, and loop stop can be asserted offline.

final_status() calls the same mapping coordinator._run_case uses (blocked_turn_result /
stopped_turn_result), so a later PR that changes the mapping changes the replay too.

A fixture may also seed the case queue: "queue": {"cases": [ids], "done": [ids], "running": id} builds a plan and the
queue, and "events": [{"before_call": n, "queue_request": {...}}] drops a web request (Redo / Undo / account) into the
run before call n, so a requested redo can be replayed against the real step-boundary pause.

Adding a fixture: drop a scrubbed JSON file in tests/fixtures/loop_replay/ with "calls"
(and optional "pages", "pack", "env", "apps", "expect"). fixture_paths() lists them, and
check_expectations() asserts the "expect" block, so later PRs add cases without new code.
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

from unittest import mock

from ..agents.tester import TesterHardStop, TesterSession
from ..coordinator import blocked_turn_result, stopped_turn_result
from ..models import CaseResult, StepResult
from ..preflight.pack_loader import load_pack
from ..run_state import RunState
from ..tools.policy import from_pack
from ..tools.screenshots import Evidence

# Placeholder host used in scrubbed fixtures; allowed on the replay policy so
# after_tool's page-site check does not treat it as an unknown site.
PLACEHOLDER_HOST = "portal.example.test"
PLACEHOLDER_ORIGIN = f"https://{PLACEHOLDER_HOST}"

_DEFAULT_PACK = Path(__file__).resolve().parents[2] / "packs/savostore"


class ScriptedModel:
    """Fake model: yields recorded tool calls in order, then stops."""

    def __init__(self, calls: list[dict]):
        self.calls = list(calls)
        self.index = 0

    def next_call(self) -> dict | None:
        if self.index >= len(self.calls):
            return None
        call = self.calls[self.index]
        self.index += 1
        return call


def load_fixture(path: Path) -> dict:
    data = json.loads(Path(path).read_text())
    pages = data.get("pages") or {}
    for call in data.get("calls") or []:
        if call.get("observation"):
            continue
        page = call.get("page")
        if page and page in pages:
            call["observation"] = pages[page]
    return data


def brief_from_fixture(fix: dict) -> dict:
    return {
        "case_id": fix["case_id"],
        "title": fix.get("title", ""),
        "expected": fix.get("expected", ""),
        "area": fix.get("area"),
        "steps": list(fix.get("steps") or []),
        "replay": True,
    }


def gate_verdict(out: "ReplayOutcome", claimed: str = "PASS") -> str:
    """What the judge's done-gate (judge.enforce_rules) leaves of a claimed verdict, given this replay's steps."""
    from ..agents.judge import enforce_rules
    sr = out.session.result
    r = CaseResult(case_id=sr.case_id, verdict=claimed, actual="x", evidence=["proof.png"])
    brief = {"case_id": sr.case_id, "required_steps": out.required_steps}
    return enforce_rules(r, brief, [], [sr]).verdict


def final_status(sr: StepResult, expected: str = "", case=None) -> CaseResult | None:
    """The case result coordinator._run_case would give this single tester turn, using the
    coordinator's own mapping. None means the turn ended normally and the judge would decide."""
    results = [sr]
    blocked = blocked_turn_result(sr.case_id, expected, sr.app, sr, results)
    if blocked is not None:
        return blocked
    stopped = stopped_turn_result(sr.case_id, expected, sr.app, sr, results, case)
    return stopped[0] if stopped is not None else None


@dataclass
class ReplayOutcome:
    session: TesterSession
    result: CaseResult | None          # None: the turn finished and the real run would ask the judge
    model: ScriptedModel
    stopped_by_code: bool = False
    tool_results: list[dict] = field(default_factory=list)
    required_steps: list[int] = field(default_factory=list)


def make_session(brief: dict, run_dir: Path, *, app: str = "portal", pack=None, env: str = "staging",
                 apps: list[str] | None = None, max_calls: int = 80, max_minutes: int = 15,
                 app_urls: dict | None = None) -> TesterSession:
    pack = pack or load_pack(_DEFAULT_PACK)
    policy = from_pack(pack, env, auto=True)
    if PLACEHOLDER_HOST not in policy.allow_hosts:
        policy.allow_hosts.append(PLACEHOLDER_HOST)
    state = RunState(run_dir)
    sess = TesterSession(app, brief, state, policy, Evidence(run_dir), max_calls, max_minutes,
                         pack=pack, env=env)
    sess.app_urls = {a: PLACEHOLDER_ORIGIN for a in {app, *(apps or [])}}
    for a, url in (app_urls or {}).items():          # distinct placeholder origins let the cross-app denial fire
        host = url.split("//", 1)[-1].split("/", 1)[0]
        if not host.endswith("example.test"):
            raise ValueError(f"replay app_urls must be placeholder hosts, got {host}")
        sess.app_urls[a] = url
        if host not in policy.allow_hosts:
            policy.allow_hosts.append(host)
    return sess


@contextmanager
def _no_settle():
    # Snapshots after a click would otherwise sleep the pack/default settle (4s). Patched only
    # for the replay, so the rest of the test process keeps its own environment.
    with mock.patch.dict("os.environ", {"TESTER_SETTLE_SECONDS": "0"}):
        yield


def _seed_queue(state: RunState, fix: dict) -> None:
    """Plan + queue for a fixture that replays a redo: `done` cases have a result, `running` is the entry in flight."""
    from .. import case_queue as CQ
    from ..models import CaseType, PlannedCase, Step, TestPlan
    q = fix["queue"]
    cases = [PlannedCase(id=cid, title=cid, type=CaseType.UI, steps=[Step(text="step", app=fix.get("app") or "portal")])
             for cid in q["cases"]]
    state.set_plan(TestPlan(task_id=1, env="staging", cases=cases))
    for cid in q.get("done") or []:
        state.set_result(CaseResult(case_id=cid, verdict="PASS"))
    CQ.ensure(state, state.plan)
    if q.get("running"):
        CQ.start(state, next(e for e in CQ.entries(state) if e["case_id"] == q["running"] and e["status"] == "queued"))


def replay(fix: dict, run_dir: Path, *, pack=None) -> ReplayOutcome:
    """Drive a real TesterSession with a ScriptedModel. No LLM and no browser."""
    if pack is None and fix.get("pack"):
        pack = load_pack(_DEFAULT_PACK.parent / fix["pack"])
    app = fix.get("app") or "portal"
    with _no_settle():
        brief = brief_from_fixture(fix)
        sess = make_session(brief, run_dir, app=app, pack=pack, env=fix.get("env") or "staging",
                            apps=fix.get("apps"), app_urls=fix.get("app_urls"))
        model = ScriptedModel(fix.get("calls") or [])
        outcome = ReplayOutcome(session=sess, result=None, model=model)
        if fix.get("queue"):
            _seed_queue(sess.state, fix)
        events = list(fix.get("events") or [])
        stopped = False
        while True:
            for ev in [e for e in events if e.get("before_call") == model.index]:
                if ev.get("guidance"):                      # a note typed in the web page: {"id", "text"}
                    with open(sess.state.dir / "guidance.jsonl", "a") as gf:
                        gf.write(json.dumps({"at": "2026-12-03T12:00:00", **ev["guidance"]}) + "\n")
                    continue
                from .. import case_queue as CQ
                req = dict(ev["queue_request"])
                CQ.add_request(sess.state.dir, req.pop("op"), **req)
            call = model.next_call()
            if call is None:
                break
            name = call["tool"]
            args = dict(call.get("args") or {})
            tool = SimpleNamespace(name=name)
            try:
                held = sess.before_tool(tool, args, None)
            except TesterHardStop:
                stopped = True
                break
            if held is not None:
                outcome.tool_results.append({"tool": name, "held": True, "result": held})
                continue
            if name == "mark_step":        # a tester function, not a browser tool: same bookkeeping as the real one
                n = int(args.get("n"))
                sess.current_step = n
                if n not in sess.result.steps_done:
                    sess.result.steps_done.append(n)
                sess.state.log_action(case_id=sess.case_id, app=sess.app, tool="mark_step", args={"n": n},
                                      plan_step=n)
                outcome.tool_results.append({"tool": name, "held": False, "result": {"ok": True}})
                continue
            if name == "finish":           # the finish tool's gate and bookkeeping (no screenshot offline)
                held_msg = sess.unfinished_steps_notice(args.get("notes", ""), bool(args.get("stuck")),
                                                        args.get("missing_control", ""))
                if held_msg is not None:
                    outcome.tool_results.append({"tool": name, "held": True, "result": held_msg})
                    continue
                sess.result.notes, sess.result.stuck = args.get("notes", ""), bool(args.get("stuck"))
                sess.result.missing_control = args.get("missing_control", "") or ""
                sess.finished = True
                outcome.tool_results.append({"tool": name, "held": False, "result": {"ok": True}})
                continue
            obs = call.get("observation") or ""
            after = sess.after_tool(tool, args, None, obs)
            outcome.tool_results.append({"tool": name, "held": False, "result": after})
    if not sess.finished and not sess.result.limit_hit:
        sess.result.stuck = True
        sess.result.notes = sess.result.notes or "tester stopped without calling finish()"
    sess.stop_evidence()
    outcome.stopped_by_code = stopped
    outcome.result = final_status(sess.result, expected=fix.get("expected", ""))
    outcome.required_steps = sorted(n for n in (s.get("n") for s in fix.get("steps") or [])
                                    if n and (fix["steps"][n - 1].get("app") not in ("none", "redmine")))
    return outcome


def check_expectations(out: ReplayOutcome, expect: dict) -> list[str]:
    """Compare a replay against a fixture's "expect" block; returns the mismatches (empty = OK).
    Keys: verdict (or null for "reaches the judge"), note_contains, limit_hit, loop, stuck,
    finished, stopped_by_code, logged_tools (subset of action_log tools), min_held, paused, tool_calls (calls that ran
    before the stop), queue_status ({case: status} among that case's entries), max_held, note_status ({note id:
    status}), notes_in_view (texts the model is shown), unperformed_steps (plan steps never marked done),
    gate_pass_becomes (a claimed PASS after the done-gate)."""
    bad: list[str] = []
    sr = out.session.result
    if "verdict" in expect:
        got = out.result.verdict if out.result is not None else None
        if got != expect["verdict"]:
            bad.append(f"verdict {got!r} != {expect['verdict']!r}")
    if "note_contains" in expect and expect["note_contains"] not in ((out.result.note if out.result else "") or ""):
        bad.append(f"note lacks {expect['note_contains']!r}")
    for flag in ("limit_hit", "loop", "stuck"):
        if flag in expect and bool(getattr(sr, flag)) != bool(expect[flag]):
            bad.append(f"{flag} is {getattr(sr, flag)!r}")
    if "finished" in expect and bool(out.session.finished) != bool(expect["finished"]):
        bad.append(f"finished is {out.session.finished!r}")
    if "stopped_by_code" in expect and out.stopped_by_code != bool(expect["stopped_by_code"]):
        bad.append(f"stopped_by_code is {out.stopped_by_code!r}")
    logged = {a.get("tool") for a in out.session.state.data.get("action_log") or []}
    for t in expect.get("logged_tools") or []:
        if t not in logged:
            bad.append(f"action_log has no {t!r}")
    if "unperformed_steps" in expect:
        got = sorted(set(out.required_steps) - set(sr.steps_done))
        if got != sorted(expect["unperformed_steps"]):
            bad.append(f"unperformed steps {got} != {expect['unperformed_steps']}")
    if "gate_pass_becomes" in expect and gate_verdict(out) != expect["gate_pass_becomes"]:
        bad.append(f"done-gate leaves {gate_verdict(out)!r}")
    if "paused" in expect and bool(sr.paused) != bool(expect["paused"]):
        bad.append(f"paused is {sr.paused!r}")
    if "tool_calls" in expect and len(out.tool_results) != int(expect["tool_calls"]):
        bad.append(f"{len(out.tool_results)} tool calls ran, expected {expect['tool_calls']}")
    for cid, st in (expect.get("queue_status") or {}).items():
        got = [e["status"] for e in out.session.state.data.get("queue", []) if e["case_id"] == cid]
        if st not in got:
            bad.append(f"queue status of {cid} is {got}, expected {st}")
    held = sum(1 for x in out.tool_results if x.get("held"))
    if "max_held" in expect and held > int(expect["max_held"]):
        bad.append(f"{held} calls were held, expected <= {expect['max_held']}")
    if expect.get("note_status") or expect.get("notes_in_view"):
        from .. import guidance as G
        sts = {n["id"]: n["status"] for n in G.view(out.session.state.dir)["notes"]}
        for nid, st in (expect.get("note_status") or {}).items():
            if sts.get(nid) != st:
                bad.append(f"note {nid} is {sts.get(nid)!r}, expected {st!r}")
        view = " ".join(getattr(out.session, "_guidance_notes", []))
        for t in expect.get("notes_in_view") or []:
            if t not in view:
                bad.append(f"the model's view lacks {t!r}")
    if held < int(expect.get("min_held", 0)):
        bad.append(f"only {held} held calls, expected >= {expect['min_held']}")
    return bad


FIXTURE_DIR = Path(__file__).resolve().parents[2] / "tests/fixtures/loop_replay"
FIXTURE_185929_TC3 = FIXTURE_DIR / "185929_tc3.json"


def fixture_paths(directory: Path | None = None) -> list[Path]:
    """Every replay fixture, sorted, so new ones are picked up by the generic test."""
    return sorted(Path(directory or FIXTURE_DIR).glob("*.json"))


def replay_fixture(path: Path | None = None, run_dir: Path | None = None) -> ReplayOutcome:
    """Replay one fixture file. Without run_dir the run folder is a temp dir removed afterwards."""
    import tempfile
    path = Path(path or FIXTURE_185929_TC3)
    if run_dir is not None:
        return replay(load_fixture(path), Path(run_dir))
    with tempfile.TemporaryDirectory(prefix="loop-replay-") as d:
        return replay(load_fixture(path), Path(d) / "run")
