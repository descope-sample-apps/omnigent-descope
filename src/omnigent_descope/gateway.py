"""Descope Connections gateway: an MCP server for Omnigent agents.

* Agents authenticate with a Descope-issued JWT (agentic client access token or
  session token). The `sub` claim is the Descope user the agent acts for.
* Third-party OAuth tokens live in Descope Outbound Apps ("Connections").
  The gateway fetches them server-side per call and injects them into the
  upstream request, so agents (and Omnigent) never see raw credentials.
* When a user has not connected an app yet, the gateway asks Descope for a
  consent URL (authorized by the user's own access token, so the connection
  is bound to them) and hands it to the client as an MCP URL elicitation
  (-32042). Clients without URL elicitation get the link in the tool result.
"""

from __future__ import annotations

import json
import secrets
import time
from html import escape
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import Context, MCPServer
from mcp.shared.exceptions import UrlElicitationRequiredError
from mcp_types import ElicitRequestURLParams
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response

from .auth import DescopeTokenVerifier, tenant_of
from .config import Connection, Settings
from .descope_api import DescopeClient, DescopeError, TokenUnavailable

ALLOWED_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}
BLOCKED_HEADERS = {"authorization", "cookie", "host", "proxy-authorization", "x-api-key"}


PENDING_TTL = 900  # seconds an outstanding connect elicitation is remembered


class ToolError(Exception):
    pass


def supports_url_elicitation(ctx: Context | None) -> bool:
    caps = ctx.client_capabilities if ctx is not None else None
    return bool(caps and caps.elicitation and caps.elicitation.url is not None)


def resolve_url(conn: Connection, path: str) -> str:
    """Join `path` onto the connection's base URL without allowing a host change."""
    if not path or "://" in path or path.startswith("//") or "\\" in path:
        raise ToolError("path must be a relative API path such as /user/repos")
    base = conn.base_url + "/"
    url = urljoin(base, path.lstrip("/"))
    b, u = urlsplit(base), urlsplit(url)
    if (u.scheme, u.netloc) != (b.scheme, b.netloc) or not u.path.startswith(b.path):
        raise ToolError("path escapes the connection's base URL")
    return url


def _principal() -> tuple[str, str | None]:
    tok = get_access_token()
    if tok is None or not tok.subject:
        raise ToolError("unauthenticated")
    return tok.subject, tenant_of(tok.claims or {})


def _bearer() -> str:
    tok = get_access_token()
    if tok is None:
        raise ToolError("unauthenticated")
    return tok.token


