"""A fake local Atlassian: protected-resource + authorization-server metadata, dynamic client registration, PKCE
authorize/token (with refresh), and a streamable-HTTP MCP endpoint that only answers a valid Bearer token. Test helper
only: loopback, no network, made-up identities and tokens."""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import socket
import threading
import time
from urllib.parse import urlencode

import uvicorn
from mcp.server.mcpserver import MCPServer
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse
from starlette.routing import Route

SITE_ID = "11111111-2222-3333-4444-555555555555"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeAtlassian:
    def __init__(self, *, expires_in: int = 3600, block_redirect: bool = False):
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.mcp_url = self.base + "/v2/mcp"
        self.expires_in, self.block_redirect = expires_in, block_redirect
        self.clients, self.codes, self.access, self.refresh = {}, {}, {}, {}
        self.log: list[tuple] = []                       # (event, detail) for assertions; never holds a secret
        self.comments: list[str] = []
        self._build()

    # ---- MCP tools
    def _tools(self):
        m = MCPServer("fake-rovo")

        @m.tool()
        def getAccessibleAtlassianResources() -> list:
            return [{"id": SITE_ID, "name": "Demo Site", "url": "https://demo.atlassian.net"}]

        @m.tool()
        def atlassianUserInfo() -> dict:
            return {"name": "Quinn Tester", "email": "quinn@example.test"}

        @m.tool()
        def getJiraIssue(cloudId: str, issueIdOrKey: str) -> dict:
            self.log.append(("getJiraIssue", cloudId))
            return {"key": issueIdOrKey, "fields": {"summary": "Cart total", "description": "Shows the total.",
                    "project": {"key": "DEMO", "name": "Demo"}, "issuetype": {"name": "Story"},
                    "status": {"name": "In QA"}, "priority": {"name": "Medium"}, "subtasks": [],
                    "attachment": [], "comment": {"comments": []}, "issuelinks": []}}

        @m.tool()
        def listJiraIssueComments(cloudId: str, issueIdOrKey: str, maxResults: int = 100) -> dict:
            return {"comments": []}
        return m

    # ---- OAuth endpoints
    async def prm(self, request: Request):
        return JSONResponse({"resource": self.mcp_url, "authorization_servers": [self.base],
                             "scopes_supported": ["read:jira:agent-interface", "offline_access"]})

    async def asm(self, request: Request):
        return JSONResponse({"issuer": self.base, "authorization_endpoint": self.base + "/authorize",
                             "token_endpoint": self.base + "/token", "registration_endpoint": self.base + "/register",
                             "response_types_supported": ["code"], "code_challenge_methods_supported": ["S256"],
                             "grant_types_supported": ["authorization_code", "refresh_token"],
                             "token_endpoint_auth_methods_supported": ["none"]})

    async def register(self, request: Request):
        body = await request.json()
        cid = "client-" + secrets.token_hex(4)
        self.clients[cid] = body
        self.log.append(("register", tuple(body.get("redirect_uris", []))))
        return JSONResponse({**body, "client_id": cid, "client_id_issued_at": int(time.time())}, status_code=201)

    async def authorize(self, request: Request):
        q = dict(request.query_params)
        c = self.clients.get(q.get("client_id"))
        if c is None or q.get("redirect_uri") not in c.get("redirect_uris", []) or self.block_redirect:
            return JSONResponse({"error": "unauthorized_client",
                                 "error_description": "redirect_uri is not registered for client"}, status_code=400)
        assert q.get("code_challenge_method") == "S256" and q.get("code_challenge") and q.get("state")
        code = secrets.token_urlsafe(16)
        self.codes[code] = (q["client_id"], q["code_challenge"], q["redirect_uri"])
        self.log.append(("authorize", q.get("scope", "")))
        return RedirectResponse(q["redirect_uri"] + "?" + urlencode({"code": code, "state": q["state"]}))

    def _issue(self, cid):
        a, r = "at-" + secrets.token_hex(12), "rt-" + secrets.token_hex(12)
        self.access[a] = time.time() + self.expires_in
        self.refresh[r] = cid
        return {"access_token": a, "token_type": "Bearer", "expires_in": self.expires_in, "refresh_token": r,
                "scope": "read:jira:agent-interface offline_access"}

    async def token(self, request: Request):
        f = dict((await request.form()).items())
        if f.get("grant_type") == "authorization_code":
            cid, chal, ru = self.codes.pop(f.get("code"), (None, None, None))
            ver = f.get("code_verifier", "")
            ok = cid == f.get("client_id") and ru == f.get("redirect_uri") and chal == \
                base64.urlsafe_b64encode(hashlib.sha256(ver.encode()).digest()).rstrip(b"=").decode()
            if not ok:
                return JSONResponse({"error": "invalid_grant"}, status_code=400)
            self.log.append(("token:code", ""))
            return JSONResponse(self._issue(cid))
        if f.get("grant_type") == "refresh_token":
            cid = self.refresh.pop(f.get("refresh_token"), None)
            if cid is None:
                return JSONResponse({"error": "invalid_grant"}, status_code=400)
            self.log.append(("token:refresh", ""))
            return JSONResponse(self._issue(cid))
        return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)

    def expire_access_tokens(self):
        for a in self.access:
            self.access[a] = 0

    # ---- app
    def _build(self):
        app = self._tools().streamable_http_app(streamable_http_path="/v2/mcp")
        app.router.routes[:0] = [
            Route("/.well-known/oauth-protected-resource/v2/mcp", self.prm),
            Route("/.well-known/oauth-protected-resource", self.prm),
            Route("/.well-known/oauth-authorization-server", self.asm),
            Route("/register", self.register, methods=["POST"]),
            Route("/authorize", self.authorize),
            Route("/token", self.token, methods=["POST"])]
        outer = self

        async def guarded(scope, receive, send):
            if scope["type"] == "http" and scope["path"].startswith("/v2/mcp"):
                h = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
                tok = h.get("authorization", "")[7:] if h.get("authorization", "").startswith("Bearer ") else ""
                if outer.access.get(tok, 0) <= time.time():
                    outer.log.append(("mcp:401", ""))
                    body = b'{"error":"unauthorized"}'
                    await send({"type": "http.response.start", "status": 401, "headers": [
                        (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                        (b"www-authenticate", f'Bearer resource_metadata="{outer.base}/.well-known/'
                                              f'oauth-protected-resource/v2/mcp"'.encode())]})
                    await send({"type": "http.response.body", "body": body})
                    return
            await app(scope, receive, send)
        self.app = guarded

    def start(self):
        cfg = uvicorn.Config(self.app, host="127.0.0.1", port=self.port, log_level="critical", lifespan="on")
        self.server = uvicorn.Server(cfg)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        for _ in range(100):
            if self.server.started:
                return self
            time.sleep(0.05)
        raise RuntimeError("fake Atlassian did not start")

    def stop(self):
        self.server.should_exit = True
        self.thread.join(5)
