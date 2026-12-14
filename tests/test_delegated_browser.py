"""The delegated browser credential: the authorize URL and its PKCE, the loopback listener and its
one callback, where it may send a request, the sign-in kept in the credential store, and no code,
verifier or token in a repr, an error, a log, the listener's page or a file."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import logging
import re
import socket
import threading
import time
import warnings
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import keyring
import pytest
from conftest import MemoryKeyring
from test_delegated import (
    ACCESS_A,
    ACCESS_B,
    API,
    CLIENT_ID,
    HOST,
    ID_A,
    ISSUER,
    LIFETIME,
    NOW,
    REFRESH_A,
    REFRESH_B,
    SCOPE,
    SECRETS,
    TENANT,
    TOKEN_ENDPOINT,
    _chain,
    _Clock,
    _Entra,
    _error,
    _issued,
)
from test_keyring_store import _entry, _Keychain

from masterly import AccessToken, EntraBrowserCredential, _delegated, _keyring_store
from masterly import __all__ as public_names
from masterly import __doc__ as package_doc
from masterly._delegated import _CALLBACK_PAGE, _MemoryTokenStore
from masterly._keyring_store import _OS_STORE_MODULES

AUTHORIZE_ENDPOINT = f"https://{HOST}/{TENANT}/oauth2/v2.0/authorize"
AUTH_CODE = "auth-code-secret-5a4b3c"
REDIRECT = re.compile(r"http://127\.0\.0\.1:(\d+)/")
_HTTP_LOGGERS = ("httpx", "httpcore.connection", "httpcore.http11")


def _document() -> dict[str, Any]:
    endpoints = {"authorization_endpoint": AUTHORIZE_ENDPOINT, "token_endpoint": TOKEN_ENDPOINT}
    return {"issuer": ISSUER, **endpoints}


def _params(url: str) -> dict[str, str]:
    parsed = parse_qs(urlsplit(url).query, strict_parsing=True)
    assert all(len(values) == 1 for values in parsed.values())
    return {name: values[0] for name, values in parsed.items()}


def _port(url: str) -> int:
    found = REDIRECT.fullmatch(_params(url)["redirect_uri"])
    assert found is not None
    return int(found.group(1))


def _b64decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _signed_in(params: dict[str, str]) -> dict[str, str]:
    return {"code": AUTH_CODE, "state": params["state"]}


class _Browser:
    """Stands in for the person's browser: records each URL it is asked to open and, as Entra
    would, sends the callback to the redirect URI, for real, over the loopback interface."""

    def __init__(
        self,
        callback: Callable[[dict[str, str]], dict[str, str]] | None = _signed_in,
        paths: tuple[str, ...] = (),
    ) -> None:
        self.callback = callback
        self.paths = paths
        self.urls: list[str] = []
        self.responses: list[httpx.Response] = []

    def __call__(self, url: str) -> None:
        self.urls.append(url)
        params = _params(url)
        redirect = params["redirect_uri"]
        # A real browser logs nothing here: only this thread's records, while it sends, are dropped.
        browser_thread = threading.get_ident()

        def not_the_browser(record: logging.LogRecord) -> bool:
            return record.thread != browser_thread

        loggers = [logging.getLogger(name) for name in _HTTP_LOGGERS]
        for logger in loggers:
            logger.addFilter(not_the_browser)
        try:
            # trust_env=False: a proxy in the environment must not carry the loopback request.
            with httpx.Client(trust_env=False, timeout=5) as http:
                for path in self.paths:
                    self.responses.append(http.get(f"{redirect}{path.lstrip('/')}"))
                if self.callback is not None:
                    self.responses.append(http.get(redirect, params=self.callback(params)))
        finally:
            for logger in loggers:
                logger.removeFilter(not_the_browser)


def _credential(
    entra: _Entra, browser: Callable[[str], object], clock: _Clock | None = None, **kwargs: Any
) -> EntraBrowserCredential:
    options: dict[str, Any] = {
        "transport": entra.transport,
        "clock": clock or _Clock(),
        "opener": browser,
        "base_url": API,
        "store": _MemoryTokenStore(),
        **kwargs,
    }
    return EntraBrowserCredential(TENANT, CLIENT_ID, options.pop("scopes", SCOPE), **options)


def _refused_port(port: int) -> None:
    with pytest.raises(ConnectionRefusedError):
        socket.create_connection(("127.0.0.1", port), timeout=1).close()


def test_the_browser_credential_is_exported() -> None:
    assert EntraBrowserCredential is _delegated.EntraBrowserCredential
    assert "EntraBrowserCredential" in public_names
    assert ":class:`EntraBrowserCredential`" in (package_doc or "")


def test_sign_in_opens_one_authorize_url_with_an_s256_challenge_and_a_fresh_state() -> None:
    states: list[str] = []
    for _ in range(2):
        browser = _Browser()
        _credential(_Entra(document=_document()), browser).get_token()

        [url] = browser.urls
        assert url.split("?")[0] == AUTHORIZE_ENDPOINT
        params = _params(url)
        scope = params.pop("scope")
        challenge = params.pop("code_challenge")
        state = params.pop("state")
        redirect_uri = params.pop("redirect_uri")
        assert scope.split() == [SCOPE, "offline_access"]
        assert len(_b64decode(challenge)) == 32
        assert len(_b64decode(state)) * 8 >= 128
        states.append(state)
        assert REDIRECT.fullmatch(redirect_uri)
        assert params == {
            "client_id": CLIENT_ID,
            "response_type": "code",
            "code_challenge_method": "S256",
        }
    assert states[0] != states[1]


def test_the_callback_code_is_exchanged_once_with_its_verifier_as_a_public_client() -> None:
    entra = _Entra(document=_document(), polls=[_issued(ACCESS_A, REFRESH_A, id_token=ID_A)])
    browser = _Browser()

    token = _credential(entra, browser).get_token()

    assert "device_authorization_endpoint" not in entra.document
    params = _params(browser.urls[0])
    assert [r.status_code for r in browser.responses] == [200]
    # The code exchange is the one token request that is not a refresh.
    assert entra.kinds() == ["discovery", "poll"]
    [form] = entra.forms("poll")
    verifier = form.pop("code_verifier")
    assert form == {
        "grant_type": "authorization_code",
        "code": AUTH_CODE,
        "redirect_uri": params["redirect_uri"],
        "client_id": CLIENT_ID,
        "scope": params["scope"],
    }
    assert re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    assert _b64decode(params["code_challenge"]) == digest
    assert isinstance(token, AccessToken)
    assert (token.token, token.expires_at) == (ACCESS_A, NOW + LIFETIME)


def _entra_error(code: str) -> Callable[[dict[str, str]], dict[str, str]]:
    def callback(params: dict[str, str]) -> dict[str, str]:
        described = f"AADSTS: {code} described {' '.join(SECRETS)} {AUTH_CODE}"
        return {"error": code, "error_description": described, "state": params["state"]}

    return callback


FORGED = "forged-state-0123456789abcdef"
FORGED_CODE = "forged-code-0123456789abcdef"


@pytest.mark.parametrize(
    ("callback", "message"),
    [
        pytest.param(
            _entra_error("access_denied"),
            "Entra refused the browser sign-in (access_denied)",
            id="error",
        ),
        pytest.param(
            _entra_error("Not<b>A Code"), "Entra refused the browser sign-in", id="error-not-a-code"
        ),
    ],
)
def test_a_callback_with_an_error_exchanges_nothing(
    callback: Callable[[dict[str, str]], dict[str, str]], message: str
) -> None:
    entra = _Entra(document=_document())

    with pytest.raises(RuntimeError) as raised:
        _credential(entra, _Browser(callback)).get_token()

    assert str(raised.value) == message
    assert entra.kinds() == ["discovery"]


@pytest.mark.parametrize(
    "forged",
    [
        pytest.param(lambda p: {"code": FORGED_CODE, "state": FORGED}, id="wrong-state"),
        pytest.param(lambda p: {"code": FORGED_CODE}, id="no-state"),
        pytest.param(lambda p: {"error": "access_denied"}, id="error-no-state"),
        pytest.param(lambda p: {"state": FORGED, "error": "access_denied"}, id="error-wrong-state"),
        pytest.param(
            lambda p: {"code": FORGED_CODE, "state": [p["state"], p["state"]]}, id="state-twice"
        ),
    ],
)
def test_a_callback_without_the_state_sent_is_refused_and_does_not_consume_the_callback(
    forged: Callable[[dict[str, str]], dict[str, Any]],
) -> None:
    entra = _Entra(document=_document())
    forger, browser = _Browser(forged), _Browser()

    def opener(url: str) -> None:
        forger(url)  # someone who does not hold the state reaches the listener first
        browser(url)

    token = _credential(entra, opener).get_token()

    assert [r.status_code for r in forger.responses] == [404]
    assert [r.status_code for r in browser.responses] == [200]
    assert token.token == ACCESS_A
    assert entra.kinds() == ["discovery", "poll"]
    assert entra.forms("poll")[0]["code"] == AUTH_CODE


def test_a_forged_callback_alone_leaves_the_sign_in_to_time_out() -> None:
    entra = _Entra(document=_document())
    clock = _Clock()
    forger = _Browser(lambda p: {"code": FORGED_CODE, "state": FORGED})

    def forge_and_walk_away(url: str) -> None:
        forger(url)
        clock.now += 300 + 1

    with pytest.raises(RuntimeError, match="not completed within 300 seconds"):
        _credential(entra, forge_and_walk_away, clock).get_token()

    assert [r.status_code for r in forger.responses] == [404]
    assert entra.kinds() == ["discovery"]


@pytest.mark.parametrize(
    "change",
    [
        pytest.param({"authorization_endpoint": "https://evil.example/authorize"}, id="off-host"),
        pytest.param({"authorization_endpoint": f"http://{HOST}/{TENANT}/authorize"}, id="http"),
        pytest.param({"authorization_endpoint": None}, id="missing"),
        pytest.param({"token_endpoint": "https://evil.example/token"}, id="token-off-host"),
        pytest.param({"issuer": f"https://{HOST}/common/v2.0"}, id="issuer"),
    ],
)
def test_a_discovery_document_off_the_pinned_authority_opens_no_browser(
    change: dict[str, Any],
) -> None:
    entra = _Entra(document={**_document(), **change})
    browser = _Browser()

    with pytest.raises(RuntimeError, match="nothing was sent"):
        _credential(entra, browser).get_token()

    assert browser.urls == []
    assert entra.kinds() == ["discovery"]


def test_the_listener_binds_the_loopback_literal_and_closes_after_one_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    servers: list[_delegated._CallbackServer] = []

    class _Recorded(_delegated._CallbackServer):
        def __init__(self) -> None:
            super().__init__()
            servers.append(self)

    monkeypatch.setattr(_delegated, "_CallbackServer", _Recorded)
    bound: list[Any] = []
    browser = _Browser()

    def opener(url: str) -> None:
        bound.append(servers[-1].socket.getsockname())
        browser(url)

    _credential(_Entra(document=_document()), opener).get_token()

    assert bound == [("127.0.0.1", _port(browser.urls[0]))]
    assert servers[0].socket.fileno() == -1
    _refused_port(_port(browser.urls[0]))


def test_a_sign_in_not_completed_in_time_times_out_and_closes_the_port() -> None:
    entra = _Entra(document=_document())
    clock = _Clock()
    urls: list[str] = []

    def walk_away(url: str) -> None:
        urls.append(url)
        clock.now += 300 + 1

    with pytest.raises(RuntimeError, match="not completed within 300 seconds"):
        _credential(entra, walk_away, clock).get_token()

    _refused_port(_port(urls[0]))
    assert entra.kinds() == ["discovery"]


def test_a_client_sending_a_byte_at_a_time_does_not_hold_the_listener_past_the_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    servers: list[_delegated._CallbackServer] = []

    class _Recorded(_delegated._CallbackServer):
        def __init__(self) -> None:
            super().__init__()
            servers.append(self)

    monkeypatch.setattr(_delegated, "_CallbackServer", _Recorded)
    entra = _Entra(document=_document())
    clock = _Clock()
    urls: list[str] = []
    clients: list[socket.socket] = []
    cut = threading.Event()

    def trickle(client: socket.socket) -> None:
        # Each byte comes within the handler's per-read timeout, so only the deadline can end it.
        for _ in range(40):
            if cut.wait(0.5):
                return
            try:
                client.sendall(b"a")
            except OSError:
                return

    def slow_client(url: str) -> None:
        urls.append(url)
        client = socket.create_connection(("127.0.0.1", _port(url)), timeout=5)
        clients.append(client)
        client.sendall(b"GET /?st")
        accepted = time.monotonic() + 5
        while servers[-1].in_flight is None and time.monotonic() < accepted:
            time.sleep(0.01)
        assert servers[-1].in_flight is not None
        threading.Thread(target=trickle, args=(client,), daemon=True).start()
        clock.now += 300 + 1

    started = time.monotonic()
    try:
        with pytest.raises(RuntimeError, match="not completed within 300 seconds"):
            _credential(entra, slow_client, clock).get_token()
        elapsed = time.monotonic() - started
    finally:
        cut.set()

    assert elapsed < 2.0
    assert not any(t.name == "masterly-sign-in" for t in threading.enumerate())
    _refused_port(_port(urls[0]))
    # The cut connection ends: an orderly close, or a reset if bytes were left unread.
    with clients[0], contextlib.suppress(ConnectionResetError):
        assert clients[0].recv(1) == b""
    assert entra.kinds() == ["discovery"]


def test_a_request_off_the_callback_path_is_refused_and_does_not_consume_the_callback() -> None:
    entra = _Entra(document=_document())
    # A path other than the callback's, and the callback's path with no authorization response.
    browser = _Browser(paths=("/favicon.ico", "/"))

    token = _credential(entra, browser).get_token()

    assert [r.status_code for r in browser.responses] == [404, 404, 200]
    assert token.token == ACCESS_A
    assert entra.kinds() == ["discovery", "poll"]
    assert entra.forms("poll")[0]["code"] == AUTH_CODE


def test_uam_fr_011_a_second_credential_refreshes_the_kept_sign_in_without_a_browser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Only the shipped stores: the in-memory backend's stand-in is taken off the list.
    monkeypatch.setattr(_keyring_store, "_OS_STORE_MODULES", _OS_STORE_MODULES)
    keychain = _Keychain()
    keyring.set_keyring(keychain)
    entra = _Entra(document=_document(), refreshes=[_issued(ACCESS_B, REFRESH_B)])
    first, second = _Browser(), _Browser()

    assert _credential(entra, first, store=None).get_token().token == ACCESS_A
    assert _entry(keychain) == {"v": 1, "refresh_token": REFRESH_A}
    assert _credential(entra, second, store=None).get_token().token == ACCESS_B

    assert (len(first.urls), second.urls) == (1, [])
    assert entra.kinds() == ["discovery", "poll", "discovery", "refresh"]
    assert entra.forms("refresh")[0]["refresh_token"] == REFRESH_A
    assert _entry(keychain) == {"v": 1, "refresh_token": REFRESH_B}


def test_uam_fr_011_invalid_grant_empties_the_store_and_the_next_call_opens_the_browser(
    keyring_backend: MemoryKeyring,
) -> None:
    entra = _Entra(
        document=_document(),
        polls=[_issued(ACCESS_A, REFRESH_A), _issued(ACCESS_B, REFRESH_B)],
        refreshes=[_error("invalid_grant")],
    )
    _credential(entra, _Browser(), store=None).get_token()
    browser = _Browser()
    credential = _credential(entra, browser, store=None)

    with pytest.raises(RuntimeError) as raised:
        credential.get_token()

    assert str(raised.value) == "Entra refused the refresh with HTTP 400 (invalid_grant)"
    assert (_entry(keyring_backend), browser.urls) == (None, [])
    assert credential.get_token().token == ACCESS_B
    assert len(browser.urls) == 1
    assert _entry(keyring_backend) == {"v": 1, "refresh_token": REFRESH_B}


def test_uam_nfr_002_no_code_verifier_or_token_reaches_a_log_a_warning_a_repr_an_error_or_a_page(
    caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    caplog.set_level(logging.DEBUG)
    echoed = {
        "error_description": " ".join([*SECRETS, AUTH_CODE]),
        "authorization_code": AUTH_CODE,
        "refresh_token": REFRESH_A,
        "access_token": ACCESS_A,
        "id_token": ID_A,
    }
    errors: list[BaseException] = []
    browsers = [_Browser(paths=("/favicon.ico",)), _Browser(), _Browser(_entra_error("x"))]
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        # A sign-in, after a stray request, then a refresh refused with a body echoing every token.
        signed_in = _Entra(
            document=_document(),
            polls=[_issued(ACCESS_A, REFRESH_A, id_token=ID_A)],
            refreshes=[_error("invalid_grant", **echoed)],
        )
        clock = _Clock()
        store = _MemoryTokenStore()
        credential = _credential(signed_in, browsers[0], clock, store=store)
        credential.get_token()
        held = store.load()
        assert held is not None and held.id_token == ID_A
        shown = [repr(credential), str(credential), repr(store), repr(held), str(held)]
        clock.now += LIFETIME + 1
        # Then a code exchange refused, and a callback error, both echoing the code and tokens.
        refused = _Entra(document=_document(), polls=[_error("invalid_grant", **echoed)])
        for call in (
            credential.get_token,
            _credential(refused, browsers[1]).get_token,
            _credential(_Entra(document=_document()), browsers[2]).get_token,
        ):
            with pytest.raises(RuntimeError) as raised:
                call()
            errors.append(raised.value)

    verifiers = [form["code_verifier"] for e in (signed_in, refused) for form in e.forms("poll")]
    assert len(verifiers) == 2
    assert str(errors[1]).endswith("exchange with HTTP 400 (invalid_grant)")
    for error in errors:
        for link in _chain(error):
            shown += [repr(link), str(link), repr(link.args)]
    shown += [str(w.message) for w in caught] + [capsys.readouterr().err]
    pages = [r.content for b in browsers for r in b.responses]
    assert len(pages) == 4 and all(page == _CALLBACK_PAGE for page in pages[1:])
    sent = [value for b in browsers for value in _params(b.urls[0]).values()]
    for secret in (*SECRETS, AUTH_CODE, *verifiers):
        assert secret not in caplog.text
        assert all(secret not in text for text in shown)
    for value in (*SECRETS, AUTH_CODE, *verifiers, *sent):
        assert all(value.encode() not in page for page in pages)


def test_uam_nfr_002_the_browser_sign_in_writes_no_token_code_or_verifier_to_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    entra = _Entra(
        document=_document(),
        polls=[_issued(ACCESS_A, REFRESH_A, id_token=ID_A)],
        refreshes=[_issued(ACCESS_B, REFRESH_B)],
    )
    clock = _Clock()
    credential = _credential(entra, _Browser(), clock, store=None)

    credential.get_token()
    clock.now += LIFETIME + 1
    assert credential.get_token().token == ACCESS_B

    assert entra.kinds() == ["discovery", "poll", "refresh"]
    verifier = entra.forms("poll")[0]["code_verifier"]
    secrets = (ACCESS_A, ACCESS_B, REFRESH_A, REFRESH_B, ID_A, AUTH_CODE, verifier)
    stderr = capsys.readouterr().err
    files = [path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()]
    for secret in secrets:
        assert secret not in stderr
        assert all(secret.encode() not in content for content in files)
