"""
Offline tests for the hosted server's OAuth sign-in (src/oauth_provider.py) and for how the
server turns an access token into a Research Match identity.

Google is replaced by a fake that hands back a chosen identity; storage is the in-memory
store. The HTTP tests drive the real routes the MCP SDK mounts (/register, /authorize,
/token, /revoke, /mcp) together with the browser steps added by the provider.

No network, no Firestore, no embedding model.

Run standalone with:
    pytest tests/test_oauth.py -q
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import os
import secrets
import sqlite3
import sys
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.testclient import TestClient

import src.research_match_server as server
from src.oauth_provider import (
    ACCESS_TOKEN_TTL,
    FLOW_TTL,
    GoogleIdentity,
    GoogleLoginError,
    GoogleOAuthProvider,
    IdentityAccessToken,
    MemoryOAuthStore,
    OAuthConfig,
    email_to_hash,
    identity_from_context,
    verify_google_id_token,
)

PUBLIC_URL = "https://rm.example"
CLAUDE_CALLBACK = "https://claude.ai/api/mcp/auth_callback"
ADA = "ada@example.org"
GRACE = "grace@example.org"


# =====================================================================
# Helpers
# =====================================================================

class Clock:
    """A clock the tests can move forward."""

    def __init__(self) -> None:
        self.offset = 0.0

    def __call__(self) -> float:
        return time.time() + self.offset


class FakeGoogle:
    """Stands in for GoogleOIDC: the 'code' Google returns names the identity to hand back."""

    def __init__(self) -> None:
        self.identities = {
            "ada": GoogleIdentity(ADA, True),
            "grace": GoogleIdentity(GRACE, True),
            "unverified": GoogleIdentity("mallory@example.org", False),
        }
        self.nonces: dict[str, str] = {}

    def authorization_url(self, *, state: str, nonce: str) -> str:
        self.nonces[state] = nonce
        return f"https://accounts.google.test/auth?state={state}"

    async def fetch_identity(self, *, code: str, nonce: str) -> GoogleIdentity:
        assert nonce in self.nonces.values(), "the nonce of this sign-in must be passed back"
        if code not in self.identities:
            raise GoogleLoginError("bad code")
        return self.identities[code]


class Hosted:
    """A small FastMCP server protected by the provider, plus a browser-like HTTP client."""

    def __init__(self) -> None:
        self.clock = Clock()
        self.config = OAuthConfig(PUBLIC_URL, "google-client-id", "google-client-secret")
        self.store = MemoryOAuthStore(clock=self.clock)
        self.google = FakeGoogle()
        self.provider = GoogleOAuthProvider(self.config, self.store, google=self.google, clock=self.clock)
        self.mcp = FastMCP(
            "oauth-test", json_response=True,
            auth=self.config.auth_settings(), auth_server_provider=self.provider,
            transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        )
        self.provider.register_routes(self.mcp)

        @self.mcp.tool()
        async def whoami(ctx: Context) -> str:
            return identity_from_context(ctx) or "anonymous"

        self.app = self.mcp.streamable_http_app()

    def browser(self) -> TestClient:
        return TestClient(self.app, base_url=PUBLIC_URL, follow_redirects=False)

    # ----- the pieces of the flow -----

    def register_client(self, http: TestClient, redirect_uri: str = CLAUDE_CALLBACK,
                        name: str = "Claude") -> dict:
        response = http.post("/register", json={
            "redirect_uris": [redirect_uri],
            "client_name": name,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        })
        assert response.status_code == 201, response.text
        return response.json()

    def authorize(self, http: TestClient, client: dict, verifier: str, state: str = "client-state"):
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        return http.get("/authorize", params={
            "response_type": "code", "client_id": client["client_id"],
            "redirect_uri": client["redirect_uris"][0], "state": state,
            "code_challenge": challenge, "code_challenge_method": "S256",
            "resource": PUBLIC_URL + "/mcp",
        })

    def to_consent_page(self, http: TestClient, client: dict, verifier: str, who: str = "ada"):
        """Run /authorize, /oauth/start and Google's callback; return the consent page response."""
        start = self.authorize(http, client, verifier)
        assert start.status_code == 302, start.text
        assert start.headers["location"].startswith(PUBLIC_URL + "/oauth/start?flow=")
        to_google = http.get(start.headers["location"])
        assert to_google.status_code == 302
        google_state = parse_qs(urlparse(to_google.headers["location"]).query)["state"][0]
        return http.get("/oauth/google/callback", params={"state": google_state, "code": who})

    @staticmethod
    def consent_id(page_html: str) -> str:
        marker = 'name="consent" value="'
        start = page_html.index(marker) + len(marker)
        return page_html[start:page_html.index('"', start)]

    def sign_in(self, http: TestClient, who: str = "ada", client: dict | None = None) -> dict:
        """The whole flow. Returns {'client': ..., 'tokens': ...}."""
        client = client or self.register_client(http)
        verifier = secrets.token_urlsafe(48)
        page = self.to_consent_page(http, client, verifier, who)
        assert page.status_code == 200, page.text
        back = http.post("/oauth/consent", data={"consent": self.consent_id(page.text), "decision": "allow"})
        assert back.status_code == 303, back.text
        query = parse_qs(urlparse(back.headers["location"]).query)
        assert query["state"] == ["client-state"]
        tokens = self.exchange_code(http, client, query["code"][0], verifier)
        assert tokens.status_code == 200, tokens.text
        return {"client": client, "tokens": tokens.json(), "code": query["code"][0], "verifier": verifier}

    def exchange_code(self, http: TestClient, client: dict, code: str, verifier: str):
        return http.post("/token", data={
            "grant_type": "authorization_code", "client_id": client["client_id"],
            "code": code, "code_verifier": verifier, "redirect_uri": client["redirect_uris"][0],
        })

    def refresh(self, http: TestClient, client: dict, refresh_token: str):
        return http.post("/token", data={
            "grant_type": "refresh_token", "client_id": client["client_id"],
            "refresh_token": refresh_token,
        })

    # ----- MCP over HTTP -----

    @staticmethod
    def _mcp_headers(access_token: str | None, session_id: str | None = None) -> dict:
        headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        if access_token:
            headers["Authorization"] = f"Bearer {access_token}"
        if session_id:
            headers["mcp-session-id"] = session_id
        return headers

    def mcp_initialize(self, http: TestClient, access_token: str | None):
        return http.post("/mcp", headers=self._mcp_headers(access_token), json={
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                       "clientInfo": {"name": "test", "version": "1"}},
        })

    def mcp_session(self, http: TestClient, access_token: str) -> str:
        response = self.mcp_initialize(http, access_token)
        assert response.status_code == 200, response.text
        session_id = response.headers["mcp-session-id"]
        done = http.post("/mcp", headers=self._mcp_headers(access_token, session_id),
                         json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert done.status_code == 202, done.text
        return session_id

    def whoami(self, http: TestClient, access_token: str, session_id: str):
        return http.post("/mcp", headers=self._mcp_headers(access_token, session_id), json={
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "whoami", "arguments": {}},
        })


