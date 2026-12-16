"""Minimal async client for the Descope Connections management API.

"""

from __future__ import annotations

from dataclasses import dataclass

import httpx


class DescopeError(RuntimeError):
    def __init__(self, status: int, message: str, code: str | None = None):
        super().__init__(f"Descope API {status}: {message}")
        self.status = status
        self.code = code
        self.message = message


class TokenUnavailable(DescopeError):
    """No usable token is stored for this user/tenant (not connected, revoked or missing scopes)."""


@dataclass(frozen=True)
class ConnectionToken:
    access_token: str
    expires_at: int | None
    scopes: tuple[str, ...]


class DescopeClient:
    def __init__(
        self,
        project_id: str,
        management_key: str,
        base_url: str = "https://api.descope.com",
        http: httpx.AsyncClient | None = None,
    ):
        self._project_id = project_id
        self._auth = f"Bearer {project_id}:{management_key}"
        self._base = base_url.rstrip("/")
        self._http = http or httpx.AsyncClient(timeout=15)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _request(self, method: str, path: str, **kw) -> dict:
        resp = await self._http.request(
            method, f"{self._base}{path}", headers={"Authorization": self._auth}, **kw
        )
        if resp.is_success:
            return resp.json() if resp.content else {}
        try:
            body = resp.json()
        except ValueError:
            body = {}
        message = body.get("errorDescription") or body.get("errorMessage") or resp.text[:200]
        code = body.get("errorCode")
        # 401/403 mean the management key is wrong; anything else on a token fetch
        # means Descope has no usable token for this principal.
        if resp.status_code in (401, 403) or not path.startswith("/v1/mgmt/outbound/app/"):
            raise DescopeError(resp.status_code, message, code)
        raise TokenUnavailable(resp.status_code, message, code)

    @staticmethod
    def _token(data: dict) -> ConnectionToken:
        tok = data.get("token") or {}
        if not tok.get("accessToken"):
            raise TokenUnavailable(404, "no access token stored")
        return ConnectionToken(
            access_token=tok["accessToken"],
            expires_at=tok.get("accessTokenExpiry"),
            scopes=tuple(tok.get("scopes") or ()),
        )

    async def fetch_user_token(
        self, app_id: str, user_id: str, scopes: list[str] | tuple[str, ...] = (), tenant_id: str | None = None
    ) -> ConnectionToken:
        """Get a valid (auto-refreshed) access token for a user's connection."""
        body: dict = {"appId": app_id, "userId": user_id, "options": {"withRefreshToken": False}}
        if tenant_id:
            body["tenantId"] = tenant_id
        if scopes:
            body["scopes"] = list(scopes)
            data = await self._request("POST", "/v1/mgmt/outbound/app/user/token", json=body)
        else:
            data = await self._request("POST", "/v1/mgmt/outbound/app/user/token/latest", json=body)
        return self._token(data)

    async def fetch_tenant_token(
        self, app_id: str, tenant_id: str, scopes: list[str] | tuple[str, ...] = ()
    ) -> ConnectionToken:
        body: dict = {"appId": app_id, "tenantId": tenant_id, "options": {"withRefreshToken": False}}
        if scopes:
            body["scopes"] = list(scopes)
            data = await self._request("POST", "/v1/mgmt/outbound/app/tenant/token", json=body)
        else:
            data = await self._request("POST", "/v1/mgmt/outbound/app/tenant/token/latest", json=body)
        return self._token(data)

    async def connect_url(
        self,
        app_id: str,
        user_access_token: str,
        redirect_url: str,
        scopes: list[str] | tuple[str, ...] = (),
        tenant_id: str | None = None,
    ) -> str:
        """Mint a Descope-hosted consent URL for the user who owns `user_access_token`.

        Authorized with the user's own Descope access token (not the management key),
        so the stored connection is bound to that user.
        """
        options: dict = {"redirectUrl": redirect_url}
        if scopes:
            options["scopes"] = list(scopes)
        body: dict = {"appId": app_id, "options": options}
        if tenant_id:
            body["tenantId"] = tenant_id
        resp = await self._http.post(
            f"{self._base}/v1/mgmt/outbound/app/connect",
            json=body,
            headers={"Authorization": f"Bearer {self._project_id}:{user_access_token}"},
        )
        if not resp.is_success:
            try:
                err = resp.json()
            except ValueError:
                err = {}
            raise DescopeError(
                resp.status_code,
                err.get("errorDescription") or err.get("errorMessage") or resp.text[:200],
                err.get("errorCode"),
            )
        url = resp.json().get("url")
        if not url:
            raise DescopeError(resp.status_code, "connect response had no url")
        return url

    async def apps_with_user_token(self, user_id: str, tenant_id: str | None = None) -> list[str]:
        params = {"userId": user_id}
        if tenant_id:
            params["tenantId"] = tenant_id
        data = await self._request("GET", "/v1/mgmt/outbound/apps-with-user-token", params=params)
        return list(data.get("appIds") or [])

    async def delete_user_tokens(self, app_id: str, user_id: str) -> None:
        await self._request(
            "DELETE", "/v1/mgmt/outbound/user/tokens", params={"appId": app_id, "userId": user_id}
        )

    # ---- Resources (MCP servers in the Agentic Identity Hub)
    async def list_resources(self) -> list[dict]:
        return (await self.load_resources())[0]

    async def load_resources(self) -> tuple[list[dict], dict[str, dict]]:
        """Resources plus Descope's per-resource discovery map: {resourceId: {issuer, discoveryUrl}}."""
        data = await self._request("GET", "/v1/mgmt/resources/load")
        return list(data.get("resources") or []), dict(data.get("discovery") or {})

    def agentic_discovery_url(self, resource_id: str) -> str:
        """Discovery document of a Resource with its own issuer (issuerType "mcpServer")."""
        return f"{self._base}/v1/apps/agentic/{self._project_id}/{resource_id}/.well-known/openid-configuration"

    async def get_json(self, url: str) -> dict:
        resp = await self._http.get(url)
        resp.raise_for_status()
        return resp.json()

    async def create_resource(self, resource: dict) -> dict:
        return (await self._request("POST", "/v1/mgmt/resource/create", json=resource)).get("resource") or {}

    async def update_resource(self, resource: dict) -> dict:
        """Replaces the whole resource; `resource` must carry `id` and the loaded `version`."""
        return (await self._request("POST", "/v1/mgmt/resource/update", json={"resource": resource})).get("resource") or {}

    # ---- Agentic clients (OAuth clients such as the Omnigent server)
    async def list_agentic_clients(self) -> list[dict]:
        data = await self._request("GET", "/v1/mgmt/thirdparty/apps/load")
        return list(data.get("apps") or [])

    async def create_agentic_client(self, app: dict) -> dict:
        """Returns {"id": ..., "cleartext": <client secret>}."""
        return await self._request("POST", "/v1/mgmt/thirdparty/app/create", json=app)

    async def load_agentic_client(self, app_id: str) -> dict:
        data = await self._request("GET", "/v1/mgmt/thirdparty/app/load", params={"id": app_id})
        return data.get("app") or data

    # ---- Roles and access policies (which users' agents may get which scopes)
    async def list_roles(self) -> list[dict]:
        return list((await self._request("GET", "/v1/mgmt/role/all")).get("roles") or [])

    async def create_role(self, name: str, description: str = "") -> None:
        await self._request("POST", "/v1/mgmt/role/create", json={"name": name, "description": description})

    async def search_policy_rules(self) -> list[dict]:
        data = await self._request("POST", "/v1/mgmt/policies/rule/search", json={})
        return list(data.get("policyRules") or [])

    async def create_policy_rule(self, rule: dict) -> dict:
        return (await self._request("POST", "/v1/mgmt/policies/rule/create", json={"policyRule": rule})).get("policyRule") or {}

    async def update_policy_rule(self, rule: dict) -> dict:
        """Replaces the whole rule; `rule` must carry `id` and the loaded `version`."""
        return (await self._request("POST", "/v1/mgmt/policies/rule/update", json={"policyRule": rule})).get("policyRule") or {}

    # ---- Federated Apps (OIDC sign-in apps, e.g. employee sign-in to Omnigent)
    async def list_federated_apps(self) -> list[dict]:
        data = await self._request("GET", "/v1/mgmt/sso/idp/apps/load")
        return list(data.get("apps") or [])

    async def create_oidc_federated_app(self, app: dict) -> dict:
        """Returns {"id": ...}."""
        return await self._request("POST", "/v1/mgmt/sso/idp/app/oidc/create", json=app)

    async def load_federated_app(self, app_id: str) -> dict:
        return await self._request("GET", "/v1/mgmt/sso/idp/app/load", params={"id": app_id})

    async def federated_app_secret(self, app_id: str) -> str:
        data = await self._request("GET", "/v1/mgmt/sso/idp/app/secret", params={"id": app_id})
        return str(data.get("cleartext") or "")

    async def list_connection_apps(self) -> list[dict]:
        data = await self._request("GET", "/v1/mgmt/outbound/apps")
        return list(data.get("apps") or [])
