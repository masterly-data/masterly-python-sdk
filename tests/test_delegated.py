"""The delegated device-code credential: the sign-in it runs, the refresh and rotation, where it
may send a request, and no token or device code in a repr, an error, a log or a file."""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from masterly import Client, TokenProviderError
from masterly import EntraDeviceCodeCredential as exported_device_code
from masterly import __all__ as public_names
from masterly import __doc__ as package_doc
from masterly._auth import _REFRESH_SKEW_SECONDS
from masterly._delegated import EntraDeviceCodeCredential, _MemoryTokenStore

TENANT = "72f988bf-86f1-41af-91ab-2d7cd011db47"
CLIENT_ID = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
SCOPE = "api://masterly-test/user_impersonation"
HOST = "login.microsoftonline.com"
ISSUER = f"https://{HOST}/{TENANT}/v2.0"
DISCOVERY = f"{ISSUER}/.well-known/openid-configuration"
DEVICE_ENDPOINT = f"https://{HOST}/{TENANT}/oauth2/v2.0/devicecode"
TOKEN_ENDPOINT = f"https://{HOST}/{TENANT}/oauth2/v2.0/token"
API = "https://app.example.com"
VERIFICATION_URI = "https://microsoft.com/devicelogin"
USER_CODE = "HJK7-LMN2"
DEVICE_CODE = "device-code-secret-7d6c5b4a"
ACCESS_A = "access-a-1f2e3d"
ACCESS_B = "access-b-4c5b6a"
ACCESS_C = "access-c-7f8e9d"
REFRESH_A = "refresh-a-0a1b2c"
REFRESH_B = "refresh-b-3d4e5f"
REFRESH_C = "refresh-c-6a7b8c"
ID_A = "id-a-9e8d7c"
SECRETS = (DEVICE_CODE, ACCESS_A, ACCESS_B, ACCESS_C, REFRESH_A, REFRESH_B, REFRESH_C, ID_A)
# Below the real time, so the client's own cache always asks the credential (see test below).
NOW = 1_000_000.0
LIFETIME = 3600


def _issued(access: str, refresh: str | None = None, **extra: Any) -> tuple[int, dict[str, Any]]:
    body: dict[str, Any] = {"token_type": "Bearer", "access_token": access, "expires_in": LIFETIME}
    if refresh is not None:
        body["refresh_token"] = refresh
    return 200, {**body, **extra}


def _error(code: str, **extra: Any) -> tuple[int, dict[str, Any]]:
    return 400, {"error": code, "error_description": f"AADSTS: {code} described", **extra}


PENDING = _error("authorization_pending")
SLOW_DOWN = _error("slow_down")


class _Clock:
    """A fake clock whose sleep moves it on and records each wait."""

    def __init__(self) -> None:
        self.now = NOW
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class _Entra:
    """One transport for discovery, the device-authorization endpoint, the token endpoint and
    the Masterly API, recording every request to the identity provider in order."""

    def __init__(
        self,
        *,
        document: dict[str, Any] | None = None,
        device_body: dict[str, Any] | None = None,
        polls: list[tuple[int, dict[str, Any]]] | None = None,
        refreshes: list[tuple[int, dict[str, Any]]] | None = None,
    ) -> None:
        self.document = document or {
            "issuer": ISSUER,
            "device_authorization_endpoint": DEVICE_ENDPOINT,
            "token_endpoint": TOKEN_ENDPOINT,
        }
        self.device_body = device_body or {
            "device_code": DEVICE_CODE,
            "user_code": USER_CODE,
            "verification_uri": VERIFICATION_URI,
            "expires_in": 900,
            "interval": 5,
        }
        self.polls = list(polls or [_issued(ACCESS_A, REFRESH_A, id_token=ID_A)])
        self.refreshes = list(refreshes or [])
        self.on_refresh: Any = None
        self.requests: list[httpx.Request] = []
        self.bearers: list[str] = []
        self.transport = httpx.MockTransport(self.handler)

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(API):
            self.bearers.append(request.headers["Authorization"].removeprefix("Bearer "))
            return httpx.Response(200, json={})
        self.requests.append(request)
        if request.method == "GET" and url == DISCOVERY:
            return httpx.Response(200, json=self.document)
        if url == DEVICE_ENDPOINT:
            return httpx.Response(200, json=self.device_body)
        if url != TOKEN_ENDPOINT:
            return httpx.Response(500)
        if _form(request)["grant_type"] == "refresh_token":
            if self.on_refresh is not None:
                self.on_refresh()
            status, body = self.refreshes.pop(0)
        else:
            status, body = self.polls.pop(0)
        return httpx.Response(status, json=body)

    def kinds(self) -> list[str]:
        def kind(request: httpx.Request) -> str:
            url = str(request.url)
            if url == DISCOVERY:
                return "discovery"
            if url == DEVICE_ENDPOINT:
                return "device"
            if url != TOKEN_ENDPOINT:
                return "elsewhere"
            return "refresh" if _form(request)["grant_type"] == "refresh_token" else "poll"

        return [kind(request) for request in self.requests]

    def forms(self, kind: str) -> list[dict[str, str]]:
        return [_form(r) for r, k in zip(self.requests, self.kinds(), strict=True) if k == kind]


