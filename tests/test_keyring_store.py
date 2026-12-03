"""The sign-in kept in the operating system's credential store: its key, what it holds, a
rotation and a refusal, the process-only fallback, a bad entry, no token in a warning, a log, an
error, a repr or a file, and the package without keyring."""

from __future__ import annotations

import importlib
import json
import logging
import re
import sys
import warnings
from pathlib import Path
from typing import Any

import keyring
import pytest
from conftest import MemoryKeyring
from keyring.backend import KeyringBackend
from keyring.backends import fail, null
from keyring.backends.chainer import ChainerBackend
from keyring.errors import KeyringError
from test_delegated import (
    ACCESS_A,
    ACCESS_B,
    ACCESS_C,
    API,
    CLIENT_ID,
    DEVICE_CODE,
    ID_A,
    LIFETIME,
    REFRESH_A,
    REFRESH_B,
    REFRESH_C,
    SCOPE,
    SECRETS,
    TENANT,
    _chain,
    _Clock,
    _credential,
    _Entra,
    _error,
    _issued,
)

from masterly import EntraDeviceCodeCredential, _keyring_store
from masterly._keyring_store import _OS_STORE_MODULES, _ProcessOnlyWarning

SERVICE = f"masterly:{API}:{TENANT}"
OTHER_API = "https://other.example.com"
OTHER_CLIENT = "9a8b7c6d-5e4f-4a3b-9c2d-1e0f9a8b7c6d"


def _entry(backend: MemoryKeyring, service: str = SERVICE, username: str = CLIENT_ID) -> Any:
    raw = backend.entries.get((service, username))
    return None if raw is None else json.loads(raw)


class _FileKeyring(MemoryKeyring):
    """Stands in for a keyrings.alt file backend: every entry lands in a file under HOME."""

    def set_password(self, service: str, username: str, password: str) -> None:
        (Path.home() / "keyring_pass.cfg").write_text(f"{service} {username} {password}\n")


_FileKeyring.__module__ = "keyrings.alt.file"


class _CryptFile(_FileKeyring):
    """Stands in for another package's file backend, such as keyrings.cryptfile."""


_CryptFile.__module__ = "keyrings.cryptfile.cryptfile"


class _Keychain(MemoryKeyring):
    """Stands in for keyring's own macOS Keychain backend."""


_Keychain.__module__ = "keyring.backends.macOS"


class _KeychainToAFile(_Keychain):
    """Another package's subclass of a store keyring ships, which keeps the entry in a file."""

    def set_password(self, service: str, username: str, password: str) -> None:
        (Path.home() / "keyring_pass.cfg").write_text(f"{service} {username} {password}\n")


_KeychainToAFile.__module__ = "keyrings.cryptfile.cryptfile"


class _Chain(ChainerBackend):
    """A chain of the given backends, in priority order."""

    def __init__(self, *members: KeyringBackend) -> None:
        super().__init__()
        self._members = list(members)

    @property
    def backends(self) -> list[KeyringBackend]:
        return self._members


class _Refusing(MemoryKeyring):
    """A backend that refuses one operation, with a message that repeats what it was given."""

    def __init__(self, refuses: str) -> None:
        super().__init__()
        self.refuses = refuses
        self.calls: list[str] = []

    def _check(self, operation: str, *given: str) -> None:
        self.calls.append(operation)
        if operation == self.refuses:
            raise KeyringError(f"refused to {operation}: {' '.join(given)}")

    def get_password(self, service: str, username: str) -> str | None:
        self._check("get", service, username, *self.entries.values())
        return super().get_password(service, username)

    def set_password(self, service: str, username: str, password: str) -> None:
        self._check("set", service, username, password)
        super().set_password(service, username, password)

    def delete_password(self, service: str, username: str) -> None:
        self._check("delete", service, username, *self.entries.values())
        super().delete_password(service, username)


# An operating-system store that refuses, like the in-memory backend it builds on.
_Refusing.__module__ = MemoryKeyring.__module__


def _process_only(caught: list[warnings.WarningMessage]) -> list[str]:
    return [str(w.message) for w in caught if issubclass(w.category, _ProcessOnlyWarning)]


def test_the_suite_runs_on_the_in_memory_backend(keyring_backend: MemoryKeyring) -> None:
    assert keyring.get_keyring() is keyring_backend
    assert type(keyring.get_keyring()) is MemoryKeyring