@contextlib.contextmanager
def another_browser(http: TestClient):
    """The same HTTP client with an empty cookie jar: a second browser on the same server.

    (One TestClient per app: the MCP session manager can only be started once.)
    """
    saved = http.cookies
    http.cookies = httpx.Cookies()
    try:
        yield http
    finally:
        http.cookies = saved


@pytest.fixture
def hosted():
    return Hosted()


@pytest.fixture
def http(hosted):
    with hosted.browser() as client:
        yield client


# =====================================================================
# Configuration
# =====================================================================

class TestConfig:
    FULL = {
        "RESEARCH_MATCH_PUBLIC_URL": "https://rm.example/",
        "RESEARCH_MATCH_GOOGLE_CLIENT_ID": "id",
        "RESEARCH_MATCH_GOOGLE_CLIENT_SECRET": "secret",
    }

    def test_not_configured_means_no_oauth(self):
        assert OAuthConfig.from_env({}) is None

    def test_full_configuration(self):
        config = OAuthConfig.from_env(self.FULL)
        assert config.public_url == "https://rm.example"
        assert config.resource_url == "https://rm.example/mcp"
        assert config.google_redirect_uri == "https://rm.example/oauth/google/callback"

    @pytest.mark.parametrize("missing", sorted(FULL))
    def test_a_partial_configuration_is_an_error_not_a_silent_no_auth(self, missing):
        env = {k: v for k, v in self.FULL.items() if k != missing}
        with pytest.raises(ValueError, match=missing):
            OAuthConfig.from_env(env)

    @pytest.mark.parametrize("url", ["http://rm.example", "https://rm.example/mcp", "rm.example"])
    def test_public_url_must_be_an_https_origin(self, url):
        with pytest.raises(ValueError):
            OAuthConfig.from_env({**self.FULL, "RESEARCH_MATCH_PUBLIC_URL": url})

    def test_http_is_accepted_on_localhost_for_development(self):
        config = OAuthConfig.from_env({**self.FULL, "RESEARCH_MATCH_PUBLIC_URL": "http://localhost:8000"})
        assert config.public_url == "http://localhost:8000"