def _form(request: httpx.Request) -> dict[str, str]:
    parsed = parse_qs(request.content.decode("ascii"), strict_parsing=True)
    assert all(len(values) == 1 for values in parsed.values())
    return {name: values[0] for name, values in parsed.items()}


def _credential(
    entra: _Entra, clock: _Clock, prompts: list[tuple[str, str]] | None = None, **kwargs: Any
) -> EntraDeviceCodeCredential:
    shown = prompts if prompts is not None else []
    options: dict[str, Any] = {
        "transport": entra.transport,
        "clock": clock,
        "sleep": clock.sleep,
        "prompt": lambda uri, code: shown.append((uri, code)),
        "base_url": API,
        **kwargs,
    }
    return EntraDeviceCodeCredential(TENANT, CLIENT_ID, options.pop("scopes", SCOPE), **options)


def _chain(error: BaseException) -> list[BaseException]:
    seen: list[BaseException] = []
    current: BaseException | None = error
    while current is not None and current not in seen:
        seen.append(current)
        current = current.__cause__ or current.__context__
    return seen


def test_the_credential_is_exported() -> None:
    assert exported_device_code is EntraDeviceCodeCredential
    assert "EntraDeviceCodeCredential" in public_names
    assert ":class:`EntraDeviceCodeCredential`" in (package_doc or "")


def test_base_url_is_keyword_only_and_its_trailing_slash_is_stripped() -> None:
    store = _MemoryTokenStore()
    with pytest.raises(TypeError):
        EntraDeviceCodeCredential(TENANT, CLIENT_ID, SCOPE, store=store)
    with pytest.raises(TypeError):
        EntraDeviceCodeCredential(TENANT, CLIENT_ID, SCOPE, API, store=store)

    credential = EntraDeviceCodeCredential(TENANT, CLIENT_ID, SCOPE, base_url=f"{API}//")

    assert credential._store._service == f"masterly:{API}:{TENANT}"


def test_sign_in_prompts_with_the_uri_and_user_code_and_polls_at_the_interval() -> None:
    entra = _Entra(polls=[PENDING, SLOW_DOWN, PENDING, SLOW_DOWN, _issued(ACCESS_A, REFRESH_A)])
    clock = _Clock()
    prompts: list[tuple[str, str]] = []

    token = _credential(entra, clock, prompts).get_token()

    assert prompts == [(VERIFICATION_URI, USER_CODE)]
    assert DEVICE_CODE not in repr(prompts)
    assert entra.kinds() == ["discovery", "device"] + ["poll"] * 5
    assert clock.sleeps == [5, 5, 10, 10, 15]
    assert [form["device_code"] for form in entra.forms("poll")] == [DEVICE_CODE] * 5
    assert {form["grant_type"] for form in entra.forms("poll")} == {
        "urn:ietf:params:oauth:grant-type:device_code"
    }
    assert token.token == ACCESS_A
    assert token.expires_at == NOW + 45 + LIFETIME


def test_sign_in_polls_every_five_seconds_when_entra_sets_no_interval() -> None:
    entra = _Entra(polls=[PENDING, _issued(ACCESS_A, REFRESH_A)])
    entra.device_body.pop("interval")
    clock = _Clock()

    _credential(entra, clock).get_token()

    assert clock.sleeps == [5, 5]


@pytest.mark.parametrize(
    "code",
    ["expired_token", "authorization_declined", "access_denied", "bad_verification_code", None],
)
def test_polling_stops_on_a_terminal_error_or_the_deadline(code: str | None) -> None:
    clock = _Clock()
    if code is None:
        # The device code lives 12 s: polls at +5 and +10 are pending, the one at +15 is not sent.
        entra = _Entra(polls=[PENDING, PENDING, PENDING])
        entra.device_body["expires_in"] = 12
    else:
        entra = _Entra(polls=[PENDING, _error(code)])

    with pytest.raises(RuntimeError) as raised:
        _credential(entra, clock).get_token()

    message = str(raised.value)
    if code is None:
        assert "expired before the sign-in was completed" in message
    else:
        assert message == f"Entra refused the device-code sign-in with HTTP 400 ({code})"
    assert "described" not in message
    assert entra.kinds() == ["discovery", "device", "poll", "poll"]


