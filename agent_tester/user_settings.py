"""Per-user settings file (outside the repo), with one accessor for every setting a user would reasonably change.

Precedence: settings file > environment / .env > built-in default. Existing .env setups keep working unchanged: a
setting that is not in the file is read from its old env name. The file lives in the user's config directory
(platformdirs conventions, no extra dependency) and is written with 0600 permissions. Secrets are never returned by
public_view() and are added to the redaction list.

QA_AGENT_SETTINGS=/path/settings.json uses another file; QA_AGENT_SETTINGS=off ignores the file (tests, CI)."""
from __future__ import annotations

import json
import os
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

APP = "qa-agent"


@dataclass(frozen=True)
class Field:
    key: str                      # name in the settings file, e.g. "jira.api_token"
    env: str                      # env / .env name read as the fallback, e.g. "JIRA_API_TOKEN"
    label: str
    kind: str = "text"            # text | url | secret | bool | int | float | choice
    default: object = None
    choices: tuple = ()
    help: str = ""
    min_value: int = 0            # int fields: 0 stays allowed (it means "off"), any other number must reach this
    max_value: float = 0          # int / float fields: upper bound (0 = INT_CAP)
    required: bool = False        # may not be saved blank (reset still goes back to .env / the default)

    @property
    def group(self) -> str:
        return self.key.split(".", 1)[0]

    @property
    def secret(self) -> bool:
        return self.kind == "secret"


def _jobs():
    out = []
    for job in ("planner", "tester", "judge", "vision"):
        J = job.upper()
        out += [Field(f"llm.{job}_model", f"LLM_{J}_MODEL", f"{job.title()} model (blank = main model)"),
                Field(f"llm.{job}_base_url", f"LLM_{J}_BASE_URL", f"{job.title()} server URL (blank = main)", "url"),
                Field(f"llm.{job}_api_key", f"LLM_{J}_API_KEY", f"{job.title()} API key (blank = main)", "secret")]
    return out


