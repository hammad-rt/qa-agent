"""Issue trackers behind one small interface (Redmine today, Jira read-only).

A tracker returns issues in one shape, the Redmine-style dict the planner already reads: subject, description,
project {id}, parent {id}, children [{id, subject}], journals [{notes}], relations [{relation_type, issue_id,
issue_to_id}], attachments. Task walking (Test Cases child, feature subtasks and related tickets) is shared.

Which tracker a task uses: a Jira key like PROJ-123 -> Jira, digits -> Redmine; `--tracker` overrides."""
from __future__ import annotations

import copy
import json
import os
import re
import time
from pathlib import Path
from typing import Protocol, runtime_checkable

JIRA_KEY = re.compile(r"^[A-Z][A-Z0-9_]{1,49}-[0-9]{1,9}\Z")      # ASCII only and bounded: it ends up in run folder names
_REDMINE_ID = re.compile(r"[0-9]{1,9}")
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
    # ASCII digits only and a bounded length: str.isdigit() accepts ١٢٣ and other scripts, and a 300-digit id is not a ticket.
    redmine = bool(_REDMINE_ID.fullmatch(s))
    if tracker == "redmine" or (tracker is None and redmine):
        if not redmine:
            raise ValueError(f"{ref!r} is not a Redmine issue number")
        return "redmine", int(s)
    key = s.upper() if s.isascii() else ""      # not-ASCII: "ı".upper() is "I", so it must not be folded into a key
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


# ---- ticket snapshot: what the run screen showed is what the run uses (read only, no tracker writes) ----------

SNAPSHOT_VERSION = 1
DEFAULT_TTL_S = 300.0


def snapshot_ttl() -> float:
    """Seconds a fetched ticket stays fresh. QA_TICKET_CACHE_S overrides (0 = never reuse)."""
    try:
        return max(0.0, float(os.environ.get("QA_TICKET_CACHE_S") or DEFAULT_TTL_S))
    except ValueError:
        return DEFAULT_TTL_S


def _drop_urls(issue):
    """A copy of an issue without file/download links (they can carry credentials and the planner never reads them)."""
    if not isinstance(issue, dict):
        return issue
    out = copy.deepcopy(issue)
    atts = []
    for a in out.get("attachments") or []:
        if isinstance(a, dict):
            a = {k: v for k, v in a.items() if "url" not in k.lower() and k.lower() != "content"}
        atts.append(a)
    if "attachments" in out:
        out["attachments"] = atts
    return out


def bundle_to_dict(b) -> dict:
    return {"issue": _drop_urls(b.issue), "test_case_task": _drop_urls(b.test_case_task) if b.test_case_task else None,
            "parent": _drop_urls(b.parent) if b.parent else None, "comments": list(b.comments or []),
            "via": getattr(b, "via", "task")}


def bundle_from_dict(d: dict):
    from .redmine import TaskBundle
    return TaskBundle(issue=copy.deepcopy(d["issue"]), test_case_task=copy.deepcopy(d.get("test_case_task")),
                      parent=copy.deepcopy(d.get("parent")), comments=list(d.get("comments") or []),
                      via=d.get("via") or "task")


class MemoClient(TaskWalker):
    """Wraps a tracker client so one issue is fetched once while a ticket and its related tickets are walked."""

    def __init__(self, inner):
        self.inner = inner
        self.kind = getattr(inner, "kind", "redmine")
        self.seen: dict[str, dict] = {}

    def issue(self, issue_id) -> dict:
        key = str(issue_id)
        if key not in self.seen:
            self.seen[key] = self.inner.issue(issue_id)
        return self.seen[key]

    def __getattr__(self, name):                 # anything else (wiki pages, ...) goes to the real client
        if name in ("inner", "seen", "kind"):
            raise AttributeError(name)
        return getattr(self.inner, name)


def _related_ids(issue: dict) -> list:
    me = issue.get("id")
    out = []
    for r in issue.get("relations") or []:
        if r.get("relation_type") == "relates":
            other = r.get("issue_to_id") if r.get("issue_id") == me else r.get("issue_id")
            if other and other not in out:
                out.append(other)
    return out