_OFF_HOST = [
    pytest.param({"device_authorization_endpoint": "https://evil.example/devicecode"}, id="device"),
    pytest.param({"token_endpoint": "https://evil.example/token"}, id="token"),
    pytest.param({"device_authorization_endpoint": f"http://{HOST}/{TENANT}/x"}, id="http"),
    pytest.param({"token_endpoint": f"https://{HOST}@evil.example/token"}, id="user-info"),
    pytest.param({"token_endpoint": None}, id="missing"),
    pytest.param({"issuer": f"https://{HOST}/common/v2.0"}, id="issuer"),
]


@pytest.mark.parametrize("change", _OFF_HOST)
def test_a_discovery_document_off_the_pinned_authority_sends_nothing(
    change: dict[str, Any],
) -> None:
    entra = _Entra()
    entra.document.update(change)
    prompts: list[tuple[str, str]] = []

    with pytest.raises(RuntimeError, match="nothing was sent"):
        _credential(entra, _Clock(), prompts).get_token()

    assert entra.kinds() == ["discovery"]
    assert prompts == []


@pytest.mark.parametrize(
    "options",
    [
        {"tenant_id": "common"},
        {"tenant_id": "contoso.onmicrosoft.com"},
        {"authority_host": f"http://{HOST}"},
        {"authority_host": f"https://{HOST}/{TENANT}"},
        {"scopes": "offline_access"},
        {"scopes": []},
        {"client_id": ""},
        {"base_url": ""},
        {"base_url": "/"},
    ],
)
def test_a_tenant_host_or_scope_that_cannot_be_pinned_is_refused_before_any_request(
    options: dict[str, Any],
) -> None:
    entra = _Entra()
    arguments: dict[str, Any] = {
        "tenant_id": TENANT,
        "client_id": CLIENT_ID,
        "scopes": SCOPE,
        "base_url": API,
    }

    with pytest.raises(ValueError):
        EntraDeviceCodeCredential(**{**arguments, **options}, transport=entra.transport)

    assert entra.requests == []


def test_the_client_refreshes_through_the_credential_and_sends_the_rotated_refresh_token() -> None:
    entra = _Entra(refreshes=[_issued(ACCESS_B, REFRESH_B), _issued(ACCESS_C, REFRESH_C)])
    clock = _Clock()
    credential = _credential(entra, clock)
    client = Client(API, credential, transport=entra.transport)

    client.request("GET", "/v1/x")
    client.request("GET", "/v1/x")  # the credential's own token is still good
    clock.now += LIFETIME + 1
    client.request("GET", "/v1/x")
    clock.now += LIFETIME + 1
    client.request("GET", "/v1/x")

    assert entra.bearers == [ACCESS_A, ACCESS_A, ACCESS_B, ACCESS_C]
    assert entra.kinds() == ["discovery", "device", "poll", "refresh", "refresh"]
    first, second = entra.forms("refresh")
    assert (first["grant_type"], first["refresh_token"]) == ("refresh_token", REFRESH_A)
    assert (second["grant_type"], second["refresh_token"]) == ("refresh_token", REFRESH_B)


def test_a_token_within_the_skew_is_refreshed_and_an_unrotated_refresh_token_is_kept() -> None:
    entra = _Entra(refreshes=[_issued(ACCESS_B), _issued(ACCESS_C)])
    clock = _Clock()
    credential = _credential(entra, clock)
    expires_at = credential.get_token().expires_at

    clock.now = expires_at - _REFRESH_SKEW_SECONDS - 1
    assert credential.get_token().token == ACCESS_A
    clock.now = expires_at - _REFRESH_SKEW_SECONDS
    assert credential.get_token().token == ACCESS_B
    clock.now += LIFETIME
    assert credential.get_token().token == ACCESS_C

    assert [form["refresh_token"] for form in entra.forms("refresh")] == [REFRESH_A, REFRESH_A]


def test_invalid_grant_empties_the_store_and_the_next_call_signs_in_again() -> None:
    entra = _Entra(
        polls=[_issued(ACCESS_A, REFRESH_A), _issued(ACCESS_B, REFRESH_B)],
        refreshes=[_error("invalid_grant")],
    )
    clock = _Clock()
    store = _MemoryTokenStore()
    credential = _credential(entra, clock, store=store)
    credential.get_token()
    clock.now += LIFETIME + 1

    with pytest.raises(RuntimeError) as raised:
        credential.get_token()

    assert str(raised.value) == "Entra refused the refresh with HTTP 400 (invalid_grant)"
    assert store.load() is None

    assert credential.get_token().token == ACCESS_B
    assert entra.kinds() == ["discovery", "device", "poll", "refresh", "device", "poll"]
    assert all(REFRESH_A not in r.content.decode("ascii") for r in entra.requests[4:])
    held = store.load()
    assert held is not None and held.refresh_token == REFRESH_B


