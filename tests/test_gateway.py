import json
import time

import httpx
import jwt
import pytest
import respx
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from starlette.testclient import TestClient

from omnigent_descope.auth import DescopeTokenVerifier, tenant_of
from omnigent_descope.config import ConfigError, Connection, Settings
from omnigent_descope.descope_api import DescopeClient
from mcp.shared.exceptions import UrlElicitationRequiredError
from mcp_types import ClientCapabilities, ElicitationCapability

from omnigent_descope.gateway import Gateway, ToolError, resolve_url

PID = "P2test"
API = "https://api.descope.com"

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class FakeJWKS:
    def get_signing_key_from_jwt(self, token):
        return type("K", (), {"key": KEY.public_key()})()


def make_token(**over):
    claims = {"sub": "U1", "iss": f"{API}/v1/apps/{PID}", "exp": int(time.time()) + 300, "scope": "openid tools"}
    claims.update(over)
    return jwt.encode(claims, KEY, algorithm="RS256", headers={"kid": "k1"})


GITHUB = Connection.from_dict("github", {"app_id": "gh", "base_url": "https://api.github.com", "scopes": ["repo"]})
JIRA = Connection.from_dict("jira", {"app_id": "jira", "base_url": "https://api.atlassian.com", "level": "tenant"})


@pytest.fixture
def settings():
    return Settings(project_id=PID, management_key="K1", public_url="https://gw.example.com",
                    connections={"github": GITHUB, "jira": JIRA})


@pytest.fixture
def gw(settings):
    return Gateway(settings, verifier=DescopeTokenVerifier(settings, FakeJWKS()))


@pytest.fixture
def login(settings):
    verifier = DescopeTokenVerifier(settings, FakeJWKS())

    async def _login(**claims):
        at = await verifier.verify_token(make_token(**claims))
        assert at is not None
        auth_context_var.set(AuthenticatedUser(at))
        return at

    return _login


# ------------------------------------------------------------------ config
def test_connection_requires_https():
    with pytest.raises(ConfigError):
        Connection.from_dict("x", {"app_id": "a", "base_url": "http://insecure"})


# -------------------------------------------------------------------- auth
async def test_verifier_accepts_descope_token(settings):
    v = DescopeTokenVerifier(settings, FakeJWKS())
    at = await v.verify_token(make_token(dct="T1"))
    assert at.subject == "U1" and at.scopes == ["openid", "tools"]
    assert tenant_of(at.claims) == "T1"


async def test_verifier_rejects_foreign_issuer_and_expired(settings):
    v = DescopeTokenVerifier(settings, FakeJWKS())
    assert await v.verify_token(make_token(iss="https://evil.example.com")) is None
    assert await v.verify_token(make_token(exp=int(time.time()) - 600)) is None


async def test_verifier_enforces_audience_when_configured(settings):
    s = Settings(**{**settings.__dict__, "token_audience": "omnigent-gw"})
    v = DescopeTokenVerifier(s, FakeJWKS())
    assert await v.verify_token(make_token()) is None
    assert await v.verify_token(make_token(aud="omnigent-gw")) is not None


# --------------------------------------------------------------- url guard
@pytest.mark.parametrize("bad", ["https://evil.com/x", "//evil.com/x", "", "\\\\evil.com"])
def test_resolve_url_blocks_escapes(bad):
    with pytest.raises(ToolError):
        resolve_url(GITHUB, bad)


def test_resolve_url_respects_base_path():
    cal = Connection.from_dict("c", {"app_id": "c", "base_url": "https://www.googleapis.com/calendar/v3"})
    assert resolve_url(cal, "/users/me/calendarList") == "https://www.googleapis.com/calendar/v3/users/me/calendarList"
    with pytest.raises(ToolError):
        resolve_url(cal, "../../drive/v3/files")


# ------------------------------------------------------------------- tools
@respx.mock
async def test_call_api_injects_descope_token(gw, login):
    await login()
    fetch = respx.post(f"{API}/v1/mgmt/outbound/app/user/token").mock(
        return_value=httpx.Response(200, json={"token": {"accessToken": "gho_secret", "scopes": ["repo"]}}))
    upstream = respx.get("https://api.github.com/user").mock(
        return_value=httpx.Response(200, json={"login": "octo"}))

    out = await gw.call_api("github", "/user", headers={"Authorization": "Bearer agent-supplied"})

    assert out["status"] == 200 and out["body"] == {"login": "octo"}
    sent = fetch.calls.last.request
    assert sent.headers["authorization"] == f"Bearer {PID}:K1"
    assert b'"userId":"U1"' in sent.content and b'"scopes":["repo"]' in sent.content
    assert upstream.calls.last.request.headers["authorization"] == "Bearer gho_secret"
    assert "gho_secret" not in str(out)