# =====================================================================
# Discovery and the unauthenticated endpoint
# =====================================================================

class TestDiscovery:
    def test_mcp_without_a_token_is_401_and_points_at_the_resource_metadata(self, hosted, http):
        response = hosted.mcp_initialize(http, None)
        assert response.status_code == 401
        challenge = response.headers["www-authenticate"]
        assert challenge.startswith("Bearer")
        assert f"{PUBLIC_URL}/.well-known/oauth-protected-resource/mcp" in challenge

    def test_mcp_with_a_made_up_token_is_401(self, hosted, http):
        assert hosted.mcp_initialize(http, "not-a-real-token").status_code == 401

    def test_protected_resource_metadata_names_this_server_as_authorization_server(self, http):
        meta = http.get("/.well-known/oauth-protected-resource/mcp").json()
        assert meta["resource"] == PUBLIC_URL + "/mcp"
        assert [u.rstrip("/") for u in meta["authorization_servers"]] == [PUBLIC_URL]

    def test_authorization_server_metadata(self, http):
        meta = http.get("/.well-known/oauth-authorization-server").json()
        assert meta["authorization_endpoint"] == PUBLIC_URL + "/authorize"
        assert meta["token_endpoint"] == PUBLIC_URL + "/token"
        assert meta["registration_endpoint"] == PUBLIC_URL + "/register"
        assert meta["revocation_endpoint"] == PUBLIC_URL + "/revoke"
        assert meta["code_challenge_methods_supported"] == ["S256"]


# =====================================================================
# The whole sign-in, and what the token gives access to
# =====================================================================

class TestSignIn:
    def test_full_flow_ends_with_a_token_that_carries_the_email_hash(self, hosted, http):
        signed = hosted.sign_in(http, "ada")
        tokens = signed["tokens"]
        assert tokens["token_type"].lower() == "bearer"
        assert tokens["expires_in"] == ACCESS_TOKEN_TTL
        session = hosted.mcp_session(http, tokens["access_token"])
        result = hosted.whoami(http, tokens["access_token"], session).json()
        assert result["result"]["content"][0]["text"] == email_to_hash(ADA)

    def test_consent_page_names_the_client_the_destination_and_the_account(self, hosted, http):
        client = hosted.register_client(http, name="Claude")
        page = hosted.to_consent_page(http, client, secrets.token_urlsafe(48), "ada")
        assert "<strong>Claude</strong>" in page.text
        assert "claude.ai" in page.text
        assert ADA in page.text
        assert page.headers["x-frame-options"] == "DENY"
        assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
        assert page.headers["cache-control"] == "no-store"

    def test_client_name_is_escaped_on_the_consent_page(self, hosted, http):
        client = hosted.register_client(http, name='<script>alert(1)</script>')
        page = hosted.to_consent_page(http, client, secrets.token_urlsafe(48), "ada")
        assert "<script>" not in page.text
        assert "&lt;script&gt;" in page.text

    def test_nothing_stored_contains_the_plain_email_or_a_live_secret(self, hosted, http):
        signed = hosted.sign_in(http, "ada")
        dump = json.dumps(hosted.store._data, default=str)
        assert ADA not in dump
        assert signed["tokens"]["access_token"] not in dump
        assert signed["tokens"]["refresh_token"] not in dump
        assert email_to_hash(ADA) in dump

    def test_the_flow_cookie_is_host_only_secure_and_http_only(self, hosted, http):
        client = hosted.register_client(http)
        start = hosted.authorize(http, client, secrets.token_urlsafe(48))
        to_google = http.get(start.headers["location"])
        cookie = to_google.headers["set-cookie"]
        assert cookie.startswith("__Host-rm_oauth=")
        lowered = cookie.lower()
        assert "secure" in lowered and "httponly" in lowered and "samesite=lax" in lowered
        assert "domain=" not in lowered and "path=/" in lowered

    def test_two_users_get_two_identities(self, hosted, http):
        ada = hosted.sign_in(http, "ada")["tokens"]["access_token"]
        with another_browser(http):
            grace = hosted.sign_in(http, "grace")["tokens"]["access_token"]
        ada_session = hosted.mcp_session(http, ada)
        grace_session = hosted.mcp_session(http, grace)
        text = lambda r: r.json()["result"]["content"][0]["text"]  # noqa: E731
        assert text(hosted.whoami(http, ada, ada_session)) == email_to_hash(ADA)
        assert text(hosted.whoami(http, grace, grace_session)) == email_to_hash(GRACE)

    def test_a_session_id_is_not_an_identity(self, hosted, http):
        """Grace, holding Ada's session id, still acts as Grace: the token decides."""
        ada = hosted.sign_in(http, "ada")["tokens"]["access_token"]
        with another_browser(http):
            grace = hosted.sign_in(http, "grace")["tokens"]["access_token"]
        ada_session = hosted.mcp_session(http, ada)
        result = hosted.whoami(http, grace, ada_session).json()
        assert result["result"]["content"][0]["text"] == email_to_hash(GRACE)


