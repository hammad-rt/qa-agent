"""Start-time health check: model, tracker, plan URLs, login pages, env match, deploy marker.

Called automatically at Start (after the plan gate, before any case) and on resume.
Hard failures (model server down, ticket environment mismatch) stop the run unless
--run-anyway is set. Other issues are warnings. Timeouts are short. Core never
hard-codes environment hosts: those come from the ticket and the pack env config.
"""
from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from typing import Callable
from urllib.parse import urljoin, urlparse

from .gap_resolver import ENV_ALIASES, normalize_env
from .tracker import tracker_of

TIMEOUT = 10
DEFAULT_ERROR_MARKERS = (
    "can't contact ldap",
    "bad gateway",
    "service unavailable",
    "database error",
)
URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)
HOSTPORT_RE = re.compile(r"\b([a-z0-9](?:[a-z0-9.-]*[a-z0-9])?(?:\[[^\]]+\])?):(\d{2,5})\b", re.I)


@dataclass
class Finding:
    kind: str                 # model, tracker, app, login, env, deploy
    target: str
    severity: str             # block | warn
    text: str

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class Probe:
    status: int | None
    body: str
    error: str | None


Getter = Callable[..., Probe]


def http_get(url: str, timeout: float = TIMEOUT, headers: dict | None = None) -> Probe:
    """One short GET; never raises. Used by the Start check and by cmd_check."""
    import requests
    try:
        r = requests.get(url, timeout=timeout, headers=headers or {}, allow_redirects=True)
        return Probe(r.status_code, (r.text or "")[:8000], None)
    except requests.RequestException as e:
        return Probe(None, "", f"unreachable ({type(e).__name__})")


def classify_page_error(text: str, pack=None) -> str | None:
    """Return the first matching error marker in page text, or None."""
    markers, seen = [], set()
    extra = list((getattr(pack, "config", None) or {}).get("error_markers") or [])
    for m in list(DEFAULT_ERROR_MARKERS) + extra:
        key = (m or "").strip().lower()
        if key and key not in seen:
            seen.add(key)
            markers.append(key)
    body = (text or "").lower()
    for m in markers:
        if m in body:
            return m
    return None


def ticket_from_bundle(bundle, task_text: str = "") -> dict:
    """Pull ticket text and named fields for env matching. Works with Redmine and Jira-shaped issues."""
    issues = []
    if bundle is None:
        issue = {}
    elif isinstance(bundle, dict):
        issue = bundle
    else:
        issue = getattr(bundle, "issue", None) or {}
        for extra in (getattr(bundle, "test_case_task", None), getattr(bundle, "parent", None)):
            if extra:
                issues.append(extra)
    issues = [issue, *issues]
    fields: dict[str, str] = {}
    for src in issues:
        for cf in src.get("custom_fields") or []:
            name = (cf.get("name") or "").strip()
            val = _field_value(cf.get("value"))
            if name and val:
                fields[name] = val
        raw = src.get("fields")
        if isinstance(raw, dict):
            for k, v in raw.items():
                if k in ("description", "comment", "attachment", "subtasks", "issuelinks"):
                    continue
                val = _field_value(v)
                if k and val:
                    fields[str(k)] = val
    if task_text:
        text = task_text
    elif hasattr(bundle, "all_text"):
        text = bundle.all_text()
    else:
        text = "\n".join(filter(None, [issue.get("subject") or issue.get("summary") or "",
                                       issue.get("description") or ""]))
    return {"text": text or "", "fields": fields}


def _field_value(v) -> str:
    if v in (None, ""):
        return ""
    if isinstance(v, (str, int, float)):
        return str(v).strip()
    if isinstance(v, list):
        return ", ".join(x for x in (_field_value(i) for i in v) if x)
    if isinstance(v, dict):
        for key in ("value", "name", "displayName", "key"):
            if key in v and v[key] not in (None, "", v):
                got = _field_value(v[key])
                if got:
                    return got
    return ""


