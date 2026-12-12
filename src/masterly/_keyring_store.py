"""A person's sign-in kept in the operating system's credential store, through ``keyring``.

:class:`_KeyringTokenStore` is the store :class:`~masterly._delegated.EntraDeviceCodeCredential`
uses when it is given none. It holds the whole token set in memory, and keeps only the refresh
token in the credential store, as a small JSON object under one entry: the service names the
Masterly install and the Entra tenant (and the authority host, when it is not the default), and
the username is the client id, so no two installs, client apps or authority hosts share a
sign-in. A credential in a new process reads that entry and refreshes, instead
of asking the person to sign in again. The access and ID tokens are never written: they are not
needed to skip a sign-in, and Windows Credential Manager refuses an entry much over 2.5 KB.

The sign-in never rests in a file. The refresh token is kept only when the selected backend is an
operating-system store that keyring itself ships: the macOS Keychain, Windows Credential Manager,
the Secret Service, libsecret or KWallet; for a chain, every backend in it must be one. Any other
backend (fail, null, ``keyrings.alt``, another package's, or one ``PYTHON_KEYRING_BACKEND`` names)
leaves the sign-in in this process only, until it exits. The same goes from the first time the store
refuses to read, save or delete the entry. Either way the store warns once. The warning names the
backend's or the error's class and nothing else: a backend's error message may repeat the value.

An entry that is not this format, or holds no refresh token, is deleted unread. ``keyring`` is
imported when the store is built, never with :mod:`masterly`.
"""

from __future__ import annotations

import importlib
import json
import threading
import warnings
from typing import Any

from masterly._delegated import _MemoryTokenStore, _TokenSet
from masterly._entra import _DEFAULT_AUTHORITY_HOST, _authority_host, _tenant

_FORMAT_VERSION = 1
_INSTALL_HINT = "pip install 'masterly[auth]'"
#: The modules of the operating-system stores keyring ships. A backend is trusted with the entry
#: only when its own class is defined in one of them: not a subclass elsewhere, not another
#: package's backend, which may keep the entry in a file.
_OS_STORE_MODULES = frozenset(
    {
        "keyring.backends.macOS",
        "keyring.backends.Windows",
        "keyring.backends.SecretService",
        "keyring.backends.libsecret",
        "keyring.backends.kwallet",
    }
)


class _ProcessOnlyWarning(UserWarning):
    """The sign-in is kept in this process only, because no operating-system store will keep it."""


def _entry_key(
    base_url: str,
    tenant_id: str,
    client_id: str,
    authority_host: str = _DEFAULT_AUTHORITY_HOST,
) -> tuple[str, str]:
    """The entry's service and username for one install, tenant and client app, signed in at one
    authority host. The credentials and the command line both address the entry through this.

    A refresh token goes back only to the authority host that issued it: a credential pinned to
    another host must not find, and send there, a sign-in made at this one. A sign-in at the
    default host keeps the service name it always had; one at another host is kept under a
    service name that names that host."""
    base_url = base_url.rstrip("/")
    if not base_url:
        raise ValueError("base_url is required")
    if not client_id:
        raise ValueError("client_id is required")
    host = _authority_host(authority_host)
    if host == _DEFAULT_AUTHORITY_HOST:
        return f"masterly:{base_url}:{_tenant(tenant_id)}", client_id
    # `masterly@` never begins the default form, and a host holds no `:`, so no two hosts, and
    # no host and the default, can name the same entry.
    return f"masterly@{host}:{base_url}:{_tenant(tenant_id)}", client_id


def _import_keyring() -> Any:
    try:
        return importlib.import_module("keyring")
    except ImportError:
        raise ImportError(
            "keeping a person's sign-in in the operating system's credential store needs keyring: "
            f"{_INSTALL_HINT}"
        ) from None


