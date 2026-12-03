"""Deterministic Jira clients. Read a task (issue, subtasks, comments, attachments) and, only when the user sends
results by hand, add ONE comment to that existing issue. Nothing here creates, edits, transitions or deletes issues.

- Jira Cloud: the official Atlassian Rovo MCP server (streamable HTTP, Basic email:api_token), called from code.
  Tool names are discovered with list_tools and only an allow-list is ever called; the LLM never sees these tools.
- Jira Server / Data Center: REST v2 with a personal access token (Bearer).
- Jira Cloud over REST v3 (Basic email:api_token, ADF bodies) when JIRA_MODE=cloud-rest.

Every issue is normalised to the Redmine-shaped dict the planner already reads, so TaskWalker works unchanged."""
from __future__ import annotations

import asyncio
import base64
import json
import re
import threading
import time
from urllib.parse import urlparse

import requests

from .tracker import TaskWalker

MCP_URL = "https://mcp.atlassian.com/v2/mcp"

# Rovo MCP tools this client may call (v2 names first, v1 names after). Anything else is refused.
T_GET_ISSUE = ("getJiraIssue",)
T_COMMENTS = ("listJiraIssueComments",)
T_ADD_COMMENT = ("addOrEditJiraIssueComment", "addCommentToJiraIssue")
T_RESOURCES = ("getAccessibleAtlassianResources",)
T_USERINFO = ("atlassianUserInfo",)
T_EXEC_READ = ("executeRead", "execute")
T_EXEC_WRITE = ("executeWrite", "execute")
ALLOWED_TOOLS = frozenset(T_GET_ISSUE + T_COMMENTS + T_ADD_COMMENT + T_RESOURCES + T_USERINFO + T_EXEC_READ + T_EXEC_WRITE)
ALLOWED_INNER = frozenset(T_GET_ISSUE + T_COMMENTS + T_ADD_COMMENT + T_RESOURCES + T_USERINFO)


class JiraError(RuntimeError):
    pass


# ---------------------------------------------------------------- text helpers