# =====================================================================
# What must fail
# =====================================================================

class TestRefusals:
    def test_no_code_is_issued_without_the_consent_post(self, hosted, http):
        client = hosted.register_client(http)
        page = hosted.to_consent_page(http, client, secrets.token_urlsafe(48), "ada")
        assert page.status_code == 200
        assert "code" not in hosted.store._data or not hosted.store._data["code"]

    def test_denying_returns_access_denied_and_no_code(self, hosted, http):
        client = hosted.register_client(http)
        page = hosted.to_consent_page(http, client, secrets.token_urlsafe(48), "ada")
        back = http.post("/oauth/consent", data={"consent": hosted.consent_id(page.text), "decision": "deny"})
        assert back.status_code == 303
        query = parse_qs(urlparse(back.headers["location"]).query)
        assert query["error"] == ["access_denied"] and "code" not in query
        assert query["state"] == ["client-state"]

    def test_consent_cannot_be_submitted_twice(self, hosted, http):
        client = hosted.register_client(http)
        page = hosted.to_consent_page(http, client, secrets.token_urlsafe(48), "ada")
        form = {"consent": hosted.consent_id(page.text), "decision": "allow"}
        assert http.post("/oauth/consent", data=form).status_code == 303
        http.cookies.set("__Host-rm_oauth", "anything")
        assert http.post("/oauth/consent", data=form).status_code == 400

    def test_consent_from_another_browser_is_refused(self, hosted, http):
        client = hosted.register_client(http)
        page = hosted.to_consent_page(http, client, secrets.token_urlsafe(48), "ada")
        form = {"consent": hosted.consent_id(page.text), "decision": "allow"}
        with another_browser(http):
            assert http.post("/oauth/consent", data=form).status_code == 400
        # ... and the attempt burned the consent, so it cannot be retried either.
        assert http.post("/oauth/consent", data=form).status_code == 400

    def test_google_callback_from_another_browser_is_refused(self, hosted, http):
        """A sign-in completed by someone else cannot be pushed into a victim's browser."""
        client = hosted.register_client(http)
        start = hosted.authorize(http, client, secrets.token_urlsafe(48))
        to_google = http.get(start.headers["location"])
        state = parse_qs(urlparse(to_google.headers["location"]).query)["state"][0]
        with another_browser(http):
            response = http.get("/oauth/google/callback", params={"state": state, "code": "grace"})
        assert response.status_code == 400
        assert "different browser" in response.text

    def test_start_link_works_once(self, hosted, http):
        client = hosted.register_client(http)
        start = hosted.authorize(http, client, secrets.token_urlsafe(48))
        assert http.get(start.headers["location"]).status_code == 302
        assert http.get(start.headers["location"]).status_code == 400

    def test_unknown_google_state_is_refused(self, http):
        assert http.get("/oauth/google/callback", params={"state": "made-up", "code": "ada"}).status_code == 400

    def test_unverified_google_email_cannot_sign_in(self, hosted, http):
        client = hosted.register_client(http)
        page = hosted.to_consent_page(http, client, secrets.token_urlsafe(48), "unverified")
        assert page.status_code == 400
        assert "not verified" in page.text

    def test_cancelled_google_sign_in_returns_access_denied_to_the_client(self, hosted, http):
        client = hosted.register_client(http)
        start = hosted.authorize(http, client, secrets.token_urlsafe(48))
        to_google = http.get(start.headers["location"])
        state = parse_qs(urlparse(to_google.headers["location"]).query)["state"][0]
        back = http.get("/oauth/google/callback", params={"state": state, "error": "access_denied"})
        assert back.status_code == 303
        assert parse_qs(urlparse(back.headers["location"]).query)["error"] == ["access_denied"]

    def test_flow_expires(self, hosted, http):
        client = hosted.register_client(http)
        page = hosted.to_consent_page(http, client, secrets.token_urlsafe(48), "ada")
        hosted.clock.offset += FLOW_TTL + 1
        back = http.post("/oauth/consent", data={"consent": hosted.consent_id(page.text), "decision": "allow"})
        assert back.status_code == 400

    def test_authorization_code_works_once(self, hosted, http):
        signed = hosted.sign_in(http, "ada")
        again = hosted.exchange_code(http, signed["client"], signed["code"], signed["verifier"])
        assert again.status_code == 400
        assert again.json()["error"] == "invalid_grant"

    def test_authorization_code_needs_the_pkce_verifier(self, hosted, http):
        client = hosted.register_client(http)
        page = hosted.to_consent_page(http, client, secrets.token_urlsafe(48), "ada")
        back = http.post("/oauth/consent", data={"consent": hosted.consent_id(page.text), "decision": "allow"})
        code = parse_qs(urlparse(back.headers["location"]).query)["code"][0]
        wrong = hosted.exchange_code(http, client, code, secrets.token_urlsafe(48))
        assert wrong.status_code == 400
        assert wrong.json()["error"] == "invalid_grant"

    def test_authorization_code_belongs_to_its_client(self, hosted, http):
        client = hosted.register_client(http)
        other = hosted.register_client(http, name="Other")
        verifier = secrets.token_urlsafe(48)
        page = hosted.to_consent_page(http, client, verifier, "ada")
        back = http.post("/oauth/consent", data={"consent": hosted.consent_id(page.text), "decision": "allow"})
        code = parse_qs(urlparse(back.headers["location"]).query)["code"][0]
        assert hosted.exchange_code(http, other, code, verifier).status_code == 400

    @pytest.mark.parametrize("uri", [
        "http://evil.example/callback",      # plain http off the loopback interface
        "javascript:alert(1)",
        "myapp://callback",
        "https://claude.ai/cb#fragment",
    ])
    def test_registration_refuses_unsafe_redirect_uris(self, http, uri):
        response = http.post("/register", json={
            "redirect_uris": [uri], "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"], "token_endpoint_auth_method": "none",
        })
        assert response.status_code == 400

    def test_registration_accepts_loopback_http_for_native_clients(self, hosted, http):
        client = hosted.register_client(http, redirect_uri="http://localhost:53124/callback")
        assert client["redirect_uris"] == ["http://localhost:53124/callback"]

    def test_authorize_refuses_a_redirect_uri_the_client_did_not_register(self, hosted, http):
        client = hosted.register_client(http)
        response = http.get("/authorize", params={
            "response_type": "code", "client_id": client["client_id"],
            "redirect_uri": "https://evil.example/cb", "state": "s",
            "code_challenge": "x" * 43, "code_challenge_method": "S256",
        })
        assert response.status_code == 400
        assert "location" not in response.headers

    def test_authorize_refuses_a_resource_on_another_origin(self, hosted, http):
        client = hosted.register_client(http)
        response = http.get("/authorize", params={
            "response_type": "code", "client_id": client["client_id"],
            "redirect_uri": CLAUDE_CALLBACK, "state": "s",
            "code_challenge": "x" * 43, "code_challenge_method": "S256",
            "resource": "https://rm.example.evil.test/mcp",
        })
        location = response.headers.get("location", "")
        assert "/oauth/start" not in location
        assert "error=invalid_request" in location