def test_two_threads_share_one_refresh() -> None:
    entra = _Entra(refreshes=[_issued(ACCESS_B, REFRESH_B)])
    clock = _Clock()
    credential = _credential(entra, clock)
    credential.get_token()
    clock.now += LIFETIME + 1
    in_flight, release = threading.Event(), threading.Event()

    def hold() -> None:
        in_flight.set()
        assert release.wait(5)

    entra.on_refresh = hold
    issued: list[str] = []

    def call() -> None:
        issued.append(credential.get_token().token)

    first = threading.Thread(target=call)
    first.start()
    assert in_flight.wait(5)
    second = threading.Thread(target=call)
    second.start()
    time.sleep(0.1)  # the second caller is now waiting while the first refresh is in flight
    release.set()
    first.join(5)
    second.join(5)

    assert issued == [ACCESS_B, ACCESS_B]
    assert entra.kinds().count("refresh") == 1


def test_no_token_or_device_code_reaches_a_repr_an_error_or_a_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    echoed = {
        "error_description": " ".join(SECRETS),
        "device_code": DEVICE_CODE,
        "refresh_token": REFRESH_A,
        "access_token": ACCESS_A,
        "id_token": ID_A,
    }
    errors: list[BaseException] = []

    # A sign-in refused with an error body that echoes the device code.
    entra = _Entra(polls=[_error("access_denied", **echoed)])
    with pytest.raises(RuntimeError) as raised:
        _credential(entra, _Clock()).get_token()
    errors.append(raised.value)

    # A refresh refused with a body that echoes every token, through the client too.
    entra = _Entra(refreshes=[_error("invalid_grant", **echoed), (400, {"error": ACCESS_A})])
    clock = _Clock()
    store = _MemoryTokenStore()
    credential = _credential(entra, clock, store=store)
    credential.get_token()
    held = store.load()
    assert held is not None and held.id_token == ID_A
    shown = [repr(credential), str(credential), repr(store), repr(held), str(held)]
    clock.now += LIFETIME + 1
    with pytest.raises(RuntimeError) as raised:
        credential.get_token()
    errors.append(raised.value)
    entra.polls.append(_issued(ACCESS_A, REFRESH_A))
    credential.get_token()
    clock.now += LIFETIME + 1
    with pytest.raises(TokenProviderError) as provider_error:
        Client(API, credential, transport=entra.transport).request("GET", "/v1/x")
    errors.append(provider_error.value)

    for error in errors:
        for link in _chain(error):
            shown += [repr(link), str(link), repr(link.args)]
    assert "(invalid_grant)" in str(errors[1])
    assert str(errors[2].__cause__) == "Entra refused the refresh with HTTP 400"
    for secret in SECRETS:
        assert secret not in caplog.text
        for text in shown:
            assert secret not in text


def test_uam_nfr_002_the_core_writes_no_token_to_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    entra = _Entra(refreshes=[_issued(ACCESS_B, REFRESH_B)])
    clock = _Clock()
    # The default prompt: the user code and the URI on stderr, never the device code.
    credential = EntraDeviceCodeCredential(
        TENANT,
        CLIENT_ID,
        SCOPE,
        base_url=API,
        transport=entra.transport,
        clock=clock,
        sleep=clock.sleep,
    )

    credential.get_token()
    clock.now += LIFETIME + 1
    assert credential.get_token().token == ACCESS_B

    assert entra.kinds() == ["discovery", "device", "poll", "refresh"]
    stderr = capsys.readouterr().err
    assert VERIFICATION_URI in stderr and USER_CODE in stderr and DEVICE_CODE not in stderr
    for path in tmp_path.rglob("*"):
        if path.is_file():
            content = path.read_bytes()
            for secret in (ACCESS_A, ACCESS_B, REFRESH_A, REFRESH_B, ID_A):
                assert secret.encode() not in content


@pytest.mark.parametrize(
    "scopes",
    [SCOPE, [SCOPE], [SCOPE, "offline_access"], f"offline_access {SCOPE} offline_access {SCOPE}"],
)
def test_every_request_is_a_public_clients_with_offline_access_once(scopes: Any) -> None:
    entra = _Entra(polls=[PENDING, _issued(ACCESS_A, REFRESH_A)])
    entra.refreshes = [_issued(ACCESS_B, REFRESH_B)]
    clock = _Clock()
    credential = _credential(entra, clock, scopes=scopes)
    credential.get_token()
    clock.now += LIFETIME + 1
    credential.get_token()

    assert entra.kinds() == ["discovery", "device", "poll", "poll", "refresh"]
    assert entra.requests[0].content == b""
    for request in entra.requests[1:]:
        form = _form(request)
        assert form["client_id"] == CLIENT_ID
        assert form["scope"].split() == [SCOPE, "offline_access"]
        for forbidden in ("client_secret", "client_assertion", "client_assertion_type", "resource"):
            assert forbidden not in form
