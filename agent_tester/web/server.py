"""Local web UI for qa-agent: start/stop runs, answer the agent's questions, watch every step live, open reports.

Start it with `python -m agent_tester web` and open http://127.0.0.1:8765. Standard library only; listens on
localhost only. Runs are started as the normal CLI in a subprocess, so the web UI and the terminal behave the same.
"""
from __future__ import annotations

import json
import re
import mimetypes
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from ..preflight.tracker import task_of_run, tracker_of
from ..preflight import jira_oauth
from . import settings_api
from .plan_gate_view import gate_plan_view

ROOT = Path(__file__).resolve().parents[2]
RUNS = ROOT / "runs"
SERVER_MTIME = Path(__file__).stat().st_mtime


def code_stale() -> bool:
    """True when the web server's own code changed on disk after it started (a restart picks it up)."""
    try:
        return Path(__file__).stat().st_mtime != SERVER_MTIME
    except OSError:
        return False
PACKS = ROOT / "packs"
MEM_FIELDS = ("id", "kind", "scope", "area", "text", "status", "source", "evidence", "linked_issue",
              "created_at", "last_confirmed_at", "success_count", "failure_count")


def run_sort_key(d) -> str:
    """Newest first by the start time in the folder name (<task>-YYYYMMDD-HHMMSS); folder mtimes change
    whenever a file inside is touched, which reshuffled the list."""
    import re as _re
    m = _re.search(r"(\d{8})-(\d{6})$", d.name)
    return m.group(1) + m.group(2) if m else "0"


def _mem_db():
    """Open the memory DB without loading the embedder. value_or_ref and secrets are never sent to the browser."""
    import os
    from ..memory.store import MemoryStore
    return MemoryStore(Path(os.environ.get("MEMORY_DB", str(ROOT / "memory" / "memory.db"))), None)


def memory_list() -> list[dict]:
    st = _mem_db()
    try:
        rows = st.db.execute(f"SELECT {', '.join(MEM_FIELDS)} FROM memories ORDER BY "
                             "CASE status WHEN 'proposed' THEN 0 WHEN 'needs_recheck' THEN 1 WHEN 'active' THEN 2 ELSE 3 END, id DESC").fetchall()
        return [dict(zip(MEM_FIELDS, r)) for r in rows]
    finally:
        st.close()


def memory_change(mid: int, action: str, text: str = "") -> dict:
    from ..memory.store import STATUSES
    st = _mem_db()
    try:
        row = st.get(mid)
        if not row:
            return {"error": "no such memory"}
        status = {"approve": "active", "reject": "retired", "retire": "retired", "restore": "active",
                  "recheck": "needs_recheck"}.get(action)
        if action == "approve":
            from ..memory.service import Memory
            Memory(st, "").approve([mid])        # same as the CLI approve: retires the active facts it contradicts
        elif status in STATUSES:
            st.set_status(mid, status)
        elif action == "edit":
            text = " ".join((text or "").split())
            if not text:
                return {"error": "text is empty"}
            st.db.execute("UPDATE memories SET text = ?, embedding = NULL WHERE id = ?", (text, mid))
            st.db.commit()
        elif action == "delete":
            st.db.execute("INSERT INTO memories_fts(memories_fts, rowid, text, area, applies_when) "
                          "VALUES ('delete', ?, ?, ?, ?)", (mid, row["text"], row.get("area"), row.get("applies_when")))
            st.db.execute("DELETE FROM memories WHERE id = ?", (mid,))
            st.db.commit()
        else:
            return {"error": f"unknown action {action}"}
        return {"ok": True}
    finally:
        st.close()


def _job_on(run: str) -> bool:
    return any(j.info()["run_dir"] == run and j.proc.poll() is None for j in JOBS.values())


def _cli_on(d: Path) -> bool:
    """A run started in a terminal (python -m agent_tester test ...) writes run.pid while it goes."""
    try:
        pid = int((d / "run.pid").read_text().strip())
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
    except (OSError, ValueError):
        return False
    return b"agent_tester" in cmd


def _orphaned(d: Path, st: dict | None = None) -> bool:
    """state.json says running, but no job and no live agent_tester pid owns the run (killed, crashed, closed)."""
    st = st if st is not None else (_read_json(d / "state.json", {}) or {})
    return st.get("status") == "running" and not _live(d)


def _run_cmd(pid: int) -> list[str]:
    """argv of a live process (empty when it is gone or unreadable)."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    return [a.decode(errors="replace") for a in raw.split(b"\0") if a]


_RUN_SUBCOMMANDS = {"test", "resume", "rerun"}


def _agent_run_pid(d: Path) -> int | None:
    """The pid in run.pid, only when it is a live `python -m agent_tester <run subcommand>` process other than this
    server. A stale pid reused by another program (or by the web server itself) is never returned."""
    try:
        pid = int((d / "run.pid").read_text().strip())
    except (OSError, ValueError):
        return None
    if pid <= 1 or pid == os.getpid():
        return None
    argv = _run_cmd(pid)
    for i, a in enumerate(argv[:-1]):
        if a == "-m" and argv[i + 1] == "agent_tester":
            rest = [x for x in argv[i + 2:] if not x.startswith("-")][:1]       # global flags may come first
            return pid if rest and rest[0] in _RUN_SUBCOMMANDS else None
    return None


def _run_lock_free() -> bool:
    """No run holds the runs/.run.lock flock (every run takes it), so nothing can be writing a run's state."""
    import fcntl
    try:
        from ..config import Settings
        lock = Settings.load().runs_dir / ".run.lock"
    except Exception:  # noqa: BLE001
        lock = RUNS / ".run.lock"
    try:
        with open(lock, "a+") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            fcntl.flock(fh, fcntl.LOCK_UN)
            return True
    except OSError:
        return True


def mark_paused(d: Path) -> dict:
    """Turn an orphaned run into a paused one (resumable); never touches a live run. The run lock is checked right
    before the write, so a resume that starts in between is not overwritten."""
    if _live(d) or not _run_lock_free():
        return {"error": "a run is still going; stop it first", "status": 409}
    from ..run_state import RunState
    st = RunState(d)
    if st.data.get("status") != "running":
        return {"error": f"this run is {st.data.get('status', 'unknown')}, not orphaned", "status": 409}
    if _live(d) or not _run_lock_free():
        return {"error": "a run just started; try again when it stops", "status": 409}
    st.checkpoint("marked paused: the run process was gone (orphaned)", status="paused")
    return {"ok": True}                       # run.pid is left alone: a dead pid already reads as not live


