"""Entra ID delegated sign-in for a person, with the device-code flow, and the tokens it yields
kept for the next run in the operating system's credential store.

:class:`EntraDeviceCodeCredential` is a :class:`~masterly.TokenProvider` that acts for the person
who signs in, as a public client: it carries no client secret and no client assertion. The first
time it is asked for a token it runs the device-authorization grant (RFC 8628) against one Entra
tenant. It shows the person a verification URI and a short user code, and they finish the sign-in
in a browser, on any device, while it polls the token endpoint at the interval Entra sets. It then
keeps the access token and the refresh token in memory and, when the access token is within
``_REFRESH_SKEW_SECONDS`` of expiring, swaps the refresh token for a new pair, keeping the rotated
refresh token Entra returns. A refresh token Entra refuses (``invalid_grant``) is dropped, and the
next call signs the person in again. Concurrent callers wait for one sign-in or one refresh.

Where a credential goes is pinned before anything is sent, as for the client-credentials
credentials in :mod:`masterly._entra`. The tenant must be a GUID. Its discovery document is fetched
once per credential, over https, from the authority host. Its ``issuer`` must be exactly
``https://<host>/<tenant>/v2.0``, and its ``device_authorization_endpoint`` and
``token_endpoint`` must both be https on that same host. A document that fails a check sends
nothing.

By default the token set is held in memory and its refresh token is kept in the operating
system's credential store (:mod:`masterly._keyring_store`, the ``auth`` extra), under the Masterly
install, the tenant and the client id, so a new process refreshes instead of signing in again.
No token is ever written to a file: where there is no such store, the sign-in lasts only for the
process. No access, refresh or ID token and no device code reaches a repr, an exception message, a
warning or a log record. The device code is
the secret half of a sign-in and is never shown; the user code is what the person types. Entra's
``error`` code is named when it refuses a request; its description and the rest of the body are
not repeated.
"""

from __future__ import annotations

import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, NamedTuple, Protocol

import httpx

from masterly._auth import _REFRESH_SKEW_SECONDS, AccessToken
from masterly._entra import (
    _DEFAULT_AUTHORITY_HOST,
    _ERROR_CODE,
    _TIMEOUT_SECONDS,
    _authority_host,
    _json_object,
    _on_authority_host,
    _tenant,
)

_DEVICE_CODE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
#: Asked for on every request, so Entra issues a refresh token with the access token.
_OFFLINE_ACCESS = "offline_access"
#: RFC 8628 §3.5: poll every 5 seconds when the device-authorization response sets no interval,
#: and 5 seconds more slowly each time the token endpoint answers ``slow_down``.
_DEFAULT_INTERVAL_SECONDS = 5.0
_SLOW_DOWN_SECONDS = 5.0
#: Never poll faster than this, whatever interval the response sets.
_MIN_INTERVAL_SECONDS = 1.0
_NOTHING_SENT = "nothing was sent"


@dataclass(frozen=True)
class _TokenSet:
    """The tokens one sign-in yields. Every token is left out of the repr."""

    access_token: str = field(repr=False)
    expires_at: float
    refresh_token: str | None = field(default=None, repr=False)
    id_token: str | None = field(default=None, repr=False)


class _TokenStore(Protocol):
    """Where a credential keeps its token set between calls."""

    def load(self) -> _TokenSet | None: ...

    def save(self, tokens: _TokenSet) -> None: ...

    def delete(self) -> None: ...


class _MemoryTokenStore:
    """A token set held in this process only, and gone when it exits."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tokens: _TokenSet | None = None

    def load(self) -> _TokenSet | None:
        with self._lock:
            return self._tokens

    def save(self, tokens: _TokenSet) -> None:
        with self._lock:
            self._tokens = tokens

    def delete(self) -> None:
        with self._lock:
            self._tokens = None

    def __repr__(self) -> str:
        return f"_MemoryTokenStore(holds_tokens={self._tokens is not None})"


class _Endpoints(NamedTuple):
    device_authorization: str
    token: str


def _prompt_on_stderr(verification_uri: str, user_code: str) -> None:
    """Tell the person where to sign in and the code to enter there."""
    print(
        f"To sign in to Masterly, open {verification_uri} and enter the code {user_code}",
        file=sys.stderr,
        flush=True,
    )


def _error_code(body: dict[str, Any] | None) -> str | None:
    """Entra's ``error`` code, when it is one; anything else in that field is not repeated."""
    code = body.get("error") if body is not None else None
    return code if isinstance(code, str) and _ERROR_CODE.fullmatch(code) else None