def adf_to_text(node) -> str:
    """Atlassian Document Format (or a plain string) to readable text."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "".join(adf_to_text(n) for n in node)
    if not isinstance(node, dict):
        return str(node)
    t = node.get("type")
    if t == "text":
        return node.get("text", "")
    if t == "hardBreak":
        return "\n"
    if t in ("mention", "emoji"):
        return (node.get("attrs") or {}).get("text", "")
    if t in ("inlineCard", "blockCard", "embedCard"):
        return (node.get("attrs") or {}).get("url", "")
    inner = adf_to_text(node.get("content", []))
    if t == "listItem":
        return "- " + inner.strip() + "\n"
    if t in ("paragraph", "heading", "codeBlock", "blockquote", "rule", "tableRow", "panel"):
        return inner.rstrip() + "\n"
    if t in ("bulletList", "orderedList", "table"):
        return inner + "\n"
    return inner


def text_to_adf(text: str) -> dict:
    """Plain text to a minimal ADF document (one paragraph per line) for Cloud REST v3 comments."""
    paras = []
    for line in text.split("\n"):
        paras.append({"type": "paragraph", "content": [{"type": "text", "text": line}] if line else []})
    return {"type": "doc", "version": 1, "content": paras}


_AC_NAME = re.compile(r"acceptance\s*criteria", re.I)


def _name(v) -> str:
    return (v or {}).get("name", "") if isinstance(v, dict) else (v or "")


def normalize(raw: dict, comments: list | None = None) -> dict:
    """Jira issue JSON (REST v2/v3 or Rovo MCP) -> the Redmine-shaped dict TaskWalker and the planner read."""
    if not isinstance(raw, dict) or not raw.get("key"):
        raise JiraError("Jira returned an issue without a key")
    f = raw.get("fields") or {}
    names = raw.get("names") or {}
    key = raw["key"]
    desc = adf_to_text(f.get("description")).strip()
    for fid, label in names.items():                          # acceptance criteria live in a custom field
        if _AC_NAME.search(label or "") and f.get(fid):
            desc += f"\n\nAcceptance criteria:\n{adf_to_text(f.get(fid)).strip()}"
    atts = [{"id": a.get("id"), "filename": a.get("filename", ""), "content_url": a.get("content", ""),
             "content_type": a.get("mimeType", ""), "filesize": a.get("size")} for a in f.get("attachment") or []]
    if atts:
        desc += "\n\nAttachments: " + ", ".join(a["filename"] for a in atts if a["filename"])
    if comments is None:
        c = f.get("comment")
        comments = (c.get("comments") if isinstance(c, dict) else c) or []
    journals = [{"id": c.get("id"), "notes": adf_to_text(c.get("body")).strip(),
                 "user": {"name": _name(c.get("author")) or (c.get("author") or {}).get("displayName", "")}}
                for c in comments if isinstance(c, dict)]
    relations = []
    for l in f.get("issuelinks") or []:
        other = l.get("outwardIssue") or l.get("inwardIssue") or {}
        if other.get("key"):
            relations.append({"relation_type": "relates", "issue_id": key, "issue_to_id": other["key"],
                              "link": _name(l.get("type"))})
    proj = f.get("project") or {}
    out = {
        "id": key,
        "key": key,
        "subject": f.get("summary") or "",
        "description": desc,
        "project": {"id": proj.get("key") or key.rsplit("-", 1)[0], "name": proj.get("name", "")},
        "tracker": {"name": _name(f.get("issuetype"))},
        "status": {"name": _name(f.get("status"))},
        "priority": {"name": _name(f.get("priority"))},
        "children": [{"id": s["key"], "subject": (s.get("fields") or {}).get("summary", "")}
                     for s in f.get("subtasks") or [] if s.get("key")],
        "journals": journals,
        "attachments": atts,
        "relations": relations,
    }
    parent = f.get("parent") or {}
    if parent.get("key"):
        out["parent"] = {"id": parent["key"]}
    return out


def _host(url: str) -> str:
    return (urlparse(url if "://" in url else f"https://{url}").hostname or "").lower()


def is_cloud(url: str) -> bool:
    return _host(url).endswith(".atlassian.net")


def resolve_mode(url: str, mode: str = "auto") -> str:
    mode = (mode or "auto").lower()
    if mode not in ("auto", "mcp", "rest", "cloud-rest"):
        raise JiraError(f"JIRA_MODE={mode!r} is not one of auto, mcp, rest, cloud-rest")
    if mode == "auto":
        return "mcp" if is_cloud(url) else "rest"
    return mode


AUTHS = ("auto", "oauth", "token", "pat")


def choose_auth(settings, mode: str, oauth_connected: bool) -> str:
    """Which credential a Jira connection uses: oauth | token | pat. auto = OAuth (if connected) > API token > PAT,
    inside what the connection mode allows (Rovo MCP: OAuth or API token; cloud-rest: API token; REST v2: PAT).
    A forced choice never falls back to another one."""
    forced = (getattr(settings, "jira_auth", "auto") or "auto").lower()
    if forced not in AUTHS:
        raise JiraError(f"JIRA_AUTH={forced!r} is not one of {', '.join(AUTHS)}")
    allowed = {"mcp": ("oauth", "token"), "cloud-rest": ("token",), "rest": ("pat",)}[mode]
    if forced == "auto":
        return "oauth" if (mode == "mcp" and oauth_connected) else allowed[-1]
    if forced not in allowed:
        raise JiraError(f"Jira sign-in method {forced!r} doesn't work with connection {mode!r} "
                        f"(it uses: {' or '.join(allowed)}). Change the sign-in method in Settings > Jira.")
    if forced == "oauth" and not oauth_connected:
        raise JiraError("Jira sign-in method is OAuth but Jira isn't connected. Click Connect Jira in Settings.")
    return forced


class _JiraBase(TaskWalker):
    kind = "jira"

    def issue(self, issue_id) -> dict:
        raise NotImplementedError

    def add_comment(self, issue_key: str, text: str) -> dict:
        raise NotImplementedError

    def test_connection(self) -> str:
        raise NotImplementedError


# ---------------------------------------------------------------- REST (Server v2 PAT, Cloud v3 Basic)

class JiraRest(_JiraBase):
    def __init__(self, base_url: str, *, pat: str = "", email: str = "", api_token: str = "", cloud: bool = False,
                 session: requests.Session | None = None, timeout: int = 20, sleep=time.sleep):
        self.base = base_url.rstrip("/")
        self.cloud = cloud
        self.v = "3" if cloud else "2"
        self.s = session or requests.Session()
        self.timeout = timeout
        self._sleep = sleep
        if cloud:
            if not (email and api_token):
                raise JiraError("Jira Cloud needs JIRA_EMAIL and JIRA_API_TOKEN")
            self._auth = "Basic " + base64.b64encode(f"{email}:{api_token}".encode()).decode()
        else:
            if not pat:
                raise JiraError("Jira Server/Data Center needs JIRA_PAT_TOKEN (a personal access token)")
            self._auth = f"Bearer {pat}"

    def _headers(self) -> dict:
        return {"Authorization": self._auth, "Accept": "application/json"}

    def _fail(self, r, path: str):
        if r.status_code == 404:
            raise JiraError(f"not found: {path}. Check the issue key and that your account can see it.")
        if r.status_code in (401, 403):
            raise JiraError(f"Jira refused access ({r.status_code}) on {path}. Check the token and its permissions.")
        if r.status_code == 429:
            raise JiraError(f"Jira rate limit (429) on {path}; try again in a minute.")
        raise JiraError(f"Jira {r.status_code} on {path}")

    def _get(self, path: str, **params) -> dict:
        """GETs retry on 429 (honouring Retry-After) and 5xx. Never used for writes."""
        url, r, err = f"{self.base}{path}", None, None
        for attempt in range(3):
            try:
                r, err = self.s.get(url, params=params, headers=self._headers(), timeout=self.timeout), None
            except requests.RequestException as e:
                r, err = None, e
            if r is not None and r.status_code < 500 and r.status_code != 429:
                break
            if attempt < 2:
                wait = 2 * (attempt + 1)
                if r is not None and r.status_code == 429:
                    try:
                        wait = min(float(r.headers.get("Retry-After", wait)), 60)
                    except ValueError:
                        pass
                self._sleep(wait)
        if r is None:
            raise JiraError(f"couldn't reach Jira at {self.base} ({type(err).__name__}). Check the URL or VPN.")
        if r.status_code >= 400:
            self._fail(r, path)
        try:
            return r.json()
        except ValueError:
            raise JiraError(f"Jira returned a non-JSON reply on {path}")

    def issue(self, issue_id) -> dict:
        key = str(issue_id)
        raw = self._get(f"/rest/api/{self.v}/issue/{key}", expand="names", fields="*all")
        return normalize(raw)

    def add_comment(self, issue_key: str, text: str) -> dict:
        """POST one comment to an existing issue. Never retried, so a send can't be doubled."""
        path = f"/rest/api/{self.v}/issue/{issue_key}/comment"
        body = {"body": text_to_adf(text) if self.cloud else text}
        try:
            r = self.s.post(f"{self.base}{path}", json=body,
                            headers={**self._headers(), "Content-Type": "application/json"}, timeout=self.timeout)
        except requests.RequestException as e:
            raise JiraError(f"couldn't reach Jira to add the comment ({type(e).__name__}); nothing was retried.")
        if r.status_code >= 400:
            self._fail(r, path)
        try:
            return r.json()
        except ValueError:
            return {}

    def test_connection(self) -> str:
        me = self._get(f"/rest/api/{self.v}/myself")
        who = me.get("displayName") or me.get("name") or "your account"
        return f"Connected to Jira {'Cloud (REST v3)' if self.cloud else 'Server/Data Center (REST v2)'} as {who}"


