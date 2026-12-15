<div align="center">

# Omnigent × Descope

**Descope as the agentic identity provider and credential manager for [Omnigent](https://omnigent.ai) agents**

[![License: Apache-2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776AB.svg?logo=python&logoColor=white)](pyproject.toml)
[![MCP](https://img.shields.io/badge/MCP-Streamable_HTTP-000000.svg)](https://modelcontextprotocol.io)
[![Descope](https://img.shields.io/badge/Descope-Agentic_Identity_Hub-6C47FF.svg)](https://docs.descope.com/agentic-identity-hub)

[Overview](#overview) · [Architecture](#architecture) · [How it works](#how-it-works) · [Quickstart](#quickstart) · [Deploy](#deploy) · [Reference](#reference) · [Security](#security-model)

</div>

> [!NOTE]
> **This is a sample app**: a reference integration, not a supported library. Omnigent's MCP
> registry is a prototype, and some Descope behavior used here is not yet documented. Pin
> versions and review before you use it in production.

## Overview

[Omnigent](https://omnigent.ai) is an open-source meta-harness that runs Claude Code, Codex,
Cursor and custom agents behind one server, with policies, sandboxing and shared sessions.
Agents built on it need two things that Omnigent doesn't provide on its own:

1. **An identity**, for the people who sign in to Omnigent and for the agents that act for them.
2. **Third-party credentials** (Google, GitHub, Slack, Jira…), held per user, refreshed, and kept
   out of the model's context and the agent's sandbox.

This sample makes Descope provide both.

| Capability | How it works | Descope feature |
| --- | --- | --- |
| **Human sign-in** | Omnigent's built-in OIDC SSO points at Descope, which can federate to your company's existing SSO provider (Okta, Entra ID, Google Workspace, any SAML or OIDC IdP) through a Descope tenant | [Agentic clients](https://docs.descope.com/agentic-identity-hub) |
| **Agent identity** | Agents present a Descope-issued access token to the gateway, which checks it against the project's signing keys (JWKS) | Agentic clients · [MCP Resources](https://docs.descope.com/agentic-identity-hub) |
| **Credential management** | The gateway fetches each user's OAuth token from Descope on every call and attaches it to the third-party request. Agents never see it. | [Connections](https://docs.descope.com/agentic-identity-hub/core-components/connections) (Outbound Apps) |
| **User consent** | Descope generates a consent link for the user, returned as a tool result or through [MCP URL elicitation](https://modelcontextprotocol.io/specification/2025-11-25/client/elicitation) | Connections |
| **Org-wide credentials** | Tenant-level connections shared by everyone in a tenant | Connections (tenant tokens) |
| **Registration** | One command creates Descope MCP Resources and the Omnigent agentic client, and writes Omnigent's MCP registry | Management API |

## Architecture

```mermaid
flowchart TB
    user(["👤 User"])

    subgraph omni["Omnigent server"]
        direction LR
        sso["SSO (OIDC)"]
        reg["MCP registry gateway<br/>/v1/mcp/{service}<br/>holds each user's Descope token"]
    end

    agent["Agent harness<br/>Claude Code · Codex · …<br/>(local, remote host or sandbox)"]

    subgraph gw["omnigent-descope gateway (Descope MCP Resource)"]
        mcp["/mcp<br/>list_connections · call_api · connect · disconnect"]
    end

    subgraph descope["Descope"]
        direction LR
        as["Authorization server<br/>agentic clients + MCP Resource"]
        vault["Connections<br/>per-user token vault"]
    end

    apis[("Third-party APIs<br/>Google · GitHub · Slack · …")]

    user -- "1 · sign in" --> sso
    sso -- "OIDC + PKCE" --> as
    reg -. "OAuth (resource = gateway URL)" .-> as
    agent -- "2 · tools/call" --> reg
    reg -- "3 · MCP + Descope JWT" --> mcp
    mcp -- "4 · fetch user token" --> vault
    mcp -- "5 · call with provider token" --> apis
    user -. "consent link" .-> vault
```

Omnigent doesn't start the gateway. You run `omnigent-descope serve` yourself (see
[Deploy](#deploy)), and Omnigent reaches it as a remote MCP server. Two gateways sit in the path:

- **Omnigent's registry gateway** (`/v1/mcp/{service}`, inside the Omnigent server) holds each
  user's Descope access token, refreshes it, applies Omnigent's tool policies, and forwards tool
  calls to the URL in the registry. The token never reaches the agent or its sandbox.
- **The `omnigent-descope` gateway** is that URL. It is registered in Descope as an **MCP
  Resource**: the Resource's URL is the gateway's `/mcp` endpoint and the audience of the tokens
  Omnigent receives, and its scopes map to your Connections. It verifies the Descope token,
  fetches the user's provider token from Connections, and calls the provider API.

The `omnigent-descope` gateway is stateless and stores no tokens. Descope keeps every third-party
credential, and the gateway asks for one only at the moment it makes a call.

You can also skip the registry and point an agent's YAML straight at the gateway
([direct mode](#5-wire-up-omnigent)). Then the agent itself sends the Descope token.

## How it works

### 1. People sign in to Omnigent with Descope

Omnigent's built-in OIDC support is configured with a Descope agentic client as the identity
provider. `omnigent-descope oidc-env` prints the settings.

**Bring your existing SSO.** Descope can federate to the identity provider your company already
uses, such as Okta, Microsoft Entra ID, Google Workspace, or any SAML or OIDC IdP. Create a
[tenant](https://docs.descope.com/management/tenant-management) for your organization in
Descope, [configure SSO](https://docs.descope.com/sso) on it, and map your email domain to the
tenant. Employees then sign in to Omnigent with their corporate credentials. Omnigent only ever
talks to Descope, so it needs no per-IdP setup, and the same tenant also scopes tenant-level
Connections (`level: tenant`).

```mermaid
sequenceDiagram
    autonumber
    actor U as User
    participant O as Omnigent server
    participant D as Descope

    U->>O: Open Omnigent
    O->>D: Authorization request<br/>(openid email profile, PKCE S256)
    D->>U: Descope login flow
    alt Email domain belongs to an SSO tenant
        D->>U: Redirect to company IdP (Okta, Entra ID…)
        U->>D: Corporate sign-in (SAML / OIDC assertion)
    else Other users
        U->>D: Authenticate (passkey, OTP, social…)
    end
    D->>O: Redirect to /auth/callback with code
    O->>D: Exchange code (client secret + PKCE verifier)
    D-->>O: id_token (iss, aud, email)
    O->>O: Validate issuer, audience, signature, email
    O-->>U: Signed in
```

> [!IMPORTANT]
> Descope ID tokens don't include `auth_time`, and by default Omnigent's forced re-authentication
> check requires it. Set `OMNIGENT_OIDC_REQUIRE_REAUTH=0`. Omnigent's docs describe the same
> setting for other identity providers that omit `auth_time`.

### 2. Agents get a Descope identity

Every call reaching the gateway carries a Descope access token that names the user it acts for
(`sub`). There are two ways to get that token.

**Through Omnigent's MCP registry (recommended).** Omnigent acts as the OAuth client. Each user
signs in to the "Descope Connections" service once, and Omnigent keeps their token encrypted
(KMS or Vault) and refreshes it.

```mermaid
sequenceDiagram
    autonumber
    actor U as User
    participant O as Omnigent server<br/>(registry gateway)
    participant D as Descope authorization server
    participant A as Agent harness
    participant G as omnigent-descope<br/>(Descope Resource)

    U->>O: Connect "Descope Connections"<br/>(Settings → MCP or session picker)
    O->>D: /authorize (client_id, PKCE,<br/>resource = gateway MCP URL)
    D->>U: Login + consent
    U->>D: Approve
    D->>O: Redirect to /v1/connections/mcp-{id}/callback
    O->>D: Exchange code for tokens
    D-->>O: Access token (aud = gateway URL) + refresh token
    O->>O: Store encrypted per workspace/user
    A->>O: tools/call (no credentials in the sandbox)
    O->>O: Apply Omnigent tool policies, refresh token if expiring
    O->>G: MCP request + Authorization: Bearer Descope token
    G->>G: Verify signature (JWKS), iss, exp, aud
    G-->>O: Tool result
    O-->>A: Tool result (after result policies)
```

**Direct mode, for local agents.** `omnigent-descope login` runs the same OAuth flow from the
terminal (local callback on port 8976). `omnigent-descope token` prints a fresh token for the
agent YAML's `Authorization` header, and the agent calls the gateway itself.

If an MCP client calls the gateway without a token, it gets a `401` that points to the gateway's
[RFC 9728](https://datatracker.ietf.org/doc/html/rfc9728) protected-resource metadata, which names
Descope as the authorization server.

### 3. Calling a third-party API

The agent never handles a provider token. It asks the gateway to make the call; with the
registry, the request arrives through Omnigent's gateway with the user's Descope token attached. The gateway gets
the user's token from Descope Connections, which refreshes it when needed, and sends the request
only to that connection's configured `https` base URL.

```mermaid
sequenceDiagram
    autonumber
    participant A as Agent harness
    participant O as Omnigent registry gateway
    participant G as omnigent-descope
    participant D as Descope Management API
    participant P as Provider API (e.g. Gmail)

    A->>O: tools/call call_api
    O->>G: tools/call call_api + Bearer Descope token<br/><br/>{connection: "gmail", path: "/users/me/messages"}
    G->>G: Verify bearer token → user = sub, tenant = dct
    G->>G: Resolve path against base_url<br/>(no host change, drop agent auth headers)
    G->>D: POST /v1/mgmt/outbound/app/user/token<br/>{appId, userId, scopes}
    D-->>G: Valid access token (refreshed if needed)
    G->>P: GET https://gmail.googleapis.com/gmail/v1/users/me/messages<br/>Authorization: Bearer provider token
    P-->>G: 200 JSON
    G-->>O: {status, body} (the provider token is never returned)
    O-->>A: Tool result
```

Tenant-level connections (`level: tenant`) work the same way, using
`/v1/mgmt/outbound/app/tenant/token` and the token's current-tenant claim (`dct`).

### 4. First-time connect

When Descope has no token for a user yet, or the provider rejects the stored one with a 401, the
gateway asks Descope for a consent link. It authorizes that request with **the user's own
access token**, so the new connection is tied to that user. How the link reaches the user
depends on the client:

- **Through Omnigent's registry** (today), the link comes back as a tool result
  (`connection_required` with `connectionUrl`) and the agent shows it. Omnigent's registry
  gateway doesn't relay upstream elicitation yet.
- **MCP clients that support [URL elicitation](https://modelcontextprotocol.io/specification/2025-11-25/client/elicitation)**
  (direct mode) get a `-32042` error carrying the URL, show it to the user, and are told when the
  connection completes.

```mermaid
sequenceDiagram
    autonumber
    actor U as User
    participant C as MCP client
    participant G as omnigent-descope
    participant D as Descope
    participant P as Provider (Google)

    C->>G: tools/call call_api {connection: "gmail"}
    G->>D: Fetch user token
    D-->>G: 404 no token
    G->>D: POST /v1/mgmt/outbound/app/connect<br/>Bearer projectId:user access token<br/>{appId, options: {redirectUrl, scopes}}
    D-->>G: {url: consent URL}
    alt Omnigent registry gateway (no elicitation relay)
        G-->>C: Tool result {error: "connection_required", connectionUrl}
        C->>U: Agent shows the link
    else Client with URL elicitation (direct mode)
        G-->>C: JSON-RPC error -32042 URLElicitationRequired<br/>{url, elicitationId}
        C->>U: "Authorize Gmail?" (opens URL)
    end
    U->>D: Open consent URL
    D->>P: OAuth authorization
    U->>P: Grant access
    P-->>D: Code → tokens (stored in Connections)
    D->>G: Redirect to /connect/done?eid=…
    opt Elicitation client
        G-->>C: notifications/elicitation/complete
    end
    C->>G: Retry tools/call → succeeds (step 3)
```

### 5. Provisioning Descope and Omnigent together

`omnigent-descope provision` reads `connections.yaml` and sets up both sides. It runs as a dry
run unless you pass `--apply`.

```mermaid
sequenceDiagram
    autonumber
    actor Dev as Developer
    participant CLI as omnigent-descope provision
    participant D as Descope Management API
    participant F as Local files

    Dev->>CLI: provision --apply
    CLI->>D: GET /v1/mgmt/resources/load
    loop each entry under resources
        alt Resource with this URL exists
            CLI->>D: POST /v1/mgmt/resource/update<br/>(keeps id, version and other settings)
        else new
            CLI->>D: POST /v1/mgmt/resource/create<br/>{type: mcp, uris, connectionsScopes}
        end
    end
    CLI->>D: GET /v1/mgmt/thirdparty/apps/load
    alt agentic client "Omnigent" missing
        CLI->>D: POST /v1/mgmt/thirdparty/app/create<br/>{approvedCallbackUrls}
        D-->>CLI: {id, cleartext secret}
        CLI->>F: Write secret to secret_file (0600)
    end
    CLI->>F: Write omnigent-registry.yaml<br/>(auth: oauth, client_id, resource)
    Dev->>Dev: export OMNIGENT_MCP_REGISTRY=omnigent-registry.yaml
```

Each linked connection becomes a scope on the Resource, for example
`connections:gmail` → `gmail:https://mail.google.com/`.

## Quickstart

### Prerequisites

- Python 3.12+ and [uv](https://docs.astral.sh/uv/)
- A Descope project with at least one [Outbound App](https://docs.descope.com/agentic-identity-hub/core-components/connections) (e.g. Google Calendar)
- A Descope [management key](https://docs.descope.com/management/management-keys)
- An [Omnigent](https://omnigent.ai/docs) server, for the SSO and registry flows

### 1. Install

```bash
git clone https://github.com/descope-sample-apps/omnigent-descope.git
cd omnigent-descope
uv venv && uv pip install -e '.[dev]'
```

### 2. Configure

```bash
cp .env.example .env
cp connections.example.yaml connections.yaml   # or start from examples/google-workspace.yaml
```

Set `DESCOPE_PROJECT_ID` and `DESCOPE_MANAGEMENT_KEY` in `.env`, and point each connection's
`app_id` at an Outbound App in your project. Then check the setup:

```bash
set -a; source .env; set +a
.venv/bin/omnigent-descope check
```

`check` confirms that Descope's discovery document and signing keys load, that the management
key works, and that every `app_id` exists.

### 3. Provision Descope and generate Omnigent's registry

```bash
.venv/bin/omnigent-descope provision            # dry run: prints the plan
.venv/bin/omnigent-descope provision --apply    # creates the Resource and agentic client
```

### 4. Run the gateway

```bash
.venv/bin/omnigent-descope serve --host 0.0.0.0 --port 8787
```

### 5. Wire up Omnigent

On the Omnigent server:

```bash
# SSO with Descope
.venv/bin/omnigent-descope oidc-env --domain agents.example.com >> deploy/docker/.env

# MCP registry
export OMNIGENT_MCP_REGISTRY=$PWD/omnigent-registry.yaml
export DESCOPE_OMNIGENT_CLIENT_SECRET="$(cat .omnigent-descope/omnigent-client-secret)"
```

Or, without the registry, add the gateway to an agent directly
([`examples/agents/descope-assistant.yaml`](examples/agents/descope-assistant.yaml)):

```yaml
tools:
  descope:
    type: mcp
    url: http://localhost:8787/mcp
    headers:
      Authorization: Bearer ${DESCOPE_AGENT_TOKEN}
```

```bash
.venv/bin/omnigent-descope login
export DESCOPE_AGENT_TOKEN=$(.venv/bin/omnigent-descope token)
omnigent run examples/agents/descope-assistant.yaml
```

## Deploy

The gateway has to be reachable at a public HTTPS URL. Omnigent's server calls it, and users'
browsers return to its `/connect/done` page after granting consent. The only exception is
running everything on one machine with `localhost`.

```bash
cp deploy/gateway.env.example deploy/gateway.env   # project ID, management key, public URL
docker compose -f deploy/docker-compose.yml up -d --build
```

The image runs `omnigent-descope serve` as a non-root user on port 8787, reads
`connections.yaml` from `/config`, and has a health check on `/healthz`. The compose file
publishes it on `127.0.0.1:8787` only. Put your TLS-terminating reverse proxy or load balancer in
front of it.

Before you deploy:

- **Keep the URLs in step.** `GATEWAY_PUBLIC_URL` + `/mcp` must equal the Resource URL in
  `connections.yaml` (`resources.<id>.url`), which `provision` registers in Descope and writes to
  Omnigent's registry. Re-run `provision --apply` if you change it.
- **Set `DESCOPE_TOKEN_AUDIENCE`** to the `aud` your tokens carry, so tokens minted for other
  resources are rejected.
- **Keep the management key on the gateway only.** It lets the gateway read users' provider
  tokens. Store it in your platform's secret manager rather than in an env file in production.
- **Scale freely.** Descope stores every connection, so replicas share nothing. The one
  in-memory item is a pending URL elicitation (15 minutes). If the consent redirect lands on
  another replica, the connection still completes, but the client isn't notified and the user
  retries the call.

## Reference

### MCP tools

| Tool | Description |
| --- | --- |
| `list_connections` | Lists the configured connections and whether the user has connected each one |
| `call_api(connection, path, method, query, body, headers)` | Calls the provider API as the user. `path` is relative to the connection's `base_url`. Any `Authorization`, `Cookie` or API-key headers the agent sends are dropped. |
| `connect(connection)` | Starts consent for a connection (URL elicitation) |
| `disconnect(connection)` | Deletes the user's stored tokens in Descope |

### CLI

| Command | Purpose |
| --- | --- |
| `omnigent-descope serve` | Run the MCP gateway |
| `omnigent-descope check` | Check discovery, signing keys, the management key, and Outbound App IDs |
| `omnigent-descope provision [--apply]` | Create or update Descope Resources and the agentic client, and write Omnigent's registry |
| `omnigent-descope oidc-env --domain …` | Print Omnigent's SSO settings for Descope |
| `omnigent-descope login` / `token` | Sign an agent in from the terminal, and print a fresh access token |

### Gateway environment

| Variable | Required | Description |
| --- | --- | --- |
| `DESCOPE_PROJECT_ID` | ✅ | Descope project ID |
| `DESCOPE_MANAGEMENT_KEY` | ✅ | Management key with permission to read Outbound App tokens |
| `GATEWAY_PUBLIC_URL` | | Public URL of the gateway (default `http://localhost:8787`) |
| `CONNECTIONS_FILE` | | Path to the connections YAML (default `connections.yaml`) |
| `DESCOPE_TOKEN_AUDIENCE` | | Reject tokens whose `aud` isn't this value. Set it to the Resource URL. |
| `DESCOPE_AUTH_ISSUER` | | The Resource's own issuer, when per-Resource issuers are enabled |
| `DESCOPE_TOKEN_ISSUERS` | | Comma-separated list of accepted `iss` values, replacing the defaults |
| `GATEWAY_REQUIRED_SCOPES` | | Scopes every token must have |
| `GATEWAY_ENFORCE_CONNECTION_SCOPES` | | Require the `connections:<name>` scope for each call |
| `GATEWAY_MAX_RESPONSE_BYTES` | | Maximum response size returned to the agent (default 100000) |

### `connections.yaml`

```yaml
connections:
  gmail:
    app_id: gmail                       # Descope Outbound App ID
    base_url: https://gmail.googleapis.com/gmail/v1
    scopes: [https://mail.google.com/]
    level: user                         # or tenant
    default_headers: {}

omnigent:                               # used by `provision`
  public_url: https://agents.example.com
  issuer: project                       # or resource (per-Resource issuer)
  client_secret_env: DESCOPE_OMNIGENT_CLIENT_SECRET
  scopes: [openid, offline_access]

resources:
  descope-connections:                  # Omnigent registry service ID
    title: Descope Connections
    url: https://gateway.example.com/mcp
    connections: [gmail]
    request_connection_scopes: true     # needs a Descope access policy (see below)
```

## Security model

- **The agent never sees a provider token.** Tokens go from Descope to the gateway to the provider
  API, and responses are returned without them.
- **The user comes from the token, not from tool input.** The user whose credentials are used is
  always the verified token's `sub` (and `dct` for tenants).
- **Upstream calls stay on the configured host.** Paths are resolved against the connection's
  `https` base URL, absolute or host-changing paths are rejected, and redirects aren't followed.
  A prompt-injected agent can't send a token anywhere else.
- **Tokens are fully checked.** The gateway verifies the signature against the project's JWKS,
  requires a trusted `iss` and an `exp`, and checks `aud` and scopes when configured.
- **Users consent once per app.** Consent links are created with the user's own token, so a
  connection can't be bound to anyone else.
- **Secrets stay on the server side.** The management key lives only on the gateway. The agentic
  client secret is written to a 0600 file and never printed.

## Limitations

- **`connections:*` scopes need a Descope access policy.** Without one, Descope rejects them with
  `invalid_scope`. Set `request_connection_scopes: false` until a policy grants them.
- **Per-Resource issuers** (`issuer: resource`) depend on a Descope feature that may not be
  enabled in your project. The default, `issuer: project`, works everywhere.
- **Omnigent's MCP registry is a prototype**, and URL elicitation needs a client that declares
  `elicitation.url`.

## Project structure

```text
src/omnigent_descope/
├── gateway.py       # MCP server: tools, URL elicitation, /connect/done
├── auth.py          # Descope JWT verification (JWKS)
├── descope_api.py   # Connections, Resources and agentic clients API client
├── provision.py     # Descope Resources → Omnigent MCP registry
├── config.py        # Settings and connections.yaml
└── cli.py           # serve, check, provision, oidc-env, login, token
examples/
├── google-workspace.yaml          # Calendar, Gmail, Docs
└── agents/descope-assistant.yaml  # Omnigent agent using the gateway
deploy/
├── docker-compose.yml             # Gateway container
├── gateway.env.example            # Gateway settings for compose
└── omnigent-server.env.example    # Omnigent SSO settings
Dockerfile                         # Gateway image
```

## Development

```bash
uv venv && uv pip install -e '.[dev]'
.venv/bin/pytest
```

## License

[Apache-2.0](LICENSE)
