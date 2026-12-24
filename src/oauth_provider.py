"""OAuth 2.1 authorization server for the hosted (streamable-http) Research Match server.

Who talks to whom:

    MCP client (Claude)  --OAuth 2.1 + PKCE-->  this server  --OpenID Connect-->  Google

The MCP client registers itself (RFC 7591) and runs the authorization-code flow against
this server; the MCP SDK serves ``/register``, ``/authorize``, ``/token`` and ``/revoke``
and calls :class:`GoogleOAuthProvider` for the decisions. This module adds the three
browser steps in between:

    /authorize              (SDK)   stores the request, sends the browser to /oauth/start
    /oauth/start                    binds the flow to this browser (cookie), goes to Google
    /oauth/google/callback          verifies Google's ID token, shows the consent page
    /oauth/consent          (POST)  issues the authorization code, returns to the client

Design rules, each of them load-bearing:

* **Identity is the SHA-256 hash of the Google-verified email**: the same identity the
  rest of Research Match uses. The plain email is shown once on the consent page and is
  never written to storage; Google's own tokens are discarded after the ID token is read.
* **The user approves every client.** Any client can register itself, and Google skips its
  own consent screen for a user who has already signed in to Research Match once, so
  without our consent page a malicious client could obtain a code silently. No code is
  issued before the POST to /oauth/consent.
* **Every browser step is bound to one browser** by a random cookie whose hash is stored
  with the flow, so a link started in one browser cannot be finished in another.
* **Secrets are stored hashed.** Codes, access tokens and refresh tokens are 256-bit random
  strings; storage is keyed by their SHA-256, so a storage leak does not leak live tokens.
* **Codes and refresh tokens are single-use**, consumed atomically (``take``).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import logging
import os
import random
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional, Protocol
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
import jwt  # PyJWT
from pydantic import AnyUrl
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

logger = logging.getLogger("research_match.oauth")

# Lifetimes, in seconds.
FLOW_TTL = 10 * 60               # from /authorize to the consent decision
AUTH_CODE_TTL = 5 * 60           # authorization code, until it is exchanged at /token
ACCESS_TOKEN_TTL = 60 * 60       # access token
REFRESH_TOKEN_TTL = 30 * 24 * 60 * 60  # refresh token; rotated on every use

# FirestoreOAuthStore.take: pauses, in seconds, before each further round of the
# transaction when Firestore keeps aborting it and the record is still there. One round
# is the client's own attempts (5), so the bound is ``len(TAKE_RETRY_DELAYS) + 1`` rounds.
TAKE_RETRY_DELAYS = (0.05, 0.2)

START_PATH = "/oauth/start"
GOOGLE_CALLBACK_PATH = "/oauth/google/callback"
CONSENT_PATH = "/oauth/consent"
MCP_PATH = "/mcp"

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"
GOOGLE_ISSUERS = ("https://accounts.google.com", "accounts.google.com")

MAX_FORM_BYTES = 8 * 1024


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def email_to_hash(email: str) -> str:
    """The identity used everywhere in Research Match: SHA-256 of the normalised email."""
    return _sha256(email.lower().strip())


def _new_secret() -> str:
    """A 256-bit URL-safe random string."""
    return secrets.token_urlsafe(32)


# =============================================================================
# CONFIGURATION
# =============================================================================

@dataclass(frozen=True)
class OAuthConfig:
    """Settings of the hosted deployment's authorization server."""

    public_url: str          # e.g. https://research-match-xxxx.run.app (no trailing slash)
    google_client_id: str
    google_client_secret: str

    ENV_PUBLIC_URL = "RESEARCH_MATCH_PUBLIC_URL"
    ENV_CLIENT_ID = "RESEARCH_MATCH_GOOGLE_CLIENT_ID"
    ENV_CLIENT_SECRET = "RESEARCH_MATCH_GOOGLE_CLIENT_SECRET"

    @classmethod
    def from_env(cls, env: Optional[Dict[str, str]] = None) -> Optional["OAuthConfig"]:
        """Read the configuration, or return None when OAuth is not configured at all.

        A partial configuration is an error: starting a public server that silently has
        no authentication because one variable was mistyped is the failure to avoid.
        """
        env = os.environ if env is None else env
        values = {
            name: (env.get(name) or "").strip()
            for name in (cls.ENV_PUBLIC_URL, cls.ENV_CLIENT_ID, cls.ENV_CLIENT_SECRET)
        }
        if not any(values.values()):
            return None
        missing = [name for name, value in values.items() if not value]
        if missing:
            raise ValueError(
                "Incomplete OAuth configuration; also set: " + ", ".join(sorted(missing))
            )
        public_url = values[cls.ENV_PUBLIC_URL].rstrip("/")
        parsed = urlparse(public_url)
        local = parsed.hostname in ("localhost", "127.0.0.1")
        if parsed.scheme != "https" and not (parsed.scheme == "http" and local):
            raise ValueError(f"{cls.ENV_PUBLIC_URL} must be an https:// URL")
        if not parsed.netloc or parsed.path or parsed.query or parsed.fragment:
            raise ValueError(f"{cls.ENV_PUBLIC_URL} must be an origin only, e.g. https://host")
        return cls(public_url, values[cls.ENV_CLIENT_ID], values[cls.ENV_CLIENT_SECRET])

    @property
    def is_https(self) -> bool:
        return self.public_url.startswith("https://")

    @property
    def resource_url(self) -> str:
        return self.public_url + MCP_PATH

    @property
    def google_redirect_uri(self) -> str:
        return self.public_url + GOOGLE_CALLBACK_PATH

    def auth_settings(self) -> AuthSettings:
        """Settings for FastMCP: this server is both authorization and resource server."""
        return AuthSettings(
            issuer_url=self.public_url,  # type: ignore[arg-type]
            resource_server_url=self.resource_url,  # type: ignore[arg-type]
            client_registration_options=ClientRegistrationOptions(enabled=True),
            revocation_options=RevocationOptions(enabled=True),
        )