def test_uam_fr_011_the_sign_in_is_kept_per_install_tenant_and_client(
    keyring_backend: MemoryKeyring,
) -> None:
    entra = _Entra(
        polls=[_issued(ACCESS_A, REFRESH_A, id_token=ID_A), _issued(ACCESS_C, REFRESH_C)],
        refreshes=[_issued(ACCESS_B, REFRESH_B)],
    )
    clock = _Clock()
    _credential(entra, clock).get_token()

    # Only the refresh token is kept, under the install and tenant, with the client id as user.
    assert list(keyring_backend.entries) == [(SERVICE, CLIENT_ID)]
    assert _entry(keyring_backend) == {"v": 1, "refresh_token": REFRESH_A}
    assert entra.kinds().count("device") == 1

    # A new process for the same install (its trailing / stripped), tenant and client: no sign-in.
    assert _credential(entra, clock, base_url=f"{API}/").get_token().token == ACCESS_B
    assert entra.kinds().count("device") == 1
    assert entra.forms("refresh")[0]["refresh_token"] == REFRESH_A
    assert _entry(keyring_backend) == {"v": 1, "refresh_token": REFRESH_B}

    # Another install signs in for itself.
    assert _credential(entra, clock, base_url=OTHER_API).get_token().token == ACCESS_C
    assert entra.kinds().count("device") == 2
    assert _entry(keyring_backend, f"masterly:{OTHER_API}:{TENANT}") == {
        "v": 1,
        "refresh_token": REFRESH_C,
    }
    assert _entry(keyring_backend) == {"v": 1, "refresh_token": REFRESH_B}


def test_uam_fr_011_another_client_app_signs_in_for_itself(
    keyring_backend: MemoryKeyring,
) -> None:
    entra = _Entra(polls=[_issued(ACCESS_A, REFRESH_A), _issued(ACCESS_B, REFRESH_B)])
    clock = _Clock()
    _credential(entra, clock).get_token()

    credential = EntraDeviceCodeCredential(
        TENANT,
        OTHER_CLIENT,
        SCOPE,
        base_url=API,
        transport=entra.transport,
        clock=clock,
        sleep=clock.sleep,
        prompt=lambda uri, code: None,
    )

    assert credential.get_token().token == ACCESS_B
    assert entra.kinds().count("device") == 2
    assert entra.forms("device")[1]["client_id"] == OTHER_CLIENT
    assert _entry(keyring_backend, username=OTHER_CLIENT) == {"v": 1, "refresh_token": REFRESH_B}
    assert _entry(keyring_backend) == {"v": 1, "refresh_token": REFRESH_A}


def test_uam_fr_011_a_rotation_is_written_and_invalid_grant_deletes_the_entry(
    keyring_backend: MemoryKeyring,
) -> None:
    entra = _Entra(
        polls=[_issued(ACCESS_A, REFRESH_A), _issued(ACCESS_C, REFRESH_C)],
        refreshes=[_issued(ACCESS_B, REFRESH_B), _error("invalid_grant")],
    )
    clock = _Clock()
    credential = _credential(entra, clock)
    credential.get_token()
    assert _entry(keyring_backend) == {"v": 1, "refresh_token": REFRESH_A}

    clock.now += LIFETIME + 1
    assert credential.get_token().token == ACCESS_B
    assert _entry(keyring_backend) == {"v": 1, "refresh_token": REFRESH_B}

    clock.now += LIFETIME + 1
    with pytest.raises(RuntimeError, match=re.escape("(invalid_grant)")):
        credential.get_token()
    assert keyring_backend.entries == {}

    assert credential.get_token().token == ACCESS_C
    assert entra.kinds()[-2:] == ["device", "poll"]
    assert entra.kinds().count("refresh") == 2
    assert _entry(keyring_backend) == {"v": 1, "refresh_token": REFRESH_C}


def test_uam_fr_011_a_kept_refresh_token_refused_in_a_new_process_is_deleted(
    keyring_backend: MemoryKeyring,
) -> None:
    entra = _Entra(refreshes=[_error("invalid_grant")])
    keyring_backend.set_password(SERVICE, CLIENT_ID, json.dumps({"v": 1, "refresh_token": "x"}))
    credential = _credential(entra, _Clock())

    with pytest.raises(RuntimeError, match=re.escape("(invalid_grant)")):
        credential.get_token()
    assert keyring_backend.entries == {}

    assert credential.get_token().token == ACCESS_A
    assert entra.kinds() == ["discovery", "refresh", "device", "poll"]