# =====================================================================
# Token lifetime: expiry, refresh rotation, revocation
# =====================================================================

class TestTokenLifetime:
    def test_access_token_expires(self, hosted, http):
        tokens = hosted.sign_in(http, "ada")["tokens"]
        assert hosted.mcp_initialize(http, tokens["access_token"]).status_code == 200
        hosted.clock.offset += ACCESS_TOKEN_TTL + 1
        assert hosted.mcp_initialize(http, tokens["access_token"]).status_code == 401

    def test_refresh_rotates_both_tokens_and_keeps_the_identity(self, hosted, http):
        signed = hosted.sign_in(http, "ada")
        old = signed["tokens"]
        session = hosted.mcp_session(http, old["access_token"])
        refreshed = hosted.refresh(http, signed["client"], old["refresh_token"])
        assert refreshed.status_code == 200, refreshed.text
        new = refreshed.json()
        assert new["access_token"] != old["access_token"]
        assert new["refresh_token"] != old["refresh_token"]
        # The old pair is dead ...
        assert hosted.mcp_initialize(http, old["access_token"]).status_code == 401
        assert hosted.refresh(http, signed["client"], old["refresh_token"]).status_code == 400
        # ... and the session opened with the old token goes on with the new one.
        result = hosted.whoami(http, new["access_token"], session).json()
        assert result["result"]["content"][0]["text"] == email_to_hash(ADA)

    def test_refresh_token_belongs_to_its_client(self, hosted, http):
        signed = hosted.sign_in(http, "ada")
        other = hosted.register_client(http, name="Other")
        assert hosted.refresh(http, other, signed["tokens"]["refresh_token"]).status_code == 400

    def test_revoking_the_refresh_token_kills_the_access_token_too(self, hosted, http):
        signed = hosted.sign_in(http, "ada")
        tokens = signed["tokens"]
        # The SDK's /revoke wants a client_secret field even from a public client; empty will do.
        revoked = http.post("/revoke", data={
            "token": tokens["refresh_token"], "client_id": signed["client"]["client_id"],
            "client_secret": "",
        })
        assert revoked.status_code == 200, revoked.text
        assert hosted.mcp_initialize(http, tokens["access_token"]).status_code == 401
        assert hosted.refresh(http, signed["client"], tokens["refresh_token"]).status_code == 400


