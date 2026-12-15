"""Settings, read from the environment and a connections YAML file."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import yaml


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Connection:
    """One third-party API the gateway can call on the user's (or tenant's) behalf.

    `app_id` is the Descope Outbound App ID; Descope holds the OAuth tokens.
    """

    name: str
    app_id: str
    base_url: str
    scopes: tuple[str, ...] = ()
    level: Literal["user", "tenant"] = "user"
    description: str = ""
    default_headers: dict[str, str] = field(default_factory=dict)
    auth_scheme: str = "Bearer"

    @staticmethod
    def from_dict(name: str, raw: dict) -> "Connection":
        if not isinstance(raw, dict):
            raise ConfigError(f"connection {name!r} must be a mapping")
        for key in ("app_id", "base_url"):
            if not raw.get(key):
                raise ConfigError(f"connection {name!r} is missing {key!r}")
        base_url = str(raw["base_url"]).rstrip("/")
        if not base_url.startswith("https://"):
            raise ConfigError(f"connection {name!r}: base_url must be https")
        level = raw.get("level", "user")
        if level not in ("user", "tenant"):
            raise ConfigError(f"connection {name!r}: level must be 'user' or 'tenant'")
        return Connection(
            name=name,
            app_id=str(raw["app_id"]),
            base_url=base_url,
            scopes=tuple(raw.get("scopes") or ()),
            level=level,
            description=str(raw.get("description", "")),
            default_headers={str(k): str(v) for k, v in (raw.get("default_headers") or {}).items()},
            auth_scheme=str(raw.get("auth_scheme", "Bearer")),
        )


def load_connections(path: str | Path) -> dict[str, Connection]:
    data = yaml.safe_load(Path(path).read_text()) or {}
    raw = data.get("connections") or {}
    if not isinstance(raw, dict) or not raw:
        raise ConfigError(f"{path}: no 'connections' defined")
    return {name: Connection.from_dict(name, spec) for name, spec in raw.items()}


@dataclass(frozen=True)
class Settings:
    project_id: str
    management_key: str
    public_url: str
    connections: dict[str, Connection]
    descope_base_url: str = "https://api.descope.com"
    token_issuers: tuple[str, ...] = ()
    auth_issuer: str | None = None  # the MCP Resource's own issuer (issuerType mcpServer)
    token_audience: str | None = None
    required_scopes: tuple[str, ...] = ()
    max_response_bytes: int = 100_000
    enforce_connection_scopes: bool = False

    @property
    def apps_issuer(self) -> str:
        """Issuer of Descope agentic client (agent) tokens."""
        return f"{self.descope_base_url}/v1/apps/{self.project_id}"

    @property
    def jwks_uri(self) -> str:
        return f"{self.descope_base_url}/{self.project_id}/.well-known/jwks.json"

    @property
    def issuer(self) -> str:
        """Authorization server advertised in the gateway's protected-resource metadata."""
        return self.auth_issuer or self.apps_issuer

    @property
    def accepted_issuers(self) -> tuple[str, ...]:
        if self.token_issuers:
            return self.token_issuers
        # Resource issuer, agentic client tokens, project session tokens (new and legacy formats).
        return (
            *((self.auth_issuer,) if self.auth_issuer else ()),
            self.apps_issuer,
            f"{self.descope_base_url}/{self.project_id}",
            self.project_id,
        )

    @property
    def mcp_url(self) -> str:
        return f"{self.public_url}/mcp"

    @staticmethod
    def from_env(env: dict[str, str] | None = None) -> "Settings":
        env = dict(os.environ if env is None else env)

        def need(key: str) -> str:
            val = env.get(key, "").strip()
            if not val:
                raise ConfigError(f"missing environment variable {key}")
            return val

        def csv(key: str) -> tuple[str, ...]:
            return tuple(s.strip() for s in env.get(key, "").split(",") if s.strip())

        return Settings(
            project_id=need("DESCOPE_PROJECT_ID"),
            management_key=need("DESCOPE_MANAGEMENT_KEY"),
            public_url=env.get("GATEWAY_PUBLIC_URL", "http://localhost:8787").rstrip("/"),
            connections=load_connections(env.get("CONNECTIONS_FILE", "connections.yaml")),
            descope_base_url=env.get("DESCOPE_BASE_URL", "https://api.descope.com").rstrip("/"),
            token_issuers=csv("DESCOPE_TOKEN_ISSUERS"),
            auth_issuer=env.get("DESCOPE_AUTH_ISSUER") or None,
            token_audience=env.get("DESCOPE_TOKEN_AUDIENCE") or None,
            required_scopes=csv("GATEWAY_REQUIRED_SCOPES"),
            max_response_bytes=int(env.get("GATEWAY_MAX_RESPONSE_BYTES", "100000")),
            enforce_connection_scopes=env.get("GATEWAY_ENFORCE_CONNECTION_SCOPES", "").lower() in ("1", "true", "yes"),
        )
