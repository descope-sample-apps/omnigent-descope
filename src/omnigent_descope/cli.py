"""omnigent-descope CLI.

  serve       run the Descope Connections MCP gateway
  login       sign in to Descope (OAuth code + PKCE) and store an agent token
  token       print a fresh agent access token (for ${DESCOPE_AGENT_TOKEN})
  oidc-env    print the Omnigent server env block for Descope SSO
  check       verify Descope config: discovery, management key, Connections
  provision   create/update Descope MCP Resources and write an Omnigent MCP registry
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.server
import json
import os
import secrets
import sys
import threading
import time
import webbrowser
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

DEFAULT_BASE = "https://api.descope.com"
TOKEN_FILE = Path(os.environ.get("OMNIGENT_DESCOPE_HOME", Path.home() / ".omnigent-descope")) / "token.json"


# ------------------------------------------------------------------ helpers
def _env(name: str, default: str | None = None) -> str:
    val = os.environ.get(name, default)
    if not val:
        sys.exit(f"error: set {name}")
    return val


def _discovery(base: str, project_id: str) -> dict:
    url = f"{base}/v1/apps/{project_id}/.well-known/openid-configuration"
    resp = httpx.get(url, timeout=10)
    resp.raise_for_status()
    data = resp.json()
    if not data.get("issuer"):
        sys.exit(f"error: no OIDC discovery document at {url} (check DESCOPE_PROJECT_ID)")
    return data


def _save(tok: dict) -> None:
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tok["obtained_at"] = int(time.time())
    fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(tok, f)


def _client_auth() -> tuple[dict, tuple[str, str] | None]:
    cid = _env("DESCOPE_AGENT_CLIENT_ID")
    secret = os.environ.get("DESCOPE_AGENT_CLIENT_SECRET")
    return ({"client_id": cid} if not secret else {}), ((cid, secret) if secret else None)


# -------------------------------------------------------------------- login
def cmd_login(args: argparse.Namespace) -> None:
    base = os.environ.get("DESCOPE_BASE_URL", DEFAULT_BASE).rstrip("/")
    disc = _discovery(base, _env("DESCOPE_PROJECT_ID"))
    client_id = _env("DESCOPE_AGENT_CLIENT_ID")
    redirect = f"http://127.0.0.1:{args.port}/callback"
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(24)
    scopes = args.scopes or os.environ.get("DESCOPE_AGENT_SCOPES", "openid offline_access")

    result: dict = {}
    done = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            q = parse_qs(urlsplit(self.path).query)
            if urlsplit(self.path).path != "/callback":
                self.send_response(404); self.end_headers(); return
            if q.get("state", [""])[0] != state:
                result["error"] = "state mismatch"
            elif "error" in q:
                result["error"] = q.get("error_description", q["error"])[0]
            else:
                result["code"] = q.get("code", [""])[0]
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            msg = "Signed in. You can close this tab." if "code" in result else f"Login failed: {result.get('error')}"
            self.wfile.write(f"<h2>{msg}</h2>".encode())
            done.set()

        def log_message(self, *_):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", args.port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    auth_url = disc["authorization_endpoint"] + "?" + urlencode({
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect,
        "scope": scopes,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })
    print(f"Opening browser to sign in with Descope...\n{auth_url}\n", file=sys.stderr)
    webbrowser.open(auth_url)
    if not done.wait(timeout=300):
        srv.shutdown(); sys.exit("error: timed out waiting for login")
    srv.shutdown()
    if "code" not in result:
        sys.exit(f"error: {result.get('error')}")

    body, basic = _client_auth()
    resp = httpx.post(disc["token_endpoint"], auth=basic, data=body | {
        "grant_type": "authorization_code",
        "code": result["code"],
        "redirect_uri": redirect,
        "code_verifier": verifier,
    }, timeout=15)
    if resp.status_code != 200:
        sys.exit(f"error: token exchange failed ({resp.status_code}): {resp.text[:300]}")
    _save(resp.json())
    print(f"Logged in. Token stored in {TOKEN_FILE}", file=sys.stderr)


# -------------------------------------------------------------------- token
def _expires_at(tok: dict) -> float:
    return tok.get("obtained_at", 0) + int(tok.get("expires_in", 0))


def cmd_token(args: argparse.Namespace) -> None:
    if not TOKEN_FILE.exists():
        sys.exit("error: not logged in; run `omnigent-descope login`")
    tok = json.loads(TOKEN_FILE.read_text())
    if _expires_at(tok) - time.time() < 120:
        if not tok.get("refresh_token"):
            sys.exit("error: token expired; run `omnigent-descope login`")
        base = os.environ.get("DESCOPE_BASE_URL", DEFAULT_BASE).rstrip("/")
        disc = _discovery(base, _env("DESCOPE_PROJECT_ID"))
        body, basic = _client_auth()
        resp = httpx.post(disc["token_endpoint"], auth=basic, data=body | {
            "grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
        }, timeout=15)
        if resp.status_code != 200:
            sys.exit(f"error: refresh failed ({resp.status_code}); run `omnigent-descope login`")
        new = resp.json()
        new.setdefault("refresh_token", tok["refresh_token"])
        _save(new)
        tok = new
    print(tok["access_token"])


# ----------------------------------------------------------------- oidc-env
def cmd_oidc_env(args: argparse.Namespace) -> None:
    project = _env("DESCOPE_PROJECT_ID")
    base = os.environ.get("DESCOPE_BASE_URL", DEFAULT_BASE).rstrip("/")
    resp = httpx.get(f"{base}/{project}/.well-known/openid-configuration", timeout=10)
    resp.raise_for_status()
    issuer = resp.json()["issuer"]
    client_id = args.client_id or "<Federated App client ID, printed by provision>"
    print(f"""# Omnigent server (deploy/docker/.env): employees sign in with a Descope Federated App