# =====================================================================
# Google's ID token
# =====================================================================

class TestGoogleIdToken:
    @pytest.fixture(scope="class")
    def key(self):
        return rsa.generate_private_key(public_exponent=65537, key_size=2048)

    @staticmethod
    def claims(**overrides) -> dict:
        now = int(time.time())
        base = {"iss": "https://accounts.google.com", "aud": "google-client-id", "sub": "1234",
                "iat": now, "exp": now + 600, "nonce": "n-1", "email": ADA, "email_verified": True}
        base.update(overrides)
        return {k: v for k, v in base.items() if v is not None}

    def verify(self, key, claims, signer=None, nonce="n-1"):
        token = jwt.encode(claims, signer or key, algorithm="RS256")
        return verify_google_id_token(
            token, client_id="google-client-id", nonce=nonce,
            key_for_token=lambda _token: key.public_key(),
        )

    def test_valid_token_yields_the_verified_email(self, key):
        assert self.verify(key, self.claims()) == GoogleIdentity(ADA, True)

    def test_unverified_email_is_reported_as_such(self, key):
        assert self.verify(key, self.claims(email_verified=False)).email_verified is False
        assert self.verify(key, self.claims(email_verified="true")).email_verified is False

    @pytest.mark.parametrize("overrides", [
        {"aud": "another-client-id"},
        {"iss": "https://accounts.evil.test"},
        {"exp": int(time.time()) - 3600},
        {"nonce": "another-sign-in"},
        {"nonce": None},
        {"email": None},
        {"sub": None},
    ])
    def test_wrong_claims_are_rejected(self, key, overrides):
        with pytest.raises(GoogleLoginError):
            self.verify(key, self.claims(**overrides))

    def test_token_signed_by_another_key_is_rejected(self, key):
        other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        with pytest.raises(GoogleLoginError):
            self.verify(key, self.claims(), signer=other)

    def test_unsigned_token_is_rejected(self, key):
        token = jwt.encode(self.claims(), key=None, algorithm="none")
        with pytest.raises(GoogleLoginError):
            verify_google_id_token(token, client_id="google-client-id", nonce="n-1",
                                   key_for_token=lambda _token: key.public_key())


# =====================================================================
# The Research Match server: identity comes from the token, and only from it
# =====================================================================

def _token(email: str) -> IdentityAccessToken:
    return IdentityAccessToken(token="t", client_id="c", scopes=[], email_hash=email_to_hash(email))


def _ctx(token: IdentityAccessToken | None, db: sqlite3.Connection | None = None, session_id: str = "s1"):
    request = SimpleNamespace(user=AuthenticatedUser(token) if token else None)
    return SimpleNamespace(request_context=SimpleNamespace(
        request=request, session=SimpleNamespace(id=session_id),
        lifespan_context={"db": db, "datastore": None, "user_email_hash": email_to_hash("env@example.org")},
    ))


