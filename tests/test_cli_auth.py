"""``masterly login``, ``logout`` and ``whoami`` against the mock Entra transport the credential
tests use and the in-memory keyring: the entry they address, that login always signs in anew, that
whoami and logout never start a sign-in, and that no token reaches the output."""

from __future__ import annotations

import base64
import json
import sys
from typing import Any

import httpx
import keyring
import pytest
from conftest import MemoryKeyring
from keyring.backends import null
from test_delegated import (
    ACCESS_A,
    ACCESS_B,
    API,
    CLIENT_ID,
    DEVICE_CODE,
    REFRESH_A,
    REFRESH_B,
    SCOPE,
    SECRETS,
    TENANT,
    USER_CODE,
    VERIFICATION_URI,
    _Clock,
    _Entra,
    _error,
    _issued,
)
from test_delegated_browser import AUTH_CODE, _Browser, _document
from test_keyring_store import _entry, _Refusing

from masterly import cli
from masterly._keyring_store import _entry_key

SERVICE = f"masterly:{API}:{TENANT}"
OID = "5b1c0a52-6d0e-4d7e-9c55-0d1f2a3b4c5d"
USER = "ada@contoso.example"
OLD_REFRESH = "refresh-old-1a2b3c"
LOGIN = ["login", "--url", API, "--tenant", TENANT, "--client-id", CLIENT_ID, "--scope", SCOPE]
WHOAMI = ["whoami", "--url", API, "--tenant", TENANT, "--client-id", CLIENT_ID, "--scope", SCOPE]
LOGOUT = ["logout", "--url", API, "--tenant", TENANT, "--client-id", CLIENT_ID]