# =============================================================================
# STORAGE
# =============================================================================

class OAuthStore(Protocol):
    """Key-value storage with expiry for the authorization server's records.

    ``kind`` is one of: client, flow, login, consent, code, access, refresh.
    ``key`` is a client id or the SHA-256 of a secret, never the secret itself.
    """

    async def put(self, kind: str, key: str, data: Dict[str, Any], expires_at: Optional[float]) -> None: ...

    async def get(self, kind: str, key: str) -> Optional[Dict[str, Any]]: ...

    async def take(self, kind: str, key: str) -> Optional[Dict[str, Any]]:
        """Return the record and delete it, atomically: at most one caller gets it."""
        ...

    async def delete(self, kind: str, key: str) -> None: ...


class MemoryOAuthStore:
    """In-process store: tests and single-process development servers only.

    Not for Cloud Run: instances do not share memory, and a restart signs everyone out.
    """

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._data: Dict[str, Dict[str, tuple]] = {}
        self._clock = clock

    def _live(self, kind: str, key: str) -> Optional[Dict[str, Any]]:
        entry = self._data.get(kind, {}).get(key)
        if entry is None:
            return None
        data, expires_at = entry
        if expires_at is not None and expires_at <= self._clock():
            self._data[kind].pop(key, None)
            return None
        return data

    async def put(self, kind: str, key: str, data: Dict[str, Any], expires_at: Optional[float]) -> None:
        self._data.setdefault(kind, {})[key] = (dict(data), expires_at)

    async def get(self, kind: str, key: str) -> Optional[Dict[str, Any]]:
        data = self._live(kind, key)
        return dict(data) if data is not None else None

    async def take(self, kind: str, key: str) -> Optional[Dict[str, Any]]:
        data = self._live(kind, key)
        if data is not None:
            self._data[kind].pop(key, None)
        return data

    async def delete(self, kind: str, key: str) -> None:
        self._data.get(kind, {}).pop(key, None)