def cancel_run(d: Path) -> dict:
    """Ask a live terminal/other-process run to stop: SIGINT to the pid in run.pid, only when /proc shows it is a
    `python -m agent_tester` run process (not this server, not a reused pid). The run turns it into 'paused'."""
    pid = _agent_run_pid(d)
    if pid is None:
        return {"error": "no live agent_tester run process owns this run", "status": 409}
    try:
        os.kill(pid, signal.SIGINT)
    except OSError as e:
        return {"error": f"could not signal the run: {e.strerror or type(e).__name__}", "status": 409}
    return {"ok": True}


def _live(d: Path) -> bool:
    return _job_on(d.name) or _cli_on(d)


def save_guide(d: Path, text: str) -> dict:
    """Store a guidance note. Live runs read it at the next model call; idle notes wait for resume/rerun."""
    from ..redact import redact, scrub_secrets
    text = scrub_secrets(redact(str(text or "").strip()))[:2000]
    if not text:
        return {"error": "write something for the agent first", "status": 400}
    live = _live(d)
    from datetime import datetime
    from .. import guidance as G
    nid = G.new_id()
    with open(d / "guidance.jsonl", "a") as f:
        f.write(json.dumps({
            "id": nid,
            "at": datetime.now().isoformat(timespec="seconds"),
            "text": text,
            "when": "live" if live else "queued",
        }) + "\n")
    return {"ok": True, "queued": not live, "id": nid}


def queue_request(d: Path, b: dict) -> dict:
    """The page's Redo / Undo / account switch. Only appends a request: the run process owns state.json and applies it
    at its next poll (a live run) or at resume. The case must be in this run's plan."""
    from .. import case_queue as CQ
    op = str(b.get("op") or "redo")
    if op not in ("redo", "undo", "account"):
        return {"error": "unknown queue operation", "status": 400}
    row = {k: str(b.get(k) or "")[:200] for k in ("case", "mode", "reason", "target", "app", "account")}
    row = {k: v for k, v in row.items() if v}
    if op == "redo":
        ids = {c.get("id") for c in ((_read_json(d / "state.json", {}) or {}).get("plan") or {}).get("cases") or []}
        if row.get("case") not in ids:
            return {"error": "that case is not in this run's plan", "status": 400}
        row["mode"] = row.get("mode") if row.get("mode") in CQ.MODES else "after_current"
    elif not row.get("target"):
        return {"error": "say which queued item", "status": 400}
    if op == "account" and "account" not in b:
        return {"error": "say which account", "status": 400}
    req = CQ.add_request(d, op, **row)
    return {"ok": True, "rid": req["rid"], "queued": not _live(d)}


def apply_headed(args: list[str], headed: bool) -> list[str]:
    """Append --headed once when the UI asks to show the browser."""
    if headed and "--headed" not in args:
        return [*args, "--headed"]
    return args


def knowledge() -> list[dict]:
    """Each pack's self-built knowledge base (learned.md) plus its hand-written facts.md, read-only facts."""
    out = []
    for p in sorted(PACKS.iterdir()) if PACKS.exists() else []:
        if p.name.startswith("_") or not (p / "pack.yaml").exists():
            continue
        lf, ff = p / "learned.md", p / "facts.md"
        out.append({"pack": p.name, "learned": lf.read_text() if lf.is_file() else "",
                    "facts": ff.read_text() if ff.is_file() else "",
                    "updated": lf.stat().st_mtime if lf.is_file() else None})
    return out
def packs_view() -> list[dict]:
    """Packs and their environments for the read-only Settings section: names, project ids, app addresses and
    account role names. Never usernames, password env names or anything else from an account entry."""
    import yaml
    out = []
    for p in sorted(PACKS.iterdir()) if PACKS.exists() else []:
        if p.name.startswith("_") or not (p / "pack.yaml").exists():
            continue
        try:
            cfg = yaml.safe_load((p / "pack.yaml").read_text()) or {}
        except Exception:  # noqa: BLE001 - one broken pack must not hide the others
            out.append({"slug": p.name, "name": p.name, "error": "pack.yaml could not be read", "apps": []})
            continue
        apps = []
        for name, a in (cfg.get("apps") or {}).items():
            a = a if isinstance(a, dict) else {}
            apps.append({"name": str(name), "label": str(a.get("label") or name),
                         "envs": {str(k): str(v) for k, v in (a.get("envs") or {}).items() if v},
                         "accounts": sorted(str(k) for k in (a.get("accounts") or {}))})
        out.append({"slug": str(cfg.get("slug") or p.name), "name": str(cfg.get("name") or p.name),
                    "redmine_projects": [str(x) for x in (cfg.get("redmine") or {}).get("project_ids") or []],
                    "jira_keys": [str(x) for x in (cfg.get("jira") or {}).get("project_keys") or []], "apps": apps})
    return out


STATIC = Path(__file__).with_name("index.html")
# Files the page loads besides itself. An allowlist, so no path from the URL ever reaches the filesystem.
# astryx-theme.css: the Astryx neutral theme tokens (MIT, Meta Platforms, Inc.; see static/ASTRYX-LICENSE).
ASSETS = {"astryx-theme.css": (Path(__file__).with_name("static") / "astryx-theme.css", "text/css; charset=utf-8")}
JOBS: dict[str, "Job"] = {}
SECRET_WORDS = ("password", "secret", "token", "api key")


