"""Replay a recorded tester tool sequence through a real TesterSession (no LLM, no browser).

The scripted model yields the recorded (tool, args) calls in order. Observations come from
the fixture's snapshots. TesterSession.before_tool / after_tool / _budget_check run for
real, so the idle-read guard, explore nudge, and loop stop can be asserted offline.

final_status() mirrors coordinator._run_case's current mapping of a stuck/limit_hit
StepResult to AGENT INCOMPLETE. Later PRs will change that mapping; the TC3 fixture
test pins the behaviour as it is today.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

from ..agents.tester import TesterHardStop, TesterSession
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


def final_status(sr: StepResult, expected: str = "") -> CaseResult:
    """Map a tester StepResult the way coordinator._run_case does today.

    A stuck or limit-hit turn becomes AGENT INCOMPLETE and never reaches the judge.
    Kept here so the replay harness can assert that outcome without running a plan.
    Later PRs (the done-gate) will change this mapping.
    """
    if (sr.notes or "").strip().upper().startswith("BLOCKED:"):
        return CaseResult(case_id=sr.case_id, verdict="BLOCKED", expected=expected,
                          values=dict(sr.values), evidence=list(sr.screenshots),
                          note=f"{sr.app}: {sr.notes.strip()[8:].strip()}")
    if sr.stuck or sr.limit_hit:
        why = ("kept repeating the same action without progress" if getattr(sr, "loop", False)
               else "hit the step/time limit" if sr.limit_hit else "got stuck")
        return CaseResult(case_id=sr.case_id, verdict="AGENT INCOMPLETE", expected=expected,
                          values=dict(sr.values), evidence=list(sr.screenshots),
                          note=f"tester on {sr.app} {why}: {sr.notes}".strip())
    return CaseResult(case_id=sr.case_id, verdict="AGENT INCOMPLETE", expected=expected,
                      values=dict(sr.values), evidence=list(sr.screenshots),
                      note=sr.notes or "tester stopped without a final status")


@dataclass
class ReplayOutcome:
    session: TesterSession
    result: CaseResult
    model: ScriptedModel
    stopped_by_code: bool = False
    tool_results: list[dict] = field(default_factory=list)


def make_session(brief: dict, run_dir: Path, *, app: str = "portal", pack=None,
                 max_calls: int = 80, max_minutes: int = 15) -> TesterSession:
    pack = pack or load_pack(_DEFAULT_PACK)
    policy = from_pack(pack, "staging", auto=True)
    if PLACEHOLDER_HOST not in policy.allow_hosts:
        policy.allow_hosts.append(PLACEHOLDER_HOST)
    state = RunState(run_dir)
    sess = TesterSession(app, brief, state, policy, Evidence(run_dir), max_calls, max_minutes,
                         pack=pack, env="staging")
    sess.app_urls = {app: PLACEHOLDER_ORIGIN, "portal": PLACEHOLDER_ORIGIN, "crm": PLACEHOLDER_ORIGIN}
    return sess


def replay(fix: dict, run_dir: Path, *, pack=None) -> ReplayOutcome:
    """Drive a real TesterSession with a ScriptedModel. No LLM and no browser."""
    # Snapshots after a click would otherwise sleep the pack/default settle (4s).
    os.environ.setdefault("TESTER_SETTLE_SECONDS", "0")
    brief = brief_from_fixture(fix)
    sess = make_session(brief, run_dir, app=fix.get("app") or "portal", pack=pack)
    model = ScriptedModel(fix.get("calls") or [])
    outcome = ReplayOutcome(session=sess, result=None, model=model)  # type: ignore[arg-type]
    stopped = False
    while True:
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


FIXTURE_185929_TC3 = Path(__file__).resolve().parents[2] / "tests/fixtures/loop_replay/185929_tc3.json"


def replay_fixture(path: Path | None = None, run_dir: Path | None = None) -> ReplayOutcome:
    import tempfile
    path = Path(path or FIXTURE_185929_TC3)
    work = Path(run_dir or tempfile.mkdtemp(prefix="loop-replay-"))
    return replay(load_fixture(path), work)
