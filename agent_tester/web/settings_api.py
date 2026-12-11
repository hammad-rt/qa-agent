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


TEST_TIMEOUT_S = 10.0          # hard limit on one connection test, so a dead server cannot hang the button
MAX_MESSAGE = 240               # replies are a short plain reason, never a server's body
# Form fields a section's test may take from the page (unsaved), and the Settings attribute each one sets.
TEST_FIELDS = {
    "model": {"llm.base_url": "llm_base_url", "llm.model": "llm_model", "llm.api_key": "llm_api_key"},
    "redmine": {"redmine.url": "redmine_url", "redmine.api_key": "redmine_api_key"},
    "jira": {"jira.url": "jira_url", "jira.mode": "jira_mode", "jira.auth": "jira_auth", "jira.email": "jira_email",
             "jira.api_token": "jira_api_token", "jira.pat_token": "jira_pat_token", "jira.mcp_url": "jira_mcp_url",
             "jira.cloud_id": "jira_cloud_id"},
}


# A saved key is only sent to the server it was saved for: when the form points a section at another server (scheme, host
# or port), the saved keys of that section are left out unless typed again (as browsers drop credentials on a cross-host
# redirect).
TEST_URLS = {"model": ("llm_base_url",), "redmine": ("redmine_url",), "jira": ("jira_url", "jira_mcp_url")}
TEST_SECRETS = {"model": ("llm_api_key",), "redmine": ("redmine_api_key",), "jira": ("jira_api_token", "jira_pat_token")}
KEY_NOT_SENT = "The saved key was not sent to a server other than the saved one: type the key to test with it."


def _origin(url: str) -> tuple:
    from urllib.parse import urlparse
    u = urlparse(url or "")
    try:
        port = u.port or {"http": 80, "https": 443}.get(u.scheme)
    except ValueError:
        port = None
    return (u.scheme.lower(), (u.hostname or "").lower(), port)


def _guard_saved_keys(section: str, st, overrides: dict) -> bool:
    """Blank the saved keys the form did not retype when it moves the section to another server. True if any was held back."""
    moved = any(a in overrides and _origin(overrides[a]) != _origin(getattr(st, a, "")) for a in TEST_URLS[section])
    held = False
    if moved:
        for a in TEST_SECRETS[section]:
            saved = str(getattr(st, a, "") or "")
            if a not in overrides and saved.strip().lower() not in ("", "none", "null"):
                overrides[a] = ""
                held = True
    return held


def _is_mask(v) -> bool:
    """Blank or a mask (the page's dots, or asterisks): means "use the saved value"."""
    s = "" if v is None else str(v).strip()
    return s == "" or set(s) <= {"\u2022", "*"}


def unsaved_overrides(section: str, values) -> tuple[dict, list[str]]:
    """Form values for one section's test -> ({Settings attribute: value}, [typed secret values]). Nothing is saved.
    A blank field or a masked secret keeps the saved value; keys of other sections are ignored. Raises
    U.SettingsError (with the field key) for a value Save would refuse too."""
    allowed = TEST_FIELDS.get(section, {})
    out, typed_secrets = {}, []
    for k, v in (values.items() if isinstance(values, dict) else ()):
        attr = allowed.get(k)
        if attr is None or _is_mask(v):
            continue
        f = U.BY_KEY[k]
        clean = U._coerce(f, v)                     # same checks as Save (URLs come back without a trailing /)
        out[attr] = clean
        if f.secret:
            typed_secrets.append(str(clean))
    return out, typed_secrets


def _short(text: str, typed_secrets=()) -> str:
    """One short plain line, with every known secret (saved, .env, and the ones typed in the form) replaced."""
    text = redact.scrub_secrets(str(text or ""))
    for sec in sorted((x for x in typed_secrets if x and len(x) >= 4), key=len, reverse=True):
        text = text.replace(sec, "[secret]")
    text = " ".join(text.split())
    return text if len(text) <= MAX_MESSAGE else text[:MAX_MESSAGE - 1].rstrip() + "\u2026"


def test_connection(section: str, auth: str | None = None, values: dict | None = None) -> dict:
    """One read-only request, with a hard TEST_TIMEOUT_S limit. Reply: {"ok", "message", "unsaved"} only: never a
    secret, a server's reply body or its headers.
    values: unsaved form values for this section ({key: value}); used for this test only and never saved. A blank
    field or a masked secret uses the saved value.
    auth (Jira only): token | pat | oauth tests that one sign-in method alone, whatever the saved choice."""
    if section not in SECTIONS:
        return {"ok": False, "message": "unknown section", "unsaved": False}
    try:
        overrides, typed = unsaved_overrides(section, values)
    except U.SettingsError as e:
        return {"ok": False, "message": _short(f"Not tested: {e}"), "field": e.key, "unsaved": True}
    import threading
    box: dict = {}

    def work():
        try:
            box["r"] = _run_test(section, auth, overrides)
        except BaseException as e:  # noqa: BLE001 - shaped below, never shown raw
            box["e"] = e
    t = threading.Thread(target=work, name=f"settings-test-{section}", daemon=True)
    t.start()
    t.join(TEST_TIMEOUT_S)
    if t.is_alive():                       # the check keeps running in the background; its result is dropped
        r = {"ok": False, "message": f"no answer within {TEST_TIMEOUT_S:g} seconds. Check the URL and your network or VPN."}
    elif "e" in box:
        r = {"ok": False, "message": _failure_text(box["e"])}
    else:
        r = box.get("r") or {"ok": False, "message": "connection test failed"}
    return {"ok": bool(r.get("ok")), "message": _short(r.get("message"), typed), "unsaved": bool(overrides)}


def _run_test(section: str, auth: str | None, overrides: dict) -> dict:
    import dataclasses
    from ..config import Settings
    st = Settings.load()
    overrides = dict(overrides)
    held = _guard_saved_keys(section, st, overrides) if overrides else False
    if overrides:
        st = dataclasses.replace(st, **overrides)
    if section == "jira" and auth in ("oauth", "token", "pat"):
        st = dataclasses.replace(st, jira_auth=auth)
    try:
        if section == "model":
            msg = _test_model(st)
        elif section == "redmine":
            msg = _test_redmine(st)
        else:
            from ..preflight.jira import make_jira
            msg = make_jira(st).test_connection()
        return {"ok": True, "message": msg}
    except Exception as e:  # noqa: BLE001
        text = _failure_text(e)
        return {"ok": False, "message": f"{text.rstrip('.')}. {KEY_NOT_SENT}" if held else text}


def _failure_text(e: BaseException) -> str:
    """JiraError/RedmineError/ConnectionTestError text is ours (minus any server text after "tool error:");
    anything else gives only its type."""
    import requests
    from ..preflight.jira import JiraError
    from ..preflight.redmine import RedmineError
    if isinstance(e, (JiraError, RedmineError, ConnectionTestError)):
        text = str(e)
        if text.startswith("Jira MCP tool error"):           # carries the MCP server's own words: drop them
            text = "the Jira MCP server reported an error"
        elif text.startswith("Redmine rejected the data"):
            text = "Redmine rejected the request"
        return text
    if isinstance(e, requests.RequestException):
        return f"couldn't reach the server ({type(e).__name__}). Check the URL and your network or VPN."
    return f"connection test failed ({type(e).__name__})"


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
