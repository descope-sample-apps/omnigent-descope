"""An internal MCP server protected by Descope.

It accepts only Descope access tokens (checked against your project's signing
keys), publishes protected-resource metadata so MCP clients know to sign in with
Descope, and knows which user is calling from the token.

Each tool checks a scope: handbook:read to read, handbook:write to edit. Descope's
access rules decide which of those a user's agent gets, based on the user's roles,
so an agent can never do more than the person it acts for.

Run:
    DESCOPE_PROJECT_ID=P... python examples/internal-mcp-server/server.py

Then register it under `resources:` in connections.yaml and run
`omnigent-descope provision --apply` (see the README).
"""

from __future__ import annotations

import os
from urllib.parse import urlsplit

import uvicorn
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from omnigent_descope.auth import DescopeTokenVerifier, tenant_of
from omnigent_descope.config import Settings

PAGES = {
    "onboarding": "Welcome! Your first week: laptop setup, SSO, and meeting your buddy.",
    "expenses": "Submit expenses within 30 days. Travel over $500 needs manager approval.",
    "on-call": "On-call rotates weekly. Page the secondary if you don't ack in 10 minutes.",
}


def build(project_id: str, public_url: str, audience: str | None = None, jwks_client=None) -> MCPServer:
    # The server only needs to check tokens, so no management key or connections.
    settings = Settings(
        project_id=project_id,
        management_key="",
        public_url=public_url.rstrip("/"),
        connections={},
        token_audience=audience,
    )
    mcp = MCPServer(
        "internal-handbook",
        token_verifier=DescopeTokenVerifier(settings, jwks_client),
        auth=AuthSettings(issuer_url=settings.issuer, resource_server_url=settings.mcp_url),
    )

    def user(scope: str | None = None) -> dict:
        tok = get_access_token()
        if tok is None or not tok.subject:
            raise ToolError("unauthenticated")
        if scope and scope not in tok.scopes:
            raise ToolError(f"missing scope {scope}: your Descope roles don't allow this agent to do that")
        return {"user_id": tok.subject, "tenant": tenant_of(tok.claims or {}),
                "email": (tok.claims or {}).get("email"), "scopes": sorted(tok.scopes)}

    @mcp.tool()
    def whoami() -> dict:
        """The Descope user this call is made for, and the scopes this agent was granted."""
        return user()

    @mcp.tool()
    def search_pages(query: str) -> list[str]:
        """Search the handbook. Returns matching page names."""
        user("handbook:read")
        q = query.lower()
        return [name for name, text in PAGES.items() if q in name or q in text.lower()]

    @mcp.tool()
    def get_page(name: str) -> str:
        """Read a handbook page by name."""
        user("handbook:read")
        if name not in PAGES:
            raise ToolError(f"no page named {name!r}")
        return PAGES[name]

    @mcp.tool()
    def edit_page(name: str, text: str) -> str:
        """Create or replace a handbook page. Needs handbook:write."""
        caller = user("handbook:write")
        PAGES[name] = text
        return f"saved {name!r} for {caller['email'] or caller['user_id']}"

    return mcp


def main() -> None:
    public_url = os.environ.get("SERVER_PUBLIC_URL", "http://localhost:8788")
    server = build(
        project_id=os.environ["DESCOPE_PROJECT_ID"],
        public_url=public_url,
        audience=os.environ.get("DESCOPE_TOKEN_AUDIENCE") or None,
    )
    port = urlsplit(public_url).port or 8788
    uvicorn.run(server.streamable_http_app(host=urlsplit(public_url).hostname), host="0.0.0.0", port=port)


if __name__ == "__main__":
    main()
