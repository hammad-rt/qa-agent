"""Settings endpoints for the web UI: read (secrets never sent), save, and per-section connection tests.
Values live in the per-user settings file (user_settings.py); this module only validates and shapes them."""
from __future__ import annotations

from .. import redact, user_settings as U

MASK = "\u2022\u2022\u2022\u2022\u2022\u2022\u2022\u2022"
SECTIONS = ("model", "redmine", "jira")


class ConnectionTestError(Exception):
    """A failure whose message is ours to show (never built from a server reply or a secret)."""


def get_settings() -> dict:
    """Every setting with its effective value and source (saved / env / default). Secrets: set + masked only."""
    view = U.public_view()
    for g in view["groups"]:
        for f in g["fields"]:
            f["source"] = {"settings": "saved"}.get(f["source"], f["source"])
            if f.get("kind") == "secret":
                f.pop("value", None)
                f["masked"] = MASK if f.get("set") else ""
    view["status"] = {s: _status(view, s) for s in SECTIONS}
    view["jira_allow_post"] = bool(_fields(view)["jira.allow_post"]["value"])      # for the run page
    from ..preflight import jira_oauth
    view["jira_oauth"] = jira_oauth.status(view["jira_allow_post"])                # never a token or client secret
    view["jira_oauth"]["auth_method"] = _jira_auth_source(view)
    if view["jira_oauth"]["connected"] and view["status"]["jira"] == "not_configured" \
            and _fields(view)["jira.auth"]["value"] in ("auto", "oauth"):
        view["status"]["jira"] = "configured"
    view["applies"] = "Saved settings apply to the next run you start; a run already going keeps what it started with."
    return view


def _fields(view: dict) -> dict:
    return {f["key"]: f for g in view["groups"] for f in g["fields"]}


def _jira_auth_source(view: dict) -> str:
    """Which credential Jira will use right now: oauth | token | pat | none."""
    f = _fields(view)
    from ..preflight import jira_oauth
    forced = f["jira.auth"]["value"]
    if forced != "auto":
        return forced
    if jira_oauth.is_connected():
        return "oauth"
    if f["jira.api_token"].get("set") and f["jira.email"].get("value"):
        return "token"
    return "pat" if f["jira.pat_token"].get("set") else "none"


def _status(view: dict, section: str) -> str:
    """Configured? (a connection test says whether it works). 'env' = every value comes from .env."""
    f = _fields(view)
    need = {"model": ["llm.base_url", "llm.model"], "redmine": ["redmine.url", "redmine.api_key"],
            "jira": ["jira.url"]}[section]
    if section == "jira":
        mode = f["jira.mode"]["value"]
        cloud = (f["jira.url"]["value"] or "").lower().endswith(".atlassian.net")
        need += ["jira.api_token", "jira.email"] if (mode in ("mcp", "cloud-rest") or (mode == "auto" and cloud)) \
            else ["jira.pat_token"]

    def filled(k):
        x = f[k]
        return x.get("set") if x["kind"] == "secret" else bool(x.get("value"))
    if not all(filled(k) for k in need):
        return "not_configured"
    return "env" if not any(f[k]["source"] == "saved" for k in need) else "configured"


def save_settings(body: dict) -> dict:
    """body: {"values": {key: value}, "reset": [key, ...]}. A blank or masked secret keeps the stored value."""
    values = body.get("values") if isinstance(body, dict) else None
    if not isinstance(values, dict):
        return {"error": "send {\"values\": {...}}"}
    updates = {}
    for k, v in values.items():
        f = U.BY_KEY.get(k)
        if f is not None and f.secret and (v is None or str(v).strip() == "" or set(str(v).strip()) <= {"\u2022", "*"}):
            continue                                   # blank / masked: keep the stored secret
        updates[k] = v
    try:
        U.save(updates, remove=[k for k in (body.get("reset") or []) if isinstance(k, str)])
    except U.SettingsError as e:
        return {"error": str(e), "field": e.key}                 # the page puts the message on that field
    return {"ok": True, **get_settings()}


def test_connection(section: str, auth: str | None = None) -> dict:
    """One read-only request against the saved settings. Replies never contain a secret.
    auth (Jira only): token | pat | oauth tests that one sign-in method alone, whatever the saved choice."""
    from ..config import Settings
    st = Settings.load()
    if section == "jira" and auth in ("oauth", "token", "pat"):
        import dataclasses
        st = dataclasses.replace(st, jira_auth=auth)
    try:
        if section == "model":
            msg = _test_model(st)
        elif section == "redmine":
            msg = _test_redmine(st)
        elif section == "jira":
            from ..preflight.jira import make_jira
            msg = make_jira(st).test_connection()
        else:
            return {"ok": False, "message": "unknown section"}
        return {"ok": True, "message": redact.scrub_secrets(msg)}
    except Exception as e:  # noqa: BLE001 - JiraError/RedmineError text is ours; others give only the type
        import requests
        from ..preflight.jira import JiraError
        from ..preflight.redmine import RedmineError
        if isinstance(e, (JiraError, RedmineError, ConnectionTestError)):
            text = str(e)
        elif isinstance(e, requests.RequestException):
            text = f"couldn't reach the server ({type(e).__name__}). Check the URL and your network or VPN."
        else:
            text = f"connection test failed ({type(e).__name__})"
        return {"ok": False, "message": redact.scrub_secrets(text)}


def _test_model(st) -> str:
    import requests
    key = redact.effective_api_key(st.llm_api_key)
    r = requests.get(st.llm_base_url.rstrip("/") + "/models", timeout=10,
                     headers={"Authorization": f"Bearer {key}"} if key and key != redact.LLM_NO_KEY_DUMMY else {})
    if r.status_code in (401, 403):
        raise ConnectionTestError("the model server refused the API key")
    if r.status_code >= 400:
        raise ConnectionTestError(f"the model server answered {r.status_code}")
    ids = [m.get("id") for m in (r.json().get("data") or [])]
    if st.llm_model in ids:
        return f"Reached the server: {st.llm_model} is served"
    return f"Reached the server, but {st.llm_model} is not in its model list ({len(ids)} models)"


def _test_redmine(st) -> str:
    from ..preflight.redmine import Redmine
    user = (Redmine(st.redmine_url, st.redmine_api_key)._get("/users/current.json") or {}).get("user") or {}
    return f"Connected as {user.get('login') or 'your account'}"
