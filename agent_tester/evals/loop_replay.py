"""Replay a recorded tester tool sequence through a real TesterSession (no LLM, no browser).

The scripted model yields the recorded (tool, args) calls in order. Observations come from
the fixture's snapshots. TesterSession.before_tool / after_tool / _budget_check run for
real, so the idle-read guard, explore nudge, and loop stop can be asserted offline.

final_status() calls the same mapping coordinator._run_case uses (blocked_turn_result /
stopped_turn_result), so a later PR that changes the mapping changes the replay too.

A fixture may also carry "queue": {"cases": [...], "done": [...]} (the run's plan and finished cases) and
"events": [{"before_call": N, "redo": {"case": "TC1", "mode": "now"}}] (a Redo click arriving before call N),
which drives the real case queue; an event may also be {"before_call": N, "guidance": "text"} (a note typed on the page); "expect" then takes paused, ran_tools and queued_redo.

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


def final_status(sr: StepResult, expected: str = "") -> CaseResult | None:
    """The case result coordinator._run_case would give this single tester turn, using the
    coordinator's own mapping. None means the turn ended normally and the judge would decide."""
    results = [sr]
    blocked = blocked_turn_result(sr.case_id, expected, sr.app, sr, results)
    if blocked is not None:
        return blocked
    stopped = stopped_turn_result(sr.case_id, expected, sr.app, sr, results)
    return stopped[0] if stopped is not None else None


@dataclass
class ReplayOutcome:
    session: TesterSession
    result: CaseResult | None          # None: the turn finished and the real run would ask the judge
    model: ScriptedModel
    stopped_by_code: bool = False
    tool_results: list[dict] = field(default_factory=list)

    @property
    def ran_tools(self) -> list[str]:
        return [x["tool"] for x in self.tool_results if not x.get("held")]


def make_session(brief: dict, run_dir: Path, *, app: str = "portal", pack=None, env: str = "staging",
                 apps: list[str] | None = None, max_calls: int = 80, max_minutes: int = 15) -> TesterSession:
    pack = pack or load_pack(_DEFAULT_PACK)
    policy = from_pack(pack, env, auto=True)
    if PLACEHOLDER_HOST not in policy.allow_hosts:
        policy.allow_hosts.append(PLACEHOLDER_HOST)
    state = RunState(run_dir)
    sess = TesterSession(app, brief, state, policy, Evidence(run_dir), max_calls, max_minutes,
                         pack=pack, env=env)
    sess.app_urls = {a: PLACEHOLDER_ORIGIN for a in {app, *(apps or [])}}
    return sess


@contextmanager
def _no_settle():
    # Snapshots after a click would otherwise sleep the pack/default settle (4s). Patched only
    # for the replay, so the rest of the test process keeps its own environment.
    with mock.patch.dict("os.environ", {"TESTER_SETTLE_SECONDS": "0"}):
        yield


def _setup_queue(sess: TesterSession, fix: dict) -> list[dict]:
    """Build the run's plan, finished cases and queue for a fixture that tests redo behaviour."""
    q = fix.get("queue")
    if not q:
        return [dict(e) for e in fix.get("events") or []]
    from .. import case_queue
    from ..models import CaseType, PlannedCase, Step, TestPlan
    st = sess.state
    st.set_plan(TestPlan(task_id=1, cases=[
        PlannedCase(id=c, title=c, area=fix.get("area") or "a", type=CaseType.UI,
                    steps=[Step(text=f"do {c}", app=sess.app)]) for c in q["cases"]]))
    for cid in q.get("done") or []:
        st.set_result(CaseResult(case_id=cid, verdict="PASS"))
    case_queue.ensure(st, st.plan)
    entry = next(e for e in case_queue.entries(st) if e["case_id"] == fix["case_id"] and e["status"] == "queued")
    case_queue.start(st, entry)
    return [dict(e) for e in fix.get("events") or []]


def replay(fix: dict, run_dir: Path, *, pack=None) -> ReplayOutcome:
    """Drive a real TesterSession with a ScriptedModel. No LLM and no browser."""
    if pack is None and fix.get("pack"):
        pack = load_pack(_DEFAULT_PACK.parent / fix["pack"])
    app = fix.get("app") or "portal"
    with _no_settle():
        brief = brief_from_fixture(fix)
        sess = make_session(brief, run_dir, app=app, pack=pack, env=fix.get("env") or "staging",
                            apps=fix.get("apps"))
        events = _setup_queue(sess, fix)
        model = ScriptedModel(fix.get("calls") or [])
        outcome = ReplayOutcome(session=sess, result=None, model=model)
        stopped = False
        while True:
            for ev in [e for e in events if e["before_call"] == model.index]:
                from .. import case_queue
                if ev.get("redo"):
                    case_queue.add_request(sess.state.dir, "redo", mode=ev["redo"].get("mode", "after_current"),
                                           case=ev["redo"]["case"], reason="replay")
                if ev.get("guidance"):                       # a note typed on the run page
                    with (sess.state.dir / "guidance.jsonl").open("a") as f:
                        f.write(json.dumps({"text": ev["guidance"], "when": "live"}) + "\n")
                events.remove(ev)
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
            obs = call.get("observation") or ""
            after = sess.after_tool(tool, args, None, obs)
            outcome.tool_results.append({"tool": name, "held": False, "result": after})
    if not sess.finished and not sess.result.limit_hit:
        sess.result.stuck = True
        sess.result.notes = sess.result.notes or "tester stopped without calling finish()"
    outcome.stopped_by_code = stopped
    outcome.result = final_status(sess.result, expected=fix.get("expected", ""))
    return outcome


def check_expectations(out: ReplayOutcome, expect: dict) -> list[str]:
    """Compare a replay against a fixture's "expect" block; returns the mismatches (empty = OK).
    Keys: verdict (or null for "reaches the judge"), note_contains, limit_hit, loop, stuck,
    finished, stopped_by_code, paused, ran_tools, queued_redo, guidance_live, guidance_status, logged_tools (subset of action_log tools), min_held."""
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
    if "guidance_live" in expect:
        from .. import guidance
        got = [x["text"] for x in guidance.live_for_case(out.session.state, out.session.case_id)]
        if got != expect["guidance_live"]:
            bad.append(f"live guidance {got!r} != {expect['guidance_live']!r}")
    if "guidance_status" in expect:
        from .. import guidance
        got = {str(n["idx"]): n["status"] for n in guidance.view(out.session.state.dir)["notes"]}
        if got != expect["guidance_status"]:
            bad.append(f"note status {got!r} != {expect['guidance_status']!r}")
    if "paused" in expect and bool(sr.paused) != bool(expect["paused"]):
        bad.append(f"paused is {sr.paused!r}")
    if "ran_tools" in expect and out.ran_tools != expect["ran_tools"]:
        bad.append(f"ran tools {out.ran_tools!r} != {expect['ran_tools']!r}")
    if "queued_redo" in expect:
        from .. import case_queue
        got = [e["case_id"] for e in case_queue.entries(out.session.state)
               if e["kind"] == "redo" and e["status"] == "queued"]
        if got != expect["queued_redo"]:
            bad.append(f"queued redo {got!r} != {expect['queued_redo']!r}")
    held = sum(1 for x in out.tool_results if x.get("held"))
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
