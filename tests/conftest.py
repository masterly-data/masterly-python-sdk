"""Every test runs against an in-memory keyring backend, so the suite never reads or writes the
credential store of the machine it runs on: a developer's Keychain or a CI runner's."""

from __future__ import annotations

from collections.abc import Iterator

import keyring
import keyring.core
import pytest
from keyring.backend import KeyringBackend
from keyring.errors import PasswordDeleteError

from masterly import _keyring_store


class MemoryKeyring(KeyringBackend):
    """Entries in a dict, keyed by service and username, gone when the test ends."""

    priority = 1

    def __init__(self) -> None:
        super().__init__()
        self.entries: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.entries.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.entries[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        if self.entries.pop((service, username), None) is None:
            raise PasswordDeleteError("no such entry")


@pytest.fixture(autouse=True)
def keyring_backend(monkeypatch: pytest.MonkeyPatch) -> Iterator[MemoryKeyring]:
    # The in-memory backend stands in for an operating-system store: only the stores keyring
    # ships, by the module their class is defined in, are trusted with the entry.
    monkeypatch.setattr(
        _keyring_store, "_OS_STORE_MODULES", _keyring_store._OS_STORE_MODULES | {__name__}
    )
    # The backend as it was, read without keyring.get_keyring(), which would first probe this
    # machine for its credential stores when none has been chosen yet.
    previous = keyring.core._keyring_backend
    backend = MemoryKeyring()
    keyring.set_keyring(backend)
    try:
        yield backend
    finally:
        keyring.core._keyring_backend = previous