@pytest.fixture
def oauth_on(monkeypatch):
    monkeypatch.setattr(server, "_oauth_provider", object())
    monkeypatch.setattr(server, "_session_user_map", {})


@pytest.fixture
def db(tmp_path):
    connection = server.init_database(str(tmp_path / "rm.db"))
    yield connection
    connection.close()


class TestServerIdentity:
    def test_identity_is_the_token_owner(self, oauth_on):
        assert server._get_user_email_hash(_ctx(_token(ADA))) == email_to_hash(ADA)

    def test_without_a_token_there_is_no_identity(self, oauth_on):
        """Neither the session binding nor RESEARCH_MATCH_USER_EMAIL fills in for a token."""
        server._session_user_map["s1"] = email_to_hash(GRACE)
        assert server._get_user_email_hash(_ctx(None)) == ""

    def test_a_session_binding_cannot_override_the_token(self, oauth_on):
        server._session_user_map["s1"] = email_to_hash(GRACE)
        assert server._get_user_email_hash(_ctx(_token(ADA))) == email_to_hash(ADA)

    def test_a_token_of_another_kind_is_not_an_identity(self, oauth_on):
        from mcp.server.auth.provider import AccessToken
        plain = AccessToken(token="t", client_id="c", scopes=[])
        ctx = _ctx(None)
        ctx.request_context.request.user = AuthenticatedUser(plain)
        assert server._get_user_email_hash(ctx) == ""

    def test_local_mode_is_unchanged(self, monkeypatch):
        monkeypatch.setattr(server, "_oauth_provider", None)
        monkeypatch.setattr(server, "_session_user_map", {})
        assert server._get_user_email_hash(_ctx(_token(ADA))) == email_to_hash("env@example.org")


class TestRegisterTool:
    @staticmethod
    def register(ctx, **fields) -> dict:
        params = server.RegisterInput(**fields)
        return json.loads(asyncio.run(server.research_match_register(params, ctx)))

    def test_hosted_registers_the_signed_in_account_without_asking_for_an_email(self, oauth_on, db):
        result = self.register(_ctx(_token(ADA), db), pseudonym="ada-l")
        assert result["status"] == "registered"
        row = db.execute("SELECT email_hash, pseudonym FROM users").fetchall()
        assert [(r["email_hash"], r["pseudonym"]) for r in row] == [(email_to_hash(ADA), "ada-l")]

    def test_hosted_accepts_the_same_email_as_a_confirmation(self, oauth_on, db):
        result = self.register(_ctx(_token(ADA), db), email=" Ada@Example.org ")
        assert result["status"] == "registered"

    def test_hosted_refuses_to_register_somebody_elses_email(self, oauth_on, db):
        result = self.register(_ctx(_token(ADA), db), email=GRACE)
        assert "error" in result
        assert db.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"] == 0

    def test_hosted_refuses_without_a_token(self, oauth_on, db):
        result = self.register(_ctx(None, db), email=ADA)
        assert "error" in result
        assert db.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"] == 0

    def test_local_still_requires_an_email(self, monkeypatch, db):
        monkeypatch.setattr(server, "_oauth_provider", None)
        monkeypatch.setattr(server, "_session_user_map", {})
        assert "error" in self.register(_ctx(None, db))
        assert self.register(_ctx(None, db), email=ADA)["status"] == "registered"


class TestHostedStartup:
    """main() on Cloud Run (PORT set): never serve the shared backend open by accident."""

    @pytest.fixture
    def cloud_run(self, monkeypatch):
        started = []
        saved = {name: getattr(server.mcp.settings, name) for name in ("host", "port", "transport_security")}
        monkeypatch.setenv("PORT", "8080")
        monkeypatch.setenv("RESEARCH_MATCH_BACKEND", "firestore")  # keeps main() away from SQLite files
        monkeypatch.delenv("RESEARCH_MATCH_ALLOW_UNAUTHENTICATED", raising=False)
        monkeypatch.setattr(sys, "argv", ["research-match"])
        monkeypatch.setattr(server.mcp, "run", lambda **kwargs: started.append(kwargs))
        yield started
        for name, value in saved.items():
            setattr(server.mcp.settings, name, value)

    def test_refuses_to_start_without_authentication(self, cloud_run, monkeypatch):
        monkeypatch.setattr(server, "_oauth_provider", None)
        with pytest.raises(SystemExit) as stopped:
            server.main()
        assert stopped.value.code == 2
        assert cloud_run == []

    def test_explicit_opt_out_starts_unauthenticated(self, cloud_run, monkeypatch):
        monkeypatch.setattr(server, "_oauth_provider", None)
        monkeypatch.setenv("RESEARCH_MATCH_ALLOW_UNAUTHENTICATED", "1")
        server.main()
        assert cloud_run == [{"transport": "streamable-http"}]

    def test_starts_with_oauth(self, cloud_run, monkeypatch):
        config = OAuthConfig(PUBLIC_URL, "id", "secret")
        monkeypatch.setattr(server, "_oauth_provider", SimpleNamespace(config=config))
        server.main()
        assert cloud_run == [{"transport": "streamable-http"}]