class FakeSession:
    def __init__(self):
        self.completed = []

    async def send_elicit_complete(self, eid, related_request_id=None):
        self.completed.append(eid)


class FakeCtx:
    def __init__(self, url_elicitation: bool):
        self.session = FakeSession()
        self.client_capabilities = ClientCapabilities(
            elicitation=ElicitationCapability(url={}) if url_elicitation else None)


def mock_not_connected():
    respx.post(f"{API}/v1/mgmt/outbound/app/user/token").mock(
        return_value=httpx.Response(404, json={"errorCode": "E0", "errorDescription": "token not found"}))
    return respx.post(f"{API}/v1/mgmt/outbound/app/connect").mock(
        return_value=httpx.Response(200, json={"url": f"{API}/connect-link?appId=gh&x=1"}))


@respx.mock
async def test_not_connected_raises_url_elicitation(gw, login):
    at = await login(dct="T1")
    connect = mock_not_connected()
    ctx = FakeCtx(url_elicitation=True)

    with pytest.raises(UrlElicitationRequiredError) as ei:
        await gw.call_api("github", "/user", ctx=ctx)

    el = ei.value.elicitations[0]
    assert el.url.startswith(f"{API}/connect-link")
    req = connect.calls.last.request
    # minted with the user's own token, not the management key
    assert req.headers["authorization"] == f"Bearer {PID}:{at.token}"
    body = json.loads(req.content)
    assert body["appId"] == "gh" and body["tenantId"] == "T1" and body["options"]["scopes"] == ["repo"]
    assert body["options"]["redirectUrl"] == f"https://gw.example.com/connect/done?eid={el.elicitation_id}&connection=github"
    assert ei.value.error.code == -32042


@respx.mock
async def test_not_connected_falls_back_to_link_without_url_elicitation(gw, login):
    await login()
    mock_not_connected()
    out = await gw.call_api("github", "/user", ctx=FakeCtx(url_elicitation=False))
    assert out["error"] == "connection_required" and out["requiresConnection"] is True
    assert out["connectionUrl"].startswith(f"{API}/connect-link")


@respx.mock
async def test_connect_done_notifies_client(gw, login):
    await login()
    mock_not_connected()
    ctx = FakeCtx(url_elicitation=True)
    with pytest.raises(UrlElicitationRequiredError) as ei:
        await gw.call_api("github", "/user", ctx=ctx)
    eid = ei.value.elicitations[0].elicitation_id
    with TestClient(gw.app(), base_url="https://gw.example.com") as c:
        r = c.get(f"/connect/done?eid={eid}&connection=github")
        assert r.status_code == 200 and "github connected" in r.text
    assert ctx.session.completed == [eid]


@respx.mock
async def test_upstream_401_asks_to_reconnect(gw, login):
    await login()
    respx.post(f"{API}/v1/mgmt/outbound/app/user/token").mock(
        return_value=httpx.Response(200, json={"token": {"accessToken": "revoked"}}))
    respx.get("https://api.github.com/user").mock(return_value=httpx.Response(401))
    respx.post(f"{API}/v1/mgmt/outbound/app/connect").mock(
        return_value=httpx.Response(200, json={"url": "https://api.descope.com/connect-link?appId=gh"}))
    assert (await gw.call_api("github", "/user"))["error"] == "connection_required"


@respx.mock
async def test_tenant_connection_uses_token_tenant(gw, login):
    await login(dct="T9")
    route = respx.post(f"{API}/v1/mgmt/outbound/app/tenant/token/latest").mock(
        return_value=httpx.Response(200, json={"token": {"accessToken": "jira_tok"}}))
    respx.get("https://api.atlassian.com/me").mock(return_value=httpx.Response(200, json={}))
    await gw.call_api("jira", "/me")
    assert b'"tenantId":"T9"' in route.calls.last.request.content


async def test_tenant_connection_without_tenant_fails(gw, login):
    await login()
    with pytest.raises(ToolError):
        await gw.call_api("jira", "/me")


@respx.mock
async def test_management_key_error_is_not_masked(gw, login):
    await login()
    respx.post(f"{API}/v1/mgmt/outbound/app/user/token").mock(return_value=httpx.Response(401, json={}))
    with pytest.raises(Exception, match="401"):
        await gw.call_api("github", "/user")


