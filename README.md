<div align="center">

# Omnigent × Descope

**Sign in to [Omnigent](https://omnigent.ai) with Descope, and give its agents secure access to Google, GitHub, Slack and more through Descope Connections**

[![License: Apache-2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776AB.svg?logo=python&logoColor=white)](pyproject.toml)
[![MCP](https://img.shields.io/badge/MCP-Streamable_HTTP-000000.svg)](https://modelcontextprotocol.io)
[![Descope](https://img.shields.io/badge/Descope-Agentic_Identity_Hub-6C47FF.svg)](https://docs.descope.com/agentic-identity-hub)

[Overview](#overview) · [How it works](#how-it-works) · [Add services](#add-apis-and-mcp-servers) · [Quickstart](#quickstart) · [Deploy](#deploy) · [Reference](#reference) · [Security](#security)

</div>

## Overview

[Omnigent](https://omnigent.ai) runs coding and custom agents (Claude Code, Codex and others) behind one server. This project makes [Descope](https://docs.descope.com/agentic-identity-hub) the identity layer for it:

| What | How |
| --- | --- |
| **Employee sign-in** | Omnigent's SSO uses a Descope Federated App, which can federate to your existing identity provider (Okta, Entra ID, Google Workspace, any SAML or OIDC) |
| **Agent identity** | Every agent call carries a Descope token for the user it acts for |
| **Third-party access** | [Connections](https://docs.descope.com/agentic-identity-hub/core-components/connections) store each user's Google, GitHub or Slack tokens. Agents never see them. |
| **Connecting accounts** | Users connect from a link the agent shows them, or ahead of time in the Descope [Admin Portal](#connect-accounts-from-the-admin-portal) |
| **Adding services** | New APIs become Connections and new MCP servers become MCP Resources, each [added in a few lines](#add-apis-and-mcp-servers) |

## How it works

```mermaid
flowchart TB
    user(["👤 Employee"])

    subgraph omni["Omnigent server"]
        direction LR
        sso["SSO"]
        reg["MCP registry gateway<br/>holds each user's Descope token"]
    end

    agent["Agent<br/>Claude Code · Codex · …"]

    subgraph gw["omnigent-descope gateway (Descope MCP Resource)"]
        mcp["/mcp<br/>list_connections · call_api · connect · disconnect"]
    end

    subgraph descope["Descope"]
        direction LR
        as["Authorization server<br/>signs users in · issues Descope tokens"]
        vault["Connections<br/>each user's third-party tokens"]
    end

    apis[("Google · GitHub · Slack · …")]

    user -- "1 · sign in" --> sso
    sso -- "employee signs in" --> as
    reg -. "gets each user's Descope token" .-> as
    agent -- "2 · tool call" --> reg
    reg -- "3 · tool call + Descope token" --> mcp
    mcp -- "4 · get user's token" --> vault
    mcp -- "5 · call API" --> apis
    user -. "connect account" .-> vault
```

- **You run the gateway** (`omnigent-descope serve`). Omnigent doesn't start it; it calls it as a remote MCP server.
- **Omnigent's registry gateway** keeps each user's Descope token and forwards agent tool calls to our gateway. The token never reaches the agent or its sandbox.
- **Our gateway** is registered in Descope as an **MCP Resource**. It checks the Descope token, gets the user's token from Connections, and calls the API.
- **Descope** keeps every third-party token and refreshes it. The gateway stores nothing.

### 1. Employees sign in

Employees sign in to Omnigent through a Descope [Federated App](https://docs.descope.com/sso-integrations) (OIDC), like any other company app. `provision` creates it, and `omnigent-descope oidc-env` prints Omnigent's settings for it. Agents use a separate agentic client (step 2).

To use the identity provider you already have, create a [tenant](https://docs.descope.com/management/tenant-management) for your company, [set up SSO](https://docs.descope.com/sso) on it, and map your email domain. Employees then sign in with their work account, and Omnigent needs no extra setup.

```mermaid
sequenceDiagram
    autonumber
    actor U as Employee
    participant O as Omnigent
    participant D as Descope
    participant I as Your IdP (Okta, Entra ID…)

    U->>O: Open Omnigent
    O->>D: Sign-in request (openid email profile)
    alt Email domain has SSO
        D->>I: Redirect
        U->>I: Sign in with work account
        I-->>D: Signed-in user
    else Everyone else
        U->>D: Passkey, one-time code, social…
    end
    D-->>O: ID token with email
    O-->>U: Signed in
```

> [!IMPORTANT]
> Set `OMNIGENT_OIDC_REQUIRE_REAUTH=0`. Descope ID tokens don't include `auth_time` yet, and Omnigent's re-authentication check needs it.

### 2. Agents get a Descope token

Each user connects the "Descope Connections" service in Omnigent once. Omnigent stores and refreshes the token, and attaches it to every tool call.

```mermaid
sequenceDiagram
    autonumber
    actor U as Employee
    participant O as Omnigent
    participant D as Descope
    participant A as Agent
    participant G as omnigent-descope

    U->>O: Connect "Descope Connections"
    O->>D: Authorize (resource = gateway URL)
    U->>D: Sign in and approve
    D-->>O: Access token + refresh token
    A->>O: Tool call
    O->>G: Tool call + Descope token
    G->>G: Check signature, issuer, expiry, audience
    G-->>O: Result
    O-->>A: Result
```

**Other MCP clients** (Claude, VS Code, Cursor…) can connect to the gateway or your internal MCP servers directly. Each needs an agentic client in Descope, created in one of two ways:

- **Manually**, in the Console or by `provision`. This is how the Omnigent client is created.
- **Automatically, with CIMD** (Client ID Metadata Documents). Turn on **Enable CIMD** under Project Settings → OIDC → Client Registration, and approve the domains clients may come from. Clients then register themselves the first time they connect. See [Client registration methods](https://docs.descope.com/agentic-identity-hub/core-components/mcp-servers/registration-methods).

The gateway and the example internal server already tell clients to sign in with Descope, so no change is needed on the server side. For a script or local agent, `omnigent-descope login` and `omnigent-descope token` give you a token to pass in the `Authorization` header ([example](examples/agents/descope-assistant.yaml)).

### 3. Agents call third-party APIs

The agent asks the gateway to make the call. The gateway gets the user's token from Connections and sends the request only to that connection's configured URL.

```mermaid
sequenceDiagram
    autonumber
    participant A as Agent (via Omnigent)
    participant G as omnigent-descope
    participant D as Descope Connections
    participant P as Gmail API

    A->>G: call_api(connection: "gmail", path: "/users/me/messages")
    G->>G: User = token's sub
    G->>D: Get this user's Gmail token
    D-->>G: Token (refreshed if needed)
    G->>P: GET /users/me/messages with the token
    P-->>G: Messages
    G-->>A: Messages (never the token)
```

Shared company accounts work the same way with tenant-level connections (`level: tenant`).

### 4. Users connect their accounts

If a user hasn't connected an account yet, the gateway asks Descope for a connect link, created with the user's own token so the account can only be linked to them.

- **In Omnigent**, the agent shows the link. After the user approves, they retry.
- **In MCP clients that support [URL elicitation](https://modelcontextprotocol.io/specification/2025-11-25/client/elicitation)**, the client opens the link itself and is told when it's done.

```mermaid
sequenceDiagram
    autonumber
    actor U as Employee
    participant C as Agent or MCP client
    participant G as omnigent-descope
    participant D as Descope Connections
    participant P as Google

    C->>G: call_api(connection: "gmail")
    G->>D: Get this user's Gmail token
    D-->>G: Not connected
    G->>D: Create a connect link for this user
    D-->>G: Link
    G-->>C: "Connect Gmail" + link
    C->>U: Show or open the link
    U->>P: Approve access
    P-->>D: Token saved to Connections
    C->>G: Retry → succeeds
```

#### Connect accounts from the Admin Portal

Employees can also connect accounts before an agent needs them. In the Descope Console, open [Widgets → Admin Portal](https://docs.descope.com/widgets/admin-portal), add the [Connections widget](https://docs.descope.com/widgets/users) to the portal, and share the portal link. Employees see every Connection available to them and connect each one in a click. See [Storing connection tokens](https://docs.descope.com/agentic-identity-hub/core-components/connections/storing-connections).

The widget shows each user's tenant's Connections, so users need to belong to a tenant.

### 5. One-command setup

`omnigent-descope provision --apply` reads `connections.yaml` and:

```mermaid
sequenceDiagram
    autonumber
    actor Dev as You
    participant CLI as omnigent-descope provision
    participant D as Descope
    participant F as Files

    Dev->>CLI: provision --apply
    CLI->>D: Create or update the MCP Resource for the gateway
    CLI->>D: Create the "Omnigent" agentic client, for agents (if missing)
    CLI->>D: Create the "Omnigent" Federated App, for sign-in (if missing)
    D-->>CLI: Client secrets
    CLI->>F: Save secrets (owner-only files)
    CLI->>F: Write omnigent-registry.yaml
```

Each connection becomes a scope on the Resource, for example `connections:gmail`.

## Add APIs and MCP servers

Adding a service is a Console step, a few lines in `connections.yaml`, and `provision --apply`.

| To add | In Descope | In `connections.yaml` | What agents get |
| --- | --- | --- | --- |
| **A third-party API** (Slack, Jira, HubSpot…) | [Create a Connection](https://docs.descope.com/agentic-identity-hub/core-components/connections/create-connections) | An entry under `connections`, added to the gateway's `resources.<id>.connections` | `call_api` with that connection. Users connect once. |
| **Your own MCP server** | An [MCP Resource](https://docs.descope.com/agentic-identity-hub/core-components/mcp-servers) for its URL (`provision` creates it). The server checks Descope tokens ([example](#build-an-internal-mcp-server)). | An entry under `resources` with its `url` and `tools` | The server's own tools, signed in with Descope |

```yaml
connections:
  slack:                                 # 1. a third-party API
    app_id: slack                        # Connection ID in Descope
    base_url: https://slack.com/api
    scopes: [chat:write, channels:read]

resources:
  descope-connections:
    url: https://gateway.example.com/mcp
    connections: [gmail, slack]          # adds the connections:slack scope

  internal-handbook:                     # 2. your own MCP server
    title: Company Handbook
    url: https://handbook-mcp.example.com/mcp
    tools: [whoami, search_pages, get_page]
```

Then run `omnigent-descope provision --apply`. If the Omnigent client needs a new redirect URI, `provision` tells you which one to add.

### Build an internal MCP server

[`examples/internal-mcp-server/server.py`](examples/internal-mcp-server/server.py) is a small company-handbook MCP server protected by Descope. It:

- accepts only Descope tokens, checked against your project's signing keys
- tells MCP clients to sign in with Descope (protected-resource metadata)
- knows which user and tenant is calling, from the token

```bash
DESCOPE_PROJECT_ID=P... \
SERVER_PUBLIC_URL=https://handbook-mcp.example.com \
DESCOPE_TOKEN_AUDIENCE=https://handbook-mcp.example.com/mcp \
  .venv/bin/python examples/internal-mcp-server/server.py
```

Then add it under `resources` (as above) and run `provision --apply`. Copy the file and replace the tools with your own. To build a server in another language, see Descope's [MCP SDKs](https://docs.descope.com/mcp/sdks).

**No token exchange needed.** Omnigent connects to each MCP server separately and asks Descope for a token meant for that server's URL. Each server gets its own token, and a token for one server is rejected by another (set `DESCOPE_TOKEN_AUDIENCE`). Users approve each server once. If they're already signed in to Descope, it's one click, or none if you turn off the consent screen on the agentic client.

**What this means in Descope**

- **Omnigent is a Federated App** for employee sign-in, next to your other company apps.
- **Every API credential lives in Connections.** You can see, revoke and audit each user's access in one place, and employees can manage it themselves in the [Admin Portal](#connect-accounts-from-the-admin-portal).
- **Every MCP server is an MCP Resource.** Each one has its own URL, scopes and access policy in Descope.
- **Agentic clients are the agents' identities.** Omnigent's is created by `provision` and gets a separate token for each service. Other clients, such as Claude or VS Code, can register themselves with CIMD.

A third-party MCP server that runs its own sign-in can also go straight into Omnigent's registry with `auth: oauth`. Its tokens then stay in Omnigent rather than Descope, so they don't appear in Connections or the Admin Portal.

## Quickstart

**You need:** Python 3.12+ and [uv](https://docs.astral.sh/uv/), a Descope project with at least one [Connection](https://docs.descope.com/agentic-identity-hub/core-components/connections), a [management key](https://docs.descope.com/management/management-keys), and an [Omnigent](https://omnigent.ai/docs) server.

```bash
# 1. Install
git clone https://github.com/descope-sample-apps/omnigent-descope.git
cd omnigent-descope
uv venv && uv pip install -e '.[dev]'

# 2. Configure: set DESCOPE_PROJECT_ID and DESCOPE_MANAGEMENT_KEY in .env,
#    and set each connection's app_id to its Connection ID in Descope
cp .env.example .env
cp connections.example.yaml connections.yaml   # or examples/google-workspace.yaml
set -a; source .env; set +a
.venv/bin/omnigent-descope check

# 3. Register in Descope and write Omnigent's registry
.venv/bin/omnigent-descope provision           # preview
.venv/bin/omnigent-descope provision --apply

# 4. Run the gateway
.venv/bin/omnigent-descope serve --host 0.0.0.0 --port 8787
```

Then, on the Omnigent server:

```bash
.venv/bin/omnigent-descope oidc-env --domain agents.example.com --client-id <from provision> >> deploy/docker/.env   # sign-in
export OMNIGENT_MCP_REGISTRY=$PWD/omnigent-registry.yaml                               # tools
export DESCOPE_OMNIGENT_CLIENT_SECRET="$(cat .omnigent-descope/omnigent-client-secret)"
```

## Deploy

The gateway needs a public HTTPS URL, because Omnigent calls it and users' browsers return to it after connecting an account.

```bash
cp deploy/gateway.env.example deploy/gateway.env   # project ID, management key, public URL
docker compose -f deploy/docker-compose.yml up -d --build
```

The container listens on `127.0.0.1:8787`. Put your HTTPS proxy in front of it.

- `GATEWAY_PUBLIC_URL` + `/mcp` must match the Resource URL in `connections.yaml`. Re-run `provision --apply` if it changes.
- Set `DESCOPE_TOKEN_AUDIENCE` to reject tokens issued for anything else.
- Keep the management key in a secret manager. Only the gateway needs it.
- Run as many copies as you like. Descope holds all state.

## Reference

### MCP tools

| Tool | What it does |
| --- | --- |
| `list_connections` | Lists connections and which ones the user has connected |
| `call_api(connection, path, method, query, body, headers)` | Calls the API as the user. `path` is relative to the connection's `base_url`. |
| `connect(connection)` | Returns a link to connect an account |
| `disconnect(connection)` | Removes the user's stored token |

### CLI

| Command | What it does |
| --- | --- |
| `serve` | Runs the gateway |
| `check` | Checks your project ID, management key and Connection IDs |
| `provision [--apply]` | Registers the Resource, the agentic client and the sign-in Federated App, and writes Omnigent's registry |
| `oidc-env --domain … --client-id …` | Prints Omnigent's sign-in settings |
| `login` / `token` | Signs a local agent in, and prints a fresh token |

### Environment

| Variable | Required | What it does |
| --- | --- | --- |
| `DESCOPE_PROJECT_ID` | ✅ | Your Descope project |
| `DESCOPE_MANAGEMENT_KEY` | ✅ | Lets the gateway read users' Connection tokens |
| `GATEWAY_PUBLIC_URL` | | Gateway URL (default `http://localhost:8787`) |
| `CONNECTIONS_FILE` | | Connections file (default `connections.yaml`) |
| `DESCOPE_TOKEN_AUDIENCE` | | Only accept tokens for this audience |
| `GATEWAY_ENFORCE_CONNECTION_SCOPES` | | Require the `connections:<name>` scope for each call |
| `GATEWAY_REQUIRED_SCOPES` | | Scopes every token must have |
| `DESCOPE_AUTH_ISSUER`, `DESCOPE_TOKEN_ISSUERS` | | Override accepted token issuers |
| `GATEWAY_MAX_RESPONSE_BYTES` | | Largest response returned to the agent (default 100000) |

### `connections.yaml`

```yaml
connections:
  gmail:
    app_id: gmail                    # Connection ID in Descope
    base_url: https://gmail.googleapis.com/gmail/v1
    scopes: [https://mail.google.com/]
    level: user                      # or tenant, for shared company accounts

omnigent:                            # used by provision
  public_url: https://agents.example.com
  client_secret_env: DESCOPE_OMNIGENT_CLIENT_SECRET

resources:
  descope-connections:               # service ID in Omnigent's registry
    title: Descope Connections
    url: https://gateway.example.com/mcp
    connections: [gmail]
    request_connection_scopes: true  # needs a Descope access policy
```

## Security

- **Agents never see third-party tokens.** They go from Descope to the gateway to the API, and are stripped from results.
- **The user comes from the verified token,** never from tool input.
- **Calls stay on the configured host.** Paths can't change the host, and redirects aren't followed, so a prompt-injected agent can't send a token elsewhere.
- **Connect links are tied to the user** who asked for them.
- **Secrets stay on the server.** The management key lives only on the gateway, and the client secret is saved to an owner-only file.

## Good to know

- `connections:*` scopes need a Descope access policy. Until you add one, set `request_connection_scopes: false`.
- Omnigent shows connect links as text today. Clients with URL elicitation open them automatically.

## Project structure

```text
src/omnigent_descope/
├── gateway.py      # MCP tools and connect flow
├── auth.py         # Descope token checks
├── descope_api.py  # Descope API client
├── provision.py    # Descope Resource → Omnigent registry
├── config.py       # Settings and connections.yaml
└── cli.py          # Commands
examples/           # Google Workspace config, sample agent, internal MCP server
deploy/             # Docker Compose and env examples
Dockerfile
```

## Development

```bash
uv venv && uv pip install -e '.[dev]'
.venv/bin/pytest
```

## License

[Apache-2.0](LICENSE)