FIELDS: tuple[Field, ...] = (
    # Redmine
    Field("redmine.url", "REDMINE_URL", "Redmine URL", "url", "https://redmine.rolustech.com"),
    Field("redmine.api_key", "REDMINE_API_KEY", "Redmine API key", "secret", "",
          help="Bug drafts and generated cases are posted as the Redmine user who owns this key, only after you "
               "approve each post."),
    # Jira
    Field("jira.url", "JIRA_URL", "Jira site URL", "url", ""),
    Field("jira.mode", "JIRA_MODE", "Connection", "choice", "auto", ("auto", "mcp", "rest", "cloud-rest"),
          "auto: *.atlassian.net uses the Atlassian Rovo MCP server, anything else REST v2 (Server/Data Center)."),
    Field("jira.auth", "JIRA_AUTH", "Sign-in method", "choice", "auto", ("auto", "oauth", "token", "pat"),
          "auto: the Connect Jira sign-in if connected, else the API token, else the personal access token. "
          "Pick one to force it (no fallback to the others)."),
    Field("jira.email", "JIRA_EMAIL", "Atlassian account email (Cloud)", "email", ""),
    Field("jira.api_token", "JIRA_API_TOKEN", "Atlassian API token (Cloud)", "secret", ""),
    Field("jira.pat_token", "JIRA_PAT_TOKEN", "Personal access token (Server/Data Center)", "secret", ""),
    Field("jira.mcp_url", "JIRA_MCP_URL", "Rovo MCP server URL", "url", "https://mcp.atlassian.com/v2/mcp"),
    Field("jira.cloud_id", "JIRA_CLOUD_ID", "Cloud ID (blank = site URL)", "text", ""),
    Field("jira.allow_post", "JIRA_ALLOW_POST", "Allow sending results", "bool", False,
          help="Off: results stay in the agent. On: you can send one results comment to the existing issue; each "
               "send still asks for your approval."),
    # LLM
    Field("llm.base_url", "LLM_BASE_URL", "Model server URL", "url", "https://ai.rolustech.com/v1", required=True),
    Field("llm.model", "LLM_MODEL", "Model id", "text", "gemma4", required=True),
    Field("llm.api_key", "LLM_API_KEY", "API key (if the server needs one)", "secret", "none"),
    Field("llm.max_tokens", "LLM_MAX_TOKENS", "Longest reply (tokens)", "int", 8192, max_value=2_000_000),
    Field("llm.context_tokens", "TESTER_COMPACT_THRESHOLD_TOKENS", "Context budget before old notes are shortened",
          "int", 40000, max_value=10_000_000),
    Field("llm.max_concurrency", "LLM_MAX_CONCURRENCY", "Parallel model calls", "int", 2, max_value=64),
    Field("llm.json_mode", "LLM_JSON_MODE", "Ask the server for JSON replies", "bool", True),
    Field("llm.timeout_s", "LLM_TIMEOUT_S", "Longest wait for one model reply (seconds)", "int", 0,
          help="0 = no limit (the tester is not cut off). The planner has its own limit in Per-job models.",
          min_value=10, max_value=86400),
    *_jobs(),
    Field("llm.planner_timeout_s", "LLM_PLANNER_TIMEOUT_S", "Planner: longest wait for one reply (seconds)", "int", 90,
          help="The planner and the plan reviewer give up on a silent model server after this long, and try once "
               "more. 0 = no limit.", min_value=10, max_value=86400),
    # Runs
    Field("run.max_tool_calls_per_case", "MAX_TOOL_CALLS_PER_CASE", "Tool calls per case", "int", 40, max_value=10_000),
    Field("run.max_minutes_per_case", "MAX_MINUTES_PER_CASE", "Minutes per case", "int", 15, max_value=1440),
    Field("run.retention", "RUN_RETENTION", "Run folders to keep per task", "int", 5, max_value=1000),
    Field("run.min_free_gb", "MIN_FREE_GB", "Warn below this free disk (GB)", "float", 5.0, max_value=100_000),
    # Memory
    Field("memory.ollama_base_url", "OLLAMA_BASE_URL", "Embeddings server (Ollama)", "url", "http://localhost:11434"),
    Field("memory.embed_model", "EMBED_MODEL", "Embedding model", "text", "nomic-embed-text"),
    # Report and email
    Field("report.pdf", "REPORT_PDF", "Also build a PDF report", "bool", True),
    Field("report.email_to", "REPORT_EMAIL_TO", "Email reports to", "email", ""),
    Field("report.smtp_user", "SMTP_USER", "SMTP user", "text", ""),
    Field("report.smtp_host", "SMTP_HOST", "SMTP host", "text", "smtp.gmail.com"),
    Field("report.smtp_port", "SMTP_PORT", "SMTP port", "int", 587, max_value=65535),
    Field("report.smtp_app_password", "SMTP_APP_PASSWORD", "SMTP app password", "secret", ""),
    # CAPTCHA
    Field("captcha.solve_images", "CAPTCHA_SOLVE_IMAGES", "Try picture CAPTCHAs myself", "bool", True),
    Field("captcha.rounds", "CAPTCHA_ROUNDS", "CAPTCHA rounds", "int", 3, max_value=20),
)
BY_KEY = {f.key: f for f in FIELDS}
BY_ENV = {f.env: f for f in FIELDS}
GROUPS = {"redmine": "Redmine", "jira": "Jira", "llm": "Model (LLM)", "run": "Runs", "memory": "Memory",
          "report": "Report and email", "captcha": "CAPTCHA"}


class SettingsError(ValueError):
    """A value the user must fix. key: the setting it is about, so the page can put the message on that field."""

    def __init__(self, message: str, key: str | None = None):
        super().__init__(message)
        self.key = key


MAX_LEN = 4000                    # one-line text settings
INT_CAP = 1_000_000_000           # numbers without their own upper bound
EMAIL_RE = r"[^@\s,]+@[^@\s,]+\.[^@\s,]+"


# ---------------------------------------------------------------- file