class Job:
    """One CLI run started from the browser: its console output and a pipe for answers."""

    def __init__(self, args: list[str]):
        self.id = uuid.uuid4().hex[:8]
        self.args = args
        self.started = time.time()
        self.out = ""
        self.pending: dict | None = None      # the question the run is waiting on (from an ASK marker line)
        self._buf = ""
        self._saved = 0                       # how much of out is already in runs/<run>/console.log
        # resume doesn't print "Run folder:", but its run is the argument
        self.run_hint = Path(args[1]).name if len(args) > 1 and args[0] in ("resume", "bugs") else None
        self.lock = threading.Lock()
        env = {**os.environ, "PYTHONUNBUFFERED": "1", "QA_WEB": "1"}
        # Headed browser: CLI flag wins; else honor QA_HEADED already in the environment.
        if "--headed" in args:
            env["QA_HEADED"] = "1"
        self.proc = subprocess.Popen([sys.executable, "-u", "-m", "agent_tester", *args], cwd=ROOT,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     env=env, start_new_session=True)
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        fd = self.proc.stdout.fileno()
        while True:
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            self._feed(chunk.decode("utf-8", "replace"))
            self._persist()
        with self.lock:
            self.out += self._buf
            self._buf = ""
        self._persist()

    def _persist(self):
        """Append new console text to runs/<run>/console.log so it is still there after the run stops,
        pauses, or the web server restarts."""
        try:
            with self.lock:
                text, start = self.out, self._saved
            run = _run_dir_from(text) or self.run_hint
            if not run or len(text) == start:
                return
            d = RUNS / run
            if not d.is_dir():
                return
            with open(d / "console.log", "a", encoding="utf-8") as f:
                if start == 0:
                    f.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')}  agent_tester {' '.join(self.args)} ===\n")
                f.write(text[start:])
            with self.lock:
                self._saved = len(text)
        except OSError:
            pass

    def _feed(self, text: str):
        """Marker lines become a readable question (no newline, the answer is echoed after it) and set pending.
        Other text goes straight to the console; a partial line is held only while it could be a marker."""
        from ..auto import ASK_END, ASK_MARK
        with self.lock:
            self._buf += text
            while self._buf:
                if self._buf.startswith(ASK_END):          # the run withdrew its question (guidance ended the wait)
                    self._buf = self._buf[len(ASK_END):]
                    self.pending = None
                    continue
                if ASK_END.startswith(self._buf):          # may be the start of that marker: wait for the rest
                    break
                if self._buf.startswith(ASK_MARK):
                    if "\n" not in self._buf:
                        break
                    line, self._buf = self._buf.split("\n", 1)
                    try:
                        q = json.loads(line[len(ASK_MARK):])
                    except ValueError:
                        q = {"prompt": line[len(ASK_MARK):], "secret": False}
                    q["secret"] = bool(q.get("secret"))      # the CLI knows which questions are secret; trust it
                    self.pending = q
                    if self.out and not self.out.endswith("\n"):
                        self.out += "\n"
                    self.out += str(q.get("prompt", "")) + " "
                    continue
                i = self._buf.find(ASK_MARK)
                if i == -1:
                    keep = 0
                    for k in range(1, len(ASK_MARK)):          # a marker may be split across reads
                        if self._buf.endswith(ASK_MARK[:k]):
                            keep = k
                    self.out += self._buf[:len(self._buf) - keep]
                    self._buf = self._buf[len(self._buf) - keep:]
                    break
                self.out += self._buf[:i]
                self._buf = self._buf[i:]

    def info(self, since: int = 0) -> dict:
        with self.lock:
            text = self.out
        running = self.proc.poll() is None
        if self.pending and running:
            waiting, prompt, secret = True, str(self.pending.get("prompt", "")), bool(self.pending.get("secret"))
        else:  # fallback for any prompt that did not come through ask_line
            tail = text.rstrip().splitlines()[-1] if text.strip() else ""
            waiting = running and not text.endswith("\n") and bool(tail)
            prompt, secret = (tail if waiting else ""), waiting and any(w in tail.lower() for w in SECRET_WORDS)
        return {"id": self.id, "args": self.args, "started": self.started, "running": self.proc.poll() is None,
                "code": self.proc.poll(), "out": text[since:], "len": len(text), "waiting": waiting,
                "secret": secret, "prompt": prompt,
                "run_dir": _run_dir_from(text) or self.run_hint}

    def answer(self, text: str):
        if self.proc.poll() is None:
            info = self.info()
            secret = info["secret"]
            self.proc.stdin.write((text + "\n").encode())
            self.proc.stdin.flush()
            with self.lock:
                self.pending = None
                self.out += ("********" if secret and text else text) + "\n"
            self._persist()

    def stop(self):
        if self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGINT)        # same as Ctrl+C: the run pauses and can be resumed


def _subtasks_of(d: Path) -> bool:
    """Whether a run was started with its subtasks (feature mode). Older runs didn't record it: default on."""
    st = _read_json(d / "state.json", {}) or {}
    return (st.get("mode") or {}).get("subtasks", True) is not False


def _run_dir_from(text: str) -> str | None:
    for line in text.splitlines():
        if "Run folder:" in line:
            return Path(line.split("Run folder:")[1].strip()).name
    return None


def _read_json(p: Path, default=None):
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return default


def _jira_allow_post() -> bool:
    """JIRA_ALLOW_POST through the central settings accessor (file > env/.env > default off)."""
    from ..config import env_flag
    return env_flag("JIRA_ALLOW_POST")


GATE_MARKS = ("plan drafted", "stopped at plan gate", "user stopped at plan gate", "dry run: stopped after plan gate")


def run_phase(st: dict, live: bool) -> str | None:
    """Where a run is before and around the plan gate, so the pill can say more than "running" or "new":
    fetching (state not written yet), planning (no plan yet), plan_gate (plan shown, waiting for the user),
    testing (plan approved), stopped_at_gate (not running, plan drafted but never approved). None otherwise.
    The drafted plan is saved as plan_draft the moment it exists (plan only after the questions are answered), and the
    checkpoint "plan drafted: waiting at the plan gate" marks the gate from then on."""
    at_gate = bool(st.get("plan")) or bool(st.get("plan_draft")) or any(str(c.get("label", "")).startswith(GATE_MARKS)
                                          for c in st.get("checkpoints") or [])
    if live:
        if not st:
            return "fetching"
        # Approved, or already producing results / running a case (older state files, or a save that came
        # before the approval was written): the plan gate is behind it.
        if st.get("approved") or st.get("results") \
                or any((e or {}).get("status") == "running" for e in st.get("queue") or []):
            return "testing"
        return "plan_gate" if at_gate else "planning"
    if at_gate and not st.get("approved") and st.get("status") in ("new", "stopped", "blocked"):
        return "stopped_at_gate"
    return None