def _not_an_os_store(backend: Any) -> str | None:
    """Why the selected backend is not an operating-system store, or None when it is one."""
    chainer = importlib.import_module("keyring.backends.chainer")
    members = list(backend.backends) if isinstance(backend, chainer.ChainerBackend) else [backend]
    if not members:
        return f"keyring backend {type(backend).__name__} chains no backend"
    for member in members:
        if type(member).__module__ not in _OS_STORE_MODULES:
            return f"keyring backend {type(member).__name__} is not an operating-system store"
    return None


def _refresh_token(entry: object) -> str | None:
    """The refresh token in a stored entry, or None when the entry is not one this store wrote."""
    if not isinstance(entry, str):
        return None
    try:
        document = json.loads(entry)
    except ValueError:
        return None
    if not isinstance(document, dict) or document.get("v") != _FORMAT_VERSION:
        return None
    refresh = document.get("refresh_token")
    return refresh if isinstance(refresh, str) and refresh else None


class _KeyringTokenStore:
    """A token set held in this process, with its refresh token kept in the credential store.

    Args:
        service: The entry's service name: the Masterly install and the Entra tenant.
        username: The entry's username: the client id.
    """

    def __init__(self, service: str, username: str) -> None:
        self._keyring = _import_keyring()
        self._service = service
        self._username = username
        self._memory = _MemoryTokenStore()
        self._lock = threading.Lock()
        # The backend, once vetted; None once the store keeps the sign-in in this process only.
        self._backend: Any = None
        self._vetted = False

    def load(self) -> _TokenSet | None:
        with self._lock:
            held = self._memory.load()
            if held is not None or not self._persisting():
                return held
            try:
                entry = self._backend.get_password(self._service, self._username)
            except Exception as error:
                self._process_only("read", error)
                return None
            if entry is None:
                return None
            refresh = _refresh_token(entry)
            if refresh is None:
                self._delete_entry()
                return None
            # Only the refresh token is kept: the credential sees an expired set and refreshes.
            return _TokenSet(access_token="", expires_at=0.0, refresh_token=refresh)

    def save(self, tokens: _TokenSet) -> None:
        with self._lock:
            self._memory.save(tokens)
            if not tokens.refresh_token or not self._persisting():
                return
            entry = json.dumps(
                {"v": _FORMAT_VERSION, "refresh_token": tokens.refresh_token},
                separators=(",", ":"),
            )
            try:
                self._backend.set_password(self._service, self._username, entry)
            except Exception as error:
                self._process_only("save", error)

    def delete(self) -> None:
        with self._lock:
            self._memory.delete()
            if self._persisting():
                self._delete_entry()

    def keeps_entry(self) -> bool:
        """Whether the credential store keeps this entry: False for a backend that is not an
        operating-system store, and from the first time the store refused an operation."""
        with self._lock:
            return self._persisting()

    def _delete_entry(self) -> None:
        try:
            self._backend.delete_password(self._service, self._username)
        except self._keyring.errors.PasswordDeleteError:
            pass  # no entry to delete
        except Exception as error:
            self._process_only("delete", error)

    def _persisting(self) -> bool:
        """Whether the credential store keeps the entry. The backend is vetted on first use, and
        a backend that is not an operating-system store leaves the sign-in in this process."""
        if not self._vetted:
            self._vetted = True
            try:
                backend = self._keyring.get_keyring()
                reason = _not_an_os_store(backend)
            except Exception as error:
                self._process_only("open", error)
                return False
            if reason is not None:
                self._warn(reason)
            else:
                self._backend = backend
        return self._backend is not None

    def _process_only(self, action: str, error: Exception) -> None:
        # Only the error's class is named: a backend's message may repeat the value it was given.
        self._backend = None
        self._warn(
            f"the operating system's credential store could not {action} the Masterly sign-in "
            f"({type(error).__name__})"
        )

    def _warn(self, reason: str) -> None:
        warnings.warn(
            f"{reason}; the sign-in is kept in this process only and ends when it exits",
            _ProcessOnlyWarning,
            stacklevel=2,
        )

    def __repr__(self) -> str:
        return (
            f"_KeyringTokenStore(service={self._service!r}, username={self._username!r}, "
            f"holds_tokens={self._memory.load() is not None})"
        )