# ---------------------------------------------------------------- Rovo MCP (Cloud)

def _run(coro):
    """Run a coroutine to completion from sync code, also when an event loop is already running here."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    box = {}

    def target():
        try:
            box["v"] = asyncio.run(coro)
        except BaseException as e:            # noqa: BLE001 - re-raised in the caller's thread
            box["e"] = e
    t = threading.Thread(target=target, daemon=True)
    t.start()
    t.join()
    if "e" in box:
        raise box["e"]
    return box.get("v")


def _adk_session_factory(url: str, headers: dict, timeout: float):
    """Open one MCP ClientSession with ADK's streamable HTTP transport. Returns (session, close)."""
    async def open_session():
        from google.adk.tools.mcp_tool.mcp_session_manager import MCPSessionManager, StreamableHTTPConnectionParams
        mgr = MCPSessionManager(StreamableHTTPConnectionParams(url=url, headers=headers, timeout=timeout))
        session = await mgr.create_session()
        return session, mgr.close
    return open_session


def _result_json(res):
    """CallToolResult -> parsed JSON (structuredContent first, then the text parts)."""
    if getattr(res, "isError", False) or getattr(res, "is_error", False):     # mcp 1.x / 2.x attribute names
        text = " ".join(getattr(c, "text", "") for c in getattr(res, "content", []) or [])[:300]
        raise JiraError(f"Jira MCP tool error: {text or 'no details'}")
    sc = getattr(res, "structuredContent", None) or getattr(res, "structured_content", None)
    if isinstance(sc, dict) and sc:
        return sc.get("result", sc) if set(sc) == {"result"} else sc
    parts = [getattr(c, "text", "") for c in getattr(res, "content", []) or []]
    text = "".join(parts)
    try:
        return json.loads(text)
    except ValueError:
        pass
    if len(parts) > 1:                                  # a list result arrives as one JSON text part per item
        try:
            return [json.loads(x) for x in parts]
        except ValueError:
            pass
    return {"text": text}