def _origin(url: str) -> tuple[str, int] | None:
    u = urlparse(url or "")
    host = (u.hostname or "").lower()
    if not host:
        return None
    port = u.port or (443 if u.scheme == "https" else 80)
    return host, port


def pack_env_origins(pack) -> dict[str, set[tuple[str, int]]]:
    """env name -> set of (host, port) taken from pack app env URLs. Never hard-coded."""
    out: dict[str, set[tuple[str, int]]] = {}
    for cfg in (getattr(pack, "apps", None) or {}).values():
        for env, url in (cfg.get("envs") or {}).items():
            origin = _origin(url)
            if origin:
                out.setdefault(env, set()).add(origin)
    return out


def origins_in_text(text: str) -> list[tuple[str, int]]:
    found, seen = [], set()
    for url in URL_RE.findall(text or ""):
        origin = _origin(url.rstrip(").,;]"))
        if origin and origin not in seen:
            seen.add(origin)
            found.append(origin)
    for host, port_s in HOSTPORT_RE.findall(text or ""):
        try:
            port = int(port_s)
        except ValueError:
            continue
        origin = (host.lower(), port)
        if origin not in seen:
            seen.add(origin)
            found.append(origin)
    return found


def envs_named_in(text: str) -> list[str]:
    """Env names mentioned as words, using the shared alias table (longest first)."""
    lower, found = (text or "").lower(), []
    for alias, env in sorted(ENV_ALIASES.items(), key=lambda kv: -len(kv[0])):
        if re.search(r"(?<![a-z0-9])" + re.escape(alias) + r"(?![a-z0-9])", lower):
            if env not in found:
                found.append(env)
    return found


def ticket_target_env(pack, ticket: dict | None) -> tuple[list[str], str]:
    """Envs the ticket names, plus a short evidence string. Hosts are matched to pack env URLs."""
    ticket = ticket or {}
    text = ticket.get("text") or ""
    fields = ticket.get("fields") or {}
    hint = ((getattr(pack, "config", None) or {}).get("target_env_hint") or {})
    wanted = [str(n).strip().lower() for n in (hint.get("fields") or []) if str(n).strip()]
    named: list[str] = []
    evidence: list[str] = []

    def add(env: str, why: str):
        if env and env not in named:
            named.append(env)
            evidence.append(why)

    for name, val in fields.items():
        if wanted and name.strip().lower() not in wanted:
            continue
        env = normalize_env(val)
        if env:
            add(env, f"field {name}={val}")
        else:
            for n in envs_named_in(val):
                add(n, f"field {name}={val}")
            origins = pack_env_origins(pack)
            for origin in origins_in_text(val):
                matches = [e for e, hosts in origins.items() if origin in hosts]
                if len(matches) == 1:
                    add(matches[0], f"field {name} host {origin[0]}:{origin[1]}")

    # If the pack listed field names, still scan ticket text for names and hosts.
    for env in envs_named_in(text):
        add(env, f"ticket text names {env}")
    origins = pack_env_origins(pack)
    matched_origin = False
    for origin in origins_in_text(text):
        matches = [e for e, hosts in origins.items() if origin in hosts]
        if len(matches) == 1:
            add(matches[0], f"ticket host {origin[0]}:{origin[1]}")
            matched_origin = True
        elif len(matches) > 1:
            evidence.append(f"ticket host {origin[0]}:{origin[1]} matches more than one pack env")
            matched_origin = True
    if not matched_origin:
        # Hostname without a port: only used when it cannot pick a single env.
        lower = (text or "").lower()
        hosts = {}
        for env, items in origins.items():
            for host, _port in items:
                hosts.setdefault(host, set()).add(env)
        for host, envs in hosts.items():
            if re.search(r"(?<![a-z0-9.-])" + re.escape(host) + r"(?![a-z0-9.-])", lower):
                if len(envs) == 1:
                    add(next(iter(envs)), f"ticket host {host}")
                elif len(envs) > 1:
                    evidence.append(f"ticket host {host} matches more than one pack env")
    return named, "; ".join(evidence)


