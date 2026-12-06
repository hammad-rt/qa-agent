"""Optional Start-time login probe (pack `preflight_login: true`): log in once per planned account with the real
login_form helper, read-only, so an auth-backend outage (for example one account's LDAP) is found in the first
minute instead of after a case has burned its budget.

Outcome per (app, account):
  ok               logged in
  environment      the page shows an outage marker (core markers + pack error_markers): block (use --run-anyway
                   to start anyway; each case that needs the account then ends BLOCKED with the reason)
  rejected         the form stayed with no outage text: warn (the password may be wrong; the run offers a re-prompt)
  captcha / other  warn only; apps in manual_login_apps are never probed (a person logs in by hand)
The browser factory is injectable; tests use a fake and never start a browser.
"""
from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path

from .health import Finding

CASE_ID = "preflight"


def probe_targets(pack, plan) -> list[tuple[str, str]]:
    """(app, account role) pairs the plan uses, from its account requirements, limited to pack accounts and
    apps that do not need a person to log in."""
    manual = set((getattr(pack, "config", None) or {}).get("manual_login_apps") or [])
    seen, out = set(), []
    for r in getattr(plan, "requirements", None) or []:
        parts = (getattr(r, "key", "") or "").split(".")
        if len(parts) < 3 or parts[0] != "account":
            continue
        app, role = parts[1], ".".join(parts[2:])
        if app in manual or app not in (getattr(pack, "apps", None) or {}):
            continue
        if role not in (pack.accounts(app) or {}) or (app, role) in seen:
            continue
        seen.add((app, role))
        out.append((app, role))
    return out


@contextlib.asynccontextmanager
async def mcp_browser_call(run_dir: Path, app: str):
    """Production factory: a Playwright MCP session (same profile and saved session as the run) as call(tool, args).
    The browser is closed cleanly on exit so the run's first tester can take the profile."""
    from mcp import ClientSession
    from mcp.client.stdio import stdio_client

    from ..agents.tester import playwright_server_params, profile_path, release_profile
    from ..helpers import HelperError

    async with stdio_client(playwright_server_params(run_dir, app)) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()

            async def call(name: str, args: dict) -> str:
                res = await session.call_tool(name, args)
                text = "\n".join(getattr(c, "text", "") or "" for c in (res.content or []))
                if getattr(res, "isError", False) or getattr(res, "is_error", False):
                    raise HelperError(f"{name} failed: {text[:500]}")
                return text

            try:
                yield call
            finally:
                with contextlib.suppress(Exception):
                    await call("browser_close", {})
    with contextlib.suppress(Exception):
        release_profile(profile_path(run_dir, app), timeout=25.0)


async def probe_logins(pack, plan, state, targets, factory=None) -> list[Finding]:
    from ..helpers import HelperContext, McpBrowser, load_helpers
    from ..helpers import run_helper as run_helper_
    factory = factory or (lambda app: mcp_browser_call(Path(state.dir), app))
    info = load_helpers(pack).get("login_form")
    if info is None or not info.enabled:
        return [Finding("login", "login probe", "warn", "login probe skipped: the login_form helper is not enabled")]
    findings: list[Finding] = []
    shots = (Path(state.dir) / "shots").resolve()
    for app, role in targets:
        label = f"{app} login as {role}"
        try:
            async with factory(app) as call:
                browser = McpBrowser(call, evidence_dir=shots)
                ctx = HelperContext(pack=pack, env=getattr(plan, "env", "staging"), app=app, case_id=CASE_ID,
                                    state=state, policy=None, shot_prefix=str(shots) + "/")
                out = await asyncio.wait_for(run_helper_(info, browser, ctx, {"account": role}), timeout=120)
        except Exception as e:  # noqa: BLE001  a probe must never stop the run by crashing
            findings.append(Finding("login", label, "warn", f"{label}: probe could not run ({type(e).__name__})"))
            continue
        findings.append(_finding(label, out))
    return findings


def _finding(label: str, out: dict) -> Finding:
    err = str((out or {}).get("error") or "")
    kind = (out or {}).get("error_kind") or ""
    if not err:
        return Finding("login", label, "ok", f"{label}: logged in")
    if kind == "environment":
        return Finding("login", label, "block",
                       f"{label}: the login backend is down ({err[:200]}). Cases using this account will be BLOCKED")
    if kind == "rejected":
        return Finding("login", label, "warn", f"{label}: the login was rejected ({err[:160]}); the saved password may be wrong")
    if kind == "captcha":
        return Finding("login", label, "warn", f"{label}: a CAPTCHA needs a person ({err[:120]})")
    return Finding("login", label, "warn", f"{label}: {err[:200]}")


def run_login_probes(pack, plan, state, *, factory=None, enabled: bool | None = None) -> list[Finding]:
    """Sync entry for apply_health. Returns [] unless the pack opted in (`preflight_login: true`)."""
    if enabled is None:
        enabled = bool((getattr(pack, "config", None) or {}).get("preflight_login"))
    if not enabled:
        return []
    targets = probe_targets(pack, plan)
    if not targets:
        return []
    try:
        return asyncio.run(probe_logins(pack, plan, state, targets, factory))
    except Exception as e:  # noqa: BLE001  e.g. already inside an event loop
        return [Finding("login", "login probe", "warn", f"login probe could not run ({type(e).__name__})")]
