# Omnigent × Descope

> **Sample app.** A reference integration, not a supported library. Omnigent's MCP registry
> is a prototype, and some Descope behavior used here is not yet documented.

Descope as the **agentic identity provider** and **credential manager** for
[Omnigent](https://omnigent.ai) agents.

| Concern | How it works |
|---|---|
| Humans signing in to the Omnigent server | Descope Inbound App as Omnigent's OIDC IdP (`OMNIGENT_OIDC_*`) |
| Agents authenticating to tools | Descope-issued JWT (Inbound App access token), verified against the project JWKS |
| Third-party credentials (GitHub, Google, Slack, Jira…) | Descope **Connections** (Outbound Apps). Tokens stay in Descope; the gateway fetches and injects them per call |
| User consent / connecting an app | Descope mints the consent URL (`/v1/mgmt/outbound/app/connect`, authorized by the user's own token) and the gateway hands it to the client as an **MCP URL elicitation** |
| Registering MCP servers | `provision` creates Descope **MCP Resources** (linked to Connections) and writes Omnigent's **MCP registry** (`OMNIGENT_MCP_REGISTRY`) |
| Shared org credentials | `level: tenant` connections resolved from the token's `dct` (current tenant) claim |

```
 Omnigent agent ──Bearer <Descope JWT>──▶ omnigent-descope gateway (MCP, /mcp)
   (claude-sdk, codex, …)                  │ 1. verify JWT (JWKS, iss, exp, aud?)
                                           │ 2. POST /v1/mgmt/outbound/app/user/token  ──▶ Descope
                                           │    {appId, userId=sub, scopes}            ◀── access token
                                           │ 3. call base_url + path with that token  ──▶ GitHub / Google / …
                                           ◀ result (never the token)
```

Omnigent never stores the third-party tokens, and neither do the agent's model or its
sandbox. That matches Omnigent's own Omnibox approach, where the agent holds a
placeholder and a proxy adds the real credential. Here, Descope plus the gateway
plays that proxy role for remote APIs.

## Tools exposed to agents

| Tool | Purpose |
|---|---|
| `list_connections` | Which connections exist and which the user has connected |
| `call_api(connection, path, method, query, body, headers)` | Call the API as the user. `path` is relative and can't leave `base_url`. Agent-supplied `Authorization`/`Cookie` headers are dropped |
| `connect(connection)` | Starts consent for a connection (URL elicitation) |
| `disconnect(connection)` | Deletes the user's stored tokens in Descope |

### Connecting apps: URL elicitation

If Descope has no token for the user, or the provider rejects the stored one (401):

1. The gateway calls `POST /v1/mgmt/outbound/app/connect` with
   `Authorization: Bearer <projectId>:<the agent's Descope access token>`, so the
   connection is bound to that user. The body is `{appId, tenantId?, options: {redirectUrl, scopes}}`.
2. If the MCP client declared `elicitation.url`, the tool call fails with
   **`-32042 URLElicitationRequired`**, carrying the Descope-hosted consent URL and an
   `elicitationId`. The client shows the link, and the user consents at the provider.
   Descope then stores the tokens.
3. Descope redirects to `<GATEWAY_PUBLIC_URL>/connect/done?eid=…`. That's a static
   "you can close this tab" page, which also sends
   `notifications/elicitation/complete` so the client can retry right away.

Clients without URL elicitation get Descope's Adaptive Connect shape in the tool
result instead (`{"error": "connection_required", "requiresConnection": true,
"connectionUrl": …}`). The agent relays the link and retries.

## Setup

### 1. Descope project

1. **Outbound Apps** (Console → Connections): add one per provider (GitHub, Google,
   Slack…). Note each app's ID and set its scopes.
2. **Inbound App "Omnigent"** for human SSO. Redirect URI:
   `https://<omnigent-domain>/auth/callback`.
3. **Inbound App "Omnigent Agents"** for agent tokens. Redirect URI:
   `http://127.0.0.1:8976/callback` (CLI login).
4. **Management key** with permission to read Outbound App tokens.

### 2. Gateway

```bash
uv tool install .            # or: pip install .
cp .env.example .env && cp connections.example.yaml connections.yaml   # edit both
set -a; source .env; set +a
omnigent-descope check       # discovery, JWKS, mgmt key, outbound app IDs
omnigent-descope serve --host 0.0.0.0 --port 8787
```

Put it behind TLS and set `GATEWAY_PUBLIC_URL` to its public origin. The MCP endpoint
is `$GATEWAY_PUBLIC_URL/mcp`, and its OAuth protected-resource metadata
(RFC 9728) points MCP clients at the Descope Inbound App issuer.

### 3. Omnigent server login (SSO)

```bash
omnigent-descope oidc-env --domain agents.example.com >> deploy/docker/.env
```

This sets `OMNIGENT_OIDC_ISSUER=https://api.descope.com/v1/apps/<project>`. Then fill in
the Inbound App client ID and secret. **Note:** Descope id_tokens don't include
`auth_time`, and Omnigent's forced re-authentication (`prompt=login`/`max_age`) fails
closed without it. That's why the block sets `OMNIGENT_OIDC_REQUIRE_REAUTH=0`. Use
Omnigent's `allowed_domains`/`admins` in `/data/config.yaml` for access control as usual.

### 4. Register MCP servers in Descope + Omnigent's MCP registry

Add `omnigent:` and `resources:` sections to the connections file (see
`connections.example.yaml`, or `examples/google-workspace.yaml` for Google Calendar,
Gmail and Docs), then:

```bash
omnigent-descope provision                     # dry run: prints the plan, writes omnigent-registry.yaml
omnigent-descope provision --apply             # create/update the Descope Resources
export OMNIGENT_MCP_REGISTRY=$PWD/omnigent-registry.yaml   # on the Omnigent server
```

For each resource this:

- **Creates or updates a Descope Resource.** It's `type: mcp`, matched by URL, so
  re-running is safe, and `uris` holds the MCP URL (the token audience). It gets one
  `connectionsScopes` entry per linked connection: `connections:github` →
  `["<outboundAppId>:repo", …]`, or `<outboundAppId>:*` when the connection declares
  no scopes. An update keeps the Resource's other settings (DCR, access policies,
  permission scopes).
- **Writes an Omnigent registry service** with `auth: oauth` pointing at the Descope
  Inbound App authorization server:

```yaml
services:
  - id: descope-connections
    url: https://gateway.example.com/mcp
    auth: oauth
    tools: [list_connections, call_api, connect, disconnect]
    oauth:
      authorize_url: https://api.descope.com/oauth2/v1/apps/authorize
      token_url: https://api.descope.com/oauth2/v1/apps/token
      client_id: <Inbound App client ID>
      scopes: [openid, offline_access, connections:github, connections:slack]
      resource: https://gateway.example.com/mcp      # RFC 8707 -> aud
      client_secret_env: DESCOPE_OMNIGENT_CLIENT_SECRET
```

If `omnigent.client_id` is left out, `provision` also finds the Inbound App named
`omnigent.inbound_app_name` (default `Omnigent`) or creates it. A new app gets every
redirect URI Omnigent needs (`/auth/callback` plus one registry callback per
service), and its client secret goes to `omnigent.secret_file` (mode 0600), never
to the terminal. The client ID is filled into the generated registry.

Users then pick "Descope Connections" in Omnigent's launch picker. Omnigent runs the
Descope OAuth sign-in once per user and keeps that user's Descope token, encrypted
with KMS or Vault. The gateway turns it into third-party credentials on each call.
Any other MCP server can be listed under `resources:` to get its own Descope
Resource and registry entry, with no gateway involved.

By default (`omnigent.issuer: project`) Omnigent signs users in against the
project-level Inbound App authorization server (`https://api.descope.com/v1/apps/<project>`),
with `resource` set to the MCP URL, so the gateway needs no issuer override. Set
`issuer: resource` to use each Resource's own issuer
(`/v1/apps/agentic/<project>/<resourceId>`) where that Descope feature is enabled.
`provision` then reads each Resource's endpoints from discovery and prints the
`DESCOPE_AUTH_ISSUER` for the gateway.
Descope grants the `connections:*` scopes only when the project has an access policy
for them; without one, sign-in fails with `invalid_scope`. Set
`request_connection_scopes: false` on the resource until such a policy exists.

Register `<public_url>/v1/connections/mcp-<id>/callback` (the generated file lists
them) as a redirect URI on the Inbound App. On the gateway, set
`DESCOPE_TOKEN_AUDIENCE=<resource url>` so it accepts only tokens minted for it, and
optionally `GATEWAY_ENFORCE_CONNECTION_SCOPES=1`. With that set, a call to `github`
also needs the `connections:github` scope in the token.

### 5. Ad-hoc agents (without the registry)

```bash
omnigent-descope login                       # browser sign-in, PKCE
export DESCOPE_AGENT_TOKEN=$(omnigent-descope token)   # refreshes automatically
omnigent run examples/agents/descope-assistant.yaml
```

The agent spec just adds the gateway as a remote MCP tool:

```yaml
tools:
  descope:
    type: mcp
    url: https://gateway.example.com/mcp
    headers:
      Authorization: Bearer ${DESCOPE_AGENT_TOKEN}
```

Built-in launchers (`omni claude`, `omni codex`, …) can inherit the same server
through `~/.omnigent/config.yaml` `mcp:` settings.

## Security notes

- Agent tokens: signature from `https://api.descope.com/<project>/.well-known/jwks.json`,
  `iss` must be the project's Inbound App or session issuer, `exp` is required, and
  `aud` is checked when `DESCOPE_TOKEN_AUDIENCE` is set. Required scopes are
  configurable (`GATEWAY_REQUIRED_SCOPES`).
- Identity used for credential lookup is the token's `sub`, never a tool argument.
- Upstream calls are restricted to the connection's `https` `base_url` prefix, with no
  redirects followed. That stops a prompt-injected agent from sending a token to
  another host.
- Responses are capped (`GATEWAY_MAX_RESPONSE_BYTES`, default 100 KB).
- The management key lives only on the gateway.

## Development

```bash
uv venv && uv pip install -e '.[dev]'
.venv/bin/pytest
```