def run_urls_for(pack, plan, state=None) -> dict[str, str]:
    from ..agents.tester import run_urls
    env = getattr(plan, "env", None) or "staging"
    if state is not None:
        return run_urls(pack, env, state)
    urls = {}
    for app in getattr(pack, "apps", {}) or {}:
        fn = getattr(pack, "url", None)
        url = fn(app, env) if callable(fn) else (pack.apps.get(app) or {}).get("envs", {}).get(env)
        if url:
            urls[app] = url
    if state is None:
        plan_data = getattr(plan, "requirements", None)
        reqs = plan_data if isinstance(plan_data, list) else []
        for r in reqs:
            key = getattr(r, "key", None) or (r.get("key") if isinstance(r, dict) else "")
            value = getattr(r, "value", None) or (r.get("value") if isinstance(r, dict) else None)
            parts = (key or "").split(".")
            if len(parts) >= 3 and parts[0] == "env" and parts[1] == env and value:
                urls[parts[2]] = value
    return urls


def login_url(pack, app: str, base: str) -> str | None:
    cfg = (getattr(pack, "apps", None) or {}).get(app) or {}
    path = cfg.get("login_path")
    if not path:
        helpers = (getattr(pack, "config", None) or {}).get("helpers") or {}
        path = (helpers.get("login_form") or {}).get("path")
    if not path:
        return urljoin(base if base.endswith("/") else base + "/", "")
    return urljoin(base if base.endswith("/") else base + "/", path)


def _model_urls(settings) -> list[tuple[str, str]]:
    """Unique (base, api_key) for the configured job models."""
    from ..config import JOBS, job_model
    seen, out = set(), []
    jobs = list(JOBS) + ["default"]
    for job in jobs:
        if job == "default":
            base, key = settings.llm_base_url, settings.llm_api_key
        else:
            base, _model, key = job_model(settings, job)
        base = (base or "").rstrip("/")
        if base and base not in seen:
            seen.add(base)
            out.append((base, key or ""))
    return out


def _tracker_probe(settings, plan) -> tuple[str, str, dict]:
    """(label, url, headers) for the tracker this plan uses."""
    kind = tracker_of(getattr(plan, "task_id", None))
    if kind == "jira":
        base = (getattr(settings, "jira_url", "") or "").rstrip("/")
        if not base:
            return "Jira", "", {}
        return "Jira", base + "/rest/api/2/serverInfo", {}
    base = (getattr(settings, "redmine_url", "") or "").rstrip("/")
    hdr = {}
    key = getattr(settings, "redmine_api_key", "") or ""
    if key:
        hdr = {"X-Redmine-API-Key": key}
    label = "Redmine" if key else "Redmine (no API key)"
    return label, (base + "/users/current.json" if base else ""), hdr


def run_health(settings, pack, plan, ticket=None, get: Getter | None = None,
               timeout: float = TIMEOUT, model_urls: list[tuple[str, str]] | None = None,
               state=None) -> list[Finding]:
    """Probe the model, tracker, plan URLs, login pages, env match and deploy marker."""
    get = get or http_get
    findings: list[Finding] = []
    jobs: list[tuple] = []

    def enqueue(kind, target, url, headers=None, block_on_fail=False, soft=False):
        jobs.append((kind, target, url, headers or {}, block_on_fail, soft))

    for base, key in (model_urls if model_urls is not None else _model_urls(settings)):
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        enqueue("model", base, base + "/models", headers, block_on_fail=True)

    t_label, t_url, t_hdr = _tracker_probe(settings, plan)
    if t_url:
        enqueue("tracker", t_label, t_url, t_hdr, soft=True)
    else:
        findings.append(Finding("tracker", t_label, "warn", f"{t_label} URL is not configured"))

    urls = run_urls_for(pack, plan, state)
    manual = set((getattr(pack, "config", None) or {}).get("manual_login_apps") or [])
    for app, url in urls.items():
        enqueue("app", f"{app} {getattr(plan, 'env', '')}", url, soft=True)
        login = login_url(pack, app, url)
        if login:
            enqueue("login", f"{app} login", login, soft=True)

    # Parallel GETs, each with a short timeout.
    if jobs:
        with ThreadPoolExecutor(max_workers=min(8, len(jobs))) as pool:
            futs = {pool.submit(get, url, timeout=timeout, headers=headers): rest
                    for (kind, target, url, headers, block_on_fail, soft) in jobs
                    for rest in [(kind, target, url, block_on_fail, soft)]}
            for fut in as_completed(futs):
                kind, target, url, block_on_fail, soft = futs[fut]
                try:
                    probe = fut.result()
                except Exception as e:  # noqa: BLE001
                    probe = Probe(None, "", f"unreachable ({type(e).__name__})")
                findings.append(_from_probe(kind, target, url, probe, pack,
                                            block_on_fail=block_on_fail, soft=soft))

    findings += _env_findings(pack, plan, ticket, urls)
    findings += _deploy_findings(pack, urls, get, timeout)
    order = {"model": 0, "env": 1, "tracker": 2, "app": 3, "login": 4, "deploy": 5}
    findings.sort(key=lambda f: (0 if f.severity == "block" else 1, order.get(f.kind, 9), f.target))
    return findings


