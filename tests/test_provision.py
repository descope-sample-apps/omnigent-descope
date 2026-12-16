import json
import textwrap

import httpx
import pytest
import respx
import yaml

from omnigent_descope.config import ConfigError
from omnigent_descope.descope_api import DescopeClient
from omnigent_descope.provision import load_plan, provision, registry_service, render_registry, resource_body

API = "https://api.descope.com"
CFG = textwrap.dedent("""
    connections:
      github: {app_id: gh, base_url: https://api.github.com, scopes: [repo, read:user]}
      keyed:  {app_id: k1, base_url: https://api.example.com}
    omnigent:
      public_url: https://agents.example.com
      client_id: CLIENT1
      client_secret_env: OMNI_SECRET
    resources:
      descope-connections:
        title: Descope Connections
        url: https://gw.example.com/mcp
        connections: [github, keyed]
      crm:
        url: https://crm.example.com/mcp
        tools: [search]
        scopes: [crm:read]
""")


@pytest.fixture
def plan(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text(CFG)
    return load_plan(p)


def test_unknown_connection_rejected(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text(CFG.replace("[github, keyed]", "[nope]"))
    with pytest.raises(ConfigError):
        load_plan(p)


@respx.mock
async def test_dry_run_changes_nothing(plan):
    respx.get(f"{API}/v1/mgmt/resources/load").mock(return_value=httpx.Response(200, json={"resources": []}))
    create = respx.post(f"{API}/v1/mgmt/resource/create")
    out = await provision(plan, DescopeClient("P1", "K"), apply=False)
    assert not create.called and len(out) == 2
    scopes = out[0]["scopes"]["connectionsScopes"]
    assert scopes[0] == {"name": "connections:github", "description": "Use the github connection",
                         "optional": True, "values": ["gh:repo", "gh:read:user"]}
    assert scopes[1]["values"] == ["k1:*"]
    assert out[0]["type"] == "mcp" and out[0]["uris"] == ["https://gw.example.com/mcp"]


@respx.mock
async def test_apply_creates_and_updates_by_uri(plan):
    existing = {"id": "R1", "version": 7, "type": "mcp", "name": "old", "uris": ["https://crm.example.com/mcp"],
                "userAccess": "allow", "createdTime": 1, "scopes": {"permissionsScopes": [{"name": "crm:read"}]}}
    respx.get(f"{API}/v1/mgmt/resources/load").mock(return_value=httpx.Response(200, json={"resources": [existing]}))
    create = respx.post(f"{API}/v1/mgmt/resource/create").mock(return_value=httpx.Response(200, json={"resource": {"id": "R2"}}))
    update = respx.post(f"{API}/v1/mgmt/resource/update").mock(return_value=httpx.Response(200, json={"resource": {"id": "R1"}}))

    await provision(plan, DescopeClient("P1", "K"), apply=True)

    assert json.loads(create.calls.last.request.content)["name"] == "Descope Connections"
    upd = json.loads(update.calls.last.request.content)["resource"]
    # update keeps id/version and unrelated settings, replaces what we own
    assert upd["id"] == "R1" and upd["version"] == 7 and upd["userAccess"] == "allow"
    assert upd["name"] == "crm" and "createdTime" not in upd
    assert upd["scopes"]["permissionsScopes"] == [{"name": "crm:read"}]
    assert create.calls.last.request.headers["authorization"] == "Bearer P1:K"


@respx.mock
async def test_refuses_to_take_over_api_resource(plan):
    respx.get(f"{API}/v1/mgmt/resources/load").mock(return_value=httpx.Response(200, json={"resources": [
        {"id": "X", "type": "api", "uris": ["https://gw.example.com/mcp"]}]}))
    with pytest.raises(ConfigError):
        await provision(plan, DescopeClient("P1", "K"), apply=True)


def test_registry_maps_to_descope_oauth(plan):
    text = render_registry(plan, API)
    assert "https://agents.example.com/v1/connections/mcp-descope-connections/callback" in text
    doc = yaml.safe_load(text)
    assert doc["public_url"] == "https://agents.example.com"
    svc = {s["id"]: s for s in doc["services"]}
    gw = svc["descope-connections"]
    assert gw["auth"] == "oauth" and gw["url"] == "https://gw.example.com/mcp"
    assert gw["tools"] == ["list_connections", "call_api", "connect", "disconnect"]
    assert gw["oauth"] == {
        "authorize_url": f"{API}/oauth2/v1/apps/authorize",
        "token_url": f"{API}/oauth2/v1/apps/token",
        "client_id": "CLIENT1",
        "scopes": ["openid", "offline_access", "connections:github", "connections:keyed"],
        "resource": "https://gw.example.com/mcp",
        "client_secret_env": "OMNI_SECRET",
    }
    assert svc["crm"]["oauth"]["scopes"] == ["openid", "offline_access", "crm:read"]
    assert svc["crm"]["tools"] == ["search"]


@respx.mock
async def test_creates_agentic_client_and_stores_secret(tmp_path, monkeypatch):
    p = tmp_path / "c.yaml"
    p.write_text(CFG.replace("  client_id: CLIENT1\n", f"  secret_file: {tmp_path}/sec\n"))
    plan = load_plan(p)
    respx.get(f"{API}/v1/mgmt/thirdparty/apps/load").mock(return_value=httpx.Response(200, json={"apps": [{"name": "Cursor"}]}))
    create = respx.post(f"{API}/v1/mgmt/thirdparty/app/create").mock(
        return_value=httpx.Response(200, json={"id": "TPA1", "cleartext": "s3cret"}))
    respx.get(f"{API}/v1/mgmt/thirdparty/app/load").mock(return_value=httpx.Response(200, json={"id": "TPA1", "clientId": "CID9"}))

    from omnigent_descope.provision import ensure_agentic_client
    await ensure_agentic_client(plan, DescopeClient("P1", "K"), "P1", API, apply=True)

    body = json.loads(create.calls.last.request.content)
    assert body["name"] == "Omnigent"
    assert body["loginPageUrl"] == f"{API}/login/P1?flow=inbound-apps-user-consent"
    assert body["approvedCallbackUrls"] == [
        "https://agents.example.com/v1/connections/mcp-descope-connections/callback",
        "https://agents.example.com/v1/connections/mcp-crm/callback",
    ]
    assert plan.omnigent.client_id == "CID9"
    sec = tmp_path / "sec"
    assert sec.read_text().strip() == "s3cret" and oct(sec.stat().st_mode & 0o777) == "0o600"
    assert "s3cret" not in " ".join(plan.actions)
    assert "client_id: CID9" in render_registry(plan, API)


@respx.mock
async def test_reuses_existing_agentic_client_and_reports_missing_callbacks(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text(CFG.replace("  client_id: CLIENT1\n", ""))
    plan = load_plan(p)
    respx.get(f"{API}/v1/mgmt/thirdparty/apps/load").mock(return_value=httpx.Response(200, json={"apps": [
        {"id": "TPA2", "name": "Omnigent", "clientId": "CID2", "approvedCallbackUrls": ["https://agents.example.com/auth/callback"]}]}))
    create = respx.post(f"{API}/v1/mgmt/thirdparty/app/create")
    from omnigent_descope.provision import ensure_agentic_client
    await ensure_agentic_client(plan, DescopeClient("P1", "K"), "P1", API, apply=True)
    assert not create.called and plan.omnigent.client_id == "CID2"
    assert "mcp-crm/callback" in plan.actions[-1]


@respx.mock
async def test_registry_uses_resource_own_issuer(plan):
    from dataclasses import replace
    plan.omnigent = replace(plan.omnigent, issuer="resource")
    disc_url = f"{API}/v1/apps/agentic/P1/RS1/.well-known/openid-configuration"
    respx.get(f"{API}/v1/mgmt/resources/load").mock(return_value=httpx.Response(200, json={
        "resources": [{"id": "RS1", "type": "mcp", "uris": ["https://gw.example.com/mcp"]}],
        "discovery": {"RS1": {"issuer": f"{API}/v1/apps/agentic/P1/RS1", "discoveryUrl": disc_url}}}))
    respx.get(disc_url).mock(return_value=httpx.Response(200, json={
        "issuer": f"{API}/v1/apps/agentic/P1/RS1",
        "authorization_endpoint": f"{API}/oauth2/v1/apps/agentic/P1/RS1/authorize",
        "token_endpoint": f"{API}/oauth2/v1/apps/agentic/P1/RS1/token",
        "scopes_supported": ["connections:github", "connections:keyed", "offline_access"]}))
    from omnigent_descope.provision import resolve_auth_servers
    await resolve_auth_servers(plan, DescopeClient("P1", "K"))
    text = render_registry(plan, API)
    svc = {s["id"]: s for s in yaml.safe_load(text)["services"]}
    gw = svc["descope-connections"]["oauth"]
    assert gw["authorize_url"].endswith("/agentic/P1/RS1/authorize")
    assert gw["token_url"].endswith("/agentic/P1/RS1/token")
    assert gw["scopes"] == ["offline_access", "connections:github", "connections:keyed"]  # openid dropped
    assert svc["crm"]["oauth"]["authorize_url"] == f"{API}/oauth2/v1/apps/authorize"  # no resource yet
    assert f"DESCOPE_AUTH_ISSUER={API}/v1/apps/agentic/P1/RS1" in text


@respx.mock
async def test_mcp_server_issuer_without_discovery_map(plan):
    from dataclasses import replace
    plan.omnigent = replace(plan.omnigent, issuer="resource")
    respx.get(f"{API}/v1/mgmt/resources/load").mock(return_value=httpx.Response(200, json={"resources": [
        {"id": "RS9", "type": "mcp", "uris": ["https://gw.example.com/mcp"],
         "dynamicRegistrationSettings": {"issuerType": "mcpServer"}}]}))
    respx.get(f"{API}/v1/apps/agentic/P1/RS9/.well-known/openid-configuration").mock(return_value=httpx.Response(200, json={
        "issuer": "I", "authorization_endpoint": "A", "token_endpoint": "T", "scopes_supported": ["offline_access"]}))
    from omnigent_descope.provision import resolve_auth_servers
    await resolve_auth_servers(plan, DescopeClient("P1", "K"))
    assert plan.auth_servers["descope-connections"].authorize_url == "A"


def test_connection_scopes_can_be_left_out(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text(CFG.replace("connections: [github, keyed]", "connections: [github, keyed]\n    request_connection_scopes: false"))
    svc = yaml.safe_load(render_registry(load_plan(p), API))["services"][0]
    assert svc["oauth"]["scopes"] == ["openid", "offline_access"]


@respx.mock
async def test_project_issuer_is_default_and_skips_lookup(plan):
    load = respx.get(f"{API}/v1/mgmt/resources/load")
    from omnigent_descope.provision import resolve_auth_servers
    await resolve_auth_servers(plan, DescopeClient("P1", "K"))
    assert not load.called and plan.omnigent.issuer == "project"
    text = render_registry(plan, API)
    gw = yaml.safe_load(text)["services"][0]["oauth"]
    assert gw["authorize_url"] == f"{API}/oauth2/v1/apps/authorize" and gw["token_url"] == f"{API}/oauth2/v1/apps/token"
    assert "DESCOPE_AUTH_ISSUER" not in text and "DESCOPE_TOKEN_AUDIENCE=https://gw.example.com/mcp" in text


def test_own_mcp_server_resource_without_connections(tmp_path):
    cfg = tmp_path / "c.yaml"
    cfg.write_text(
        "connections:\n"
        "  slack: {app_id: slack, base_url: 'https://slack.com/api'}\n"
        "omnigent: {public_url: 'https://agents.example.com', client_id: abc}\n"
        "resources:\n"
        "  internal-wiki:\n"
        "    title: Internal Wiki\n"
        "    url: https://wiki-mcp.example.com/mcp\n"
        "    tools: [search_pages, get_page]\n"
    )
    plan = load_plan(cfg)
    (spec,) = plan.resources
    body = resource_body(spec, plan.connections)
    assert body["type"] == "mcp" and body["uris"] == ["https://wiki-mcp.example.com/mcp"]
    assert not body.get("scopes", {}).get("connectionsScopes")
    svc = registry_service(spec, plan.omnigent, "https://api.descope.com")
    assert svc["tools"] == ["search_pages", "get_page"]
    assert svc["auth"] == "oauth" and svc["oauth"]["resource"] == "https://wiki-mcp.example.com/mcp"


@respx.mock
async def test_creates_federated_sign_in_app_and_stores_secret(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text(CFG.replace("  client_id: CLIENT1\n", f"  client_id: CLIENT1\n  sign_in_secret_file: {tmp_path}/signin\n"))
    plan = load_plan(p)
    respx.get(f"{API}/v1/mgmt/sso/idp/apps/load").mock(return_value=httpx.Response(200, json={"apps": [
        {"id": "descope-default-oidc", "name": "OIDC default application", "appType": "oidc"}]}))
    create = respx.post(f"{API}/v1/mgmt/sso/idp/app/oidc/create").mock(return_value=httpx.Response(200, json={"id": "SA1"}))
    respx.get(f"{API}/v1/mgmt/sso/idp/app/secret").mock(return_value=httpx.Response(200, json={"cleartext": "f3d"}))
    respx.get(f"{API}/v1/mgmt/sso/idp/app/load").mock(return_value=httpx.Response(200, json={
        "id": "SA1", "oidcSettings": {"clientId": "FED1", "issuer": f"{API}/P1"}}))

    from omnigent_descope.provision import ensure_sign_in_app
    await ensure_sign_in_app(plan, DescopeClient("P1", "K"), "P1", API, apply=True)

    body = json.loads(create.calls.last.request.content)
    assert body["name"] == "Omnigent" and body["clientType"] == "confidential"
    assert body["loginPageUrl"] == f"{API}/login/P1?flow=sign-up-or-in"
    assert plan.sign_in == {"client_id": "FED1", "issuer": f"{API}/P1"}
    sec = tmp_path / "signin"
    assert sec.read_text().strip() == "f3d" and oct(sec.stat().st_mode & 0o777) == "0o600"
    assert "f3d" not in " ".join(plan.actions)


@respx.mock
async def test_reuses_existing_federated_sign_in_app(plan):
    respx.get(f"{API}/v1/mgmt/sso/idp/apps/load").mock(return_value=httpx.Response(200, json={"apps": [
        {"id": "SA2", "name": "Omnigent", "appType": "oidc"}]}))
    create = respx.post(f"{API}/v1/mgmt/sso/idp/app/oidc/create")
    respx.get(f"{API}/v1/mgmt/sso/idp/app/load").mock(return_value=httpx.Response(200, json={
        "id": "SA2", "oidcSettings": {"clientId": "FED2", "issuer": f"{API}/P1"}}))
    from omnigent_descope.provision import ensure_sign_in_app
    await ensure_sign_in_app(plan, DescopeClient("P1", "K"), "P1", API, apply=True)
    assert not create.called and plan.sign_in["client_id"] == "FED2"


ACCESS_CFG = """
connections:
  github: {app_id: gh, base_url: https://api.github.com}
omnigent:
  public_url: https://agents.example.com
  client_id: CLIENT1
resources:
  handbook:
    title: Company Handbook
    url: https://handbook.example.com/mcp
    scopes:
      handbook:read: Read handbook pages
      handbook:write: Edit handbook pages
    access:
      - roles: [Handbook Editor]
        scopes: [handbook:read, handbook:write]
      - scopes: [handbook:read]
"""


@respx.mock
async def test_access_rules_create_role_scopes_and_policy_rules(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text(ACCESS_CFG)
    plan = load_plan(p)
    respx.get(f"{API}/v1/mgmt/resources/load").mock(return_value=httpx.Response(200, json={"resources": []}))
    res = respx.post(f"{API}/v1/mgmt/resource/create").mock(
        return_value=httpx.Response(200, json={"resource": {"id": "RS9"}}))
    respx.get(f"{API}/v1/mgmt/role/all").mock(side_effect=[
        httpx.Response(200, json={"roles": [{"name": "Tenant Admin", "id": "R0"}]}),
        httpx.Response(200, json={"roles": [{"name": "Handbook Editor", "id": "R1"}]})])
    role = respx.post(f"{API}/v1/mgmt/role/create").mock(return_value=httpx.Response(200, json={}))
    respx.post(f"{API}/v1/mgmt/policies/rule/search").mock(return_value=httpx.Response(200, json={"policyRules": [
        {"id": "PR2", "version": "3", "name": "Company Handbook #2 (omnigent-descope handbook)"}]}))
    create = respx.post(f"{API}/v1/mgmt/policies/rule/create").mock(return_value=httpx.Response(200, json={}))
    update = respx.post(f"{API}/v1/mgmt/policies/rule/update").mock(return_value=httpx.Response(200, json={}))

    await provision(plan, DescopeClient("P1", "K"), apply=True)

    perms = json.loads(res.calls.last.request.content)["scopes"]["permissionsScopes"]
    assert [s["name"] for s in perms] == ["handbook:read", "handbook:write"]
    assert json.loads(role.calls.last.request.content)["name"] == "Handbook Editor"
    editors = json.loads(create.calls.last.request.content)["policyRule"]
    assert editors["effect"] == "permit" and editors["actionKinds"] == ["user_access"]
    assert editors["resourceTargets"] == [{"type": "mcp", "ids": ["RS9"]}]
    assert editors["grants"] == [{"scopes": ["handbook:read", "handbook:write"]}]
    assert editors["conditions"] == [{"key": "user.roles", "operator": "in", "value": ["R1"]}]
    everyone = json.loads(update.calls.last.request.content)["policyRule"]
    assert everyone["id"] == "PR2" and everyone["version"] == "3"
    assert everyone["grants"] == [{"scopes": ["handbook:read"]}] and everyone["conditions"] == []
    svc = yaml.safe_load(render_registry(plan, API))["services"][0]
    assert svc["oauth"]["scopes"][-2:] == ["handbook:read", "handbook:write"]


def test_access_rule_with_undefined_scope_is_rejected(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text(ACCESS_CFG.replace("scopes: [handbook:read]\n", "scopes: [handbook:admin]\n"))
    with pytest.raises(ConfigError, match="handbook:admin"):
        load_plan(p)