def run_summary(d: Path, *, jira_allow_post: bool | None = None) -> dict:
    st = _read_json(d / "state.json", {}) or {}
    plan = st.get("plan") or {}
    results = st.get("results") or {}
    counts: dict = {}
    for r in results.values():
        v = (r or {}).get("verdict")
        if v:
            counts[v] = counts.get(v, 0) + 1
    cps = st.get("checkpoints") or []
    live = _live(d)
    task = plan.get("task_id") or task_of_run(d.name)
    is_jira = tracker_of(task) == "jira"
    allow = _jira_allow_post() if jira_allow_post is None else jira_allow_post
    can_send = bool(is_jira and allow and results and not st.get("tracker_comment"))
    return {"id": d.name, "task": task, "tracker": tracker_of(task), "sent": bool(st.get("tracker_comment")),
            "jira_allow_post": allow, "can_send_jira": can_send,
            "env": plan.get("env") or st.get("env"),       # the plan has it once drafted; state.env from the start
            "phase": run_phase(st, live),
            "status": "running" if live else ("orphaned" if st.get("status") == "running" else st.get("status", "unknown")),
            "external": bool(live and not _job_on(d.name)), "cases": len(plan.get("cases") or []),
            "done": len(results), "counts": counts,
            "current": (next((e.get("case_id") for e in st.get("queue") or [] if e.get("status") == "running"), None)
                        or next((c.get("id") for c in plan.get("cases") or [] if c.get("id") not in results
                                 and (not (st.get("mode") or {}).get("cases") or c.get("id") in (st.get("mode") or {}).get("cases"))), None)) if live else None, "started": cps[0]["at"] if cps else None,
            "last": cps[-1]["label"] if cps else None, "mtime": d.stat().st_mtime,
            "label": (d / "label.txt").read_text().strip() if (d / "label.txt").exists() else "",
            "report": next((f.name for f in (d / "report.html", d / "report.pdf") if f.exists()), None)}


def run_detail(d: Path) -> dict:
    st = _read_json(d / "state.json", {}) or {}
    shots = sorted((p.name for p in (d / "shots").glob("*.png")), key=lambda n: (d / "shots" / n).stat().st_mtime) \
        if (d / "shots").exists() else []
    progress = (d / "progress.log").read_text() if (d / "progress.log").exists() else ""
    reports = [f.name for f in d.iterdir() if f.name.startswith(("report", "bug")) or f.suffix == ".md"]
    summary = run_summary(d)
    return {"summary": summary, "plan": st.get("plan"), "results": st.get("results"),
            # the plan as cards, only while the run waits at the requirement questions or the plan gate (None otherwise:
            # the page shows the console text). plan_draft is the newest draft; plan is the fallback.
            "gate": gate_plan_view(st) if summary.get("phase") == "plan_gate" else None,
            "preflight": st.get("preflight"),
            "values": st.get("values"), "checkpoints": st.get("checkpoints"), "ledger": st.get("ledger"),
            "compactions": st.get("compactions") or [], "case_ledgers": st.get("case_ledgers") or {},
            "action_log": (st.get("action_log") or [])[-400:], "shots": shots, "progress": progress,
            "reports": sorted(reports), "model": st.get("model"), "mode": st.get("mode"),
            "prompt": cli_prompt(d), "queue": queue_view(d, st), "guidance": guidance_view(d),
            "usage": usage_summary(d / "trace.jsonl")}


def guidance_view(d: Path) -> dict:
    """Per-note delivery status for the guide box (ids, text and states only)."""
    from .. import guidance as G
    try:
        return G.view(d)
    except Exception:  # noqa: BLE001
        return {"notes": [], "waiting_on": ""}


def queue_view(d: Path, st: dict) -> dict:
    """Queue entries, attempts, flaky cases and not-yet-applied requests, for the Cases tab (ids and statuses only)."""
    if not st.get("queue"):
        return {"entries": [], "log": [], "pending": [], "attempts": {}, "flaky": []}
    from .. import case_queue as CQ
    from types import SimpleNamespace
    try:
        return CQ.view(SimpleNamespace(data=st, dir=d))
    except Exception:  # noqa: BLE001  a half-written state file must not break the page
        return {"entries": [], "log": [], "pending": [], "attempts": {}, "flaky": []}


_USAGE_CACHE: dict[str, tuple[int, int, dict]] = {}
_USAGE_CACHE_MAX = 64


def usage_summary(p: Path) -> dict:
    """Token totals for the run page. The run detail is polled every few seconds and trace.jsonl only grows, so the
    totals are kept per file and recomputed only when its mtime or size changes."""
    from ..usage_log import summarize
    try:
        stt = Path(p).stat()
        key = (stt.st_mtime_ns, stt.st_size)
    except OSError:
        return summarize(p)
    hit = _USAGE_CACHE.get(str(p))
    if hit and hit[:2] == key:
        return dict(hit[2])
    tot = summarize(p)
    if len(_USAGE_CACHE) >= _USAGE_CACHE_MAX:
        _USAGE_CACHE.pop(next(iter(_USAGE_CACHE)), None)
    _USAGE_CACHE[str(p)] = (*key, tot)
    return dict(tot)


def cli_prompt(d: Path) -> dict | None:
    """The question a terminal run is waiting on (runs/<run>/prompt.json), only while that run is alive.
    Runs started from this page use the Job pipe instead and never write the file."""
    from .. import prompt_channel
    return prompt_channel.pending(d) if _cli_on(d) else None


def trace_lines(d: Path, since: int) -> dict:
    p = d / "trace.jsonl"
    if not p.exists():
        return {"lines": [], "next": since}
    rows = p.read_text(errors="replace").splitlines()
    out = []
    for raw in rows[since:]:
        try:
            out.append(json.loads(raw))
        except ValueError:
            continue
    return {"lines": out, "next": len(rows)}


def _safe(base: Path, rel: str) -> Path | None:
    p = (base / unquote(rel)).resolve()
    return p if str(p).startswith(str(base.resolve()) + os.sep) and p.is_file() else None


def _loopback_peer(addr: str) -> bool:
    import ipaddress
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    return ip.is_loopback or bool(getattr(ip, "ipv4_mapped", None) and ip.ipv4_mapped.is_loopback)


# Hostname 127.x.x.x, localhost or [::1], with an optional port. Nothing else (no ::ffff:127.0.0.1, no "localhost.").
_LOOPBACK_HOST = re.compile(r"(?:localhost|127(?:\.(?:25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])){3}|\[::1\])(?::[0-9]{1,5})?",
                            re.IGNORECASE)
HOST_REFUSED = "This server only accepts requests addressed to this computer"


def _loopback_host(host_header: str) -> bool:
    """Host header names this computer: refuses DNS-rebinding pages, whose Origin and Host are both the attacker's name."""
    return bool(_LOOPBACK_HOST.fullmatch((host_header or "").strip()))