def _refused(what: str, response: httpx.Response, code: str | None) -> RuntimeError:
    named = f" ({code})" if code is not None else ""
    return RuntimeError(f"Entra refused the {what} with HTTP {response.status_code}{named}")


def _seconds(value: object) -> float | None:
    """A positive, finite number of seconds from a JSON field, or None."""
    # ASCII digits only: int() raises on others ("²"), and its message would repeat the value.
    if isinstance(value, str) and value.isascii() and value.isdigit():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if 0 < value < float("inf") else None


def _scope(scopes: str | Sequence[str]) -> str:
    """The caller's scopes, each once, then ``offline_access`` once."""
    given = scopes.split() if isinstance(scopes, str) else list(scopes)
    ordered: list[str] = []
    for scope in given:
        if not isinstance(scope, str) or not scope or any(c.isspace() for c in scope):
            raise ValueError("each scope must be a non-empty string with no whitespace")
        if scope != _OFFLINE_ACCESS and scope not in ordered:
            ordered.append(scope)
    if not ordered:
        raise ValueError(
            "scopes must name the Masterly API's delegated scope, e.g. "
            "'api://<application id>/user_impersonation'"
        )
    return " ".join([*ordered, _OFFLINE_ACCESS])


class EntraDeviceCodeCredential:
    """A person's token from Entra ID, signed in with a device code and refreshed when it is due.

    Args:
        tenant_id: The Entra tenant's GUID.
        client_id: The public client app registration's application (client) id.
        scopes: The Masterly API's delegated scope or scopes. ``offline_access`` is added.
        base_url: The Masterly install the tokens are for, as given to :class:`~masterly.Client`.
            It keys the sign-in kept in the credential store, with the tenant and the client id.
        authority_host: The Entra authority host. Use the default unless the tenant lives in a
            national cloud.
        transport: An httpx transport, for tests.
        clock: Seconds since the epoch, for tests.
        sleep: Waits between polls, for tests.
        prompt: Shows the verification URI and the user code to the person. Writes them to
            stderr by default.
        store: Where the token set is kept. By default, in memory with the refresh token in the
            operating system's credential store, which needs ``pip install 'masterly[auth]'``.
    """

    def __init__(
        self,
        tenant_id: str,
        client_id: str,
        scopes: str | Sequence[str],
        *,
        base_url: str,
        authority_host: str = _DEFAULT_AUTHORITY_HOST,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        prompt: Callable[[str, str], None] = _prompt_on_stderr,
        store: _TokenStore | None = None,
    ) -> None:
        self._tenant_id = _tenant(tenant_id)
        self._host = _authority_host(authority_host)
        if not client_id:
            raise ValueError("client_id is required")
        self._client_id = client_id
        self._scope = _scope(scopes)
        base_url = base_url.rstrip("/")
        if not base_url:
            raise ValueError("base_url is required")
        self._transport = transport
        self._clock = clock
        self._sleep = sleep
        self._prompt = prompt
        if store is None:
            # Imported here: the store imports this module, and keyring only when it is built.
            from masterly._keyring_store import _KeyringTokenStore

            store = _KeyringTokenStore(f"masterly:{base_url}:{self._tenant_id}", client_id)
        self._store: _TokenStore = store
        self._lock = threading.Lock()
        self._endpoints: _Endpoints | None = None

    @property
    def _issuer(self) -> str:
        return f"https://{self._host}/{self._tenant_id}/v2.0"

    def get_token(self) -> AccessToken:
        # One lock around the whole check-refresh-store sequence: a second caller waits for the
        # first one's sign-in or refresh and then uses its result, so a rotated refresh token is
        # never sent twice.
        with self._lock:
            held = self._store.load()
            if held is not None and self._clock() < held.expires_at - _REFRESH_SKEW_SECONDS:
                return AccessToken(held.access_token, held.expires_at)
            with httpx.Client(
                transport=self._transport, timeout=_TIMEOUT_SECONDS, follow_redirects=False
            ) as http:
                endpoints = self._discover(http)
                if held is not None and held.refresh_token:
                    tokens = self._refresh(http, endpoints.token, held.refresh_token)
                else:
                    tokens = self._sign_in(http, endpoints)
            self._store.save(tokens)
            return AccessToken(tokens.access_token, tokens.expires_at)

    def _discover(self, http: httpx.Client) -> _Endpoints:
        """The tenant's endpoints, fetched once and checked before they are trusted. Called
        under the credential's lock."""
        if self._endpoints is None:
            self._endpoints = self._fetch_endpoints(http)
        return self._endpoints

    def _fetch_endpoints(self, http: httpx.Client) -> _Endpoints:
        response = http.get(f"{self._issuer}/.well-known/openid-configuration")
        if response.status_code != 200:
            raise RuntimeError(
                f"Entra discovery for tenant {self._tenant_id} answered HTTP "
                f"{response.status_code}; {_NOTHING_SENT}"
            )
        document = _json_object(response)
        if document is None:
            raise RuntimeError(f"Entra discovery did not answer a JSON object; {_NOTHING_SENT}")
        if document.get("issuer") != self._issuer:
            raise RuntimeError(
                f"Entra discovery does not name the issuer {self._issuer}; {_NOTHING_SENT}"
            )
        found: list[str] = []
        for name in ("device_authorization_endpoint", "token_endpoint"):
            endpoint = document.get(name)
            if not isinstance(endpoint, str) or not _on_authority_host(endpoint, self._host):
                raise RuntimeError(
                    f"Entra discovery names a {name} that is not https on {self._host}; "
                    f"{_NOTHING_SENT}"
                )
            found.append(endpoint)
        return _Endpoints(*found)

    def _sign_in(self, http: httpx.Client, endpoints: _Endpoints) -> _TokenSet:
        """The device-authorization grant: ask for a code, show it, poll until it is used."""
        started = self._clock()
        response = http.post(
            endpoints.device_authorization,
            data={"client_id": self._client_id, "scope": self._scope},
        )
        body = _json_object(response)
        if response.status_code != 200 or body is None:
            raise _refused("device-code request", response, _error_code(body))
        device_code = body.get("device_code")
        user_code = body.get("user_code")
        verification_uri = body.get("verification_uri")
        lifetime = _seconds(body.get("expires_in"))
        if (
            not isinstance(device_code, str)
            or not device_code
            or not isinstance(user_code, str)
            or not user_code
            or not isinstance(verification_uri, str)
            or not verification_uri.startswith("https://")
            or lifetime is None
        ):
            raise RuntimeError("Entra's device-code response is incomplete")
        interval = max(
            _seconds(body.get("interval")) or _DEFAULT_INTERVAL_SECONDS, _MIN_INTERVAL_SECONDS
        )
        deadline = started + lifetime
        self._prompt(verification_uri, user_code)
        while True:
            self._sleep(interval)
            now = self._clock()
            if now >= deadline:
                raise RuntimeError(
                    "the device code expired before the sign-in was completed; sign in again"
                )
            response = http.post(
                endpoints.token,
                data={
                    "grant_type": _DEVICE_CODE_GRANT,
                    "device_code": device_code,
                    "client_id": self._client_id,
                    "scope": self._scope,
                },
            )
            body = _json_object(response)
            if response.status_code == 200:
                return self._token_set(body, now, None)
            code = _error_code(body)
            if code == "authorization_pending":
                continue
            if code == "slow_down":
                interval += _SLOW_DOWN_SECONDS
                continue
            # expired_token, authorization_declined, access_denied, bad_verification_code and
            # anything else end the sign-in.
            raise _refused("device-code sign-in", response, code)

    def _refresh(self, http: httpx.Client, token_endpoint: str, refresh: str) -> _TokenSet:
        """A new token set for the refresh token. One Entra refuses is dropped from the store."""
        now = self._clock()
        response = http.post(
            token_endpoint,
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh,
                "client_id": self._client_id,
                "scope": self._scope,
            },
        )
        body = _json_object(response)
        if response.status_code != 200:
            code = _error_code(body)
            if code == "invalid_grant":
                # Revoked, expired or already rotated: never send it again. The next call signs
                # the person in afresh.
                self._store.delete()
            raise _refused("refresh", response, code)
        return self._token_set(body, now, refresh)

    @staticmethod
    def _token_set(body: dict[str, Any] | None, now: float, refresh: str | None) -> _TokenSet:
        """The token set in a token response. A refresh token Entra rotates replaces the one
        sent; when it returns none, the one sent is kept."""
        body = body or {}
        access = body.get("access_token")
        if not isinstance(access, str) or not access:
            raise RuntimeError("Entra's token response carries no access_token")
        lifetime = _seconds(body.get("expires_in"))
        if lifetime is None:
            raise RuntimeError("Entra's token response carries no usable expires_in")
        rotated = body.get("refresh_token")
        identity = body.get("id_token")
        return _TokenSet(
            access_token=access,
            expires_at=now + lifetime,
            refresh_token=rotated if isinstance(rotated, str) and rotated else refresh,
            id_token=identity if isinstance(identity, str) and identity else None,
        )

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(tenant_id={self._tenant_id!r}, client_id={self._client_id!r})"
        )