class FirestoreOAuthStore:
    """Firestore store for the hosted deployment: one collection per kind (``oauth_<kind>``).

    Every record carries ``expires_at`` (epoch seconds, checked on every read) and
    ``expire_time`` (a timestamp, for a Firestore TTL policy that deletes old records in
    the background; see the deployment notes in SUBMISSION.md). The Admin SDK bypasses
    ``firestore.rules``, which deny all direct client access to these collections.
    """

    def __init__(self, client: Any = None, clock: Callable[[], float] = time.time) -> None:
        self._client = client
        self._clock = clock

    def _db(self) -> Any:
        if self._client is None:
            from google.cloud import firestore  # type: ignore[import-untyped]
            self._client = firestore.Client()
        return self._client

    def _ref(self, kind: str, key: str) -> Any:
        return self._db().collection(f"oauth_{kind}").document(key)

    def _unwrap(self, snapshot: Any) -> Optional[Dict[str, Any]]:
        if not snapshot.exists:
            return None
        doc = snapshot.to_dict() or {}
        expires_at = doc.get("expires_at")
        if expires_at is not None and expires_at <= self._clock():
            return None
        return doc.get("data") or {}

    def _put_sync(self, kind: str, key: str, data: Dict[str, Any], expires_at: Optional[float]) -> None:
        doc: Dict[str, Any] = {"data": data, "expires_at": expires_at}
        if expires_at is not None:
            doc["expire_time"] = datetime.fromtimestamp(expires_at, tz=timezone.utc)
        self._ref(kind, key).set(doc)

    def _get_sync(self, kind: str, key: str) -> Optional[Dict[str, Any]]:
        return self._unwrap(self._ref(kind, key).get())

    def _take_sync(self, kind: str, key: str) -> Optional[Dict[str, Any]]:
        from google.api_core.exceptions import Aborted  # type: ignore[import-untyped]
        from google.cloud import firestore  # type: ignore[import-untyped]

        ref = self._ref(kind, key)

        @firestore.transactional
        def consume(transaction: Any) -> Optional[Dict[str, Any]]:
            snapshot = ref.get(transaction=transaction)
            if not snapshot.exists:
                return None
            transaction.delete(ref)
            return self._unwrap(snapshot)

        # Callers racing for one record make Firestore abort the losing transactions
        # (ABORTED). The client retries a commit a few times and then gives up with a
        # ValueError caused by the last abort; an abort outside the commit is raised as
        # it is. Losing that race is an ordinary outcome, not an error: if the record is
        # gone, another caller took it and this one answers None. If it is still there,
        # nobody has won yet, so run the transaction again, a bounded number of times.
        # The record is only ever returned by the transaction that deleted it.
        delays = iter(TAKE_RETRY_DELAYS)
        while True:
            try:
                return consume(self._db().transaction())
            except (Aborted, ValueError) as exc:
                if not isinstance(exc, Aborted) and not isinstance(exc.__cause__, Aborted):
                    raise
                if self._get_sync(kind, key) is None:
                    return None
                delay = next(delays, None)
                if delay is None:
                    raise
            # Jittered, so callers that collided do not all come back at the same moment.
            time.sleep(delay * (0.5 + random.random()))

    def _delete_sync(self, kind: str, key: str) -> None:
        self._ref(kind, key).delete()

    async def put(self, kind: str, key: str, data: Dict[str, Any], expires_at: Optional[float]) -> None:
        await asyncio.to_thread(self._put_sync, kind, key, data, expires_at)

    async def get(self, kind: str, key: str) -> Optional[Dict[str, Any]]:
        return await asyncio.to_thread(self._get_sync, kind, key)

    async def take(self, kind: str, key: str) -> Optional[Dict[str, Any]]:
        return await asyncio.to_thread(self._take_sync, kind, key)

    async def delete(self, kind: str, key: str) -> None:
        await asyncio.to_thread(self._delete_sync, kind, key)


# =============================================================================
# GOOGLE (OpenID Connect)
# =============================================================================

@dataclass(frozen=True)
class GoogleIdentity:
    email: str
    email_verified: bool


class GoogleLoginError(Exception):
    """Google sign-in did not produce a usable, verified identity."""


def verify_google_id_token(
    id_token: str,
    *,
    client_id: str,
    nonce: str,
    key_for_token: Callable[[str], Any],
) -> GoogleIdentity:
    """Check an ID token's signature and claims and return the identity it carries.

    ``key_for_token`` returns the public key that must have signed the token (in
    production, the key from Google's JWKS that matches the token's ``kid``).
    """
    try:
        claims = jwt.decode(
            id_token,
            key_for_token(id_token),
            algorithms=["RS256"],
            audience=client_id,
            options={"require": ["exp", "iat", "aud", "iss", "sub"]},
            leeway=30,
        )
    except jwt.PyJWTError as exc:
        raise GoogleLoginError(f"ID token rejected: {exc}") from exc
    if claims.get("iss") not in GOOGLE_ISSUERS:
        raise GoogleLoginError("ID token was not issued by Google")
    token_nonce = claims.get("nonce")
    if not isinstance(token_nonce, str) or not hmac.compare_digest(token_nonce, nonce):
        raise GoogleLoginError("ID token does not belong to this sign-in")
    email = claims.get("email")
    if not isinstance(email, str) or "@" not in email:
        raise GoogleLoginError("Google did not return an email address")
    return GoogleIdentity(email=email, email_verified=claims.get("email_verified") is True)


