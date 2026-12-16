"""Verify Descope-issued bearer tokens presented by Omnigent agents."""

from __future__ import annotations

import asyncio
import logging

import jwt
from mcp.server.auth.provider import AccessToken

from .config import Settings

log = logging.getLogger(__name__)

ALGORITHMS = ["RS256", "RS384", "RS512", "PS256", "ES256", "ES384"]


def _scopes(claims: dict) -> list[str]:
    raw = claims.get("scope") or claims.get("scp") or claims.get("scopes") or []
    if isinstance(raw, str):
        return [s for s in raw.split() if s]
    return [str(s) for s in raw]


def tenant_of(claims: dict) -> str | None:
    """The tenant the token acts in: Descope's current-tenant claim, else its only tenant."""
    if claims.get("dct"):
        return str(claims["dct"])
    tenants = claims.get("tenants")
    if isinstance(tenants, dict) and len(tenants) == 1:
        return next(iter(tenants))
    return None


class DescopeTokenVerifier:
    """mcp TokenVerifier backed by the Descope project's JWKS."""

    def __init__(self, settings: Settings, jwks_client: jwt.PyJWKClient | None = None):
        self._s = settings
        # Descope's edge refuses Python's default urllib User-Agent (403), so send our own.
        self._jwks = jwks_client or jwt.PyJWKClient(
            settings.jwks_uri, cache_keys=True, lifespan=600, headers={"User-Agent": "omnigent-descope"})

    def decode(self, token: str) -> dict:
        key = self._jwks.get_signing_key_from_jwt(token).key
        options = {"require": ["exp", "sub", "iss"], "verify_aud": bool(self._s.token_audience)}
        claims = jwt.decode(
            token,
            key,
            algorithms=ALGORITHMS,
            audience=self._s.token_audience,
            options=options,
            leeway=30,
        )
        if claims["iss"] not in self._s.accepted_issuers:
            raise jwt.InvalidIssuerError(f"untrusted issuer {claims['iss']!r}")
        return claims

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            claims = await asyncio.to_thread(self.decode, token)
        except jwt.PyJWTError as exc:
            log.info("rejected bearer token: %s", exc)
            return None
        aud = claims.get("aud")
        return AccessToken(
            token=token,
            client_id=str(claims.get("azp") or claims.get("client_id") or (aud[0] if isinstance(aud, list) and aud else aud) or "descope"),
            scopes=_scopes(claims),
            expires_at=int(claims["exp"]),
            subject=str(claims["sub"]),
            claims=claims,
        )
