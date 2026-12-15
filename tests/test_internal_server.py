"""The example internal MCP server accepts Descope tokens only."""

import importlib.util
from pathlib import Path

from starlette.testclient import TestClient

from test_gateway import API, PID, FakeJWKS, make_token

spec = importlib.util.spec_from_file_location(
    "internal_server", Path(__file__).parents[1] / "examples/internal-mcp-server/server.py")
internal_server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(internal_server)

URL = "https://wiki-mcp.example.com"
HDRS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def _client(audience=None):
    server = internal_server.build(PID, URL, audience=audience, jwks_client=FakeJWKS())
    return TestClient(server.streamable_http_app(host="wiki-mcp.example.com"), base_url=URL)


def _call(c, token, method, params=None):
    h = HDRS | {"Authorization": f"Bearer {token}"}
    init = c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}})
    if init.status_code != 200:
        return init
    sid = init.headers.get("mcp-session-id")
    h |= {"mcp-session-id": sid} if sid else {}
    c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    return c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 2, "method": method, "params": params or {}})


def test_requires_token_and_points_to_descope():
    with _client() as c:
        r = c.post("/mcp", json={})
        assert r.status_code == 401
        meta = c.get("/.well-known/oauth-protected-resource/mcp").json()
        assert meta["resource"].rstrip("/") == f"{URL}/mcp"
        assert meta["authorization_servers"][0].rstrip("/") == f"{API}/v1/apps/{PID}"


def test_tools_know_the_calling_user():
    with _client() as c:
        r = _call(c, make_token(sub="U42", dct="T7"), "tools/call", {"name": "whoami", "arguments": {}})
        assert r.status_code == 200, r.text
        assert "U42" in r.text and "T7" in r.text
        r = _call(c, make_token(), "tools/call", {"name": "search_pages", "arguments": {"query": "expenses"}})
        assert "expenses" in r.text


def test_rejects_wrong_issuer_and_wrong_audience():
    with _client() as c:
        assert _call(c, make_token(iss="https://evil.example.com"), "tools/list").status_code == 401
    with _client(audience=f"{URL}/mcp") as c:
        assert _call(c, make_token(aud="https://other.example.com/mcp"), "tools/list").status_code == 401
        assert _call(c, make_token(aud=f"{URL}/mcp"), "tools/list").status_code == 200