def _link_test_case_tickets(memo: MemoClient, bundles: list, prefix: str, cap: int = 10) -> list[dict]:
    """A Test Cases ticket that is only *related* to a work item (not its child) is skipped by the feature walk, so
    its cases never reached the plan. Attach it as that item's Test Cases task and say so."""
    pre = (prefix or "").strip()
    linked, used = [], 0
    for b in bundles:
        if b.test_case_task is not None or b.via not in ("task", "feature", "subtask"):
            continue
        for other in _related_ids(b.issue):
            if used >= cap:
                return linked
            used += 1
            try:
                oi = memo.issue(other)
            except Exception:                    # an unreadable related ticket must not hide the others
                continue
            if pre and str(oi.get("subject", "")).startswith(pre):
                b.test_case_task = oi
                linked.append({"for": b.issue.get("id"), "id": oi.get("id"), "subject": str(oi.get("subject") or "")})
                break
    return linked


def build_snapshot(client, kind: str, task_id, tc_prefix: str = "Test Cases - ", now: float | None = None) -> dict:
    """Fetch the ticket the way `agent_tester test` does (the ticket, its Test Cases task, parent, subtasks and related
    tickets) and keep the result. Read only."""
    from .. import feature as F
    memo = client if isinstance(client, MemoClient) else MemoClient(client)
    main = memo.fetch_task(task_id, tc_prefix)
    feature = memo.feature_tasks(task_id, tc_prefix)
    if not F.is_feature(feature, task_id):
        feature = []
    linked = _link_test_case_tickets(memo, [main, *feature], tc_prefix)
    main_id = str(main.issue.get("id"))
    if feature and any(str(x["for"]) == main_id for x in linked) and \
            not any(str(b.issue.get("id")) == main_id for b in feature):
        main.via = "feature"                     # the feature itself has Test Cases now, so it is planned with them
        feature.insert(0, main)
    return {"version": SNAPSHOT_VERSION, "saved_at": time.time() if now is None else now, "kind": kind,
            "task_id": task_id, "tc_prefix": tc_prefix, "main": bundle_to_dict(main),
            "feature": [bundle_to_dict(b) for b in feature], "linked_test_cases": linked}


def snapshot_age(snap: dict, now: float | None = None) -> float:
    return max(0.0, (time.time() if now is None else now) - float(snap.get("saved_at") or 0))


def snapshot_fresh(snap: dict | None, ttl: float | None = None, now: float | None = None) -> bool:
    ttl = snapshot_ttl() if ttl is None else ttl
    return bool(snap) and ttl > 0 and snapshot_age(snap, now) <= ttl


def write_snapshot(path, snap: dict) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(snap, ensure_ascii=False))
    os.chmod(tmp, 0o600)
    tmp.replace(p)


def load_snapshot(path, kind: str, task_id) -> tuple[dict | None, str]:
    """(snapshot, "") or (None, why). A file for another ticket or tracker, or a damaged one, is never used."""
    try:
        snap = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(snap, dict) or snap.get("version") != SNAPSHOT_VERSION:
            return None, "not a ticket snapshot this version can read"
        _ = snap["main"]["issue"], snap["feature"], snap["tc_prefix"]
    except (OSError, ValueError, KeyError, TypeError) as e:
        return None, f"cannot read it ({type(e).__name__})"
    if snap.get("kind") != kind or str(snap.get("task_id")) != str(task_id):
        return None, f"it is for {snap.get('kind')} {snap.get('task_id')}, not {kind} {task_id}"
    return snap, ""


class SnapshotClient:
    """Serves the ticket from a snapshot (same objects the live fetch would give) and anything else live."""

    def __init__(self, snap: dict, inner):
        self.snap, self.inner = snap, inner
        self.kind = snap.get("kind") or getattr(inner, "kind", "redmine")

    def _is_main(self, issue_id, prefix=None) -> bool:
        return str(issue_id) == str(self.snap["task_id"]) and (prefix is None or prefix == self.snap["tc_prefix"])

    def issue(self, issue_id) -> dict:
        if self._is_main(issue_id):
            return copy.deepcopy(self.snap["main"]["issue"])
        return self.inner.issue(issue_id)

    def fetch_task(self, issue_id, test_case_prefix: str = "Test Cases - "):
        if self._is_main(issue_id, test_case_prefix):
            return bundle_from_dict(self.snap["main"])
        return self.inner.fetch_task(issue_id, test_case_prefix)

    def feature_tasks(self, issue_id, test_case_prefix: str = "Test Cases - ", **kw) -> list:
        if self._is_main(issue_id, test_case_prefix) and not kw:
            return [bundle_from_dict(d) for d in self.snap["feature"]]
        return self.inner.feature_tasks(issue_id, test_case_prefix, **kw)

    def __getattr__(self, name):
        if name in ("snap", "inner", "kind"):
            raise AttributeError(name)
        return getattr(self.inner, name)


