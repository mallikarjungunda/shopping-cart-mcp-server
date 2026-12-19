import base64
import hashlib
import re
import secrets
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from fastapi.testclient import TestClient
from fastmcp import Client

from shopping_cart_mcp.auth_server import create_app, load_users, valid_redirect_uri
from shopping_cart_mcp.devtools import ALL_SCOPES

CALLBACK = "https://claude.ai/api/mcp/auth_callback"
USERS = {"alice": "alice-password", "bob": "bob-password"}


@pytest.fixture
def auth(env):
    s = env["settings"]
    return TestClient(create_app(s.issuer, s.audience, env["private"], USERS), follow_redirects=False)


def pkce():
    verifier = secrets.token_urlsafe(40)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def register(auth, **extra):
    r = auth.post("/oauth2/register", json={"client_name": "Claude", "redirect_uris": [CALLBACK],
                                            "token_endpoint_auth_method": "none", **extra})
    assert r.status_code == 201, r.text
    return r.json()


def login_page(auth, client_id, challenge, **extra):
    params = {"response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK, "state": "xyz",
              "code_challenge": challenge, "code_challenge_method": "S256", **extra}
    return auth.get("/oauth2/authorize", params=params)


def request_id(page):
    return re.search(r'name="request" value="([^"]+)"', page.text).group(1)


def sign_in(auth, client_id, challenge, user="alice", password=None, **extra):
    page = login_page(auth, client_id, challenge, **extra)
    assert page.status_code == 200, page.text
    r = auth.post("/oauth2/login", data={"request": request_id(page), "username": user,
                                         "password": password or USERS[user], "action": "allow"})
    assert r.status_code == 302
    q = parse_qs(urlsplit(r.headers["location"]).query)
    assert r.headers["location"].startswith(CALLBACK) and q["state"] == ["xyz"]
    return q["code"][0]


def exchange(auth, client_id, code, verifier, **extra):
    return auth.post("/oauth2/token", data={"grant_type": "authorization_code", "client_id": client_id,
                                            "code": code, "redirect_uri": CALLBACK,
                                            "code_verifier": verifier, **extra})


def test_metadata_and_jwks(auth, env):
    issuer = env["settings"].issuer
    meta = auth.get("/.well-known/oauth-authorization-server").json()
    assert meta["issuer"] == issuer
    assert meta["registration_endpoint"] == f"{issuer}/oauth2/register"
    assert meta["code_challenge_methods_supported"] == ["S256"]
    assert auth.get("/oauth2/jwks").json()["keys"][0]["kty"] == "RSA"


async def test_full_flow_token_works_on_mcp_server(auth, env):
    client = register(auth)
    assert "client_secret" not in client
    verifier, challenge = pkce()
    code = sign_in(auth, client["client_id"], challenge, scope="cart:read cart:write")
    body = exchange(auth, client["client_id"], code, verifier).json()
    assert body["token_type"] == "Bearer" and body["scope"] == "cart:read cart:write"

    key = jwt.PyJWK(auth.get("/oauth2/jwks").json()["keys"][0]).key
    claims = jwt.decode(body["access_token"], key, algorithms=["RS256"], audience=env["settings"].audience)
    assert claims["sub"] == "alice" and claims["iss"] == env["settings"].issuer

    async with Client(f"{env['url']}/mcp", auth=body["access_token"]) as c:
        names = {t.name for t in await c.list_tools()}
        assert "view_cart" in names and "checkout" not in names  # orders:write was not granted
        await c.call_tool("add_to_cart", {"product_id": "107", "quantity": 1})
    assert env["store"].carts["alice"]["items"]


def test_refresh_token_rotates(auth):
    client = register(auth)
    verifier, challenge = pkce()
    first = exchange(auth, client["client_id"], sign_in(auth, client["client_id"], challenge), verifier).json()
    assert first["scope"] == " ".join(ALL_SCOPES)
    data = {"grant_type": "refresh_token", "client_id": client["client_id"], "refresh_token": first["refresh_token"]}
    second = auth.post("/oauth2/token", data=data)
    assert second.status_code == 200 and second.json()["refresh_token"] != first["refresh_token"]
    assert auth.post("/oauth2/token", data=data).json()["error"] == "invalid_grant"  # old one is spent