def _leaf_type(e: BaseException) -> str:
    """Type name of the first real error inside exception groups (the group's own name says nothing)."""
    subs = getattr(e, "exceptions", None)
    return _leaf_type(subs[0]) if subs else type(e).__name__


def _jira_error_in(e: BaseException):
    """A JiraError buried in an exception group (anyio task groups wrap errors), or None."""
    if isinstance(e, JiraError):
        return e
    for sub in getattr(e, "exceptions", ()) or ():
        found = _jira_error_in(sub)
        if found is not None:
            return found
    return None


class JiraMcp(_JiraBase):
    def __init__(self, site_url: str, email: str, api_token: str, *, mcp_url: str = MCP_URL, cloud_id: str = "",
                 session_factory=None, timeout: float = 30.0, auth_kind: str = "token"):
        self.auth_kind = auth_kind                          # token (Basic email:api_token) | oauth (Bearer, SDK flow)
        if auth_kind == "token" and not (email and api_token):
            raise JiraError("Jira Cloud (Rovo MCP) needs JIRA_EMAIL and JIRA_API_TOKEN")
        self.site = site_url.rstrip("/")
        self.cloud_id = cloud_id or self.site               # the server accepts the site URL as cloudId
        if session_factory is None:
            if auth_kind != "token":
                raise JiraError("Jira OAuth needs a session factory (Connect Jira in Settings)")
            headers = {"Authorization": "Basic " + base64.b64encode(f"{email}:{api_token}".encode()).decode()}
            session_factory = _adk_session_factory(mcp_url or MCP_URL, headers, timeout)
        self._factory = session_factory
        self.tools: set[str] | None = None

    def _pick(self, names: tuple) -> str | None:
        return next((n for n in names if n in (self.tools or set())), None)

    async def _call(self, session, name: str, args: dict):
        if name not in ALLOWED_TOOLS:
            raise JiraError(f"refusing to call Jira MCP tool {name!r} (not on the read/comment allow-list)")
        if name in T_EXEC_READ + T_EXEC_WRITE and args.get("name") not in ALLOWED_INNER:
            raise JiraError(f"refusing to run Jira MCP tool {args.get('name')!r} (not on the allow-list)")
        return _result_json(await session.call_tool(name, args))

    async def _via(self, session, direct: tuple, family: tuple, args: dict):
        """Call a tool directly when listed, else through the execute family; None when neither exists."""
        name = self._pick(direct)
        if name:
            return await self._call(session, name, {"cloudId": self.cloud_id, **args})
        ex = self._pick(family)
        if ex:
            return await self._call(session, ex, {"name": direct[0], "cloudId": self.cloud_id, "inputs": args})
        return None

    async def _with_session(self, fn):
        try:
            session, close = await self._factory()
        except JiraError:
            raise
        except BaseException as e:                # noqa: BLE001 - network/auth failures become one clear message
            if isinstance(e, (KeyboardInterrupt, SystemExit)):
                raise
            inner = _jira_error_in(e)
            if inner is not None:                 # e.g. "sign-in expired", raised inside the SDK's task group
                raise inner
            if self.auth_kind == "oauth":
                raise JiraError(f"couldn't connect to the Atlassian Rovo MCP server with your Jira sign-in "
                                f"({_leaf_type(e)}). Open Settings > Jira and click Connect Jira again, or use "
                                "an API token.")
            raise JiraError(f"couldn't connect to the Atlassian Rovo MCP server ({_leaf_type(e)}). Check "
                            "the Jira email and API token and that an org admin enabled API-token auth for Rovo MCP.")
        try:
            if self.tools is None:
                listed = await session.list_tools()
                self.tools = {t.name for t in getattr(listed, "tools", listed) or []}
            return await fn(session)
        finally:
            try:
                r = close()
                if asyncio.iscoroutine(r):
                    await r
            except Exception:                     # noqa: BLE001 - closing must not hide the real result
                pass

    def issue(self, issue_id) -> dict:
        key = str(issue_id)

        async def go(session):
            name = self._pick(T_GET_ISSUE)
            if not name:
                raise JiraError("the Rovo MCP server offers no getJiraIssue tool to this token (check its scopes)")
            raw = await self._call(session, name, {"cloudId": self.cloud_id, "issueIdOrKey": key})
            raw = raw.get("issue", raw) if isinstance(raw, dict) else raw
            comments = None
            res = await self._via(session, T_COMMENTS, T_EXEC_READ, {"issueIdOrKey": key, "maxResults": 100})
            if isinstance(res, dict):
                comments = res.get("comments") or res.get("values") or []
            elif isinstance(res, list):
                comments = res
            return normalize(raw, comments)
        return _run(self._with_session(go))

    def add_comment(self, issue_key: str, text: str) -> dict:
        async def go(session):
            res = await self._via(session, T_ADD_COMMENT, T_EXEC_WRITE,
                                  {"issueIdOrKey": str(issue_key), "commentBody": text})
            if res is None:
                raise JiraError("the Rovo MCP server offers no comment tool to this token "
                                "(sending needs the write:jira:agent-interface scope)")
            return res if isinstance(res, dict) else {"result": res}
        return _run(self._with_session(go))

    async def _whoami(self, session) -> dict:
        """{"account": name, "sites": [{id, name, url}]} from the read-only identity tools; best effort."""
        out = {"account": "", "sites": []}
        try:
            name = self._pick(T_RESOURCES)
            if name:
                res = await self._call(session, name, {})
            elif self._pick(T_EXEC_READ):
                res = await self._call(session, self._pick(T_EXEC_READ), {"name": T_RESOURCES[0], "inputs": {}})
            else:
                res = None
            if isinstance(res, dict) and res.get("id") and res.get("url"):
                res = [res]                                 # a one-site list arrives as the bare item
            rows = res if isinstance(res, list) else (res or {}).get("resources") or (res or {}).get("sites") or []
            out["sites"] = [{"id": str(r.get("id", "")), "name": str(r.get("name", "")), "url": str(r.get("url", ""))}
                            for r in rows if isinstance(r, dict) and r.get("id")]
        except JiraError:
            pass
        try:
            if self._pick(T_USERINFO):
                u = await self._call(session, self._pick(T_USERINFO), {})
                u = u if isinstance(u, dict) else {}
                out["account"] = str(u.get("name") or u.get("displayName") or u.get("email") or "")
        except JiraError:
            pass
        return out

    async def whoami_async(self) -> dict:
        async def go(session):
            return await self._whoami(session)
        return await self._with_session(go)

    def test_connection(self) -> str:
        async def go(session):
            if not self._pick(T_GET_ISSUE):
                raise JiraError("connected, but getJiraIssue isn't available to this token (check its scopes)")
            who = ""
            if self.auth_kind == "oauth":
                info = await self._whoami(session)
                site = next((x["name"] for x in info["sites"] if x["id"] == self.cloud_id), "")
                who = " as " + " · ".join(x for x in (info["account"], site) if x) if (info["account"] or site) else ""
            via = " with your Jira sign-in (OAuth)" if self.auth_kind == "oauth" else " with an API token"
            return (f"Connected to the Atlassian Rovo MCP server{via}{who} ({len(self.tools or ())} tools); "
                    f"sending comments {'available' if self._pick(T_ADD_COMMENT + T_EXEC_WRITE) else 'not available'}")
        return _run(self._with_session(go))


