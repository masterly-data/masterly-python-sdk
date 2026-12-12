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

:class:`EntraBrowserCredential` does the same with a browser on this machine instead: the
authorization-code grant with PKCE (S256) over a loopback redirect. A one-shot listener on
``127.0.0.1``, at a port the operating system picks, takes the one callback that carries the
``state`` sent, answers a static page and closes; the code is exchanged with its verifier.

Where a credential goes is pinned before anything is sent, as for the client-credentials
credentials in :mod:`masterly._entra`. The tenant must be a GUID. Its discovery document is fetched
once per credential, over https, from the authority host. Its ``issuer`` must be exactly
``https://<host>/<tenant>/v2.0``, and the endpoints the sign-in uses (``token_endpoint``, with
``device_authorization_endpoint`` or ``authorization_endpoint``) must all be https on that same
host. A document that fails a check sends nothing and opens no browser.

By default the token set is held in memory and its refresh token is kept in the operating
system's credential store (:mod:`masterly._keyring_store`, the ``auth`` extra), under the Masterly
install, the tenant and the client id, so a new process refreshes instead of signing in again.
Both credentials use the same entry, so either refreshes a sign-in the other made for the same
app. No token is ever written to a file: where there is no such store, the sign-in lasts only for
the process. No access, refresh or ID token, no device code, no authorization code and no code
verifier reaches a repr, an exception message, a warning, a log record or the listener's page.
The device code is the secret half of a sign-in and is never shown; the user code is what the
person types. Entra's ``error`` code is named when it refuses a request; its description and the
rest of the body are not repeated.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import math
import socket
import socketserver
import sys
import threading
import time
import webbrowser
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from secrets import token_urlsafe
from typing import Any, ClassVar, Protocol, cast
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from masterly._auth import _REFRESH_SKEW_SECONDS, AccessToken
from masterly._entra import (
    _DEFAULT_AUTHORITY_HOST,
    _ERROR_CODE,
    _TIMEOUT_SECONDS,
    _authority_host,
    _b64url,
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
#: The loopback literal the browser sign-in listens on. Never ``localhost``, which may resolve to
#: ``::1`` or be mapped elsewhere, and never a wildcard address another machine could reach.
_LOOPBACK = "127.0.0.1"
#: How long a person has to finish a browser sign-in, by default.
_BROWSER_TIMEOUT_SECONDS = 300.0
#: How often the wait for the callback looks at the clock, and the listener at its stop flag.
_POLL_SECONDS = 0.1
#: The listener's only page. Static: it repeats nothing the request carried.
_CALLBACK_PAGE = (
    b"<!doctype html><html><head><meta charset=\"utf-8\"><title>Masterly sign-in</title></head>"
    b"<body><p>The sign-in has reached Masterly. You can close this window.</p></body></html>"
)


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


def _prompt_on_stderr(verification_uri: str, user_code: str) -> None:
    """Tell the person where to sign in and the code to enter there."""
    print(
        f"To sign in to Masterly, open {verification_uri} and enter the code {user_code}",
        file=sys.stderr,
        flush=True,
    )


def _open_in_browser(url: str) -> None:
    """Open Entra's sign-in page in the person's browser, or tell them where it is."""
    if not webbrowser.open(url):
        print(
            f"To sign in to Masterly, open {url} in a browser on this machine",
            file=sys.stderr,
            flush=True,
        )


class _CallbackHandler(BaseHTTPRequestHandler):
    """Takes the one callback on ``/`` that carries the ``state`` sent. Anything else is answered
    404 and leaves it waiting."""

    timeout = 2.0  # a connection that sends no request in time is dropped, not left to hold it

    def do_GET(self) -> None:  # noqa: N802 - the name http.server calls
        server = cast(_CallbackServer, self.server)
        parts = urlsplit(self.path)
        query = parse_qs(parts.query, keep_blank_values=True)
        # Only the callback that carries the state sent uses it up. A probe of the port, or a
        # stale or forged callback, is answered 404 and leaves the listener waiting, so a request
        # from anyone who does not hold the state cannot end the sign-in.
        callback = parts.path == "/" and server.carries_state(query)
        if not callback or server.query is not None:
            self._answer(404, b"")
            return
        self._answer(200, _CALLBACK_PAGE)
        server.query = query
        server.received.set()

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        # The default page repeats the request line, which may carry the code.
        self._answer(code, b"")

    def _answer(self, status: int, page: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(page)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - http.server's name
        # The default writes the request line, with the code and state, to stderr.
        pass


class _CallbackServer(HTTPServer):
    """A one-shot listener on the loopback address, at a port the operating system picks."""

    # Not SO_REUSEADDR: on Windows it would let another process bind the same port.
    allow_reuse_address = False

    def __init__(self) -> None:
        self.query: dict[str, list[str]] | None = None
        #: The state the sign-in sent, set before the listener takes a request. While it is None
        #: no request is taken as the callback.
        self.expected_state: str | None = None
        self.received = threading.Event()
        self.in_flight: Any = None
        self._closing = False
        self._lock = threading.Lock()
        super().__init__((_LOOPBACK, 0), _CallbackHandler)
        self.timeout = _POLL_SECONDS

    def server_bind(self) -> None:
        # TCPServer's bind alone: HTTPServer's would look the address up for a name never used.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = _LOOPBACK, int(self.server_address[1])

    def carries_state(self, query: dict[str, list[str]]) -> bool:
        """Whether ``query`` carries exactly one ``state``, and it is the one the sign-in sent."""
        expected = self.expected_state
        values = query.get("state")
        if expected is None or values is None or len(values) != 1:
            return False
        return hmac.compare_digest(values[0].encode("utf-8"), expected.encode("ascii"))

    def process_request(self, request: Any, client_address: Any) -> None:
        with self._lock:
            if self._closing:
                self.shutdown_request(request)
                return
            self.in_flight = request
        try:
            super().process_request(request, client_address)
        finally:
            with self._lock:
                self.in_flight = None

    def abandon(self) -> None:
        """Take no more requests and cut the one in flight. The handler's timeout bounds each
        read, not the request, so a client sending a byte at a time could otherwise hold it."""
        with self._lock:
            self._closing = True
            if self.in_flight is not None:
                with contextlib.suppress(OSError):
                    self.in_flight.shutdown(socket.SHUT_RDWR)

    def handle_error(self, request: Any, client_address: Any) -> None:
        # The default prints a traceback to stderr, which may repeat what the request carried.
        pass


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


class _EntraDelegatedCredential:
    """Pinning, discovery, the refresh and the store; a subclass runs the sign-in."""

    #: The discovery document's endpoints the sign-in uses, each https on the authority host.
    _ENDPOINTS: ClassVar[tuple[str, ...]]

    def __init__(
        self,
        tenant_id: str,
        client_id: str,
        scopes: str | Sequence[str],
        *,
        base_url: str,
        authority_host: str,
        transport: httpx.BaseTransport | None,
        clock: Callable[[], float],
        store: _TokenStore | None,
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
        if store is None:
            # Imported here: the store imports this module, and keyring only when it is built.
            from masterly._keyring_store import _entry_key, _KeyringTokenStore

            # The authority host is part of the key: a refresh token is sent back only to the
            # host that issued it, never to whichever host this credential is pinned to.
            store = _KeyringTokenStore(
                *_entry_key(base_url, self._tenant_id, client_id, self._host)
            )
        self._store: _TokenStore = store
        self._lock = threading.Lock()
        self._endpoints: dict[str, str] | None = None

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
                    tokens = self._refresh(http, endpoints["token_endpoint"], held.refresh_token)
                else:
                    tokens = self._sign_in(http, endpoints)
            self._store.save(tokens)
            return AccessToken(tokens.access_token, tokens.expires_at)

    def _sign_in_afresh(self) -> AccessToken:
        """Run a new interactive sign-in even when a token set is held, and keep the result. The
        held set is replaced only once the sign-in succeeds, so a failed one loses nothing."""
        with self._lock:
            with httpx.Client(
                transport=self._transport, timeout=_TIMEOUT_SECONDS, follow_redirects=False
            ) as http:
                tokens = self._sign_in(http, self._discover(http))
            self._store.save(tokens)
            return AccessToken(tokens.access_token, tokens.expires_at)

    def _discover(self, http: httpx.Client) -> dict[str, str]:
        """The tenant's endpoints, fetched once and checked before they are trusted. Called
        under the credential's lock."""
        if self._endpoints is None:
            self._endpoints = self._fetch_endpoints(http)
        return self._endpoints

    def _fetch_endpoints(self, http: httpx.Client) -> dict[str, str]:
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
        found: dict[str, str] = {}
        for name in self._ENDPOINTS:
            endpoint = document.get(name)
            if not isinstance(endpoint, str) or not _on_authority_host(endpoint, self._host):
                raise RuntimeError(
                    f"Entra discovery names a {name} that is not https on {self._host}; "
                    f"{_NOTHING_SENT}"
                )
            found[name] = endpoint
        return found

    def _sign_in(self, http: httpx.Client, endpoints: dict[str, str]) -> _TokenSet:
        raise NotImplementedError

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


class EntraDeviceCodeCredential(_EntraDelegatedCredential):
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

    _ENDPOINTS = ("device_authorization_endpoint", "token_endpoint")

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
        super().__init__(
            tenant_id,
            client_id,
            scopes,
            base_url=base_url,
            authority_host=authority_host,
            transport=transport,
            clock=clock,
            store=store,
        )
        self._sleep = sleep
        self._prompt = prompt

    def _sign_in(self, http: httpx.Client, endpoints: dict[str, str]) -> _TokenSet:
        """The device-authorization grant: ask for a code, show it, poll until it is used."""
        started = self._clock()
        response = http.post(
            endpoints["device_authorization_endpoint"],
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
                endpoints["token_endpoint"],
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


class EntraBrowserCredential(_EntraDelegatedCredential):
    """A person's token from Entra ID, signed in in a browser on this machine and refreshed when
    it is due.

    The authorization-code grant with PKCE (S256) over a loopback redirect: a listener on
    ``127.0.0.1`` takes Entra's one callback, which must carry the ``state`` sent, and the code
    is exchanged with its verifier. The app registration needs the redirect URI
    ``http://127.0.0.1`` under "Mobile and desktop applications"; Entra accepts any port on it.

    ``tenant_id``, ``client_id``, ``scopes``, ``base_url``, ``authority_host``, ``transport``,
    ``clock`` and ``store`` are as for :class:`EntraDeviceCodeCredential`; the sign-in is kept
    under the same entry, so either credential refreshes one the other made for the same app.

    Args:
        opener: Opens the sign-in URL in the person's browser. By default the system browser,
            and the URL on stderr when there is none.
        timeout: Seconds the person has to finish the sign-in before it is given up.
    """

    _ENDPOINTS = ("authorization_endpoint", "token_endpoint")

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
        opener: Callable[[str], object] = _open_in_browser,
        timeout: float = _BROWSER_TIMEOUT_SECONDS,
        store: _TokenStore | None = None,
    ) -> None:
        valid = isinstance(timeout, (int, float)) and not isinstance(timeout, bool)
        if not valid or not 0 < timeout < math.inf:
            raise ValueError("timeout must be a positive, finite number of seconds")
        super().__init__(
            tenant_id,
            client_id,
            scopes,
            base_url=base_url,
            authority_host=authority_host,
            transport=transport,
            clock=clock,
            store=store,
        )
        self._opener = opener
        self._timeout = float(timeout)

    def _sign_in(self, http: httpx.Client, endpoints: dict[str, str]) -> _TokenSet:
        """Open the authorize page, take the callback on the loopback listener, exchange the
        code with its verifier."""
        verifier = token_urlsafe(64)  # 86 characters, within RFC 7636's 43 to 128
        challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
        state = token_urlsafe(32)
        server = _CallbackServer()
        server.expected_state = state  # before the listening thread takes any request
        stop = threading.Event()

        def serve() -> None:
            while not server.received.is_set() and not stop.is_set():
                server.handle_request()

        listening = threading.Thread(target=serve, name="masterly-sign-in", daemon=True)
        try:
            redirect_uri = f"http://{_LOOPBACK}:{server.server_port}/"
            authorize = endpoints["authorization_endpoint"]
            url = f"{authorize}{'&' if '?' in authorize else '?'}" + urlencode(
                {
                    "client_id": self._client_id,
                    "response_type": "code",
                    "redirect_uri": redirect_uri,
                    "scope": self._scope,
                    "state": state,
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                }
            )
            deadline = self._clock() + self._timeout
            listening.start()
            self._opener(url)
            while not server.received.wait(_POLL_SECONDS):
                if self._clock() >= deadline:
                    raise RuntimeError(
                        f"the browser sign-in was not completed within {self._timeout:g} "
                        "seconds; sign in again"
                    )
        finally:
            stop.set()
            server.abandon()
            if listening.is_alive():
                # Bounded: once cut, the thread ends within one poll of the listening socket.
                listening.join(1.0)
            server.server_close()
        query = server.query or {}
        code = self._callback_value(query, "code")
        returned = self._callback_value(query, "state")
        if returned is None or not hmac.compare_digest(
            returned.encode("utf-8"), state.encode("ascii")
        ):
            raise RuntimeError(f"the callback did not carry the state sent; {_NOTHING_SENT}")
        if "error" in query:
            error = self._callback_value(query, "error")
            named = f" ({error})" if error is not None and _ERROR_CODE.fullmatch(error) else ""
            raise RuntimeError(f"Entra refused the browser sign-in{named}")
        if not code:
            raise RuntimeError("the browser sign-in's callback carries no code")
        now = self._clock()
        response = http.post(
            endpoints["token_endpoint"],
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": self._client_id,
                "scope": self._scope,
                "code_verifier": verifier,
            },
        )
        body = _json_object(response)
        if response.status_code != 200:
            raise _refused("authorization-code exchange", response, _error_code(body))
        return self._token_set(body, now, None)

    @staticmethod
    def _callback_value(query: dict[str, list[str]], name: str) -> str | None:
        """The one value the callback carries for ``name``; None when it carries none or more."""
        values = query.get(name)
        return values[0] if values is not None and len(values) == 1 else None
