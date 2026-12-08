"""``masterly login``, ``logout`` and ``whoami``: delegated Entra sign-in from a shell.

The commands build the same credentials a script would (:class:`EntraDeviceCodeCredential` and
:class:`EntraBrowserCredential`) over the same keyring entry, so a script that builds one for the
same install, tenant and client id refreshes the sign-in made here. They need the ``auth`` extra.

No access, refresh or ID token, device code or authorization code is ever printed: the output is
fixed text, the install, tenant and client id the caller gave, two claims of the ID token, and the
credentials' own error messages, which name Entra's error code and nothing else. The ID token is
decoded for display only and is not verified; nothing is decided from it.
"""

from __future__ import annotations

import argparse
import base64
import json
import sys
import warnings
from collections.abc import Callable
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:
    from masterly._keyring_store import _KeyringTokenStore

#: Asked for with the caller's scope: ``openid`` makes Entra issue an ID token, and ``profile``
#: puts ``preferred_username`` in it.
_IDENTITY_SCOPES = ("openid", "profile")


def _fail(command: str, message: object, code: int = 2) -> int:
    print(f"masterly {command}: {message}", file=sys.stderr)
    return code


def _open_store(command: str, args: argparse.Namespace) -> _KeyringTokenStore | int:
    """The store for the entry the flags name, or the exit code when it cannot be built: a tenant
    that is not a GUID, or the ``auth`` extra missing."""
    from masterly._keyring_store import _entry_key, _KeyringTokenStore

    try:
        return _KeyringTokenStore(*_entry_key(args.url, args.tenant, args.client_id))
    except (ImportError, ValueError) as exc:
        return _fail(command, exc)


def _id_claims(id_token: str | None) -> dict[str, Any]:
    """The payload of an ID token, for display only. Empty when there is none or it is not one."""
    if not id_token:
        return {}
    try:
        payload = id_token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError):
        return {}
    return claims if isinstance(claims, dict) else {}


def _claim(claims: dict[str, Any], name: str) -> str:
    """A claim as printable text; anything else, and control characters, stay off the terminal."""
    value = claims.get(name)
    return value if isinstance(value, str) and value.isprintable() else "-"


def run_login(
    args: argparse.Namespace,
    *,
    transport: httpx.BaseTransport | None,
    clock: Callable[[], float] | None,
    sleep: Callable[[float], None] | None,
    opener: Callable[[str], object] | None,
) -> int:
    from masterly._delegated import EntraBrowserCredential, EntraDeviceCodeCredential
    from masterly._keyring_store import _ProcessOnlyWarning

    store = _open_store("login", args)
    if isinstance(store, int):
        return store
    not_kept = (
        "the sign-in was not kept: no operating-system credential store would hold it "
        "(the `auth` extra needs a keychain, Credential Manager or Secret Service)"
    )
    common: dict[str, Any] = {"base_url": args.url, "store": store, "transport": transport}
    if clock is not None:
        common["clock"] = clock
    scopes = [args.scope, *_IDENTITY_SCOPES]
    try:
        with warnings.catch_warnings():
            # The command says the sign-in was not kept itself, once.
            warnings.simplefilter("ignore", _ProcessOnlyWarning)
            if not store.keeps_entry():
                return _fail("login", f"{not_kept}; nothing was sent", code=1)
            credential: EntraDeviceCodeCredential | EntraBrowserCredential
            if args.device_code:
                if sleep is not None:
                    common["sleep"] = sleep
                credential = EntraDeviceCodeCredential(
                    args.tenant, args.client_id, scopes, **common
                )
            else:
                if opener is not None:
                    common["opener"] = opener
                credential = EntraBrowserCredential(
                    args.tenant, args.client_id, scopes, **common
                )
            credential._sign_in_afresh()
            if not store.keeps_entry():
                return _fail("login", not_kept, code=1)
    except OSError as exc:
        # The loopback listener could not bind, or the browser could not be started.
        return _fail("login", f"could not start the sign-in ({type(exc).__name__})")
    except (RuntimeError, ValueError, httpx.HTTPError) as exc:
        return _fail("login", exc if not isinstance(exc, httpx.HTTPError) else type(exc).__name__)
    held = store.load()
    user = _claim(_id_claims(held.id_token if held else None), "preferred_username")
    print(f"Signed in to {args.url.rstrip('/')}" + ("" if user == "-" else f" as {user}"))
    return 0


def run_logout(args: argparse.Namespace) -> int:
    from masterly._keyring_store import _ProcessOnlyWarning

    store = _open_store("logout", args)
    if isinstance(store, int):
        return store
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", _ProcessOnlyWarning)
        had = store.load() is not None
        store.delete()
    base_url = args.url.rstrip("/")
    print(f"Signed out of {base_url}" if had else f"No sign-in was kept for {base_url}")
    return 0


def _no_prompt(verification_uri: str, user_code: str) -> None:
    raise RuntimeError("not signed in; run `masterly login`")


def run_whoami(
    args: argparse.Namespace,
    *,
    transport: httpx.BaseTransport | None,
    clock: Callable[[], float] | None,
) -> int:
    from masterly._delegated import EntraDeviceCodeCredential
    from masterly._entra import _tenant
    from masterly._keyring_store import _ProcessOnlyWarning

    store = _open_store("whoami", args)
    if isinstance(store, int):
        return store
    common: dict[str, Any] = {}
    if clock is not None:
        common["clock"] = clock
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", _ProcessOnlyWarning)
            held = store.load()
            if held is None or not held.refresh_token:
                # Nothing is sent: asking the credential for a token here would start a sign-in.
                return _fail("whoami", "not signed in", code=1)
            # A prompt that refuses, so no path from here can start a device-code sign-in.
            credential = EntraDeviceCodeCredential(
                args.tenant,
                args.client_id,
                [args.scope, *_IDENTITY_SCOPES],
                base_url=args.url,
                store=store,
                transport=transport,
                prompt=_no_prompt,
                **common,
            )
            credential.get_token()
            tokens = store.load()
            kept = store.keeps_entry()
    except (RuntimeError, ValueError, httpx.HTTPError) as exc:
        return _fail("whoami", exc if not isinstance(exc, httpx.HTTPError) else type(exc).__name__)
    claims = _id_claims(tokens.id_token if tokens else None)
    if tokens is None or not claims:
        return _fail("whoami", "Entra returned no ID token, so the signed-in user is unknown")
    if not kept:
        print(
            "masterly whoami: the refreshed sign-in was not kept: the credential store refused "
            "the rotated token, so the stored sign-in may no longer work; run `masterly login`",
            file=sys.stderr,
        )
    expires = datetime.fromtimestamp(tokens.expires_at, timezone.utc)
    print(f"user: {_claim(claims, 'preferred_username')}")
    print(f"oid: {_claim(claims, 'oid')}")
    print(f"tenant: {_tenant(args.tenant)}")
    print(f"access token expires: {expires.strftime('%Y-%m-%dT%H:%M:%SZ')}")
    return 0