def _segment(value: dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")


ID_TOKEN = ".".join(
    [
        _segment({"alg": "none"}),
        _segment({"preferred_username": USER, "oid": OID, "tid": TENANT}),
        "signature-secret-9z8y7x",
    ]
)


def _seed(backend: MemoryKeyring, refresh: str = OLD_REFRESH, **where: str) -> None:
    key = (where.get("service", SERVICE), where.get("username", CLIENT_ID))
    backend.entries[key] = json.dumps({"v": 1, "refresh_token": refresh})


def _no_request(request: httpx.Request) -> httpx.Response:
    pytest.fail(f"unexpected request to {request.url}")


def test_device_code_login_keeps_the_refresh_token(
    keyring_backend: MemoryKeyring, capsys: pytest.CaptureFixture[str]
) -> None:
    entra, clock = _Entra(polls=[_issued(ACCESS_A, REFRESH_A, id_token=ID_TOKEN)]), _Clock()
    code = cli.main(
        [*LOGIN, "--device-code"], transport=entra.transport, clock=clock, sleep=clock.sleep
    )
    assert code == 0
    assert entra.kinds() == ["discovery", "device", "poll"]
    assert list(keyring_backend.entries) == [(SERVICE, CLIENT_ID)]
    assert _entry(keyring_backend) == {"v": 1, "refresh_token": REFRESH_A}
    scopes = entra.forms("device")[0]["scope"].split()
    assert scopes == [SCOPE, "openid", "profile", "offline_access"]
    out, err = capsys.readouterr()
    assert f"Signed in to {API} as {USER}" in out
    assert VERIFICATION_URI in err and USER_CODE in err and DEVICE_CODE not in err


def test_browser_login_keeps_the_refresh_token(keyring_backend: MemoryKeyring) -> None:
    entra, browser = _Entra(document=_document()), _Browser()
    code = cli.main(LOGIN, transport=entra.transport, opener=browser)
    assert code == 0
    assert len(browser.urls) == 1
    assert entra.kinds() == ["discovery", "poll"]
    form = entra.forms("poll")[0]
    assert form["code"] == AUTH_CODE and form["code_verifier"]
    assert _entry(keyring_backend) == {"v": 1, "refresh_token": REFRESH_A}


def test_login_with_a_cached_entry_signs_in_anew(
    keyring_backend: MemoryKeyring, capsys: pytest.CaptureFixture[str]
) -> None:
    _seed(keyring_backend)
    entra, clock = _Entra(), _Clock()
    code = cli.main(
        [*LOGIN, "--device-code"], transport=entra.transport, clock=clock, sleep=clock.sleep
    )
    assert code == 0
    assert entra.kinds() == ["discovery", "device", "poll"]
    assert _entry(keyring_backend) == {"v": 1, "refresh_token": REFRESH_A}
    assert OLD_REFRESH not in json.dumps([r.content.decode() for r in entra.requests])
    capsys.readouterr()


def test_a_failed_login_keeps_the_cached_entry(
    keyring_backend: MemoryKeyring, capsys: pytest.CaptureFixture[str]
) -> None:
    _seed(keyring_backend)
    entra, clock = _Entra(polls=[_error("access_denied")]), _Clock()
    code = cli.main(
        [*LOGIN, "--device-code"], transport=entra.transport, clock=clock, sleep=clock.sleep
    )
    assert code == 2
    assert "access_denied" in capsys.readouterr().err
    assert _entry(keyring_backend) == {"v": 1, "refresh_token": OLD_REFRESH}


def test_login_says_when_no_os_store_keeps_the_sign_in(
    capsys: pytest.CaptureFixture[str],
) -> None:
    keyring.set_keyring(null.Keyring())
    entra = _Entra()
    code = cli.main([*LOGIN, "--device-code"], transport=entra.transport)
    assert code != 0
    assert entra.requests == []
    err = capsys.readouterr().err
    assert "was not kept" in err and "Traceback" not in err


def test_login_says_when_the_store_refuses_to_save(capsys: pytest.CaptureFixture[str]) -> None:
    refusing = _Refusing("set")
    keyring.set_keyring(refusing)
    entra, clock = _Entra(), _Clock()
    code = cli.main(
        [*LOGIN, "--device-code"], transport=entra.transport, clock=clock, sleep=clock.sleep
    )
    assert code != 0
    assert refusing.entries == {}
    err = capsys.readouterr().err
    assert "was not kept" in err and REFRESH_A not in err


def test_login_reports_a_listener_or_browser_failure_cleanly(
    keyring_backend: MemoryKeyring, capsys: pytest.CaptureFixture[str]
) -> None:
    def opener(url: str) -> bool:
        raise OSError("no browser")

    assert cli.main(LOGIN, transport=_Entra(document=_document()).transport, opener=opener) == 2
    err = capsys.readouterr().err
    assert "masterly login:" in err and "OSError" in err and "Traceback" not in err


def test_whoami_says_when_the_rotated_sign_in_was_not_kept(
    capsys: pytest.CaptureFixture[str],
) -> None:
    refusing = _Refusing("set")
    keyring.set_keyring(refusing)
    _seed(refusing)
    entra, clock = _Entra(refreshes=[_issued(ACCESS_B, REFRESH_B, id_token=ID_TOKEN)]), _Clock()
    assert cli.main(WHOAMI, transport=entra.transport, clock=clock) == 0
    captured = capsys.readouterr()
    assert "was not kept" in captured.err
    assert REFRESH_B not in captured.err + captured.out


def test_logout_deletes_only_the_named_entry(
    keyring_backend: MemoryKeyring, capsys: pytest.CaptureFixture[str]
) -> None:
    other_client = "00000000-1111-2222-3333-444444444444"
    _seed(keyring_backend)
    _seed(keyring_backend, "refresh-other-client", username=other_client)
    _seed(keyring_backend, "refresh-other-install", service=f"masterly:https://b.example:{TENANT}")
    entra = httpx.MockTransport(_no_request)
    assert cli.main(LOGOUT, transport=entra) == 0
    assert (SERVICE, CLIENT_ID) not in keyring_backend.entries
    assert len(keyring_backend.entries) == 2
    assert f"Signed out of {API}" in capsys.readouterr().out


def test_logout_without_an_entry_exits_zero(
    keyring_backend: MemoryKeyring, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(LOGOUT) == 0
    assert keyring_backend.entries == {}
    assert "No sign-in was kept" in capsys.readouterr().out


def test_whoami_prints_the_signed_in_user(
    keyring_backend: MemoryKeyring, capsys: pytest.CaptureFixture[str]
) -> None:
    _seed(keyring_backend)
    entra, clock = _Entra(refreshes=[_issued(ACCESS_B, REFRESH_B, id_token=ID_TOKEN)]), _Clock()
    assert cli.main(WHOAMI, transport=entra.transport, clock=clock) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"user: {USER}",
        f"oid: {OID}",
        f"tenant: {TENANT}",
        "access token expires: 1970-01-12T14:46:40Z",
    ]
    assert entra.kinds() == ["discovery", "refresh"]
    assert entra.forms("refresh")[0]["scope"].split() == [
        SCOPE,
        "openid",
        "profile",
        "offline_access",
    ]
    assert _entry(keyring_backend) == {"v": 1, "refresh_token": REFRESH_B}


def test_whoami_without_an_entry_never_starts_a_sign_in(
    capsys: pytest.CaptureFixture[str],
) -> None:
    transport = httpx.MockTransport(_no_request)
    assert cli.main(WHOAMI, transport=transport) == 1
    assert "not signed in" in capsys.readouterr().err


def test_whoami_when_entra_refuses_the_refresh(
    keyring_backend: MemoryKeyring, capsys: pytest.CaptureFixture[str]
) -> None:
    _seed(keyring_backend)
    entra = _Entra(refreshes=[_error("invalid_grant")])
    assert cli.main(WHOAMI, transport=entra.transport, clock=_Clock()) == 2
    assert "invalid_grant" in capsys.readouterr().err
    assert entra.kinds() == ["discovery", "refresh"]


def test_no_secret_reaches_the_output_of_any_command(
    keyring_backend: MemoryKeyring, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = _Clock()
    seen = [
        # login with the device code, then the browser
        cli.main(
            [*LOGIN, "--device-code"],
            transport=_Entra(polls=[_issued(ACCESS_A, REFRESH_A, id_token=ID_TOKEN)]).transport,
            clock=clock,
            sleep=clock.sleep,
        ),
        cli.main(
            LOGIN,
            transport=_Entra(
                document=_document(), polls=[_issued(ACCESS_A, REFRESH_A, id_token=ID_TOKEN)]
            ).transport,
            opener=_Browser(),
        ),
        # whoami, then a refused refresh, a refused sign-in, and logout
        cli.main(
            WHOAMI,
            transport=_Entra(
                refreshes=[_issued(ACCESS_B, REFRESH_B, id_token=ID_TOKEN)]
            ).transport,
            clock=clock,
        ),
        cli.main(
            WHOAMI, transport=_Entra(refreshes=[_error("invalid_grant")]).transport, clock=clock
        ),
        cli.main(
            [*LOGIN, "--device-code"],
            transport=_Entra(polls=[_error("access_denied")]).transport,
            clock=clock,
            sleep=clock.sleep,
        ),
        cli.main(LOGOUT),
    ]
    assert seen == [0, 0, 0, 2, 2, 0]
    out, err = capsys.readouterr()
    secrets = (*SECRETS, AUTH_CODE, ID_TOKEN, "signature-secret-9z8y7x", OLD_REFRESH)
    for secret in secrets:
        assert secret not in out and secret not in err


@pytest.mark.parametrize("command", [LOGIN, WHOAMI, LOGOUT])
def test_a_missing_auth_extra_is_a_usage_error(
    command: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setitem(sys.modules, "keyring", None)
    transport = httpx.MockTransport(_no_request)
    assert cli.main(command, transport=transport) == 2
    err = capsys.readouterr().err
    assert "pip install 'masterly[auth]'" in err and "Traceback" not in err


@pytest.mark.parametrize("command", [LOGIN, WHOAMI, LOGOUT])
def test_a_tenant_that_is_not_a_guid_is_a_usage_error(
    command: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    command = [*command[:4], "contoso.onmicrosoft.com", *command[5:]]
    transport = httpx.MockTransport(_no_request)
    assert cli.main(command, transport=transport) == 2
    assert capsys.readouterr().err.startswith("masterly ")


def test_the_entry_key_is_shared_by_the_credentials_and_the_commands() -> None:
    assert _entry_key(f"{API}/", TENANT.upper(), CLIENT_ID) == (SERVICE, CLIENT_ID)
    with pytest.raises(ValueError):
        _entry_key("", TENANT, CLIENT_ID)
    with pytest.raises(ValueError):
        _entry_key(API, TENANT, "")


def test_a_sign_in_at_another_authority_host_has_an_entry_of_its_own() -> None:
    # A refresh token goes back only to the host that issued it: a credential pinned to another
    # authority host must not find the sign-in `masterly login` keeps for the default one.
    assert _entry_key(API, TENANT, CLIENT_ID, "login.microsoftonline.com") == (SERVICE, CLIENT_ID)
    other = _entry_key(API, TENANT, CLIENT_ID, "login.microsoftonline.us")
    assert other == (f"masterly@login.microsoftonline.us:{API}:{TENANT}", CLIENT_ID)
    assert other[0] != SERVICE
    assert _entry_key(API, TENANT, CLIENT_ID, "https://login.microsoftonline.us/") == other
