"""Issue trackers behind one small interface (Redmine today, Jira read-only).

A tracker returns issues in one shape, the Redmine-style dict the planner already reads: subject, description,
project {id}, parent {id}, children [{id, subject}], journals [{notes}], relations [{relation_type, issue_id,
issue_to_id}], attachments. Task walking (Test Cases child, feature subtasks and related tickets) is shared.

Which tracker a task uses: a Jira key like PROJ-123 -> Jira, digits -> Redmine; `--tracker` overrides."""
from __future__ import annotations

import re
from typing import Protocol, runtime_checkable

JIRA_KEY = re.compile(r"^[A-Z][A-Z0-9_]+-\d+$")
_RUN_DIR = re.compile(r"^(?P<task>.+)-(?P<date>\d{8})-(?P<time>\d{6})$")
TRACKERS = ("redmine", "jira")


@runtime_checkable
class Tracker(Protocol):
    kind: str

    def issue(self, issue_id) -> dict: ...
    def fetch_task(self, issue_id, test_case_prefix: str = "Test Cases - "): ...
    def feature_tasks(self, issue_id, test_case_prefix: str = "Test Cases - ", max_depth: int = 3,
                      max_tasks: int = 30) -> list: ...


def parse_task_ref(ref, tracker: str | None = None) -> tuple[str, int | str]:
    """('redmine', 186160) or ('jira', 'PROJ-123'). Raises ValueError for anything else."""
    s = str(ref).strip().lstrip("#")
    if tracker and tracker not in TRACKERS:
        raise ValueError(f"unknown tracker {tracker!r}: use redmine or jira")
    if tracker == "redmine" or (tracker is None and s.isdigit()):
        if not s.isdigit():
            raise ValueError(f"{ref!r} is not a Redmine issue number")
        return "redmine", int(s)
    key = s.upper()
    if JIRA_KEY.match(key):
        return "jira", key
    if tracker == "jira":
        raise ValueError(f"{ref!r} is not a Jira issue key like PROJ-123")
    raise ValueError(f"{ref!r} is not a Redmine issue number or a Jira key like PROJ-123")


def tracker_of(task_id) -> str:
    """Tracker of a task id already stored in a plan: str keys are Jira, ints are Redmine."""
    return "jira" if isinstance(task_id, str) and JIRA_KEY.match(task_id) else "redmine"


def task_of_run(name: str) -> str:
    """Task part of a run folder name <task>-YYYYMMDD-HHMMSS (works for Jira keys with a dash)."""
    m = _RUN_DIR.match(name)
    return m.group("task") if m else name.split("-")[0]


class TaskWalker:
    """Test Cases child, parent and feature walking over self.issue(). Shared by every tracker."""

    def fetch_task(self, issue_id, test_case_prefix: str = "Test Cases - "):
        from .redmine import TaskBundle
        issue = self.issue(issue_id)
        parent = self.issue(issue["parent"]["id"]) if issue.get("parent") else None
        tc = None
        if issue.get("subject", "").startswith(test_case_prefix):
            tc = issue
        else:
            for child in issue.get("children", []):
                if child.get("subject", "").startswith(test_case_prefix):
                    tc = self.issue(child["id"])
                    break
        comments = []
        for src in (issue, tc, parent):
            if src:
                comments += [j["notes"] for j in src.get("journals", []) if j.get("notes")]
        return TaskBundle(issue=issue, test_case_task=tc if tc is not issue else None, parent=parent, comments=comments)

    def feature_tasks(self, issue_id, test_case_prefix: str = "Test Cases - ", max_depth: int = 3,
                      max_tasks: int = 30) -> list:
        """Feature mode: every work item under a feature, each with its own Test Cases task (if any).
        Walks subtasks (grandchildren included, up to max_depth) and "related to" tickets of the feature and its
        subtasks (one hop). A subtask that only groups other subtasks and has no Test Cases of its own is not
        planned itself; its children are. Test Cases tasks are never planned as work items."""
        prefix = test_case_prefix.strip()
        out, seen, queue = [], set(), [(issue_id, 0, "feature")]
        while queue and len(out) < max_tasks:
            iid, depth, why = queue.pop(0)
            if iid in seen:
                continue
            seen.add(iid)
            b = self.fetch_task(iid, test_case_prefix)
            if b.issue.get("subject", "").startswith(prefix) and iid != issue_id:
                continue
            kids = [c for c in b.issue.get("children", []) if not c.get("subject", "").startswith(prefix)]
            if depth < max_depth:
                queue += [(c["id"], depth + 1, "subtask") for c in kids]
            if depth <= 1:
                for r in b.issue.get("relations", []) or []:
                    if r.get("relation_type") == "relates":
                        other = r["issue_to_id"] if r.get("issue_id") == iid else r.get("issue_id")
                        if other:
                            queue.append((other, max_depth, "related"))   # related: no walking further down
            if b.test_case_task is not None or not kids:
                b.via = why
                out.append(b)
        return out