def make_jira(settings, *, session=None, mcp_session_factory=None) -> _JiraBase:
    """Jira client from settings. auto: *.atlassian.net -> Rovo MCP, anything else -> REST v2 with a PAT.
    Credential (JIRA_AUTH): auto = Connect Jira sign-in (OAuth) > API token > PAT; or forced."""
    from . import jira_oauth as O
    connected = O.is_connected()
    url = getattr(settings, "jira_url", "") or (O.meta().get("site_url", "") if connected else "")
    if not url:
        raise JiraError("JIRA_URL is not set (Settings page)")
    mode = getattr(settings, "jira_mode", "auto")
    if (mode or "auto").lower() == "auto" and connected and not getattr(settings, "jira_url", ""):
        mode = "mcp"                                    # only a Connect Jira sign-in: it is a Cloud site
    mode = resolve_mode(url, mode)
    auth = choose_auth(settings, mode, connected)
    if mode == "mcp":
        if auth == "oauth":
            cloud = O.resolve_cloud_id(url, getattr(settings, "jira_cloud_id", ""))
            return JiraMcp(url, "", "", mcp_url=settings.jira_mcp_url, cloud_id=cloud, auth_kind="oauth",
                           session_factory=mcp_session_factory or O.runtime_factory(settings.jira_mcp_url or MCP_URL))
        return JiraMcp(url, settings.jira_email, settings.jira_api_token, mcp_url=settings.jira_mcp_url,
                       cloud_id=settings.jira_cloud_id, session_factory=mcp_session_factory)
    if mode == "cloud-rest":
        return JiraRest(url, email=settings.jira_email, api_token=settings.jira_api_token, cloud=True, session=session)
    return JiraRest(url, pat=settings.jira_pat_token, session=session)