class GoogleOIDC:
    """The two calls made to Google: build the sign-in URL, turn a code into an identity."""

    def __init__(self, config: OAuthConfig) -> None:
        self._config = config
        self._jwks = jwt.PyJWKClient(GOOGLE_JWKS_URL, cache_keys=True)

    def authorization_url(self, *, state: str, nonce: str) -> str:
        return GOOGLE_AUTH_URL + "?" + urlencode({
            "client_id": self._config.google_client_id,
            "redirect_uri": self._config.google_redirect_uri,
            "response_type": "code",
            "scope": "openid email",
            "state": state,
            "nonce": nonce,
            "prompt": "select_account",
        })

    def _key_for_token(self, id_token: str) -> Any:
        return self._jwks.get_signing_key_from_jwt(id_token).key

    async def fetch_identity(self, *, code: str, nonce: str) -> GoogleIdentity:
        try:
            async with httpx.AsyncClient(timeout=10.0) as http:
                response = await http.post(GOOGLE_TOKEN_URL, data={
                    "code": code,
                    "client_id": self._config.google_client_id,
                    "client_secret": self._config.google_client_secret,
                    "redirect_uri": self._config.google_redirect_uri,
                    "grant_type": "authorization_code",
                })
        except httpx.HTTPError as exc:
            raise GoogleLoginError(f"Could not reach Google: {type(exc).__name__}") from exc
        if response.status_code != 200:
            raise GoogleLoginError(f"Google refused the sign-in code (HTTP {response.status_code})")
        id_token = response.json().get("id_token")
        if not isinstance(id_token, str):
            raise GoogleLoginError("Google returned no ID token")
        # Fetching the signing key is a blocking HTTP call (cached afterwards).
        return await asyncio.to_thread(
            verify_google_id_token, id_token,
            client_id=self._config.google_client_id, nonce=nonce,
            key_for_token=self._key_for_token,
        )


# =============================================================================
# TOKEN MODELS: the SDK's models plus the identity they stand for
# =============================================================================

class IdentityAuthorizationCode(AuthorizationCode):
    email_hash: str


class IdentityRefreshToken(RefreshToken):
    email_hash: str
    resource: Optional[str] = None


class IdentityAccessToken(AccessToken):
    email_hash: str


# =============================================================================
# PROVIDER
# =============================================================================

def _redirect_uri_allowed(uri: str) -> bool:
    """https anywhere, or http on the loopback interface (native apps, RFC 8252)."""
    parsed = urlparse(uri)
    if parsed.fragment:
        return False
    if parsed.scheme == "https":
        return bool(parsed.hostname)
    if parsed.scheme == "http":
        return parsed.hostname in ("localhost", "127.0.0.1", "::1")
    return False