def _loopback_bind(host: str) -> bool:
    """The --host the server listens on is this computer only (127.x, localhost, ::1)."""
    return _loopback_host(f"[{host}]" if ":" in host else host)


def _oauth_page(ok: bool, msg: str) -> str:
    import html
    return ("<!doctype html><meta charset=utf-8><title>qa-agent: Jira</title>"
            "<body style='font:16px system-ui;background:#0b1220;color:#e2e8f0;display:grid;place-items:center;height:100vh'>"
            f"<div style='max-width:520px'><h2>{'Jira connected' if ok else 'Jira was not connected'}</h2>"
            f"<p>{html.escape(msg)}</p></div></body>")


# Tickets fetched on the run screen, by (tracker, id). The run starts from this copy (see /api/start), so the
# cases come from exactly what the card showed and related tickets are not fetched twice. Read only.
_TICKETS: dict[tuple[str, str], dict] = {}
_TICKETS_LOCK = threading.Lock()
_TICKETS_KEEP = 20
_CACHE_FILE_MAX_AGE_S = 86400


def _fetch_ticket_snapshot(kind: str, task_id):
    """Fetch the ticket and what the run reads with it (Test Cases, parent, subtasks, related). Returns (snap, pack)."""
    from ..config import Settings
    from ..main import _tc_prefix, tracker_for
    from ..preflight.pack_loader import NoPackFound, find_pack
    from ..preflight.tracker import MemoClient, build_snapshot
    settings = Settings.load()
    memo = MemoClient(tracker_for(settings, task_id))
    first = memo.issue(task_id)
    proj = str(task_id).rsplit("-", 1)[0] if kind == "jira" else (first.get("project") or {}).get("id")
    try:
        pack = find_pack(settings.packs_dir, [proj])
    except NoPackFound:
        pack = None
    prefix = _tc_prefix(pack, kind) if pack is not None else "Test Cases - "
    snap = build_snapshot(memo, kind, task_id, prefix)
    with _TICKETS_LOCK:
        _TICKETS[(kind, str(task_id))] = snap
        while len(_TICKETS) > _TICKETS_KEEP:
            _TICKETS.pop(next(iter(_TICKETS)))
    return snap, pack


def _pack_for_snapshot(snap: dict):
    from ..config import Settings
    from ..preflight.pack_loader import NoPackFound, find_pack
    issue = snap["main"]["issue"]
    proj = str(snap["task_id"]).rsplit("-", 1)[0] if snap["kind"] == "jira" else (issue.get("project") or {}).get("id")
    try:
        return find_pack(Settings.load().packs_dir, [proj])
    except NoPackFound:
        return None


def _ticket_get(q: dict) -> tuple[int, dict]:
    """Read-only ticket card for the run screen. Never creates, edits or comments on an issue."""
    from ..preflight.jira import JiraError
    from ..preflight.redmine import RedmineError
    from ..preflight.tracker import TRACKERS, parse_task_ref, preview_from_snapshot, snapshot_fresh
    ref = str(q.get("task") or "").strip()
    forced = str(q.get("tracker") or "").strip().lower() or None
    if forced and forced not in TRACKERS:
        return 400, {"error": "tracker must be redmine or jira"}
    if not ref:
        return 400, {"error": "enter a Redmine task number or a Jira key like PROJ-123"}
    try:
        kind, task_id = parse_task_ref(ref, forced)
        refresh = str(q.get("refresh") or "") in ("1", "true", "yes")
        with _TICKETS_LOCK:
            snap = _TICKETS.get((kind, str(task_id)))
        cached = bool(snap) and not refresh and snapshot_fresh(snap)
        pack = _pack_for_snapshot(snap) if cached else None
        if not cached:
            snap, pack = _fetch_ticket_snapshot(kind, task_id)
        card = preview_from_snapshot(snap, pack, str(q.get("env") or "") or None)
        card["cached"] = cached
        return 200, card
    except ValueError as e:
        return 400, {"error": str(e)}
    except (RedmineError, JiraError) as e:
        msg = str(e)
        body = {"error": msg}
        if any(x in msg.lower() for x in ("not set", "settings", "not connected", "connect jira", "sign in")):
            body["connect"] = True
        return 400, body
    except OSError as e:                      # network down, DNS, refused
        return 502, {"error": f"cannot reach the tracker: {type(e).__name__}"}