def settings_path() -> Path | None:
    o = os.environ.get("QA_AGENT_SETTINGS", "").strip()
    if o.lower() in ("off", "0", "none", "disabled"):
        return None
    if o:
        return Path(o).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME", "")
    if xdg.startswith("/"):
        base = Path(xdg)
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    elif os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        base = Path.home() / ".config"
    return base / APP / "settings.json"


_CACHE: dict = {}


def load() -> dict:
    """{key: value} from the settings file; {} when there is none (or it is unreadable). Cached by mtime."""
    p = settings_path()
    if p is None:
        return {}
    try:
        st = p.stat()
    except OSError:
        return {}
    sig = (str(p), st.st_mtime_ns, st.st_size)
    if _CACHE.get("sig") == sig:
        return dict(_CACHE["values"])
    try:
        data = json.loads(p.read_text())
    except (OSError, ValueError):
        return {}
    flat = {}
    for k, v in (data.items() if isinstance(data, dict) else ()):
        if isinstance(v, dict):                          # nested {"jira": {"url": ...}} is accepted too
            flat.update({f"{k}.{kk}": vv for kk, vv in v.items()})
        else:
            flat[k] = v
    values = {k: v for k, v in flat.items() if k in BY_KEY and v is not None}
    _CACHE.update(sig=sig, values=values)
    return dict(values)


