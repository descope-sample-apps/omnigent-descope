"""Provision Descope MCP Resources and generate the matching Omnigent MCP registry.

For every entry under `resources:` in the connections file this:

1. Creates (or updates, matched by URL) a Descope Resource of type `mcp` whose
   `uris` is the MCP server URL, with one `connectionsScopes` entry per linked
   connection (`connections:<name>` -> `<connectionId>:<scope>` values).
2. Emits an Omnigent `OMNIGENT_MCP_REGISTRY` service using `auth: oauth` against
   the Descope agentic client authorization server, with `resource` set to the MCP
   URL so Descope issues tokens whose `aud` is that server.

Omnigent then holds each user's Descope token (encrypted, per workspace/user) and
the MCP server -- e.g. this package's gateway -- resolves third-party credentials
from Descope Connections at call time.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import yaml

from .config import ConfigError, Connection, load_connections
from .descope_api import DescopeClient

GATEWAY_TOOLS = ["list_connections", "call_api", "connect", "disconnect"]


def connection_scope(name: str) -> str:
    return f"connections:{name}"


@dataclass(frozen=True)
class ResourceSpec:
    id: str  # Omnigent registry service id
    url: str  # MCP endpoint; Descope Resource uri / token audience
    title: str
    description: str = ""
    tools: tuple[str, ...] = tuple(GATEWAY_TOOLS)
    connections: tuple[str, ...] = ()
    extra_scopes: tuple[str, ...] = ()
    allowed_users: tuple[str, ...] = ()
    timeout: int | None = None
    # Scopes defined on the Resource ({name: description}); Omnigent requests all of them and
    # Descope's access rules decide which each user's agent actually gets.
    scopes: dict[str, str] = field(default_factory=dict)
    access: tuple["AccessRule", ...] = ()
    # Request connections:<name> scopes at sign-in. Descope only grants scopes defined on a
    # Resource when the project has an access policy for them (else: invalid_scope).
    request_connection_scopes: bool = True


@dataclass(frozen=True)
class AccessRule:
    """One Descope policy rule for a Resource: users with any of `roles` (or anyone, if empty)
    get at most `scopes`. Rules are evaluated in order; the first match wins."""
    scopes: tuple[str, ...]
    roles: tuple[str, ...] = ()


@dataclass(frozen=True)
class OmnigentSettings:
    public_url: str
    client_id: str = ""  # empty / "<...>" -> provision finds or creates the agentic client
    client_secret_env: str | None = None
    scopes: tuple[str, ...] = ("openid", "offline_access")
    client_name: str = "Omnigent"
    login_page_url: str | None = None
    secret_file: str = ".omnigent-descope/omnigent-client-secret"
    # Employee sign-in to Omnigent uses a Descope Federated App (OIDC), not the agentic client.
    sign_in_app_name: str = "Omnigent"
    sign_in_secret_file: str = ".omnigent-descope/omnigent-sign-in-secret"
    # "project": sign in against the project-level agentic client authorization server
    # (https://api.descope.com/v1/apps/<project>). "resource": use each Resource's own
    # issuer (/v1/apps/agentic/<project>/<resourceId>), which needs that feature enabled.
    issuer: str = "project"

    @property
    def has_client_id(self) -> bool:
        return bool(self.client_id) and not self.client_id.startswith("<")


@dataclass(frozen=True)
class AuthServer:
    """Where Omnigent signs users in for one Resource (from Descope discovery)."""
    issuer: str
    authorize_url: str
    token_url: str
    scopes_supported: tuple[str, ...] = ()


@dataclass
class Plan:
    omnigent: OmnigentSettings
    resources: list[ResourceSpec]
    connections: dict[str, Connection]
    actions: list[str] = field(default_factory=list)
    auth_servers: dict[str, AuthServer] = field(default_factory=dict)  # by ResourceSpec.id
    sign_in: dict[str, str] = field(default_factory=dict)  # Federated App: client_id, issuer


def load_plan(path: str | Path) -> Plan:
    data = yaml.safe_load(Path(path).read_text()) or {}
    conns = load_connections(path)
    om = data.get("omnigent") or {}
    if not om.get("public_url"):
        raise ConfigError("omnigent.public_url is required for provisioning")
    omnigent = OmnigentSettings(
        public_url=str(om["public_url"]).rstrip("/"),
        client_id=str(om.get("client_id") or ""),
        client_secret_env=om.get("client_secret_env"),
        scopes=tuple(om.get("scopes") or ("openid", "offline_access")),
        client_name=str(om.get("client_name") or om.get("inbound_app_name") or "Omnigent"),
        login_page_url=om.get("login_page_url"),
        secret_file=str(om.get("secret_file") or ".omnigent-descope/omnigent-client-secret"),
        issuer=str(om.get("issuer") or "project"),
        sign_in_app_name=str(om.get("sign_in_app_name") or "Omnigent"),
        sign_in_secret_file=str(om.get("sign_in_secret_file") or ".omnigent-descope/omnigent-sign-in-secret"),
    )
    if omnigent.issuer not in ("project", "resource"):
        raise ConfigError("omnigent.issuer must be 'project' or 'resource'")
    raw = data.get("resources") or {}
    if not raw:
        raise ConfigError(f"{path}: no 'resources' to provision")
    specs = []
    for rid, r in raw.items():
        if not r.get("url"):
            raise ConfigError(f"resource {rid!r} is missing 'url'")
        linked = tuple(r.get("connections") or ())
        for name in linked:
            if name not in conns:
                raise ConfigError(f"resource {rid!r} links unknown connection {name!r}")
        tools = tuple(r.get("tools") or GATEWAY_TOOLS)
        raw_scopes = r.get("scopes") or ()
        defined = {str(k): str(v or k) for k, v in raw_scopes.items()} if isinstance(raw_scopes, dict) else {}
        access = []
        for i, a in enumerate(r.get("access") or ()):
            rule = AccessRule(scopes=tuple(a.get("scopes") or ()), roles=tuple(a.get("roles") or ()))
            unknown = [sc for sc in rule.scopes if sc not in defined]
            if not rule.scopes or unknown:
                raise ConfigError(f"resource {rid!r} access rule {i + 1}: scopes must be listed under 'scopes' "
                                  f"(unknown: {unknown or 'none given'})")
            access.append(rule)
        specs.append(ResourceSpec(
            id=str(rid),
            url=str(r["url"]),
            title=str(r.get("title") or rid),
            description=str(r.get("description", "")),
            tools=tools,
            connections=linked,
            extra_scopes=tuple(raw_scopes),
            scopes=defined,
            access=tuple(access),
            allowed_users=tuple(r.get("allowed_users") or ()),
            timeout=r.get("timeout"),
            request_connection_scopes=bool(r.get("request_connection_scopes", True)),
        ))
    return Plan(omnigent=omnigent, resources=specs, connections=conns)


def connections_scopes(spec: ResourceSpec, conns: dict[str, Connection]) -> list[dict]:
    out = []
    for name in spec.connections:
        c = conns[name]
        values = [f"{c.app_id}:{s}" for s in c.scopes] or [f"{c.app_id}:*"]
        out.append({
            "name": connection_scope(name),
            "description": f"Use the {name} connection" + (f" ({c.description})" if c.description else ""),
            "optional": True,
            "values": values,
        })
    return out


def resource_body(spec: ResourceSpec, conns: dict[str, Connection], existing: dict | None = None) -> dict:
    """Body for /v1/mgmt/resource/create or /update (update replaces the whole resource)."""
    body: dict[str, Any] = dict(existing or {})
    for k in ("createdTime", "modifiedTime"):
        body.pop(k, None)
    scopes = dict(body.get("scopes") or {})
    scopes["connectionsScopes"] = connections_scopes(spec, conns)
    if spec.scopes:
        scopes["permissionsScopes"] = [
            {"name": n, "description": d, "optional": True} for n, d in spec.scopes.items()
        ]
    body.update({
        "name": spec.title,
        "description": spec.description,
        "type": "mcp",
        "uris": [spec.url],
        "scopes": scopes,
    })
    body.pop("uri", None)
    return body


def registry_service(spec: ResourceSpec, om: OmnigentSettings, auth_base: str, server: AuthServer | None = None) -> dict:
    conn_scopes = [connection_scope(n) for n in spec.connections] if spec.request_connection_scopes else []
    scopes = list(dict.fromkeys([*om.scopes, *conn_scopes, *spec.extra_scopes]))
    if server and server.scopes_supported:
        # e.g. a per-MCP-server issuer offers only its own scopes (+ offline_access), not openid
        scopes = [sc for sc in scopes if sc in server.scopes_supported]
    oauth: dict[str, Any] = {
        "authorize_url": server.authorize_url if server else f"{auth_base}/oauth2/v1/apps/authorize",
        "token_url": server.token_url if server else f"{auth_base}/oauth2/v1/apps/token",
        "client_id": om.client_id,
        "scopes": scopes,
        "resource": spec.url,
    }
    if om.client_secret_env:
        oauth["client_secret_env"] = om.client_secret_env
    svc: dict[str, Any] = {
        "id": spec.id,
        "title": spec.title,
        "url": spec.url,
        "auth": "oauth",
        "tools": list(spec.tools),
        "oauth": oauth,
    }
    if spec.description:
        svc["description"] = spec.description
    if spec.allowed_users:
        svc["allowed_users"] = list(spec.allowed_users)
    if spec.timeout:
        svc["timeout"] = int(spec.timeout)
    if spec.url.startswith("http://"):
        svc["allow_http"] = True
    return svc


def callback_urls(plan: Plan) -> list[str]:
    """Redirect URIs the agentic client needs: one per MCP registry service."""
    base = plan.omnigent.public_url
    return [f"{base}/v1/connections/mcp-{r.id}/callback" for r in plan.resources]


def agentic_client_body(plan: Plan, project_id: str, auth_base: str) -> dict:
    om = plan.omnigent
    return {
        "name": om.client_name,
        "description": "Omnigent server: SSO login and MCP registry OAuth client",
        "loginPageUrl": om.login_page_url or f"{auth_base}/login/{project_id}?flow=inbound-apps-user-consent",
        "approvedCallbackUrls": callback_urls(plan),
    }


def _write_secret(path: str, secret: str) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(secret + "\n")


async def ensure_agentic_client(plan: Plan, client: DescopeClient, project_id: str, auth_base: str, apply: bool) -> None:
    """Find or create the agentic client Omnigent uses as its OAuth client; fills plan.omnigent.client_id."""
    om = plan.omnigent
    if om.has_client_id:
        plan.actions.append(f"use existing agentic client client_id {om.client_id} (from config)")
        return
    existing = [a for a in await client.list_agentic_clients() if a.get("name") == om.client_name]
    if existing:
        app = existing[0]
        missing = [u for u in callback_urls(plan) if u not in (app.get("approvedCallbackUrls") or [])]
        plan.omnigent = replace(om, client_id=app.get("clientId") or "")
        note = f"; add these redirect URIs to it in the Console: {missing}" if missing else ""
        plan.actions.append(f"use existing agentic client {om.client_name!r} ({app.get('id')}){note}")
        return
    body = agentic_client_body(plan, project_id, auth_base)
    plan.actions.append(f"create agentic client {om.client_name!r} with redirect URIs {body['approvedCallbackUrls']}")
    if not apply:
        return
    created = await client.create_agentic_client(body)
    if created.get("cleartext"):
        _write_secret(om.secret_file, created["cleartext"])
        plan.actions.append(f"wrote the agentic client secret to {om.secret_file} (mode 0600)")
    loaded = await client.load_agentic_client(created["id"])
    plan.omnigent = replace(om, client_id=loaded.get("clientId") or "")


async def ensure_sign_in_app(plan: Plan, client: DescopeClient, project_id: str, auth_base: str, apply: bool) -> None:
    """Find or create the Federated App (OIDC) employees use to sign in to Omnigent; fills plan.sign_in."""
    om = plan.omnigent
    existing = [a for a in await client.list_federated_apps()
                if a.get("name") == om.sign_in_app_name and a.get("appType") == "oidc"]
    if existing:
        app_id = existing[0]["id"]
        plan.actions.append(f"use existing Federated App {om.sign_in_app_name!r} ({app_id}) for sign-in")
    else:
        plan.actions.append(f"create Federated App {om.sign_in_app_name!r} (OIDC) for employee sign-in")
        if not apply:
            return
        created = await client.create_oidc_federated_app({
            "name": om.sign_in_app_name,
            "description": "Employee sign-in to Omnigent",
            "loginPageUrl": f"{auth_base}/login/{project_id}?flow=sign-up-or-in",
            "enabled": True,
            "clientType": "confidential",
        })
        app_id = created["id"]
        secret = await client.federated_app_secret(app_id)
        if secret:
            _write_secret(om.sign_in_secret_file, secret)
            plan.actions.append(f"wrote the sign-in app secret to {om.sign_in_secret_file} (mode 0600)")
    loaded = await client.load_federated_app(app_id)
    oidc = loaded.get("oidcSettings") or {}
    plan.sign_in = {"client_id": str(oidc.get("clientId") or ""), "issuer": str(oidc.get("issuer") or "")}


def render_registry(plan: Plan, auth_base: str) -> str:
    doc = {
        "public_url": plan.omnigent.public_url,
        "services": [registry_service(s, plan.omnigent, auth_base, plan.auth_servers.get(s.id)) for s in plan.resources],
    }
    header = (
        "# Generated by `omnigent-descope provision`. Point OMNIGENT_MCP_REGISTRY at this file.\n"
        "# Register each callback on the Descope agentic client used as client_id:\n"
        + "".join(f"#   {plan.omnigent.public_url}/v1/connections/mcp-{s.id}/callback\n" for s in plan.resources)
        + "".join(
            f"# Gateway env for {s.id}: "
            + (f"DESCOPE_AUTH_ISSUER={plan.auth_servers[s.id].issuer} " if s.id in plan.auth_servers else "")
            + f"DESCOPE_TOKEN_AUDIENCE={s.url}\n"
            for s in plan.resources
        )
    )
    return header + yaml.safe_dump(doc, sort_keys=False)


async def resolve_auth_servers(plan: Plan, client: DescopeClient) -> None:
    """Look up each provisioned Resource's authorization server via Descope discovery.

    Only used with `omnigent.issuer: resource`; the project-level issuer needs no lookup.
    """
    if plan.omnigent.issuer != "resource":
        return
    resources, discovery = await client.load_resources()
    for spec in plan.resources:
        res = next((r for r in resources if spec.url in (r.get("uris") or []) or r.get("uri") == spec.url), None)
        if not res:
            continue  # not created yet (dry run): keep the generic endpoints
        info = discovery.get(res["id"]) or {}
        url = info.get("discoveryUrl")
        if not url and (res.get("dynamicRegistrationSettings") or {}).get("issuerType") == "mcpServer":
            url = client.agentic_discovery_url(res["id"])
        if not url:
            continue  # project-level issuer: the generic agentic client endpoints apply
        doc = await client.get_json(url)
        plan.auth_servers[spec.id] = AuthServer(
            issuer=doc.get("issuer") or info.get("issuer", ""),
            authorize_url=doc["authorization_endpoint"],
            token_url=doc["token_endpoint"],
            scopes_supported=tuple(doc.get("scopes_supported") or ()),
        )


async def provision(plan: Plan, client: DescopeClient, apply: bool) -> list[dict]:
    """Create/update Descope Resources. Returns the resulting (or planned) resources."""
    existing = await client.list_resources()
    by_uri: dict[str, dict] = {}
    for r in existing:
        for u in [*(r.get("uris") or []), r.get("uri")]:
            if u:
                by_uri[u] = r
    results = []
    for spec in plan.resources:
        current = by_uri.get(spec.url)
        if current and current.get("type") not in (None, "", "mcp"):
            raise ConfigError(f"{spec.url} already belongs to a non-MCP Resource {current.get('id')!r}")
        body = resource_body(spec, plan.connections, current)
        verb = "update" if current else "create"
        plan.actions.append(f"{verb} Descope MCP Resource {spec.title!r} ({spec.url}) "
                            f"with scopes {[s['name'] for k in ('permissionsScopes', 'connectionsScopes') for s in body['scopes'].get(k) or []]}")
        if not apply:
            results.append(body)
            plan.actions.extend(f"create or update access rule {access_rule_name(spec, i)!r}: "
                                f"{' or '.join(r.roles) or 'everyone else'} -> {', '.join(r.scopes)}"
                                for i, r in enumerate(spec.access))
            continue
        saved = await (client.update_resource(body) if current else client.create_resource(body))
        results.append(saved)
        if spec.access:
            await ensure_access_rules(plan, client, spec, saved.get("id") or (current or {}).get("id"))
    return results


def access_rule_name(spec: ResourceSpec, index: int) -> str:
    return f"{spec.title} #{index + 1} (omnigent-descope {spec.id})"


def policy_rule_body(spec: ResourceSpec, resource_id: str, rule: AccessRule, index: int,
                     role_ids: dict[str, str]) -> dict:
    """A Descope "user access" permit rule: matching users' agents get at most rule.scopes."""
    who = " or ".join(rule.roles) if rule.roles else "everyone else"
    body: dict[str, Any] = {
        "name": access_rule_name(spec, index),
        "description": f"{who}: {', '.join(rule.scopes)}",
        "enabled": True,
        "ruleFamily": "resource_access",
        "actionKinds": ["user_access"],
        "effect": "permit",
        "principalType": "any",
        "resourceTargets": [{"type": "mcp", "ids": [resource_id]}],
        "grants": [{"scopes": list(rule.scopes)}],
        "conditions": [],
    }
    if rule.roles:
        body["conditions"] = [{"key": "user.roles", "operator": "in", "value": [role_ids[r] for r in rule.roles]}]
    return body


async def ensure_access_rules(plan: Plan, client: DescopeClient, spec: ResourceSpec, resource_id: str | None) -> None:
    """Create the roles and policy rules behind spec.access (in order, so the first match wins)."""
    if not resource_id:
        raise ConfigError(f"Descope did not return an id for Resource {spec.title!r}")
    roles = {r["name"]: r["id"] for r in await client.list_roles()}
    for name in dict.fromkeys(r for rule in spec.access for r in rule.roles):
        if name not in roles:
            await client.create_role(name, f"Created by omnigent-descope for {spec.title}")
            plan.actions.append(f"create role {name!r}")
    if any(r not in roles for rule in spec.access for r in rule.roles):
        roles = {r["name"]: r["id"] for r in await client.list_roles()}
    existing = {r.get("name"): r for r in await client.search_policy_rules()}
    for i, rule in enumerate(spec.access):
        body = policy_rule_body(spec, resource_id, rule, i, roles)
        current = existing.get(body["name"])
        if current:
            body.update(id=current["id"], version=current.get("version"))
            await client.update_policy_rule(body)
        else:
            await client.create_policy_rule(body)
        plan.actions.append(f"{'update' if current else 'create'} access rule {body['name']!r}: {body['description']}")