def _ticket_cache_file(kind: str, task_id) -> Path | None:
    """The ticket copy the run screen showed, as a file for `--ticket-cache`. Older than QA_TICKET_CACHE_S (default
    5 min): fetched again first. Never fetched on this screen: None, and the run fetches it itself as before."""
    from ..preflight.tracker import snapshot_fresh, write_snapshot
    with _TICKETS_LOCK:
        snap = _TICKETS.get((kind, str(task_id)))
    if snap is None:
        return None
    if not snapshot_fresh(snap):
        try:
            from ..preflight.tracker import parse_task_ref
            snap, _pack = _fetch_ticket_snapshot(kind, parse_task_ref(str(task_id), kind)[1])
        except Exception:                     # noqa: BLE001  the run will fetch it and report the real error
            return None
    d = RUNS / ".ticket-cache"
    path = d / f"{kind}-{task_id}-{int(time.time())}-{uuid.uuid4().hex[:6]}.json"
    write_snapshot(path, snap)
    for old in d.glob("*.json"):
        try:
            if time.time() - old.stat().st_mtime > _CACHE_FILE_MAX_AGE_S:
                old.unlink()
        except OSError:
            pass
    return path


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def parse_request(self) -> bool:
        """Every request on every method (static page included) must be addressed to this computer, unless the server was
        started with an explicit non-loopback --host (then only the per-route loopback rules apply)."""
        if not super().parse_request():
            return False
        if getattr(self.server, "any_host", False):
            return True
        hosts = self.headers.get_all("Host") or []
        if len(hosts) == 1 and _loopback_host(hosts[0]):
            return True
        self.close_connection = True
        api = urlparse(self.path).path.startswith("/api/")
        body = (json.dumps({"error": HOST_REFUSED}) if api else HOST_REFUSED + "\n").encode()
        try:
            self.send_response(403)
            self.send_header("Content-Type", "application/json" if api else "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        return False

    def _send(self, code: int, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else (json.dumps(body, default=str) if ctype == "application/json"
                                                      else str(body)).encode()
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True      # the browser left (reload, tab closed, newer poll) before the reply; harmless

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return {}

    def _local_json(self) -> str | None:
        """Why a state-changing request is refused (None = fine): it must be JSON from this page, not a cross-site form."""
        if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
            return "send JSON (Content-Type: application/json)"
        origin = self.headers.get("Origin")
        if origin and urlparse(origin).netloc != self.headers.get("Host"):
            return "cross-site request refused"
        return None

    @staticmethod
    def _is_settings_test(parts: list[str]) -> bool:
        return len(parts) == 4 and parts[:3] == ["api", "settings", "test"]

    @staticmethod
    def _needs_loopback(parts: list[str]) -> bool:
        """Routes that start, answer, stop or delete work, or reach out with credentials (Test connection): only a page
        opened on this computer (Host is loopback) may call them, so a DNS-rebinding page (Origin and Host both the
        attacker's name) is refused even though they match."""
        if parts in (["api", "start"], ["api", "runs", "delete_many"]) or Handler._is_settings_test(parts):
            return True
        return len(parts) == 4 and ((parts[:2] == ["api", "jobs"] and parts[3] in ("input", "stop"))
                                    or (parts[:2] == ["api", "runs"] and parts[3] == "delete"))

    def _refusal(self, parts: list[str]) -> str | None:
        """Why a POST is refused before any route runs (None = fine). Every state-changing route goes through here once, so a
        new route cannot be added unguarded: JSON from this page (a cross-site form can only send text/plain, urlencoded or
        multipart without a preflight) and, for the risky ones, a loopback Host."""
        why = self._local_json()
        if why:
            return why
        if self._needs_loopback(parts) and not _loopback_host(self.headers.get("Host", "")):
            return "this action is accepted from this computer only"
        if self._is_settings_test(parts):
            # Test connection sends saved (or typed) credentials to a server named in the request: a client on this
            # computer only, even when --host opened the server to the network, and the page's own Origin is required.
            if not _loopback_peer(self.client_address[0]):
                return "this action is accepted from this computer only"
            if not self.headers.get("Origin"):
                return "cross-site request refused"
        return None

    def do_PUT(self):
        try:
            parts = [p for p in urlparse(self.path).path.split("/") if p]
            if parts == ["api", "settings"]:
                why = self._local_json()
                if why:
                    return self._send(403, {"error": why})
                r = settings_api.save_settings(self._body())
                return self._send(400 if "error" in r else 200, r)
            return self._send(404, {"error": "unknown endpoint"})
        except Exception as e:  # noqa: BLE001
            return self._send(500, {"error": f"{type(e).__name__}"})

    def _run(self, name: str) -> Path | None:
        d = (RUNS / name).resolve()
        return d if d.parent == RUNS.resolve() and d.is_dir() else None

    def do_GET(self):
        try:
            u = urlparse(self.path)
            parts = [p for p in u.path.split("/") if p]
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            if not parts:
                return self._send(200, STATIC.read_bytes(), "text/html; charset=utf-8")
            if len(parts) == 2 and parts[0] == "static":
                asset = ASSETS.get(parts[1])
                if not asset or not asset[0].is_file():
                    return self._send(404, {"error": "no such file"})
                return self._send(200, asset[0].read_bytes(), asset[1])
            if parts == ["api", "runs"]:
                ds = sorted((d for d in RUNS.iterdir() if d.is_dir() and not d.name.startswith(".")),
                            key=run_sort_key, reverse=True) if RUNS.exists() else []
                allow = _jira_allow_post()
                return self._send(200, [run_summary(d, jira_allow_post=allow) for d in ds[:100]])
            if parts == ["api", "version"]:
                return self._send(200, {"stale": code_stale()})
            if parts == ["api", "jobs"]:
                return self._send(200, [j.info(len(j.out)) for j in JOBS.values()])
            if parts == ["api", "knowledge"]:
                return self._send(200, knowledge())
            if parts == ["api", "memory"]:
                return self._send(200, memory_list())
            if parts == ["api", "packs"]:
                return self._send(200, packs_view())
            if parts == ["api", "settings"]:
                return self._send(200, settings_api.get_settings())
            if parts == ["api", "jira", "oauth", "status"]:
                return self._send(200, jira_oauth.status(_jira_allow_post()))
            if parts == ["api", "ticket"]:
                return self._send(*_ticket_get(q))
            if parts == ["api", "jira", "oauth", "callback"]:
                # Atlassian sends the browser here. No Origin rule applies to a navigation; the one-shot state does.
                # The redirect is always http://127.0.0.1:<port>, so a real callback only comes from this computer.
                if not _loopback_peer(self.client_address[0]):
                    return self._send(403, _oauth_page(False, "Sign-in replies are only taken from this computer."),
                                      "text/html; charset=utf-8")
                ok, msg = jira_oauth.FLOW.complete(q)
                return self._send(200 if ok else 400, _oauth_page(ok, msg), "text/html; charset=utf-8")
            if len(parts) >= 3 and parts[:2] == ["api", "runs"]:
                d = self._run(parts[2])
                if not d:
                    return self._send(404, {"error": "no such run"})
                if len(parts) == 3:
                    return self._send(200, run_detail(d))
                if parts[3] == "console":
                    f = d / "console.log"
                    text = f.read_text(errors="replace")[-300_000:] if f.is_file() else ""
                    return self._send(200, {"text": text})
                if parts[3] == "trace":
                    return self._send(200, trace_lines(d, int(q.get("since", 0))))
                if parts[3] == "file":
                    f = _safe(d, q.get("path", ""))
                    if not f:
                        return self._send(404, {"error": "no such file"})
                    return self._send(200, f.read_bytes(), mimetypes.guess_type(f.name)[0] or "text/plain")
            if len(parts) == 4 and parts[:2] == ["api", "jobs"] and parts[3] == "out":
                j = JOBS.get(parts[2])
                return self._send(200, j.info(int(q.get("since", 0)))) if j else self._send(404, {"error": "no job"})
            return self._send(404, {"error": "unknown endpoint: this server is older than the page. Stop agent_tester web and start it again."})
        except Exception as e:  # noqa: BLE001
            return self._send(500, {"error": f"{type(e).__name__}: {e}"})

    def do_POST(self):
        try:
            parts = [p for p in urlparse(self.path).path.split("/") if p]
            why = self._refusal(parts)        # JSON + same Origin for every POST, before the body is read and before any route
            if why:
                return self._send(403, {"error": why})
            b = self._body()
            if len(parts) == 4 and parts[:2] == ["api", "memory"] and parts[2].isdigit():
                r = memory_change(int(parts[2]), parts[3], str(b.get("text", "")))
                return self._send(400 if "error" in r else 200, r)
            if len(parts) == 4 and parts[:2] == ["api", "runs"]:
                d = self._run(parts[2])
                if not d:
                    return self._send(404, {"error": "no such run"})
                if parts[3] == "answer":           # answer to a terminal run's question (card); first answer wins
                    from .. import prompt_channel
                    if urlparse("//" + (self.headers.get("Host") or "")).hostname not in ("127.0.0.1", "localhost", "::1"):
                        return self._send(403, {"error": "answers are accepted from this computer only"})
                    if not _cli_on(d) or not prompt_channel.submit_answer(d, str(b.get("id", "")), str(b.get("text", ""))):
                        return self._send(409, {"error": "that question is no longer waiting (answered elsewhere or withdrawn)"})
                    return self._send(200, {"ok": True})
                if parts[3] == "guide":            # note for the agent; live → next model call; idle → next resume/rerun
                    r = save_guide(d, b.get("text", ""))
                    return self._send(r.pop("status", 200) if "error" in r else 200, r)
                if parts[3] == "queue":            # Redo / Undo / account for one attempt; applied by the run itself
                    r = queue_request(d, b)
                    return self._send(r.pop("status", 200) if "error" in r else 200, r)
                if parts[3] in ("cancel", "mark-paused"):   # this computer only, JSON from this page (as /answer)
                    why = (None if _loopback_host(self.headers.get("Host", ""))
                                                 and _loopback_peer(self.client_address[0])
                                                 else "this action is accepted from this computer only")
                    if why:
                        return self._send(403, {"error": why})
                if parts[3] == "cancel":           # SIGINT to a live terminal run (run.pid, agent_tester run only)
                    r = cancel_run(d)
                    return self._send(r.pop("status", 200) if "error" in r else 200, r)
                if parts[3] == "mark-paused":
                    r = mark_paused(d)
                    return self._send(r.pop("status", 200) if "error" in r else 200, r)
                if _live(d):
                    return self._send(409, {"error": "this run is still going; stop it first"})
                if parts[3] == "delete":
                    import shutil
                    shutil.rmtree(d)
                    return self._send(200, {"ok": True})
                if parts[3] == "label":
                    (d / "label.txt").write_text(str(b.get("label", "")).strip()[:200] + "\n")
                    return self._send(200, {"ok": True})
                if parts[3] == "report":           # build report.html from the cases finished so far
                    if not (_read_json(d / "state.json", {}) or {}).get("plan"):
                        return self._send(400, {"error": "this run has no plan yet, so there is nothing to report"})
                    try:
                        r = subprocess.run([sys.executable, "-m", "agent_tester", "report", str(d)], cwd=ROOT,
                                           capture_output=True, text=True, timeout=300)
                    except subprocess.TimeoutExpired:
                        return self._send(504, {"error": "building the report took too long"})
                    if r.returncode != 0 or not (d / "report.html").exists():
                        tail = (r.stdout + r.stderr).strip().splitlines()[-3:]
                        return self._send(500, {"error": "report not built: " + " ".join(tail)})
                    return self._send(200, {"ok": True})
                if parts[3] == "delete_shot":
                    f = _safe(d, "shots/" + Path(str(b.get("name", ""))).name)
                    if not f or f.suffix.lower() != ".png":
                        return self._send(404, {"error": "no such screenshot"})
                    f.unlink()
                    return self._send(200, {"ok": True})
                return self._send(404, {"error": "unknown endpoint: this server is older than the page. Stop agent_tester web and start it again."})
            if parts == ["api", "runs", "delete_many"]:
                done, skipped = [], []
                import shutil
                for name in b.get("ids") or []:
                    d = self._run(str(name))
                    if d and not _live(d):
                        shutil.rmtree(d); done.append(d.name)
                    else:
                        skipped.append(str(name))
                return self._send(200, {"deleted": done, "skipped": skipped})
            if parts == ["api", "knowledge"]:
                name = str(b.get("pack", ""))
                d = (PACKS / name).resolve()
                if not name or d.parent != PACKS.resolve() or not (d / "pack.yaml").exists():
                    return self._send(404, {"error": "no such pack"})
                text = str(b.get("learned", ""))
                if len(text) > 200_000:
                    return self._send(400, {"error": "too long"})
                (d / "learned.md").write_text(text if text.endswith("\n") else text + "\n")
                return self._send(200, {"ok": True})
            if len(parts) == 4 and parts[:3] == ["api", "settings", "test"]:
                vals = b.get("values")
                if vals is not None and not isinstance(vals, dict):
                    return self._send(400, {"error": "send {\"values\": {...}}"})
                return self._send(200, settings_api.test_connection(parts[3], str(b.get("auth") or "") or None, vals))
            if parts == ["api", "jira", "oauth", "start"]:
                why = (None if _loopback_host(self.headers.get("Host", ""))
                                             else "open the web UI at http://127.0.0.1:<port> to connect Jira")
                if why:
                    return self._send(403, {"error": why})
                from ..config import Settings
                st = Settings.load()
                port = (self.headers.get("Host") or "").rsplit(":", 1)[-1]
                if not port.isdigit():
                    return self._send(400, {"error": "open the web UI by its address (host:port) to connect Jira"})
                try:
                    url = jira_oauth.FLOW.start(f"http://127.0.0.1:{port}{jira_oauth.CALLBACK_PATH}",
                                                mcp_url=st.jira_mcp_url or jira_oauth.MCP_URL, allow_send=st.jira_allow_post,
                                                jira_url=st.jira_url, cloud_id=st.jira_cloud_id)
                except jira_oauth.OAuthUnavailable as e:
                    return self._send(409, {"error": str(e)})
                return self._send(200, {"authorize_url": url})
            if parts == ["api", "jira", "oauth", "disconnect"]:
                why = (None if _loopback_host(self.headers.get("Host", ""))
                                             else "open the web UI at http://127.0.0.1:<port> to connect Jira")
                if why:
                    return self._send(403, {"error": why})
                jira_oauth.disconnect()
                return self._send(200, {"ok": True, **jira_oauth.status(_jira_allow_post())})
            if parts == ["api", "start"]:
                if any(j.proc.poll() is None for j in JOBS.values()):
                    return self._send(409, {"error": "a run is already going; stop it or wait for it to finish"})
                if b.get("rerun"):
                    d = self._run(str(b["rerun"]))
                    if not d:
                        return self._send(404, {"error": "no such run"})
                    task = task_of_run(d.name)
                    st = _read_json(d / "state.json", {}) or {}
                    args = ["rerun", task, "--from", str(d)]
                    if not st.get("plan"):          # cancelled before planning: start the same task again
                        env = st.get("env") or "staging"
                        args = ["test", task, "--env", str(env)]
                        only = (st.get("mode") or {}).get("cases") or []
                        if only:
                            args += ["--cases", ",".join(only)]
                    elif str(b.get("cases") or "").strip():
                        args += ["--cases", str(b["cases"]).replace(" ", "")]
                    elif b.get("failed"):
                        args.append("--failed")
                elif b.get("fresh"):
                    d = self._run(str(b["fresh"]))
                    if not d:
                        return self._send(404, {"error": "no such run"})
                    env = "staging"
                    try:
                        env = (json.loads((d / "state.json").read_text()).get("plan") or {}).get("env") or env
                    except (OSError, ValueError):
                        pass
                    args = ["test", task_of_run(d.name), "--env", env, "--fresh-plan"]
                    if not _subtasks_of(d):
                        args.append("--no-subtasks")
                    if (d / "cases_file.md").exists():
                        args += ["--cases-file", str(d / "cases_file.md")]
                elif b.get("execute"):                # run the plan of a plan-only run
                    d = self._run(str(b["execute"]))
                    if not d:
                        return self._send(404, {"error": "no such run"})
                    st = _read_json(d / "state.json", {}) or {}
                    plan = st.get("plan") or {}
                    if st.get("status") != "dry_run" or not plan.get("cases"):
                        return self._send(400, {"error": "this run has no plan-only draft to execute"})
                    args = ["test", str(plan.get("task_id") or task_of_run(d.name)), "--env", plan.get("env") or "staging",
                            "--from-draft", d.name]
                    if not _subtasks_of(d):
                        args.append("--no-subtasks")
                elif b.get("send"):                   # manual "Send results to Jira": one comment, asks first
                    from ..config import Settings
                    from ..main import JIRA_SEND_OFF
                    d = self._run(str(b["send"]))
                    if not d:
                        return self._send(404, {"error": "no such run"})
                    st = _read_json(d / "state.json", {}) or {}
                    task = (st.get("plan") or {}).get("task_id")
                    if task is None or tracker_of(task) != "jira":
                        return self._send(400, {"error": "only Jira runs can send results to Jira"})
                    if not Settings.load().jira_allow_post:
                        return self._send(403, {"error": JIRA_SEND_OFF})
                    if st.get("tracker_comment"):
                        return self._send(409, {"error": f"results were already sent to {task}"})
                    if not st.get("results"):
                        return self._send(400, {"error": "this run has no results to send yet"})
                    args = ["bugs", str(d), "--post"]
                elif b.get("resume"):
                    d = self._run(str(b["resume"]))
                    if not d:
                        return self._send(404, {"error": "no such run"})
                    args = ["resume", str(d)]
                else:
                    from ..preflight.tracker import TRACKERS, parse_task_ref
                    forced = str(b.get("tracker") or "").strip().lower() or None
                    if forced and forced not in TRACKERS:
                        return self._send(400, {"error": "tracker must be redmine or jira"})
                    try:
                        kind, task = parse_task_ref(str(b.get("task", "")).strip(), forced)
                        task = str(task)
                    except ValueError:
                        return self._send(400, {"error": "enter a Redmine task number or a Jira key like PROJ-123"})
                    args = ["test", task, "--env", str(b.get("env") or "staging")]
                    if forced:
                        args += ["--tracker", forced]
                    cache = _ticket_cache_file(kind, task)
                    if cache is not None:
                        args += ["--ticket-cache", str(cache)]
                    if str(b.get("cases") or "").strip():
                        args += ["--cases", str(b["cases"]).replace(" ", "")]
                    if b.get("dry_run"):
                        args.append("--dry-run")
                    if b.get("subtasks") is False:
                        args.append("--no-subtasks")
                    cf = str(b.get("cases_file") or "").strip()
                    if cf:
                        p = Path(cf).expanduser()
                        if p.suffix.lower() not in (".md", ".txt", ".markdown") or not p.is_file():
                            return self._send(400, {"error": f"no .md or .txt file at {cf}"})
                        args += ["--cases-file", str(p.resolve())]
                if b.get("headed"):
                    # Safe on resume/rerun/start: Playwright MCP relaunches; falls back to headless if no display.
                    args = apply_headed(args, True)
                if b.get("run_anyway") and args[0] in ("test", "resume", "rerun"):
                    args.append("--run-anyway")
                if b.get("skip_preflight") and args[0] in ("test", "resume", "rerun"):
                    args.append("--skip-preflight")
                j = Job(args)
                JOBS[j.id] = j
                return self._send(200, j.info())
            if len(parts) == 4 and parts[:2] == ["api", "jobs"]:
                j = JOBS.get(parts[2])
                if not j:
                    return self._send(404, {"error": "no job"})
                if parts[3] == "input":
                    j.answer(str(b.get("text", "")))
                elif parts[3] == "stop":
                    j.stop()
                return self._send(200, j.info(len(j.out)))
            return self._send(404, {"error": "unknown endpoint: this server is older than the page. Stop agent_tester web and start it again."})
        except Exception as e:  # noqa: BLE001
            return self._send(500, {"error": f"{type(e).__name__}: {e}"})


def serve(host: str = "127.0.0.1", port: int = 8765) -> int:
    srv = ThreadingHTTPServer((host, port), Handler)
    srv.any_host = not _loopback_bind(host)     # explicit non-loopback --host: no global Host check, per-route rules stay
    if srv.any_host:
        print(f"Listening on {host}: requests addressed to any host name are accepted; start, stop, delete, answers and "
              "Jira connect still need http://127.0.0.1 on this computer.")
    print(f"qa-agent web UI: http://{host}:{port}  (Ctrl+C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        for j in JOBS.values():
            j.stop()
        print("\nStopped.")
    return 0