class Gateway:
    def __init__(
        self,
        settings: Settings,
        descope: DescopeClient | None = None,
        verifier: DescopeTokenVerifier | None = None,
        upstream: httpx.AsyncClient | None = None,
    ):
        self.s = settings
        self.descope = descope or DescopeClient(
            settings.project_id, settings.management_key, settings.descope_base_url
        )
        self.upstream = upstream or httpx.AsyncClient(timeout=30, follow_redirects=False)
        self.mcp = MCPServer(
            name="descope-connections",
            instructions=(
                "Call third-party APIs (GitHub, Google, Slack, ...) as the signed-in user. "
                "Credentials are held by Descope; never ask the user for tokens. "
                "If a tool returns status 'connection_required', show the user the connect_url "
                "and retry after they confirm."
            ),
            token_verifier=verifier or DescopeTokenVerifier(settings),
            auth=AuthSettings(
                issuer_url=settings.issuer,
                resource_server_url=settings.mcp_url,
                required_scopes=list(settings.required_scopes) or None,
            ),
        )
        # elicitation_id -> (session, created_at); lets /connect/done notify the client.
        self._pending: dict[str, tuple[Any, float]] = {}
        self._register_tools()
        self._register_routes()

    # ---------------------------------------------------------------- helpers
    def _conn(self, name: str) -> Connection:
        conn = self.s.connections.get(name)
        if conn is None:
            raise ToolError(f"unknown connection {name!r}; available: {', '.join(self.s.connections)}")
        if self.s.enforce_connection_scopes:
            needed = f"connections:{name}"
            tok = get_access_token()
            if tok is None or needed not in (tok.scopes or []):
                raise ToolError(
                    f"this agent's Descope token lacks scope {needed!r}; reconnect the service in "
                    "Omnigent and grant it"
                )
        return conn

    async def _token(self, conn: Connection, user_id: str, tenant_id: str | None) -> str:
        if conn.level == "tenant":
            if not tenant_id:
                raise ToolError(f"{conn.name} is a tenant connection but the token carries no tenant")
            tok = await self.descope.fetch_tenant_token(conn.app_id, tenant_id, conn.scopes)
        else:
            tok = await self.descope.fetch_user_token(conn.app_id, user_id, conn.scopes, tenant_id)
        return tok.access_token

    def _remember(self, eid: str, ctx: Context | None) -> None:
        now = time.time()
        for k, (_, ts) in list(self._pending.items()):
            if now - ts > PENDING_TTL:
                del self._pending[k]
        if ctx is not None:
            self._pending[eid] = (ctx.session, now)

    async def require_connection(self, conn: Connection, ctx: Context | None, why: str) -> dict:
        """Get the user through consent for `conn`.

        Raises UrlElicitationRequiredError when the client supports URL elicitation;
        otherwise returns Descope's Adaptive Connect shape for the agent to relay.
        """
        if conn.level == "tenant":
            return {
                "error": "connection_required",
                "requiresConnection": True,
                "appId": conn.app_id,
                "message": f"A tenant admin must connect {conn.name} in Descope first ({why}).",
            }
        _, tenant_id = _principal()
        eid = secrets.token_urlsafe(16)
        redirect = f"{self.s.public_url}/connect/done?eid={eid}&connection={conn.name}"
        url = await self.descope.connect_url(conn.app_id, _bearer(), redirect, conn.scopes, tenant_id)
        self._remember(eid, ctx)
        message = f"Authorize {conn.name} so your agent can act on your behalf."
        if supports_url_elicitation(ctx):
            raise UrlElicitationRequiredError(
                [ElicitRequestURLParams(message=message, url=url, elicitation_id=eid)],
                message=f"{conn.name} connection required",
            )
        return {
            "error": "connection_required",
            "requiresConnection": True,
            "appId": conn.app_id,
            "connectionUrl": url,
            "message": message + " Show the user connectionUrl, then retry after they confirm.",
        }

    # ------------------------------------------------------------------ tools
    async def list_connections(self) -> dict:
        user_id, tenant_id = _principal()
        try:
            connected = set(await self.descope.apps_with_user_token(user_id, tenant_id))
        except DescopeError:
            connected = set()
        return {
            "user": user_id,
            "tenant": tenant_id,
            "connections": [
                {
                    "name": c.name,
                    "description": c.description,
                    "base_url": c.base_url,
                    "level": c.level,
                    "connected": c.app_id in connected if c.level == "user" else None,
                }
                for c in self.s.connections.values()
            ],
        }

    async def call_api(
        self,
        connection: str,
        path: str,
        method: str = "GET",
        query: dict[str, Any] | None = None,
        body: Any = None,
        headers: dict[str, str] | None = None,
        ctx: Context | None = None,
    ) -> dict:
        user_id, tenant_id = _principal()
        conn = self._conn(connection)
        method = method.upper()
        if method not in ALLOWED_METHODS:
            raise ToolError(f"method must be one of {sorted(ALLOWED_METHODS)}")
        url = resolve_url(conn, path)

        try:
            token = await self._token(conn, user_id, tenant_id)
        except TokenUnavailable as exc:
            return await self.require_connection(conn, ctx, exc.message)

        req_headers = dict(conn.default_headers)
        for k, v in (headers or {}).items():
            if k.lower() not in BLOCKED_HEADERS:
                req_headers[k] = str(v)
        req_headers["Authorization"] = f"{conn.auth_scheme} {token}"

        kwargs: dict[str, Any] = {"params": query or None, "headers": req_headers}
        if body is not None:
            if isinstance(body, (dict, list)):
                kwargs["json"] = body
            else:
                kwargs["content"] = str(body)
        resp = await self.upstream.request(method, url, **kwargs)

        if resp.status_code == 401:
            # Token revoked upstream: Descope can't refresh it, the user must reconnect.
            return await self.require_connection(conn, ctx, "upstream rejected the stored token")

        raw = resp.content[: self.s.max_response_bytes]
        text = raw.decode(resp.encoding or "utf-8", errors="replace")
        payload: Any = text
        if "json" in resp.headers.get("content-type", "") and len(resp.content) <= self.s.max_response_bytes:
            try:
                payload = json.loads(text)
            except ValueError:
                pass
        return {
            "status": resp.status_code,
            "url": url,
            "truncated": len(resp.content) > self.s.max_response_bytes,
            "body": payload,
        }

    async def disconnect(self, connection: str) -> dict:
        user_id, _ = _principal()
        conn = self._conn(connection)
        if conn.level != "user":
            raise ToolError("tenant connections are managed by tenant admins in Descope")
        await self.descope.delete_user_tokens(conn.app_id, user_id)
        return {"status": "disconnected", "connection": conn.name}

    def _register_tools(self) -> None:
        names = ", ".join(self.s.connections)

        @self.mcp.tool(description="List the third-party connections available to this user and whether each is connected.")
        async def list_connections() -> dict:
            return await self.list_connections()

        @self.mcp.tool(
            description=(
                f"Call a connected third-party API as the user. connection: one of [{names}]. "
                "path is relative to the connection's base URL (e.g. /user/repos). "
                "Credentials are injected by the gateway; do not pass Authorization headers."
            )
        )
        async def call_api(
            connection: str,
            path: str,
            method: str = "GET",
            query: dict[str, Any] | None = None,
            body: Any = None,
            headers: dict[str, str] | None = None,
            ctx: Context | None = None,
        ) -> dict:
            return await self.call_api(connection, path, method, query, body, headers, ctx)

        @self.mcp.tool(description="Ask the user to connect (authorize) a third-party app via a Descope consent link.")
        async def connect(connection: str, ctx: Context | None = None) -> dict:
            _principal()
            return await self.require_connection(self._conn(connection), ctx, "requested")

        @self.mcp.tool(description="Revoke the user's stored credentials for a connection.")
        async def disconnect(connection: str) -> dict:
            return await self.disconnect(connection)

    # ----------------------------------------------------------------- routes
    def _register_routes(self) -> None:
        @self.mcp.custom_route("/connect/done", methods=["GET"])
        async def connect_done(request: Request) -> Response:
            """Where Descope sends the user after provider consent."""
            name = escape(request.query_params.get("connection", "the app"))
            err = request.query_params.get("err") or request.query_params.get("error")
            pending = self._pending.pop(request.query_params.get("eid", ""), None)
            if err:
                return HTMLResponse(f"<h1>Could not connect {name}</h1><p>{escape(err)}</p>", status_code=400)
            if pending is not None:
                session, _ = pending
                try:  # tell the MCP client the URL elicitation finished so it can retry
                    await session.send_elicit_complete(request.query_params["eid"])
                except Exception:  # noqa: BLE001 - best effort; the session may be gone
                    pass
            return HTMLResponse(
                f"<h1>{name} connected</h1><p>You can close this tab and return to Omnigent.</p>",
                headers={"Cache-Control": "no-store"},
            )

        @self.mcp.custom_route("/healthz", methods=["GET"])
        async def healthz(_: Request) -> Response:
            return JSONResponse({"ok": True, "connections": list(self.s.connections)})

    def app(self):
        return self.mcp.streamable_http_app(host=urlsplit(self.s.public_url).hostname or "127.0.0.1")


def create_app(settings: Settings | None = None):
    return Gateway(settings or Settings.from_env()).app()


__all__ = ["Gateway", "ToolError", "create_app", "resolve_url"]