@respx.mock
async def test_list_connections_marks_connected(gw, login):
    await login()
    respx.get(f"{API}/v1/mgmt/outbound/apps-with-user-token").mock(
        return_value=httpx.Response(200, json={"appIds": ["gh"]}))
    out = await gw.list_connections()
    by = {c["name"]: c for c in out["connections"]}
    assert by["github"]["connected"] is True and by["jira"]["connected"] is None


# ------------------------------------------------------------------- HTTP
def test_mcp_endpoint_requires_bearer_and_serves_metadata(gw):
    with TestClient(gw.app(), base_url="https://gw.example.com") as c:
        r = c.post("/mcp", json={})
        assert r.status_code == 401
        assert "resource_metadata" in r.headers.get("www-authenticate", "")
        meta = c.get("/.well-known/oauth-protected-resource/mcp").json()
        assert meta["authorization_servers"][0].rstrip("/") == f"{API}/v1/apps/{PID}"


def test_mcp_tools_list_with_valid_token(gw):
    tok = make_token()
    hdrs = {"Authorization": f"Bearer {tok}", "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json"}
    with TestClient(gw.app(), base_url="https://gw.example.com") as c:
        init = c.post("/mcp", headers=hdrs, json={
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}})
        assert init.status_code == 200, init.text
        sid = init.headers.get("mcp-session-id")
        h2 = hdrs | ({"mcp-session-id": sid} if sid else {})
        c.post("/mcp", headers=h2, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        r = c.post("/mcp", headers=h2, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert r.status_code == 200, r.text
        for name in ("list_connections", "call_api", "connect", "disconnect"):
            assert name in r.text


def test_url_elicitation_over_http(gw):
    """End to end over streamable HTTP: an unconnected user gets JSON-RPC -32042."""
    hdrs = {"Authorization": f"Bearer {make_token()}", "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json"}
    with respx.mock(assert_all_called=False) as rx, TestClient(gw.app(), base_url="https://gw.example.com") as c:
        rx.post(f"{API}/v1/mgmt/outbound/app/user/token").mock(return_value=httpx.Response(404, json={}))
        rx.post(f"{API}/v1/mgmt/outbound/app/connect").mock(
            return_value=httpx.Response(200, json={"url": f"{API}/connect-link?appId=gh"}))
        init = c.post("/mcp", headers=hdrs, json={
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-11-25", "capabilities": {"elicitation": {"url": {}}},
                       "clientInfo": {"name": "t", "version": "1"}}})
        sid = init.headers.get("mcp-session-id")
        h2 = hdrs | ({"mcp-session-id": sid} if sid else {})
        c.post("/mcp", headers=h2, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        r = c.post("/mcp", headers=h2, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                              "params": {"name": "call_api", "arguments": {"connection": "github", "path": "/user"}}})
        assert '"code":-32042' in r.text.replace(" ", ""), r.text
        assert "/connect-link?appId=gh" in r.text


def test_old_connect_page_is_gone(gw):
    with TestClient(gw.app(), base_url="https://gw.example.com") as c:
        assert c.get("/connect/github").status_code == 404


@respx.mock
async def test_enforced_connection_scope(settings, login):
    s = Settings(**{**settings.__dict__, "enforce_connection_scopes": True})
    g = Gateway(s, verifier=DescopeTokenVerifier(s, FakeJWKS()))
    await login(scope="openid")
    with pytest.raises(ToolError, match="connections:github"):
        await g.call_api("github", "/user")
    await login(scope="openid connections:github")
    respx.post(f"{API}/v1/mgmt/outbound/app/user/token").mock(
        return_value=httpx.Response(200, json={"token": {"accessToken": "t"}}))
    respx.get("https://api.github.com/user").mock(return_value=httpx.Response(200, json={}))
    assert (await g.call_api("github", "/user"))["status"] == 200


async def test_gateway_accepts_and_advertises_resource_issuer(settings):
    iss = f"{API}/v1/apps/agentic/{PID}/RS1"
    s = Settings(**{**settings.__dict__, "auth_issuer": iss})
    v = DescopeTokenVerifier(s, FakeJWKS())
    assert await v.verify_token(make_token(iss=iss)) is not None
    g = Gateway(s, verifier=v)
    with TestClient(g.app(), base_url="https://gw.example.com") as c:
        meta = c.get("/.well-known/oauth-protected-resource/mcp").json()
    assert meta["authorization_servers"][0].rstrip("/") == iss


def test_jwks_client_sends_its_own_user_agent(settings):
    # Descope's edge returns 403 to Python's default urllib User-Agent.
    from omnigent_descope.auth import DescopeTokenVerifier
    v = DescopeTokenVerifier(settings)
    assert v._jwks.headers.get("User-Agent") == "omnigent-descope"