def _from_probe(kind, target, url, probe: Probe, pack, *, block_on_fail: bool, soft: bool) -> Finding:
    severity = "warn" if soft or not block_on_fail else "block"
    if probe.error:
        text = f"{target} at {url}: {probe.error}"
        return Finding(kind, target, "block" if block_on_fail else "warn", text)
    if probe.status is None:
        return Finding(kind, target, "block" if block_on_fail else "warn",
                       f"{target} at {url}: no response")
    if kind == "model" and probe.status != 200:
        return Finding(kind, target, "block", f"model server {url} returned HTTP {probe.status}")
    if probe.status >= 500:
        return Finding(kind, target, severity, f"{target} at {url} returned HTTP {probe.status}")
    marker = classify_page_error(probe.body, pack)
    if marker:
        return Finding(kind, target, "warn", f"{target} at {url} page contains {marker!r}")
    return Finding(kind, target, "ok", f"{target} at {url}: HTTP {probe.status}")


def _env_findings(pack, plan, ticket, urls: dict[str, str]) -> list[Finding]:
    named, evidence = ticket_target_env(pack, ticket)
    env = getattr(plan, "env", None) or "staging"
    if not named:
        return []
    conflict = [e for e in named if e != env]
    if not conflict:
        return [Finding("env", env, "ok",
                        f"run env {env} matches the environment the ticket names ({evidence or env})")]
    # Show pack hosts for both sides, never a hard-coded example.
    origins = pack_env_origins(pack)
    def fmt(e):
        hosts = ", ".join(f"{h}:{p}" for h, p in sorted(origins.get(e, ())) ) or "no pack URL"
        return f"{e} ({hosts})"
    text = (f"run is on {fmt(env)} but the ticket names {', '.join(fmt(e) for e in conflict)}"
            + (f" ({evidence})" if evidence else ""))
    return [Finding("env", env, "block", text)]


def _deploy_findings(pack, urls: dict[str, str], get: Getter, timeout: float) -> list[Finding]:
    probe = (getattr(pack, "config", None) or {}).get("deploy_probe")
    if not probe:
        return [Finding("deploy", "deploy", "warn", "deploy not confirmed")]
    probes = probe if isinstance(probe, list) else [probe]
    out = []
    for item in probes:
        if not isinstance(item, dict):
            continue
        url = (item.get("url") or "").strip()
        app, path = item.get("app"), item.get("path") or ""
        if not url and app and app in urls:
            url = urljoin(urls[app] if urls[app].endswith("/") else urls[app] + "/", path.lstrip("/"))
        target = item.get("name") or app or url or "deploy"
        if not url:
            out.append(Finding("deploy", target, "warn", "deploy not confirmed (no probe URL)"))
            continue
        result = get(url, timeout=timeout, headers={})
        if result.error or result.status is None or (result.status and result.status >= 500):
            why = result.error or f"HTTP {result.status}"
            out.append(Finding("deploy", target, "warn", f"deploy not confirmed ({why})"))
            continue
        pattern = item.get("regex") or item.get("marker")
        if pattern:
            if re.search(pattern, result.body or ""):
                out.append(Finding("deploy", target, "ok", f"deploy marker matched at {url}"))
            else:
                out.append(Finding("deploy", target, "warn",
                                   f"deploy not confirmed (marker not found at {url})"))
        else:
            out.append(Finding("deploy", target, "ok", f"deploy probe at {url}: HTTP {result.status}"))
    return out or [Finding("deploy", "deploy", "warn", "deploy not confirmed")]