# ---- the card the run screen shows --------------------------------------------------------------------------------

def _cut(s, n: int = 8000) -> str:
    s = str(s or "").strip()
    return s if len(s) <= n else s[:n] + "…"


def _attachment_names(issue: dict) -> list[dict]:
    out = []
    for a in issue.get("attachments") or []:
        if not isinstance(a, dict) or not str(a.get("filename") or "").strip():
            continue
        item = {"filename": str(a["filename"]).strip()}
        size = a.get("filesize") if a.get("filesize") is not None else a.get("file_size")
        if size is not None:
            item["filesize"] = size
        out.append(item)
    return out


def _brief(issue: dict | None) -> dict | None:
    if not issue:
        return None
    return {"id": issue.get("id"), "subject": _cut(issue.get("subject"), 200),
            "status": str((issue.get("status") or {}).get("name") or "")}


def preview_from_bundle(bundle, kind: str, task_id) -> dict:
    """Read-only card for one ticket: title, description, comments, attachment names. No file URLs."""
    issue = bundle.issue or {}
    tc = bundle.test_case_task or {}
    project = issue.get("project") or {}
    return {
        "source": kind,
        "id": issue.get("id") if issue.get("id") is not None else task_id,
        "subject": str(issue.get("subject") or ""),
        "description": _cut(issue.get("description")),
        "status": str((issue.get("status") or {}).get("name") or ""),
        "project": str(project.get("name") or project.get("id") or ""),
        "comments": [_cut(c, 4000) for c in (bundle.comments or []) if str(c).strip()][:50],
        "attachments": _attachment_names(issue),
        "test_cases": _brief(tc) if tc else None,
        "parent": _brief(bundle.parent),
    }


def preview_from_snapshot(snap: dict, pack=None, env: str | None = None, now: float | None = None) -> dict:
    """The card: the ticket, its parent, Test Cases task, subtasks and related tickets, whether the Test Cases were
    read, and the environment the ticket names (health.ticket_from_bundle). Same bundles the run will plan from."""
    from types import SimpleNamespace

    from .gap_resolver import normalize_env
    from .health import _env_findings, _ticket_envs, ticket_from_bundle
    main = bundle_from_dict(snap["main"])
    feature = [bundle_from_dict(d) for d in snap["feature"]]
    card = preview_from_bundle(main, snap["kind"], snap["task_id"])
    linked = {str(x["id"]): x for x in snap.get("linked_test_cases") or []}
    main_id = str(main.issue.get("id"))
    items = []
    for b in feature:
        if str(b.issue.get("id")) == main_id:
            continue
        items.append({**(_brief(b.issue) or {}), "via": b.via,
                      "test_cases": _brief(b.test_case_task) if b.test_case_task else None,
                      "test_cases_linked": bool(b.test_case_task and str(b.test_case_task.get("id")) in linked),
                      "has_description": bool(str(b.issue.get("description") or "").strip())})
    tc = main.test_case_task
    tc_ids = [str(b.test_case_task.get("id")) for b in [main, *feature] if b.test_case_task]
    card["test_case_tickets"] = {
        "read": bool(tc_ids),
        "ids": list(dict.fromkeys(tc_ids)),
        "linked": [x for x in snap.get("linked_test_cases") or []],
        "note": ("" if tc_ids else
                 "No Test Cases ticket found (as a child or a related ticket): the cases will be written from the "
                 "ticket text for you to review."),
    }
    card["test_cases"] = _brief(tc) if tc else None
    card["related"] = items
    task_text = "\n\n".join(f"#{b.issue['id']}:\n{b.all_text()}" for b in feature) if feature else main.all_text()
    ticket = ticket_from_bundle(main, task_text)
    named, evidence, strong = _ticket_envs(pack, ticket)
    card["target_env"] = {"named": named, "strong": sorted(strong), "evidence": evidence}
    chosen = normalize_env(env) if env else None
    check = None
    if chosen and named:                              # the same comparison the Start health check makes
        f = _env_findings(pack, SimpleNamespace(env=chosen), ticket, {})
        if f:
            check = {"env": chosen, "severity": f[0].severity, "text": f[0].text}
    card["env_check"] = check
    card["fetched_at"] = snap.get("saved_at")
    card["age_s"] = round(snapshot_age(snap, now))
    card["ttl_s"] = snapshot_ttl()
    return card