@pytest.mark.parametrize("chained", [False, True], ids=["alone", "chained"])
def test_uam_nfr_002_a_store_keyring_ships_keeps_the_sign_in(
    chained: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Only the shipped stores: the in-memory backend's stand-in is taken off the list.
    monkeypatch.setattr(_keyring_store, "_OS_STORE_MODULES", _OS_STORE_MODULES)
    keychain = _Keychain()
    keyring.set_keyring(_Chain(keychain, _Keychain()) if chained else keychain)
    entra = _Entra(refreshes=[_issued(ACCESS_B, REFRESH_B)])
    clock = _Clock()

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        _credential(entra, clock).get_token()
        assert _credential(entra, clock).get_token().token == ACCESS_B

    assert _entry(keychain) == {"v": 1, "refresh_token": REFRESH_B}
    assert entra.kinds().count("device") == 1
    assert _process_only(caught) == []


@pytest.mark.parametrize(
    "backend",
    [
        pytest.param(fail.Keyring(), id="fail"),
        pytest.param(null.Keyring(), id="null"),
        pytest.param(_FileKeyring(), id="keyrings.alt.file"),
        pytest.param(_CryptFile(), id="another-package"),
        pytest.param(_KeychainToAFile(), id="subclass-of-an-os-store"),
        pytest.param("test_keyring_store._CryptFile", id="PYTHON_KEYRING_BACKEND"),
        pytest.param(_Chain(MemoryKeyring(), _FileKeyring()), id="chain-with-file"),
        pytest.param(_Chain(_Keychain(), _CryptFile()), id="chain-with-another-package"),
        pytest.param(_Chain(null.Keyring()), id="chain-with-null"),
        pytest.param(_Chain(), id="empty-chain"),
    ],
)
def test_uam_nfr_002_without_an_os_store_the_sign_in_is_process_only(
    backend: KeyringBackend | str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    # The autouse fixture puts the previous backend back.
    if isinstance(backend, str):
        monkeypatch.setenv("PYTHON_KEYRING_BACKEND", backend)
        keyring.core.init_backend()  # the variable is read first, so nothing else is probed
        assert type(keyring.get_keyring()) is _CryptFile
    else:
        keyring.set_keyring(backend)
    entra = _Entra(
        polls=[_issued(ACCESS_A, REFRESH_A, id_token=ID_A), _issued(ACCESS_B, REFRESH_B)],
        refreshes=[_error("invalid_grant")],
    )
    clock = _Clock()
    credential = _credential(entra, clock)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert credential.get_token().token == ACCESS_A
        assert credential.get_token().token == ACCESS_A  # held in this process
        clock.now += LIFETIME + 1
        with pytest.raises(RuntimeError):
            credential.get_token()
        assert credential.get_token().token == ACCESS_B  # the second sign-in

    assert entra.kinds().count("device") == 2
    shown = _process_only(caught)
    assert len(shown) == 1
    assert "process only" in shown[0]
    assert Path.cwd() == tmp_path == Path.home()
    assert not (tmp_path / "keyring_pass.cfg").exists()
    for path in tmp_path.rglob("*"):
        if path.is_file():
            for secret in SECRETS:
                assert secret.encode() not in path.read_bytes()


@pytest.mark.parametrize("refuses", ["set", "get"])
def test_uam_nfr_002_a_store_that_refuses_leaves_the_sign_in_process_only(refuses: str) -> None:
    backend = _Refusing(refuses)
    if refuses == "get":
        backend.entries[(SERVICE, CLIENT_ID)] = json.dumps({"v": 1, "refresh_token": REFRESH_C})
    keyring.set_keyring(backend)
    entra = _Entra(refreshes=[_issued(ACCESS_B, REFRESH_B)])
    clock = _Clock()
    credential = _credential(entra, clock)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert credential.get_token().token == ACCESS_A
        clock.now += LIFETIME + 1
        assert credential.get_token().token == ACCESS_B

    assert entra.kinds() == ["discovery", "device", "poll", "refresh"]
    assert entra.forms("refresh")[0]["refresh_token"] == REFRESH_A
    assert backend.calls == (["get", "set"] if refuses == "set" else ["get"])
    # Nothing was written: the entry a refused read could not return is left as it was.
    assert _entry(backend) == (None if refuses == "set" else {"v": 1, "refresh_token": REFRESH_C})
    shown = _process_only(caught)
    assert len(shown) == 1
    assert f"could not {'save' if refuses == 'set' else 'read'}" in shown[0]
    assert "KeyringError" in shown[0]
    for secret in (*SECRETS, REFRESH_C, SERVICE):
        assert secret not in shown[0]


@pytest.mark.parametrize(
    "entry",
    [
        "{not json stale-entry-5e6f",
        json.dumps({"v": 1, "id_token": "stale-entry-5e6f"}),
        json.dumps({"v": 1, "refresh_token": "", "note": "stale-entry-5e6f"}),
        json.dumps({"v": 2, "refresh_token": "stale-entry-5e6f"}),
        json.dumps(["stale-entry-5e6f"]),
    ],
)
def test_uam_fr_011_an_entry_this_store_did_not_write_is_deleted_unread(
    entry: str, keyring_backend: MemoryKeyring, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    keyring_backend.entries[(SERVICE, CLIENT_ID)] = entry
    entra = _Entra(polls=[_error("access_denied", error_description=entry)])

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with pytest.raises(RuntimeError) as raised:
            _credential(entra, _Clock()).get_token()

    assert keyring_backend.entries == {}
    assert entra.kinds() == ["discovery", "device", "poll"]
    shown = [str(w.message) for w in caught] + [caplog.text]
    shown += [text for link in _chain(raised.value) for text in (repr(link), str(link))]
    assert all("stale-entry-5e6f" not in text for text in shown)


def test_uam_nfr_002_no_token_reaches_a_warning_a_log_an_error_or_a_repr_on_the_cache_path(
    keyring_backend: MemoryKeyring, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    echoed = {"error_description": " ".join(SECRETS), "refresh_token": REFRESH_A}
    shown: list[str] = []
    errors: list[BaseException] = []

    # The happy path: the kept entry, the store and the credential.
    entra = _Entra(refreshes=[_error("invalid_grant", **echoed)])
    clock = _Clock()
    credential = _credential(entra, clock)
    credential.get_token()
    shown += [repr(credential), str(credential), repr(credential._store), str(credential._store)]

    # A store that refuses a delete, saying what it holds, after a refresh Entra refuses.
    refusing = _Refusing("delete")
    refusing.entries = dict(keyring_backend.entries)
    keyring.set_keyring(refusing)
    credential = _credential(entra, clock)
    with pytest.warns(_ProcessOnlyWarning) as caught, pytest.raises(RuntimeError) as raised:
        credential.get_token()
    errors.append(raised.value)
    shown += [str(w.message) for w in caught]
    shown += [repr(credential), repr(credential._store)]

    # A store that refuses to read or to save, saying what it holds or was given.
    for refuses in ("get", "set"):
        refusing = _Refusing(refuses)
        if refuses == "get":
            kept = json.dumps({"v": 1, "refresh_token": REFRESH_B})
            refusing.entries[(SERVICE, CLIENT_ID)] = kept
        keyring.set_keyring(refusing)
        credential = _credential(_Entra(), _Clock())
        with pytest.warns(_ProcessOnlyWarning) as caught:
            credential.get_token()
        shown += [str(w.message) for w in caught]
        shown += [repr(credential), str(credential), repr(credential._store)]

    for error in errors:
        for link in _chain(error):
            shown += [repr(link), str(link), repr(link.args)]
    assert len(shown) > 8
    for secret in (*SECRETS, DEVICE_CODE):
        assert secret not in caplog.text
        for text in shown:
            assert secret not in text


def test_masterly_imports_without_keyring_and_the_default_store_names_the_extra(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def ours(name: str) -> bool:
        return name == "masterly" or name.startswith("masterly.")

    loaded = {name for name in sys.modules if ours(name)}
    monkeypatch.setitem(sys.modules, "keyring", None)
    for name in loaded:
        monkeypatch.delitem(sys.modules, name)
    try:
        fresh = importlib.import_module("masterly")
        assert "EntraDeviceCodeCredential" in fresh.__all__

        with pytest.raises(ImportError, match=re.escape("pip install 'masterly[auth]'")) as raised:
            fresh.EntraDeviceCodeCredential(TENANT, CLIENT_ID, SCOPE, base_url=API)
        assert raised.value.__cause__ is None and raised.value.__suppress_context__

        entra = _Entra()
        clock = _Clock()
        store = importlib.import_module("masterly._delegated")._MemoryTokenStore()
        credential = fresh.EntraDeviceCodeCredential(
            TENANT,
            CLIENT_ID,
            SCOPE,
            base_url=API,
            store=store,
            transport=entra.transport,
            clock=clock,
            sleep=clock.sleep,
            prompt=lambda uri, code: None,
        )
        assert credential.get_token().token == ACCESS_A
    finally:
        for name in [name for name in sys.modules if ours(name) and name not in loaded]:
            del sys.modules[name]