class TestBuildProvider:
    NAMES = ("RESEARCH_MATCH_PUBLIC_URL", "RESEARCH_MATCH_GOOGLE_CLIENT_ID",
             "RESEARCH_MATCH_GOOGLE_CLIENT_SECRET")

    @pytest.fixture(autouse=True)
    def clean_env(self, monkeypatch):
        for name in self.NAMES + ("RESEARCH_MATCH_BACKEND", "GOOGLE_APPLICATION_CREDENTIALS"):
            monkeypatch.delenv(name, raising=False)

    def test_nothing_set_means_no_provider(self):
        assert server._build_oauth_provider() is None

    def test_all_set_builds_a_provider(self, monkeypatch):
        for name, value in zip(self.NAMES, (PUBLIC_URL, "id", "secret")):
            monkeypatch.setenv(name, value)
        provider = server._build_oauth_provider()
        assert isinstance(provider, GoogleOAuthProvider)
        assert isinstance(provider.store, MemoryOAuthStore)

    def test_firestore_backend_uses_the_shared_store(self, monkeypatch):
        from src.oauth_provider import FirestoreOAuthStore
        for name, value in zip(self.NAMES, (PUBLIC_URL, "id", "secret")):
            monkeypatch.setenv(name, value)
        monkeypatch.setenv("RESEARCH_MATCH_BACKEND", "firestore")
        assert isinstance(server._build_oauth_provider().store, FirestoreOAuthStore)

    def test_half_a_configuration_stops_the_import(self, monkeypatch):
        monkeypatch.setenv(self.NAMES[0], PUBLIC_URL)
        with pytest.raises(ValueError):
            server._build_oauth_provider()


class TestHostedNeverTouchesItsOwnDisk:
    """prepare_commit reads a folder the caller names: fine on their machine, not on ours."""

    @staticmethod
    def prepare(**fields) -> dict:
        params = server.PrepareCommitInput(**fields)
        return json.loads(asyncio.run(server.research_match_prepare_commit(params, _ctx(_token(ADA)))))

    @pytest.fixture
    def no_disk_access(self, monkeypatch):
        def forbidden(*args, **kwargs):
            raise AssertionError("the hosted server must not read a path or clone a repository")
        monkeypatch.setattr(server, "_import_analyze_repo", forbidden)
        monkeypatch.setattr(server, "_deep_search_clone", forbidden)
        monkeypatch.setattr(server, "_select_key_files", forbidden)

    @pytest.mark.parametrize("fields", [
        {"mode": "extract", "project_path": "/app"},
        {"mode": "extract", "repo_url": "https://github.com/owner/repo"},
        {"mode": "validate", "project_path": "/app", "narrative_json": "{}"},
        {"mode": "submit", "project_path": "/etc", "narrative_json": "{}"},
    ])
    def test_refused_with_oauth(self, oauth_on, no_disk_access, fields):
        fields["project_path"] = os.path.abspath(fields["project_path"]) if "project_path" in fields else None
        result = self.prepare(**{k: v for k, v in fields.items() if v is not None})
        assert "hosted server" in result["error"]
        assert "deep_search" in result["tip"]

    def test_refused_on_cloud_run_even_without_oauth(self, monkeypatch, no_disk_access):
        monkeypatch.setattr(server, "_oauth_provider", None)
        monkeypatch.setenv("PORT", "8080")
        assert "hosted server" in self.prepare(mode="extract", project_path=os.path.abspath("/app"))["error"]

    def test_local_install_still_reads_the_folder(self, monkeypatch, tmp_path):
        monkeypatch.setattr(server, "_oauth_provider", None)
        monkeypatch.delenv("PORT", raising=False)
        result = self.prepare(mode="extract", project_path=str(tmp_path / "missing"))
        assert result["error"].startswith("Directory not found")