class GoogleOAuthProvider(OAuthAuthorizationServerProvider[
        IdentityAuthorizationCode, IdentityRefreshToken, IdentityAccessToken]):
    """Authorization server whose users sign in with Google."""

    def __init__(
        self,
        config: OAuthConfig,
        store: OAuthStore,
        google: Optional[Any] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self.store = store
        self.google = google if google is not None else GoogleOIDC(config)
        self._clock = clock

    # ----- cookie that binds the browser steps to one browser -----------------

    @property
    def cookie_name(self) -> str:
        # The __Host- prefix makes browsers refuse the cookie unless it is Secure, has
        # Path=/ and no Domain: it cannot be set or overwritten from a sibling subdomain.
        return "__Host-rm_oauth" if self.config.is_https else "rm_oauth"

    def _set_cookie(self, response: Response, value: str) -> None:
        response.set_cookie(
            self.cookie_name, value, max_age=FLOW_TTL, path="/",
            secure=self.config.is_https, httponly=True, samesite="lax",
        )

    def _clear_cookie(self, response: Response) -> None:
        response.delete_cookie(
            self.cookie_name, path="/",
            secure=self.config.is_https, httponly=True, samesite="lax",
        )

    def _same_browser(self, request: Request, flow: Dict[str, Any]) -> bool:
        cookie = request.cookies.get(self.cookie_name, "")
        expected = flow.get("browser_hash", "")
        return bool(cookie) and bool(expected) and hmac.compare_digest(_sha256(cookie), expected)

    # ----- clients -----------------------------------------------------------

    async def get_client(self, client_id: str) -> Optional[OAuthClientInformationFull]:
        data = await self.store.get("client", client_id)
        return OAuthClientInformationFull.model_validate(data) if data else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        for uri in client_info.redirect_uris or []:
            if not _redirect_uri_allowed(str(uri)):
                raise RegistrationError(
                    "invalid_redirect_uri",
                    "redirect_uris must be https:// URLs, or http:// on localhost",
                )
        await self.store.put(
            "client", client_info.client_id,
            client_info.model_dump(mode="json", exclude_none=True), None,
        )

    # ----- /authorize -> /oauth/start -> Google -> consent -> code -------------

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        # Tokens are opaque and only this server accepts them, so the resource indicator
        # carries no authority here; it is still refused when it names another origin.
        if params.resource and not (params.resource.rstrip("/") + "/").startswith(
                self.config.public_url + "/"):
            raise AuthorizeError("invalid_request", "Unknown resource")
        flow_id = _new_secret()
        await self.store.put("flow", _sha256(flow_id), {
            "client_id": client.client_id,
            "client_name": client.client_name or "",
            "redirect_uri": str(params.redirect_uri),
            "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
            "code_challenge": params.code_challenge,
            "state": params.state,
            "scopes": params.scopes or [],
            "resource": params.resource,
        }, self._clock() + FLOW_TTL)
        return f"{self.config.public_url}{START_PATH}?{urlencode({'flow': flow_id})}"

    async def handle_start(self, request: Request) -> Response:
        flow = await self.store.take("flow", _sha256(request.query_params.get("flow", "")))
        if flow is None:
            return self._error_page("This sign-in link has expired or was already used.")
        browser_secret, google_state, nonce = _new_secret(), _new_secret(), _new_secret()
        flow.update(browser_hash=_sha256(browser_secret), nonce=nonce)
        await self.store.put("login", _sha256(google_state), flow, self._clock() + FLOW_TTL)
        response = RedirectResponse(
            self.google.authorization_url(state=google_state, nonce=nonce), status_code=302,
        )
        self._set_cookie(response, browser_secret)
        return self._no_store(response)

    async def handle_google_callback(self, request: Request) -> Response:
        query = request.query_params
        flow = await self.store.take("login", _sha256(query.get("state", "")))
        if flow is None:
            return self._error_page("This sign-in has expired or was already completed.")
        if not self._same_browser(request, flow):
            return self._error_page("This sign-in was started in a different browser.")
        if query.get("error") or not query.get("code"):
            return self._finish(flow, error="access_denied",
                                error_description="Google sign-in was cancelled")
        try:
            identity = await self.google.fetch_identity(code=query["code"], nonce=flow["nonce"])
        except GoogleLoginError as exc:
            logger.warning("Google sign-in failed: %s", exc)
            return self._error_page("Google sign-in could not be verified. Please try again.")
        if not identity.email_verified:
            return self._error_page(
                "This Google account's email address is not verified, so it cannot be used "
                "to sign in to Research Match."
            )
        consent_id = _new_secret()
        flow.pop("nonce", None)
        flow["email_hash"] = email_to_hash(identity.email)
        await self.store.put("consent", _sha256(consent_id), flow, self._clock() + FLOW_TTL)
        # The email is rendered here and nowhere stored.
        return self._no_store(HTMLResponse(_consent_page(
            action=self.config.public_url + CONSENT_PATH,
            consent_id=consent_id,
            client_name=flow.get("client_name") or "An application",
            redirect_host=urlparse(flow["redirect_uri"]).netloc,
            email=identity.email,
        ), headers=_PAGE_HEADERS))

    async def handle_consent(self, request: Request) -> Response:
        body = await request.body()
        if len(body) > MAX_FORM_BYTES:
            return self._error_page("Request too large.")
        form = {k: v[0] for k, v in parse_qs(body.decode("utf-8", errors="replace")).items()}
        flow = await self.store.take("consent", _sha256(form.get("consent", "")))
        if flow is None:
            return self._error_page("This approval page has expired or was already used.")
        if not self._same_browser(request, flow):
            return self._error_page("This sign-in was started in a different browser.")
        if form.get("decision") != "allow":
            return self._finish(flow, error="access_denied",
                                error_description="The user denied the request")
        code = _new_secret()
        expires_at = self._clock() + AUTH_CODE_TTL
        await self.store.put("code", _sha256(code), {
            "scopes": flow["scopes"],
            "expires_at": expires_at,
            "client_id": flow["client_id"],
            "code_challenge": flow["code_challenge"],
            "redirect_uri": flow["redirect_uri"],
            "redirect_uri_provided_explicitly": flow["redirect_uri_provided_explicitly"],
            "resource": flow.get("resource"),
            "email_hash": flow["email_hash"],
        }, expires_at)
        return self._finish(flow, code=code)

    def _finish(self, flow: Dict[str, Any], **params: Optional[str]) -> Response:
        """Send the browser back to the client and end the browser-bound part of the flow."""
        target = construct_redirect_uri(flow["redirect_uri"], state=flow.get("state"), **params)
        response = RedirectResponse(target, status_code=303)
        self._clear_cookie(response)
        return self._no_store(response)

    @staticmethod
    def _no_store(response: Response) -> Response:
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    def _error_page(self, message: str, status_code: int = 400) -> Response:
        return self._no_store(HTMLResponse(
            _page("Sign-in problem", f"<p>{html.escape(message)}</p>"
                  "<p>Close this tab and start again from your Claude app.</p>"),
            status_code=status_code, headers=_PAGE_HEADERS,
        ))

    # ----- /token ------------------------------------------------------------

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> Optional[IdentityAuthorizationCode]:
        data = await self.store.get("code", _sha256(authorization_code))
        if data is None or data["client_id"] != client.client_id:
            return None
        return IdentityAuthorizationCode(code=authorization_code, **data)

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: IdentityAuthorizationCode
    ) -> OAuthToken:
        # The SDK has checked expiry, redirect_uri and the PKCE verifier. Consuming the
        # record here is what makes the code single-use, also under concurrent requests.
        if await self.store.take("code", _sha256(authorization_code.code)) is None:
            raise TokenError("invalid_grant", "Authorization code already used")
        return await self._issue_tokens(
            client_id=authorization_code.client_id,
            scopes=authorization_code.scopes,
            email_hash=authorization_code.email_hash,
            resource=authorization_code.resource,
        )

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> Optional[IdentityRefreshToken]:
        data = await self.store.get("refresh", _sha256(refresh_token))
        if data is None or data["client_id"] != client.client_id:
            return None
        return IdentityRefreshToken(
            token=refresh_token, client_id=data["client_id"], scopes=data["scopes"],
            expires_at=data["expires_at"], email_hash=data["email_hash"],
            resource=data.get("resource"),
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: IdentityRefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        if not set(scopes).issubset(refresh_token.scopes):
            raise TokenError("invalid_scope", "Cannot widen the scopes of a refresh token")
        data = await self.store.take("refresh", _sha256(refresh_token.token))
        if data is None:
            raise TokenError("invalid_grant", "Refresh token already used")
        if data.get("access_key"):
            await self.store.delete("access", data["access_key"])
        return await self._issue_tokens(
            client_id=refresh_token.client_id,
            scopes=scopes or refresh_token.scopes,
            email_hash=refresh_token.email_hash,
            resource=refresh_token.resource,
        )

    async def _issue_tokens(self, *, client_id: str, scopes: list[str], email_hash: str,
                            resource: Optional[str]) -> OAuthToken:
        access, refresh = _new_secret(), _new_secret()
        now = self._clock()
        common = {"client_id": client_id, "scopes": scopes, "email_hash": email_hash,
                  "resource": resource}
        access_expires = int(now + ACCESS_TOKEN_TTL)
        refresh_expires = int(now + REFRESH_TOKEN_TTL)
        await self.store.put("access", _sha256(access), {
            **common, "expires_at": access_expires, "refresh_key": _sha256(refresh),
        }, access_expires)
        await self.store.put("refresh", _sha256(refresh), {
            **common, "expires_at": refresh_expires, "access_key": _sha256(access),
        }, refresh_expires)
        return OAuthToken(
            access_token=access, token_type="Bearer", expires_in=ACCESS_TOKEN_TTL,
            scope=" ".join(scopes) if scopes else None, refresh_token=refresh,
        )

    # ----- every MCP request ---------------------------------------------------

    async def load_access_token(self, token: str) -> Optional[IdentityAccessToken]:
        data = await self.store.get("access", _sha256(token))
        if data is None:
            return None
        return IdentityAccessToken(
            token=token, client_id=data["client_id"], scopes=data["scopes"],
            expires_at=data["expires_at"], resource=data.get("resource"),
            email_hash=data["email_hash"],
        )

    # ----- /revoke -----------------------------------------------------------

    async def revoke_token(self, token: IdentityAccessToken | IdentityRefreshToken) -> None:
        key = _sha256(token.token)
        if isinstance(token, IdentityRefreshToken):
            data = await self.store.take("refresh", key)
            if data and data.get("access_key"):
                await self.store.delete("access", data["access_key"])
        else:
            data = await self.store.take("access", key)
            if data and data.get("refresh_key"):
                await self.store.delete("refresh", data["refresh_key"])

    # ----- wiring --------------------------------------------------------------

    def register_routes(self, mcp: Any) -> None:
        """Add the browser steps to a FastMCP server (they are not behind the bearer check)."""
        mcp.custom_route(START_PATH, methods=["GET"])(self.handle_start)
        mcp.custom_route(GOOGLE_CALLBACK_PATH, methods=["GET"])(self.handle_google_callback)
        mcp.custom_route(CONSENT_PATH, methods=["POST"])(self.handle_consent)


# =============================================================================
# IDENTITY OF THE CURRENT REQUEST
# =============================================================================

def identity_from_context(ctx: Any) -> Optional[str]:
    """Email hash of the user whose access token came with *this* request, if any.

    Read from the HTTP request attached to the MCP message, not from session state: in a
    long-lived MCP session the token is refreshed hourly, and a session id must never be
    enough to act as the user who opened the session.
    """
    try:
        request = ctx.request_context.request
        token = getattr(getattr(request, "user", None), "access_token", None)
    except Exception:
        return None
    if isinstance(token, IdentityAccessToken):
        return token.email_hash
    return None


# =============================================================================
# PAGES
# =============================================================================

# No scripts, no external resources, never framed. `form-action` is deliberately not set:
# Chrome applies it to the redirect that follows the form post, which goes to the client.
_PAGE_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
}