def blocks(findings: list[Finding]) -> list[Finding]:
    return [f for f in findings if f.severity == "block"]


def warnings(findings: list[Finding]) -> list[Finding]:
    return [f for f in findings if f.severity == "warn"]


def format_report(findings: list[Finding], *, overridden: bool = False, skipped: bool = False) -> str:
    if skipped:
        return "Preflight skipped (--skip-preflight)."
    lines = ["Preflight"]
    if not findings:
        lines.append("  all checks passed.")
        return "\n".join(lines)
    for f in findings:
        if f.severity == "ok":
            tag = "ok"
        elif f.severity == "block":
            tag = "BLOCK" + (" (overridden)" if overridden else "")
        else:
            tag = "warn"
        lines.append(f"  [{tag}] {f.text}")
    hard = blocks(findings)
    if hard and not overridden:
        lines.append("The run did not start: " + "; ".join(f.text for f in hard))
        lines.append("Re-run with --run-anyway to continue anyway, or --skip-preflight to skip this check.")
    elif hard and overridden:
        lines.append("Continuing anyway (--run-anyway), despite: " + "; ".join(f.text for f in hard))
    return "\n".join(lines)


def apply_health(settings, pack, plan, state, *, ticket=None, skip=None, run_anyway=None,
                 out=print, get: Getter | None = None, timeout: float = TIMEOUT,
                 model_urls: list[tuple[str, str]] | None = None) -> int | None:
    """Run the Start health check. Returns an exit code to stop, or None to proceed."""
    opts = (getattr(state, "data", None) or {}).get("preflight_opts") or {}
    if skip is None:
        skip = bool(opts.get("skip"))
    if run_anyway is None:
        run_anyway = bool(opts.get("run_anyway"))
    ticket = ticket if ticket is not None else (getattr(state, "data", None) or {}).get("preflight_ticket")
    if skip:
        record = {"skipped": True, "findings": [], "blocked": False, "overridden": False}
        _store(state, record)
        out(format_report([], skipped=True))
        return None
    findings = run_health(settings, pack, plan, ticket=ticket, get=get, timeout=timeout,
                          model_urls=model_urls, state=state)
    hard = blocks(findings)
    record = {"skipped": False, "findings": [f.as_dict() for f in findings],
              "blocked": bool(hard) and not run_anyway, "overridden": bool(hard) and run_anyway}
    _store(state, record)
    out(format_report(findings, overridden=record["overridden"]))
    if hard and not run_anyway:
        if hasattr(state, "checkpoint"):
            state.checkpoint("stopped at preflight: " + "; ".join(f.text for f in hard),
                             status="preflight_blocked")
        elif hasattr(state, "save"):
            state.data["status"] = "preflight_blocked"
            state.save()
        return 2
    return None


def _store(state, record: dict) -> None:
    if state is None or not hasattr(state, "data"):
        return
    state.data["preflight"] = record
    if hasattr(state, "save"):
        state.save()


# cmd_check still imports requests itself; this helper keeps its rows compatible.
def probe_row(name: str, url: str, get: Getter | None = None, **kw) -> tuple[str, str, str]:
    get = get or http_get
    timeout = kw.pop("timeout", TIMEOUT)
    headers = kw.get("headers") or {}
    p = get(url, timeout=timeout, headers=headers)
    if p.error:
        return name, url, p.error
    return name, url, str(p.status)
