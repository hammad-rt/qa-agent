"""Sign in to Jira Cloud with the official Atlassian Rovo MCP server's OAuth 2.1 flow ("Connect Jira").

The MCP SDK's OAuthClientProvider does the protocol (resource + authorization-server discovery, dynamic client
registration, PKCE S256, state and issuer checks, code exchange, refresh). This module adds only what the app needs:

- tokens and the registered client are kept per user in <settings dir>/jira_oauth.json (dir 0700, file 0600), never in
  the repo, never logged, never returned by an API; runs are separate processes and read the same file;
- a one-at-a-time browser flow: the web server's callback route hands the code to the waiting flow, after checking the
  one-shot state itself;
- a session factory for JiraMcp (runs never open a browser: an expired sign-in is a clear error);
- a status view with no secrets.

Nothing here creates, edits or deletes Jira data."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import secrets
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

try:                                                   # advisory lock between the server and run subprocesses
    import fcntl
except ImportError:                                    # pragma: no cover - Windows
    fcntl = None

MCP_URL = "https://mcp.atlassian.com/v2/mcp"
CALLBACK_PATH = "/api/jira/oauth/callback"
FILE_NAME = "jira_oauth.json"
FLOW_TIMEOUT = 300.0                                   # seconds the user has to finish in the browser
SCOPE_READ = "read:jira:agent-interface search:jira:agent-interface"
SCOPE_SEND = "write:jira:agent-interface"
SCOPE_BASE = "offline_access read:me read:account"      # refresh tokens + who/which sites
ADMIN_HINT = ("If Atlassian showed 'Your organization admin must authorize access from this redirect URL', an org "
              "admin has to allow the local redirect in Atlassian Administration > Rovo > Rovo MCP server > Domain "
              "settings. Otherwise use the API token below.")


class OAuthUnavailable(RuntimeError):
    """A failure whose message is ours to show (never built from a server reply or a secret)."""


def scope_for(allow_send: bool) -> str:
    return " ".join([SCOPE_READ, SCOPE_BASE] + ([SCOPE_SEND] if allow_send else []))


# ---------------------------------------------------------------- file

def oauth_path() -> Path | None:
    from .. import user_settings as U
    p = U.settings_path()
    return None if p is None else p.parent / FILE_NAME


@contextlib.contextmanager
def _locked(path: Path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    if fcntl is None:
        yield
        return
    fd = os.open(str(path.parent / ".jira_oauth.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _read(path: Path | None) -> dict:
    if path is None:
        return {}
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(path: Path, data: dict) -> None:
    fd, tmp = tempfile.mkstemp(prefix=".jira_oauth-", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())                       # a rotated refresh token must survive a crash
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    os.chmod(path, 0o600)


def _update(mutate) -> dict:
    p = oauth_path()
    if p is None:
        raise OAuthUnavailable("the settings file is turned off (QA_AGENT_SETTINGS=off), so there is nowhere "
                               "private to keep a Jira sign-in")
    with _locked(p):
        data = _read(p)
        mutate(data)
        _write(p, data)
    return data


class FileTokenStorage:
    """The SDK's TokenStorage over jira_oauth.json. `redirect_uri` is where this process wants the browser sent back
    to: a client registered for a different redirect (or MCP URL) is dropped so the SDK registers a fresh one."""

    def __init__(self, redirect_uri: str = "", mcp_url: str = MCP_URL, fresh: bool = False):
        self.redirect_uri, self.mcp_url, self.fresh = redirect_uri, mcp_url, fresh   # fresh: ignore old tokens
        self.stale = False                                                          # stale: force a refresh first

    async def get_tokens(self):
        from mcp.shared.auth import OAuthToken
        if self.fresh:
            return None
        t = _read(oauth_path()).get("tokens")
        if not (isinstance(t, dict) and t.get("access_token")):
            return None
        if t.get("mcp_url") != self.mcp_url:                                        # a token only goes to the
            return None                                                             # server it was issued for
        left, stale = None, self.stale
        if t.get("expires_at"):
            left = int(float(t["expires_at"]) - time.time()) - 60                   # refresh a minute early
            if left <= 0:
                left, stale = None, True                                            # no usable access token: refresh
        return OAuthToken(access_token="" if stale else t["access_token"], token_type=t.get("token_type") or "Bearer",
                          expires_in=left, scope=t.get("scope"), refresh_token=t.get("refresh_token"))

    async def set_tokens(self, tokens) -> None:
        d = tokens.model_dump(mode="json", exclude_none=True)
        if d.get("expires_in"):
            d["expires_at"] = time.time() + float(d["expires_in"])
        d.pop("expires_in", None)
        d["mcp_url"] = self.mcp_url                                                 # bound to this MCP server
        # a refresh response may omit the refresh token or scope: keep the ones we had
        def mut(data):
            old = data.get("tokens") or {}
            for k in ("refresh_token", "scope"):
                if not d.get(k) and old.get(k):
                    d[k] = old[k]
            data["tokens"] = d
        _update(mut)

    async def get_client_info(self):
        from mcp.shared.auth import OAuthClientInformationFull
        data = _read(oauth_path())
        c, meta = data.get("client_info"), data.get("meta") or {}
        if not isinstance(c, dict):
            return None
        if self.redirect_uri and meta.get("redirect_uri") not in (None, self.redirect_uri):
            return None
        if meta.get("mcp_url") not in (None, self.mcp_url):
            return None
        try:
            return OAuthClientInformationFull.model_validate(c)
        except ValueError:
            return None

    async def set_client_info(self, client_info) -> None:
        def mut(data):
            data["client_info"] = client_info.model_dump(mode="json", exclude_none=True)
            data.setdefault("meta", {}).update(redirect_uri=self.redirect_uri, mcp_url=self.mcp_url)
        _update(mut)


# ---------------------------------------------------------------- status (no secrets)

def meta() -> dict:
    return dict(_read(oauth_path()).get("meta") or {})


def is_connected() -> bool:
    t = _read(oauth_path()).get("tokens")
    return bool(isinstance(t, dict) and t.get("access_token") and (meta().get("connected")))


def secret_env() -> dict:
    """{NAME: value} of the stored tokens, for the redaction list."""
    t = _read(oauth_path()).get("tokens") or {}
    c = _read(oauth_path()).get("client_info") or {}
    out = {"JIRA_OAUTH_ACCESS_TOKEN": t.get("access_token"), "JIRA_OAUTH_REFRESH_TOKEN": t.get("refresh_token"),
           "JIRA_OAUTH_CLIENT_SECRET": c.get("client_secret")}
    return {k: str(v) for k, v in out.items() if v}


def status(allow_send: bool = False) -> dict:
    """Everything the Settings page may show about the sign-in. Never a token, a client id or a secret."""
    m = meta()
    connected = is_connected()
    granted = set(str((_read(oauth_path()).get("tokens") or {}).get("scope") or "").split())
    out = {"connected": connected, "account": m.get("account", "") if connected else "",
           "site": m.get("site", "") if connected else "", "site_url": m.get("site_url", "") if connected else "",
           "can_send": SCOPE_SEND in granted if connected else False,
           "needs_reconnect_for_send": bool(connected and allow_send and SCOPE_SEND not in granted),
           "available": oauth_path() is not None}
    out.update(FLOW.snapshot())
    return out


def disconnect() -> None:
    FLOW.cancel()
    p = oauth_path()
    if p is None:
        return
    with _locked(p):
        with contextlib.suppress(FileNotFoundError):
            p.unlink()


def resolve_cloud_id(jira_url: str = "", configured: str = "") -> str:
    """JIRA_CLOUD_ID > the accessible site whose host matches the Jira URL > the site chosen at sign-in."""
    if configured:
        return configured
    m = meta()
    host = (urlparse(jira_url if "://" in jira_url else f"https://{jira_url}").hostname or "").lower() if jira_url else ""
    for s in m.get("sites") or []:
        if host and (urlparse(s.get("url", "")).hostname or "").lower() == host and s.get("id"):
            return s["id"]
    return m.get("cloud_id", "")


# ---------------------------------------------------------------- sessions

def _client_metadata(redirect_uri: str, scope: str):
    from mcp.shared.auth import OAuthClientMetadata
    from pydantic import AnyUrl
    return OAuthClientMetadata(client_name="qa-agent", redirect_uris=[AnyUrl(redirect_uri)], scope=scope,
                               token_endpoint_auth_method="none", grant_types=["authorization_code", "refresh_token"],
                               response_types=["code"])


def _factory(mcp_url: str, provider, timeout: float):
    async def open_session():
        import httpx2
        from mcp import Client
        from mcp.client.streamable_http import streamable_http_client
        stack = contextlib.AsyncExitStack()
        try:
            http = await stack.enter_async_context(
                httpx2.AsyncClient(auth=provider, timeout=httpx2.Timeout(timeout, read=300.0)))
            client = await stack.enter_async_context(Client(streamable_http_client(mcp_url, http_client=http)))
        except BaseException:
            await stack.aclose()
            raise
        return client, stack.aclose
    return open_session


def runtime_factory(mcp_url: str = MCP_URL, timeout: float = 30.0):
    """For runs and connection tests: uses the stored tokens, refreshes them on expiry (also when the server rejects
    a token we thought was still good), and never opens a browser."""
    from mcp.client.auth import OAuthClientProvider
    from .jira import JiraError

    def expired():
        e = JiraError("Jira sign-in has expired or was revoked. Open Settings > Jira and click Connect Jira again.")
        e.signin_expired = True
        return e

    async def no_browser(_url: str) -> None:
        raise expired()

    async def no_callback():
        raise expired()

    def attempt(stale: bool):
        m = meta()
        redirect = m.get("redirect_uri") or "http://127.0.0.1:8765" + CALLBACK_PATH
        storage = FileTokenStorage(redirect, mcp_url)
        storage.stale = stale
        provider = OAuthClientProvider(server_url=mcp_url,
                                       client_metadata=_client_metadata(redirect, m.get("scope_requested") or scope_for(False)),
                                       storage=storage, redirect_handler=no_browser, callback_handler=no_callback)
        return _factory(mcp_url, provider, timeout)

    async def open_session():
        from .jira import _jira_error_in
        data = _read(oauth_path())
        if (data.get("tokens") or {}).get("mcp_url") != mcp_url or not isinstance(data.get("client_info"), dict):
            raise JiraError("Jira is connected for a different Rovo MCP server URL (or not at all). Open Settings > "
                            "Jira and click Connect Jira again.")              # never register a client from a run
        try:
            return await attempt(False)()
        except BaseException as e:                     # noqa: BLE001 - one retry, after a forced refresh
            inner = _jira_error_in(e)
            if inner is None or not getattr(inner, "signin_expired", False):
                raise
        return await attempt(True)()
    return open_session


# ---------------------------------------------------------------- the browser flow

class OAuthFlow:
    """One sign-in at a time, run on its own thread/event loop. start() returns the Atlassian URL to open;
    complete() is called by the callback route; snapshot() feeds the status endpoint."""

    def __init__(self):
        self._lock = threading.Lock()
        self._reset()

    def _reset(self):
        self.phase, self.error = "idle", ""
        self.state, self.deadline = None, 0.0
        self._loop = self._fut = None
        self._url_ready = threading.Event()
        self._auth_url = ""

    def snapshot(self) -> dict:
        with self._lock:
            if self.phase == "pending" and time.time() > self.deadline:
                self.phase, self.error = "error", "Timed out waiting for the Atlassian sign-in. " + ADMIN_HINT
            return {"pending": self.phase == "pending", "error": self.error if self.phase == "error" else ""}

    def cancel(self):
        with self._lock:
            self._abort("")
            self._reset()

    def _abort(self, why: str):
        if self._loop is not None and self._fut is not None and not self._fut.done():
            with contextlib.suppress(RuntimeError):                  # the flow's loop already closed
                self._loop.call_soon_threadsafe(self._fut.cancel)

    # -- start
    def start(self, redirect_uri: str, *, mcp_url: str = MCP_URL, allow_send: bool = False,
              jira_url: str = "", cloud_id: str = "") -> str:
        if oauth_path() is None:
            raise OAuthUnavailable("the settings file is turned off (QA_AGENT_SETTINGS=off), so there is nowhere "
                                   "private to keep a Jira sign-in")
        with self._lock:
            if self.phase == "pending" and time.time() <= self.deadline:
                raise OAuthUnavailable("a Jira sign-in is already open in your browser; finish it or wait for it to time out")
            self._reset()
            self.phase, self.deadline = "pending", time.time() + FLOW_TIMEOUT
        threading.Thread(target=self._thread, daemon=True,
                         args=(redirect_uri, mcp_url, scope_for(allow_send), jira_url, cloud_id)).start()
        if not self._url_ready.wait(30):
            with self._lock:
                self.phase, self.error = "error", "Couldn't reach Atlassian to start the sign-in. Check your network or VPN."
            self._abort("")
            raise OAuthUnavailable(self.error)
        with self._lock:
            if self.phase == "error":
                raise OAuthUnavailable(self.error)
            return self._auth_url

    def _thread(self, redirect_uri, mcp_url, scope, jira_url, cloud_id):
        try:
            asyncio.run(self._main(redirect_uri, mcp_url, scope, jira_url, cloud_id))
        except BaseException as e:                     # noqa: BLE001 - mapped to one safe message
            self._fail(e)
        finally:
            self._url_ready.set()

    def _fail(self, e: BaseException):
        with self._lock:
            if self.phase in ("idle", "error", "connected"):   # cancelled, or already has its own message
                return
            if isinstance(e, (OAuthUnavailable,)) or type(e).__name__ == "JiraError":
                msg = str(e)
            elif isinstance(e, (asyncio.TimeoutError, TimeoutError)):
                msg = "Timed out waiting for the Atlassian sign-in. " + ADMIN_HINT
            elif isinstance(e, asyncio.CancelledError):
                msg = "The Jira sign-in was cancelled."
            else:
                from .jira import _leaf_type, _jira_error_in
                inner = _jira_error_in(e)
                if inner is not None:
                    self.phase, self.error = "error", str(inner)
                    return
                msg = (f"Jira sign-in failed ({_leaf_type(e)}). If Atlassian blocked it, an org admin may have "
                       "to allow the local redirect (Administration > Rovo > Rovo MCP server > Domain settings); "
                       "otherwise use the API token below.")
            self.phase, self.error = "error", msg

    async def _main(self, redirect_uri, mcp_url, scope, jira_url, cloud_id):
        from mcp.client.auth import OAuthClientProvider
        from .jira import JiraMcp
        self._loop = asyncio.get_running_loop()
        self._fut = self._loop.create_future()
        storage = FileTokenStorage(redirect_uri, mcp_url, fresh=True)

        async def redirect_handler(url: str):
            u = urlparse(url)
            if not (u.scheme == "https" or (u.scheme == "http" and (u.hostname or "") in ("127.0.0.1", "localhost"))):
                raise OAuthUnavailable("the sign-in server gave an authorization address that isn't https, so it "
                                       "was not opened")
            qs = parse_qs(u.query)
            self.state = (qs.get("state") or [None])[0]
            self._auth_url = url
            self._url_ready.set()

        async def callback_handler():
            from .jira import JiraError
            try:
                return await asyncio.wait_for(asyncio.shield(self._fut), max(0.2, self.deadline - time.time()))
            except (asyncio.TimeoutError, TimeoutError):
                raise JiraError("Timed out waiting for the Atlassian sign-in. " + ADMIN_HINT)
            except asyncio.CancelledError:
                raise JiraError("The Jira sign-in was cancelled.")

        provider = OAuthClientProvider(server_url=mcp_url, client_metadata=_client_metadata(redirect_uri, scope),
                                       storage=storage, redirect_handler=redirect_handler,
                                       callback_handler=callback_handler)
        jira = JiraMcp(jira_url or "https://atlassian.invalid", "", "", auth_kind="oauth", cloud_id=cloud_id,
                       session_factory=_factory(mcp_url, provider, 30.0), mcp_url=mcp_url)
        info = await jira.whoami_async()
        sites = info.get("sites") or []
        site = next((s for s in sites if jira_url and (urlparse(s.get("url", "")).hostname or "").lower()
                     == (urlparse(jira_url if "://" in jira_url else f"https://{jira_url}").hostname or "").lower()),
                    sites[0] if sites else {})

        def mut(data):
            m = data.setdefault("meta", {})
            m.update(connected=True, account=info.get("account", ""), site=site.get("name", ""),
                     site_url=site.get("url", ""), cloud_id=cloud_id or site.get("id", ""), sites=sites,
                     scope_requested=scope, connected_at=int(time.time()), redirect_uri=redirect_uri, mcp_url=mcp_url)
        _update(mut)
        with self._lock:
            self.phase, self.error = "connected", ""

    # -- callback route
    def complete(self, params: dict) -> tuple[bool, str]:
        """(ok, message for the page). A wrong state is refused and leaves the sign-in waiting."""
        from mcp.client.auth import AuthorizationCodeResult
        with self._lock:
            if self.phase != "pending" or time.time() > self.deadline or self.state is None:
                return False, "No Jira sign-in is waiting. Start it again from Settings > Jira."
            err = params.get("error")
            # the state is checked for an error reply too: otherwise any page could cancel a waiting sign-in
            if not (params.get("state") and secrets.compare_digest(str(params["state"]), str(self.state))):
                return False, "This sign-in link doesn't match the one you started, so it was refused."
            loop, fut = self._loop, self._fut
            self.state = None                                        # one-shot: a replayed link is refused
        if err:
            msg = ("Atlassian refused the sign-in" + (" (you declined it)." if err == "access_denied" else ".") +
                   " " + ADMIN_HINT)
            with self._lock:
                self.phase, self.error = "error", msg
            loop.call_soon_threadsafe(lambda: fut.done() or fut.cancel())
            return False, msg
        res = AuthorizationCodeResult(code=str(params.get("code") or ""), state=str(params["state"]),
                                      iss=params.get("iss"))
        loop.call_soon_threadsafe(lambda: fut.done() or fut.set_result(res))
        return True, "Jira is connected. You can close this tab and go back to qa-agent."


FLOW = OAuthFlow()