def _write(values: dict) -> Path:
    p = settings_path()
    if p is None:
        raise SettingsError("the settings file is turned off (QA_AGENT_SETTINGS=off)")
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(p.parent, 0o700)
    except OSError:
        pass
    nested: dict = {}
    for k in sorted(values):
        g, name = k.split(".", 1)
        nested.setdefault(g, {})[name] = values[k]
    fd, tmp = tempfile.mkstemp(prefix=".settings-", dir=p.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(nested, f, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.chmod(p, 0o600)
    _CACHE.clear()
    return p


# ---------------------------------------------------------------- values

def _coerce(f: Field, v):
    try:
        return _coerce1(f, v)
    except SettingsError as e:
        raise SettingsError(str(e), f.key) from None


def _coerce1(f: Field, v):
    """Same rules as the page checks before sending (index.html setCheck), so both say the same thing."""
    import re
    if f.kind == "bool":
        if isinstance(v, bool):
            return v
        s = str(v).strip().lower()
        if s in ("1", "true", "yes", "on"):
            return True
        if s in ("0", "false", "no", "off", ""):
            return False
        raise SettingsError(f"{f.label}: on or off")
    if f.kind in ("int", "float"):
        t = str(v).strip()
        if isinstance(v, bool) or not re.fullmatch(r"\d+" if f.kind == "int" else r"\d+(\.\d+)?", t):
            raise SettingsError(f"{f.label}: a whole number, 0 or more" if f.kind == "int" else f"{f.label}: a number, 0 or more")
        n = int(t) if f.kind == "int" else float(t)
        if f.min_value and 0 < n < f.min_value:
            raise SettingsError(f"{f.label}: at least {f.min_value}, or 0 for no limit")
        cap = f.max_value or INT_CAP
        if n > cap:
            raise SettingsError(f"{f.label}: at most {cap:g}" if f.kind == "float" else f"{f.label}: at most {int(cap)}")
        return n
    s = "" if v is None else str(v).strip()
    if "\n" in s or "\r" in s or "\0" in s:
        raise SettingsError(f"{f.label}: one line")
    if len(s) > MAX_LEN:
        raise SettingsError(f"{f.label}: at most {MAX_LEN} characters ({len(s)} now)")
    if f.required and not s:
        raise SettingsError(f"{f.label}: required")
    if f.kind == "email" and s:
        if not re.fullmatch(EMAIL_RE, s):          # one address: notify.py sends to (and keeps) exactly this one
            raise SettingsError(f"{f.label}: an email address like name@example.com")
    if f.kind == "url" and s:
        from urllib.parse import urlparse
        u = urlparse(s)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise SettingsError(f"{f.label}: must start with https:// (or http://)")
        s = s.rstrip("/")
    if f.kind == "choice" and s and s not in f.choices:
        raise SettingsError(f"{f.label}: one of {', '.join(f.choices)}")
    return s


def _env_text(f: Field, v) -> str:
    if isinstance(v, bool):
        return "1" if v else "0"
    return str(v)


def get(env_name: str, default=None):
    """Central accessor by the (old) env name: settings file > environment/.env > default. Returns text, like
    os.environ.get, so call sites change only the function they call."""
    f = BY_ENV.get(env_name)
    if f is not None:
        v = load().get(f.key)
        if v is not None:
            return _env_text(f, v)
    v = os.environ.get(env_name)
    if v is not None:
        return v
    if default is not None:
        return default
    return None if f is None or f.default is None else _env_text(f, f.default)


def source_of(f: Field, file_values: dict | None = None) -> str:
    file_values = load() if file_values is None else file_values
    if f.key in file_values:
        return "settings"
    return "env" if os.environ.get(f.env) is not None else "default"


_ENV_BEFORE: dict[str, str | None] = {}         # env values before the file was overlaid (to restore on reset)


def apply_to_environ() -> None:
    """Copy file values over os.environ, so every reader (and the runs the web UI starts) sees the same values
    and the redaction list includes secrets kept only in the file."""
    for k, v in load().items():
        f = BY_KEY[k]
        _ENV_BEFORE.setdefault(f.env, os.environ.get(f.env))
        os.environ[f.env] = _env_text(f, v)


def save(updates: dict, remove: list | tuple = ()) -> dict:
    """Validate and store {key: value}. A blank secret keeps the stored one; keys in `remove` go back to the
    environment/.env value (or the default). Returns the new file values."""
    values = load()
    clean = {}
    for k, v in (updates or {}).items():
        f = BY_KEY.get(k)
        if f is None:
            raise SettingsError(f"unknown setting {k!r}", k)
        if f.secret and (v is None or str(v).strip() == "" or set(str(v).strip()) <= {"\u2022", "*"}):
            continue                                   # blank or a mask: keep the stored secret
        clean[k] = _coerce(f, v)
    for k in remove or ():
        if k not in BY_KEY:
            raise SettingsError(f"unknown setting {k!r}")
    values.update(clean)
    for k in remove or ():
        values.pop(k, None)
        f = BY_KEY[k]
        if f.env in _ENV_BEFORE:
            before = _ENV_BEFORE.pop(f.env)
            if before is None:
                os.environ.pop(f.env, None)
            else:
                os.environ[f.env] = before
    _write(values)
    for k, v in clean.items():
        f = BY_KEY[k]
        _ENV_BEFORE.setdefault(f.env, os.environ.get(f.env))
        os.environ[f.env] = _env_text(f, v)
    return values


def secret_env() -> dict:
    """{ENV_NAME: value} of secrets stored in the file, for the redaction list."""
    return {BY_KEY[k].env: str(v) for k, v in load().items() if BY_KEY[k].secret and v}


def public_view() -> dict:
    """Every setting with its effective value and where it comes from. Secret values are NEVER included."""
    file_values = load()
    groups = []
    for g, title in GROUPS.items():
        items = []
        for f in (x for x in FIELDS if x.group == g):
            raw = get(f.env)
            item = {"key": f.key, "env": f.env, "label": f.label, "kind": f.kind, "help": f.help,
                    "choices": list(f.choices), "source": source_of(f, file_values), "required": f.required}
            if f.kind in ("int", "float"):                   # the page checks the same bounds before saving
                item["min"], item["max"] = f.min_value, f.max_value or INT_CAP
            elif f.kind not in ("bool", "choice"):
                item["max_len"] = MAX_LEN
            if f.secret:
                item["set"] = bool(raw) and raw.strip().lower() not in ("", "none")
            else:
                item["value"] = (str(raw or "").strip().lower() in ("1", "true", "yes", "on")) if f.kind == "bool" \
                    else (raw or "")
            items.append(item)
        groups.append({"id": g, "title": title, "fields": items})
    p = settings_path()
    return {"path": str(p) if p else None, "groups": groups}