_STYLE = (
    "body{font:16px/1.5 system-ui,sans-serif;max-width:30rem;margin:12vh auto;padding:0 1.25rem;"
    "color:#1c1c1c;background:#fff}h1{font-size:1.35rem}dl{margin:1.25rem 0}"
    "dt{font-size:.85rem;color:#555}dd{margin:0 0 .75rem;font-weight:600;overflow-wrap:anywhere}"
    "button{font:inherit;padding:.6rem 1.1rem;border-radius:.4rem;border:1px solid #1c1c1c;"
    "cursor:pointer;margin-right:.5rem}button[value=allow]{background:#1c1c1c;color:#fff}"
    "button[value=deny]{background:#fff;color:#1c1c1c}small{color:#555}"
    "@media(prefers-color-scheme:dark){body{background:#161616;color:#eee}dt,small{color:#aaa}"
    "button{border-color:#eee}button[value=allow]{background:#eee;color:#161616}"
    "button[value=deny]{background:#161616;color:#eee}}"
)


def _page(title: str, body: str) -> str:
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{html.escape(title)} - Research Match</title><style>{_STYLE}</style></head>"
        f"<body><h1>{html.escape(title)}</h1>{body}</body></html>"
    )


def _consent_page(*, action: str, consent_id: str, client_name: str, redirect_host: str,
                  email: str) -> str:
    esc = html.escape
    return _page("Connect to Research Match", (
        f"<p><strong>{esc(client_name)}</strong> is asking to use your Research Match account.</p>"
        "<dl>"
        f"<dt>Signed in as</dt><dd>{esc(email)}</dd>"
        f"<dt>You will be sent back to</dt><dd>{esc(redirect_host)}</dd>"
        "</dl>"
        "<p>If you allow it, this application can read and change your Research Match "
        "profile, research commits, requests and teams on your behalf.</p>"
        f'<form method="post" action="{esc(action, quote=True)}">'
        f'<input type="hidden" name="consent" value="{esc(consent_id, quote=True)}">'
        '<button type="submit" name="decision" value="allow">Allow</button>'
        '<button type="submit" name="decision" value="deny">Deny</button>'
        "</form>"
        "<p><small>Only allow this if you started the connection yourself. Research Match "
        "stores a SHA-256 hash of your email address, never the address itself.</small></p>"
    ))