OMNIGENT_DOMAIN={args.domain}
OMNIGENT_OIDC_ISSUER={issuer}
OMNIGENT_OIDC_CLIENT_ID={client_id}
OMNIGENT_OIDC_CLIENT_SECRET=<contents of .omnigent-descope/omnigent-sign-in-secret>
OMNIGENT_OIDC_TOKEN_ENDPOINT_AUTH_METHOD=client_secret_post
# Descope ID tokens don't include auth_time yet, which Omnigent's re-auth check needs.
OMNIGENT_OIDC_REQUIRE_REAUTH=0""")


# -------------------------------------------------------------------- check
def cmd_check(args: argparse.Namespace) -> None:
    from .config import Settings

    s = Settings.from_env()
    ok = True
    disc = _discovery(s.descope_base_url, s.project_id)
    print(f"[ok] OIDC discovery: issuer {disc['issuer']}")
    jw = httpx.get(s.jwks_uri, timeout=10).json()
    print(f"[{'ok' if jw.get('keys') else 'FAIL'}] JWKS: {len(jw.get('keys') or [])} keys at {s.jwks_uri}")
    resp = httpx.get(
        f"{s.descope_base_url}/v1/mgmt/outbound/apps",
        headers={"Authorization": f"Bearer {s.project_id}:{s.management_key}"},
        timeout=10,
    )
    if resp.status_code != 200:
        print(f"[FAIL] management key: HTTP {resp.status_code} {resp.text[:200]}")
        sys.exit(1)
    apps = {a.get("id") for a in resp.json().get("apps") or []}
    print(f"[ok] management key; {len(apps)} Connections in project")
    for c in s.connections.values():
        found = c.app_id in apps
        ok &= found
        print(f"[{'ok' if found else 'FAIL'}] connection {c.name!r} -> Connection {c.app_id!r}")
    sys.exit(0 if ok else 1)


# ---------------------------------------------------------------- provision
def cmd_provision(args: argparse.Namespace) -> None:
    import asyncio

    from .descope_api import DescopeClient
    from .provision import (
        ensure_agentic_client, ensure_sign_in_app, load_plan, provision, render_registry, resolve_auth_servers,
    )

    plan = load_plan(args.file)
    base = os.environ.get("DESCOPE_BASE_URL", DEFAULT_BASE).rstrip("/")
    project = _env("DESCOPE_PROJECT_ID")
    client = DescopeClient(project, _env("DESCOPE_MANAGEMENT_KEY"), base)

    async def run():
        try:
            await provision(plan, client, apply=args.apply)
            await ensure_agentic_client(plan, client, project, base, apply=args.apply)
            await ensure_sign_in_app(plan, client, project, base, apply=args.apply)
            await resolve_auth_servers(plan, client)
        finally:
            await client.aclose()

    asyncio.run(run())
    for a in plan.actions:
        print(("" if args.apply else "[dry-run] ") + a, file=sys.stderr)
    Path(args.out).write_text(render_registry(plan, base))
    print(f"Wrote Omnigent MCP registry to {args.out}", file=sys.stderr)
    if plan.sign_in.get("client_id"):
        print("Sign-in settings: omnigent-descope oidc-env --domain <your Omnigent domain> "
              f"--client-id {plan.sign_in['client_id']}", file=sys.stderr)
    if not args.apply:
        print("Nothing changed in Descope. Re-run with --apply to create/update the Resources.", file=sys.stderr)


# -------------------------------------------------------------------- serve
def cmd_serve(args: argparse.Namespace) -> None:
    import uvicorn

    from .gateway import create_app

    uvicorn.run(create_app(), host=args.host, port=args.port, proxy_headers=True)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="omnigent-descope", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("serve"); sp.add_argument("--host", default="127.0.0.1"); sp.add_argument("--port", type=int, default=8787)
    sp.set_defaults(fn=cmd_serve)
    lp = sub.add_parser("login"); lp.add_argument("--port", type=int, default=8976); lp.add_argument("--scopes")
    lp.set_defaults(fn=cmd_login)
    sub.add_parser("token").set_defaults(fn=cmd_token)
    op = sub.add_parser("oidc-env"); op.add_argument("--domain", required=True); op.add_argument("--client-id")
    op.set_defaults(fn=cmd_oidc_env)
    sub.add_parser("check").set_defaults(fn=cmd_check)
    pp = sub.add_parser("provision", help="Descope MCP Resources -> Omnigent MCP registry")
    pp.add_argument("--file", default=os.environ.get("CONNECTIONS_FILE", "connections.yaml"))
    pp.add_argument("--out", default="omnigent-registry.yaml")
    pp.add_argument("--apply", action="store_true", help="actually create/update Resources in Descope")
    pp.set_defaults(fn=cmd_provision)
    args = p.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