def test_code_is_single_use_and_bound_to_pkce(auth):
    client = register(auth)
    verifier, challenge = pkce()
    code = sign_in(auth, client["client_id"], challenge)
    assert exchange(auth, client["client_id"], code, "wrong-verifier").json()["error"] == "invalid_grant"
    assert exchange(auth, client["client_id"], code, verifier).json()["error"] == "invalid_grant"

    other = register(auth)
    code = sign_in(auth, client["client_id"], challenge)
    assert exchange(auth, other["client_id"], code, verifier).json()["error"] == "invalid_grant"


def test_pkce_is_required(auth):
    client = register(auth)
    r = login_page(auth, client["client_id"], "", code_challenge_method="plain")
    assert r.status_code == 302 and "error=invalid_request" in r.headers["location"]


def test_unregistered_redirect_is_not_followed(auth):
    client = register(auth)
    _, challenge = pkce()
    r = login_page(auth, client["client_id"], challenge, redirect_uri="https://evil.example/cb")
    assert r.status_code == 400 and "location" not in r.headers
    assert login_page(auth, "unknown", challenge).status_code == 400


def test_unknown_scope_rejected(auth):
    client = register(auth)
    r = login_page(auth, client["client_id"], pkce()[1], scope="cart:read admin")
    assert r.status_code == 302 and "error=invalid_scope" in r.headers["location"]


def test_wrong_password_then_lockout_of_the_page(auth):
    client = register(auth)
    rid = request_id(login_page(auth, client["client_id"], pkce()[1]))
    attempt = {"request": rid, "username": "alice", "password": "nope", "action": "allow"}
    for _ in range(4):
        r = auth.post("/oauth2/login", data=attempt)
        assert r.status_code == 401 and "Wrong username or password" in r.text
    r = auth.post("/oauth2/login", data=attempt)
    assert r.status_code == 302 and "error=access_denied" in r.headers["location"]
    assert auth.post("/oauth2/login", data={**attempt, "password": USERS["alice"]}).status_code == 400


def test_deny_returns_access_denied(auth):
    client = register(auth)
    rid = request_id(login_page(auth, client["client_id"], pkce()[1]))
    r = auth.post("/oauth2/login", data={"request": rid, "action": "deny"})
    assert r.status_code == 302 and "error=access_denied" in r.headers["location"]


def test_confidential_client_needs_its_secret(auth):
    client = register(auth, token_endpoint_auth_method="client_secret_post")
    verifier, challenge = pkce()
    code = sign_in(auth, client["client_id"], challenge)
    assert exchange(auth, client["client_id"], code, verifier).status_code == 401
    code = sign_in(auth, client["client_id"], challenge)
    ok = exchange(auth, client["client_id"], code, verifier, client_secret=client["client_secret"])
    assert ok.status_code == 200


def test_client_name_is_escaped_on_the_login_page(auth):
    client = register(auth, client_name="<script>alert(1)</script>")
    page = login_page(auth, client["client_id"], pkce()[1])
    assert "<script>" not in page.text and "&lt;script&gt;" in page.text


@pytest.mark.parametrize("uri,ok", [
    ("https://claude.ai/api/mcp/auth_callback", True),
    ("http://localhost:6274/oauth/callback", True),
    ("http://127.0.0.1:3000/cb", True),
    ("http://example.com/cb", False),
    ("javascript:alert(1)", False),
    ("https://example.com/cb#frag", False),
])
def test_redirect_uri_rules(uri, ok, auth):
    assert valid_redirect_uri(uri) is ok
    r = auth.post("/oauth2/register", json={"redirect_uris": [uri]})
    assert r.status_code == (201 if ok else 400)


def test_load_users():
    assert load_users("alice:password1, bob:password2") == ({"alice": "password1", "bob": "password2"}, False)
    users, generated = load_users(None)
    assert generated and set(users) == {"alice", "bob"} and users["alice"] != users["bob"]
    with pytest.raises(RuntimeError):
        load_users("alice:short")
