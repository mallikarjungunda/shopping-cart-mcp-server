"""In-memory OAuth 2.1 authorization server, a stand-in for the Spring Authorization Server.

DEMO ONLY. It lets connector-style clients (Claude.ai, Claude Desktop, Claude Code's
/mcp sign-in, MCP Inspector) log a demo user in and obtain an access token for the
MCP server. It supports what those clients need and nothing more:

* authorization-server metadata (RFC 8414) and a JWKS endpoint
* dynamic client registration (RFC 7591)
* authorization code flow with mandatory PKCE (S256)
* rotating refresh tokens

Everything lives in memory, so clients and sessions are lost on restart. Access
tokens are RS256 JWTs signed with the key from `shopping-cart-devtoken keys`, so
the MCP server accepts them with AUTH_MODE=dev (same key file) or AUTH_MODE=jwks
(JWKS_URI=<issuer>/oauth2/jwks).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import os
import secrets
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit, urlunsplit

import jwt
from cryptography.hazmat.primitives import serialization
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from .devtools import ALL_SCOPES

PENDING_TTL = 600          # seconds a login page stays valid
CODE_TTL = 60              # seconds an authorization code stays valid
REFRESH_TTL = 8 * 3600     # seconds a refresh token stays valid
MAX_CLIENTS = 500
MAX_PENDING = 1000
MAX_ATTEMPTS = 5           # wrong passwords allowed per login page
LOCK_FAILURES = 10         # wrong passwords per user before a temporary lock
LOCK_WINDOW = 300
AUTH_METHODS = ("none", "client_secret_post", "client_secret_basic")
LOOPBACK = {"localhost", "127.0.0.1", "::1"}
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
PAGE_HEADERS = {**NO_STORE, "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"}


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def valid_redirect_uri(uri: str) -> bool:
    """https anywhere, plain http only on this machine; no fragments or other schemes."""
    try:
        p = urlsplit(uri)
    except ValueError:
        return False
    if p.fragment or not p.hostname or len(uri) > 500:
        return False
    return p.scheme == "https" or (p.scheme == "http" and p.hostname in LOOPBACK)


def _with_params(uri: str, **params: str | None) -> str:
    p = urlsplit(uri)
    query = parse_qsl(p.query, keep_blank_values=True) + [(k, v) for k, v in params.items() if v is not None]
    return urlunsplit(p._replace(query=urlencode(query)))


def _redirect(uri: str, **params: str | None) -> RedirectResponse:
    return RedirectResponse(_with_params(uri, **params), status_code=302, headers=NO_STORE)


def _oauth_error(error: str, description: str, status: int = 400) -> JSONResponse:
    headers = dict(NO_STORE)
    if status == 401:
        headers["WWW-Authenticate"] = 'Basic realm="token"'
    return JSONResponse({"error": error, "error_description": description}, status_code=status, headers=headers)


_STYLE = """body{font-family:system-ui,sans-serif;background:#f4f5f7;color:#1c1e21;margin:0;padding:16px}
main{max-width:380px;margin:8vh auto;background:#fff;border-radius:12px;padding:28px;box-shadow:0 2px 12px rgba(0,0,0,.08)}
h1{font-size:20px;margin:0 0 6px}p{margin:6px 0 14px;font-size:14px;line-height:1.45}
label{display:block;font-size:13px;font-weight:600;margin:12px 0 4px}
input{width:100%;box-sizing:border-box;padding:10px;border:1px solid #c5c8ce;border-radius:8px;font-size:15px}
ul{margin:4px 0 8px;padding-left:20px;font-size:14px}.row{display:flex;gap:10px;margin-top:20px}
button{flex:1;padding:11px;border-radius:8px;border:1px solid #c5c8ce;background:#fff;font-size:15px;cursor:pointer}
button.go{background:#1a56db;border-color:#1a56db;color:#fff;font-weight:600}
.err{background:#fde8e8;color:#9b1c1c;padding:10px;border-radius:8px}.demo{color:#6b7280;font-size:12px;margin-top:18px}"""

_SCOPE_TEXT = {"cart:read": "See your cart", "cart:write": "Change your cart",
               "orders:read": "See your orders", "orders:write": "Place orders for you"}


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    doc = (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
           f'<meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(title)}</title>'
           f"<style>{_STYLE}</style></head><body><main>{body}"
           f'<p class="demo">Demo authorization server. Not for real accounts.</p></main></body></html>')
    return HTMLResponse(doc, status_code=status, headers=PAGE_HEADERS)


def _error_page(message: str, status: int = 400) -> HTMLResponse:
    return _page("Sign-in problem", f'<h1>Sign-in problem</h1><p class="err">{html.escape(message)}</p>', status)


def _login_page(request_id: str, client_name: str, scopes: list[str], error: str = "", status: int = 200) -> HTMLResponse:
    items = "".join(f"<li>{html.escape(_SCOPE_TEXT.get(s, s))}</li>" for s in scopes)
    err = f'<p class="err">{html.escape(error)}</p>' if error else ""
    body = (f"<h1>Sign in to Shopping Cart</h1><p><strong>{html.escape(client_name)}</strong> wants to:</p>"
            f'<ul>{items}</ul>{err}<form method="post" action="login">'
            f'<input type="hidden" name="request" value="{html.escape(request_id, quote=True)}">'
            '<label for="u">Username</label><input id="u" name="username" autocomplete="username" required autofocus>'
            '<label for="p">Password</label>'
            '<input id="p" name="password" type="password" autocomplete="current-password" required>'
            '<div class="row"><button name="action" value="deny" formnovalidate>Deny</button>'
            '<button class="go" name="action" value="allow">Sign in and allow</button></div></form>')
    return _page("Sign in", body, status)


class AuthStore:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.clients: dict[str, dict] = {}
        self.pending: dict[str, dict] = {}
        self.codes: dict[str, dict] = {}
        self.refresh: dict[str, dict] = {}
        self.failures: dict[str, list[float]] = {}

    def purge(self) -> None:
        now = time.time()
        for table in (self.pending, self.codes, self.refresh):
            for key in [k for k, v in table.items() if v["exp"] < now]:
                del table[key]

    def locked(self, user: str) -> bool:
        recent = [t for t in self.failures.get(user, []) if t > time.time() - LOCK_WINDOW]
        self.failures[user] = recent
        return len(recent) >= LOCK_FAILURES


def create_app(issuer: str, audience: str, private_key_pem: str, users: dict[str, str],
               access_minutes: float = 15) -> FastAPI:
    issuer = issuer.rstrip("/")
    key = serialization.load_pem_private_key(private_key_pem.encode(), password=None)
    public = key.public_key()
    kid = hashlib.sha256(public.public_bytes(serialization.Encoding.DER,
                                             serialization.PublicFormat.SubjectPublicKeyInfo)).hexdigest()[:16]
    numbers = public.public_numbers()
    jwk = {"kty": "RSA", "use": "sig", "alg": "RS256", "kid": kid,
           "n": _b64url(numbers.n.to_bytes((numbers.n.bit_length() + 7) // 8, "big")),
           "e": _b64url(numbers.e.to_bytes((numbers.e.bit_length() + 7) // 8, "big"))}
    metadata = {
        "issuer": issuer,
        "authorization_endpoint": f"{issuer}/oauth2/authorize",
        "token_endpoint": f"{issuer}/oauth2/token",
        "registration_endpoint": f"{issuer}/oauth2/register",
        "jwks_uri": f"{issuer}/oauth2/jwks",
        "scopes_supported": ALL_SCOPES,
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": list(AUTH_METHODS),
    }

    store = AuthStore()
    app = FastAPI(title="Demo authorization server", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.store = store
    # Browser-based clients (MCP Inspector) call metadata, register and token cross-origin.
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "POST"], allow_headers=["*"])

    def issue(client_id: str, sub: str, scope: str) -> JSONResponse:
        now = int(time.time())
        lifetime = int(access_minutes * 60)
        access = jwt.encode({"iss": issuer, "aud": audience, "sub": sub, "scope": scope, "client_id": client_id,
                             "iat": now, "exp": now + lifetime, "jti": secrets.token_urlsafe(12)},
                            private_key_pem, algorithm="RS256", headers={"kid": kid})
        refresh = secrets.token_urlsafe(32)
        store.refresh[refresh] = {"client_id": client_id, "sub": sub, "scope": scope, "exp": now + REFRESH_TTL}
        return JSONResponse({"access_token": access, "token_type": "Bearer", "expires_in": lifetime,
                             "refresh_token": refresh, "scope": scope}, headers=NO_STORE)

    async def form(request: Request) -> dict[str, str]:
        body = (await request.body())[:20_000].decode("utf-8", "replace")
        return {k: v[0] for k, v in parse_qs(body, keep_blank_values=True).items()}

    @app.get("/.well-known/oauth-authorization-server")
    @app.get("/.well-known/openid-configuration")
    def discovery():
        return metadata

    @app.get("/oauth2/jwks")
    def jwks():
        return {"keys": [jwk]}

    @app.post("/oauth2/register")
    async def register(request: Request):
        try:
            body = await request.json()
        except Exception:
            body = None
        if not isinstance(body, dict):
            return _oauth_error("invalid_client_metadata", "Body must be a JSON object.")
        uris = body.get("redirect_uris")
        if (not isinstance(uris, list) or not 1 <= len(uris) <= 10
                or not all(isinstance(u, str) and valid_redirect_uri(u) for u in uris)):
            return _oauth_error("invalid_redirect_uri",
                                "redirect_uris must be 1 to 10 https URLs (http is allowed for localhost only).")
        method = body.get("token_endpoint_auth_method", "client_secret_basic")
        if method not in AUTH_METHODS:
            return _oauth_error("invalid_client_metadata", "Unsupported token_endpoint_auth_method.")
        name = body.get("client_name")
        client = {"client_id": secrets.token_urlsafe(16), "client_id_issued_at": int(time.time()),
                  "client_name": name.strip()[:80] if isinstance(name, str) and name.strip() else "An application",
                  "redirect_uris": uris, "token_endpoint_auth_method": method,
                  "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]}
        if method != "none":
            client["client_secret"] = secrets.token_urlsafe(32)
            client["client_secret_expires_at"] = 0
        with store.lock:
            while len(store.clients) >= MAX_CLIENTS:  # demo: forget the oldest registration
                del store.clients[next(iter(store.clients))]
            store.clients[client["client_id"]] = client
        return JSONResponse(client, status_code=201, headers=NO_STORE)

    @app.get("/oauth2/authorize")
    def authorize(request: Request):
        q = request.query_params
        client = store.clients.get(q.get("client_id", ""))
        redirect_uri = q.get("redirect_uri", "")
        # Never redirect to an address that is not registered for this client.
        if not client:
            return _error_page("This application is not registered. Remove the connector and add it again.")
        if redirect_uri not in client["redirect_uris"]:
            return _error_page("The application's return address does not match its registration.")
        state = q.get("state")
        if q.get("response_type") != "code":
            return _redirect(redirect_uri, error="unsupported_response_type", state=state)
        challenge = q.get("code_challenge", "")
        if not 43 <= len(challenge) <= 128 or q.get("code_challenge_method") != "S256":
            return _redirect(redirect_uri, error="invalid_request",
                             error_description="PKCE with code_challenge_method=S256 is required", state=state)
        scopes = q.get("scope", "").split() or list(ALL_SCOPES)
        if not set(scopes) <= set(ALL_SCOPES):
            return _redirect(redirect_uri, error="invalid_scope", state=state)
        scopes = [s for s in ALL_SCOPES if s in scopes]
        request_id = secrets.token_urlsafe(32)
        with store.lock:
            store.purge()
            if len(store.pending) >= MAX_PENDING:
                return _error_page("The demo server is busy. Try again in a few minutes.", 503)
            store.pending[request_id] = {"client_id": client["client_id"], "redirect_uri": redirect_uri,
                                         "state": state, "challenge": challenge, "scopes": scopes,
                                         "attempts": 0, "exp": time.time() + PENDING_TTL}
        return _login_page(request_id, client["client_name"], scopes)

    @app.post("/oauth2/login")
    async def login(request: Request):
        f = await form(request)
        request_id = f.get("request", "")
        with store.lock:
            store.purge()
            pending = store.pending.get(request_id)
            if not pending:
                return _error_page("This sign-in page has expired. Go back to the application and connect again.")
            if f.get("action") == "deny":
                del store.pending[request_id]
                return _redirect(pending["redirect_uri"], error="access_denied", state=pending["state"])
            user = f.get("username", "").strip()[:80]
            expected = users.get(user)
            # Compare against a dummy when the user is unknown so timing does not reveal valid names.
            ok = _same(f.get("password", ""), expected if expected is not None else secrets.token_urlsafe(16))
            if store.locked(user) or expected is None or not ok:
                store.failures.setdefault(user, []).append(time.time())
                if len(store.failures) > 5000:
                    store.failures.clear()
                pending["attempts"] += 1
                if pending["attempts"] >= MAX_ATTEMPTS:
                    del store.pending[request_id]
                    return _redirect(pending["redirect_uri"], error="access_denied", state=pending["state"])
                name = store.clients.get(pending["client_id"], {}).get("client_name", "An application")
                return _login_page(request_id, name, pending["scopes"], "Wrong username or password.", 401)
            del store.pending[request_id]
            code = secrets.token_urlsafe(32)
            store.codes[code] = {"client_id": pending["client_id"], "redirect_uri": pending["redirect_uri"],
                                 "challenge": pending["challenge"], "scope": " ".join(pending["scopes"]),
                                 "sub": user, "exp": time.time() + CODE_TTL}
        return _redirect(pending["redirect_uri"], code=code, state=pending["state"])

    @app.post("/oauth2/token")
    async def token(request: Request):
        f = await form(request)
        client_id, client_secret = f.get("client_id", ""), f.get("client_secret")
        header = request.headers.get("authorization", "")
        if header.lower().startswith("basic "):
            try:
                client_id, _, client_secret = base64.b64decode(header[6:]).decode().partition(":")
            except Exception:
                return _oauth_error("invalid_client", "Malformed Authorization header.", 401)
        with store.lock:
            store.purge()
            client = store.clients.get(client_id)
            if not client:
                return _oauth_error("invalid_client", "Unknown client.", 401)
            if "client_secret" in client and not _same(client_secret or "", client["client_secret"]):
                return _oauth_error("invalid_client", "Client authentication failed.", 401)
            grant = f.get("grant_type")
            if grant == "authorization_code":
                code = store.codes.pop(f.get("code", ""), None)  # single use
                if not code or code["client_id"] != client_id or code["redirect_uri"] != f.get("redirect_uri"):
                    return _oauth_error("invalid_grant", "The authorization code is invalid or expired.")
                verifier = f.get("code_verifier", "")
                if not _same(_b64url(hashlib.sha256(verifier.encode()).digest()), code["challenge"]):
                    return _oauth_error("invalid_grant", "PKCE verification failed.")
                return issue(client_id, code["sub"], code["scope"])
            if grant == "refresh_token":
                old = store.refresh.pop(f.get("refresh_token", ""), None)  # rotated on every use
                if not old or old["client_id"] != client_id:
                    return _oauth_error("invalid_grant", "The refresh token is invalid or expired.")
                return issue(client_id, old["sub"], old["scope"])
        return _oauth_error("unsupported_grant_type", "Use authorization_code or refresh_token.")

    return app


def load_users(spec: str | None) -> tuple[dict[str, str], bool]:
    """Parse DEMO_USERS ("alice:pw,bob:pw"). Without it, make random passwords for alice and bob."""
    if spec and spec.strip():
        users = dict(pair.strip().split(":", 1) for pair in spec.split(",") if ":" in pair)
        if not users or any(not u or len(p) < 8 for u, p in users.items()):
            raise RuntimeError("DEMO_USERS must look like 'alice:password,bob:password' (passwords 8+ characters)")
        return users, False
    return {u: secrets.token_urlsafe(9) for u in ("alice", "bob")}, True


def main() -> None:
    import uvicorn

    e = os.environ.get
    issuer = e("OAUTH_ISSUER", "http://localhost:9000")
    key_file = Path(e("AUTH_PRIVATE_KEY_FILE", ".dev/private.pem"))
    if not key_file.exists():
        raise SystemExit(f"{key_file} not found. Run `shopping-cart-devtoken keys` first.")
    users, generated = load_users(e("DEMO_USERS"))
    if generated:
        print("DEMO_USERS is not set. Demo sign-ins for this run:", file=sys.stderr)
        for user, password in users.items():
            print(f"  {user} / {password}", file=sys.stderr)
    print(f"Issuer: {issuer}  (must match OAUTH_ISSUER on the MCP server)", file=sys.stderr)
    app = create_app(issuer, e("OAUTH_AUDIENCE", "shopping-cart-mcp"), key_file.read_text(), users,
                     access_minutes=float(e("ACCESS_TOKEN_MINUTES", "15")))
    uvicorn.run(app, host=e("AUTH_HOST", "127.0.0.1"), port=int(e("AUTH_PORT", "9000")), log_level="info")


if __name__ == "__main__":
    main()
