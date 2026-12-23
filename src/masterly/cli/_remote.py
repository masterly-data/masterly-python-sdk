"""``masterly config lint --remote`` and ``masterly config format pull``: the two configuration
commands that talk to an install.

They talk to the install the caller names, by ``--url`` or ``MASTERLY_BASE_URL``, and follow no
redirect away from it. Nothing in the repository can name one. The token is read from
``MASTERLY_TOKEN``, or refreshed from the sign-in ``masterly login`` keeps, which also asks
Microsoft Entra ID. It is never an argument, where a process list and a shell history keep it, and
never printed.

``lint --remote`` posts configuration files and nothing else. Which files those are is the
install's to say, so its own format is read first: a directory only a newer release knows is then
checked too, and the agent files, a README or a workflow never leave the machine.
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import warnings
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx

from masterly._client import ApiError, Client
from masterly.cli._format import PULLED_FORMAT, Format, parse_format

if TYPE_CHECKING:
    from masterly._auth import TokenProvider
    from masterly.cli._lint import FileSet, Issue

TOKEN_VARIABLE = "MASTERLY_TOKEN"  # noqa: S105 - the variable's name, not a token
URL_VARIABLE = "MASTERLY_BASE_URL"
ENVIRONMENT_VARIABLE = "MASTERLY_ENVIRONMENT"
ORGANIZATION_VARIABLE = "MASTERLY_ORGANIZATION"

#: The server queues a check behind others for up to 30 seconds before it starts.
_TIMEOUT = httpx.Timeout(120.0, connect=10.0)


class RemoteError(Exception):
    """A reason the install could not be asked, or did not answer, for the terminal."""


class Install:
    """The Environment a command was pointed at. Every failure is a RemoteError whose text holds
    no token."""

    def __init__(
        self,
        args: argparse.Namespace,
        *,
        environ: Mapping[str, str] | None = None,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        environ = os.environ if environ is None else environ
        self.url = _checked_url(args.url or environ.get(URL_VARIABLE))
        environment = args.environment or environ.get(ENVIRONMENT_VARIABLE)
        if not environment:
            raise RemoteError(f"name the Environment with --environment or {ENVIRONMENT_VARIABLE}")
        if not environment.isascii() or not environment.isprintable():
            raise RemoteError("the Environment id is not one")
        self.environment = environment
        organization = (args.organization or environ.get(ORGANIZATION_VARIABLE) or "").strip()
        if not organization.isascii() or (organization and not organization.isprintable()):
            raise RemoteError("the Organization id is not one")
        token: str | TokenProvider
        if environ.get(TOKEN_VARIABLE, "").strip():
            token = _checked_token(environ[TOKEN_VARIABLE])
        else:
            token = _cached_sign_in(args, self.url, transport, clock)
            # The sign-in names a person, not an Organization, and the install picks none for
            # them: without this it refuses the call.
            if not organization:
                raise RemoteError(
                    "name the Organization with --organization or "
                    f"{ORGANIZATION_VARIABLE}: a `masterly login` sign-in does not name one"
                )
        self._client = Client(
            self.url, token, environment, organization=organization or None, transport=transport
        )
        self._client._http.timeout = _TIMEOUT

    def __enter__(self) -> Install:
        return self

    def __exit__(self, *exc: object) -> None:
        self._client.close()

    def format(self) -> Format | None:
        """The install's own configuration format, or None from a release that serves none."""
        try:
            document = self._call("GET", "/v1/config/format")
        except _NotFound:
            return None
        return parse_format(json.dumps(document), f"served by {self.url}")

    def lint(self, files: tuple[tuple[str, str], ...]) -> list[Issue]:
        from masterly.cli._lint import Issue

        body = {"files": [{"path": path, "content": content} for path, content in files]}
        answer = self._call("POST", "/v1/config:lint", json=body)
        held = answer.get("issues") if isinstance(answer, dict) else None
        if not isinstance(held, list):
            raise RemoteError(f"{self.url} answered with something other than a lint report")
        issues = []
        for entry in held:
            if not isinstance(entry, dict):
                raise RemoteError(f"{self.url} answered with something other than a lint report")
            line = entry.get("line")
            issues.append(
                Issue(
                    path=str(entry.get("path", "")),
                    line=line if isinstance(line, int) and line > 0 else None,
                    # Anything but a stated warning counts as an error: a severity this client
                    # does not know must not turn a refusal into a pass.
                    severity="warning" if entry.get("severity") == "warning" else "error",
                    # An install from before the codes sends none.
                    code=str(entry.get("code") or "UNCODED"),
                    message=str(entry.get("message", "")),
                )
            )
        return issues

    def _call(self, method: str, path: str, *, json: Any = None) -> Any:
        from masterly._auth import TokenProviderError

        try:
            answer = self._client.request(method, path, json=json)
            if answer is None:
                raise ValueError("an empty answer")
            return answer
        except ApiError as exc:
            if exc.status_code == 404:
                raise _NotFound(f"{self.url} does not serve {path}") from exc
            raise RemoteError(_refusal(exc, self.url)) from exc
        except TokenProviderError as exc:
            reason = exc.__cause__
            text = str(reason) if isinstance(reason, (RuntimeError, ValueError)) else str(exc)
            raise RemoteError(f"could not refresh the sign-in: {text}") from exc
        except httpx.HTTPError as exc:
            raise RemoteError(f"could not reach {self.url} ({type(exc).__name__})") from exc
        except ValueError as exc:  # a redirect or a page, where JSON was due
            raise RemoteError(
                f"{self.url} did not answer as a Masterly install does; check the URL"
            ) from exc


class _NotFound(RemoteError):
    pass


def _refusal(exc: ApiError, url: str) -> str:
    text = f"{url} refused: {exc.code} ({exc.status_code}): {exc.message}"
    if exc.status_code == 401:
        return (
            f"{text}\nThe token must be a signed-in person's, and still valid. A service "
            "account's token is not accepted here, and an older release does not accept a "
            "`masterly login` sign-in."
        )
    if exc.status_code == 403:
        return f"{text}\nThis needs the permission to manage configuration in the Environment."
    return text


def _checked_url(url: str | None) -> str:
    """The install's URL, refused when a token sent there would cross a network unencrypted."""
    if not url:
        raise RemoteError(f"name the install with --url or {URL_VARIABLE}")
    try:
        parts = urlsplit(url)
        host = parts.hostname
        httpx.URL(url)
    except (ValueError, httpx.InvalidURL) as exc:
        raise RemoteError("the install's URL is not one") from exc
    local = host in ("localhost", "127.0.0.1", "::1")
    if not host or parts.username is not None or parts.query or parts.fragment:
        raise RemoteError("the install's URL must be like https://app.example.com")
    if parts.scheme != "https" and not (parts.scheme == "http" and local):
        raise RemoteError("the install's URL must start with https://")
    return url.rstrip("/")


def _checked_token(token: str) -> str:
    """The token without the line break a file or a command leaves on it. One that could not be
    a header is refused here, because the HTTP library's own refusal quotes it."""
    token = token.strip()
    if not token.isascii() or not token.isprintable() or " " in token:
        raise RemoteError(f"{TOKEN_VARIABLE} does not hold a token")
    return token


def _cached_sign_in(
    args: argparse.Namespace,
    url: str,
    transport: httpx.BaseTransport | None,
    clock: Callable[[], float] | None,
) -> TokenProvider:
    """The sign-in ``masterly login`` kept for this install. It is refreshed, never started."""
    how = (
        f"set {TOKEN_VARIABLE}, or sign in with `masterly login` and pass its --tenant, "
        "--client-id and --scope here"
    )
    if not (args.tenant and args.client_id and args.scope):
        raise RemoteError(f"no token: {how}")
    from masterly._delegated import EntraDeviceCodeCredential
    from masterly._keyring_store import _entry_key, _KeyringTokenStore, _ProcessOnlyWarning
    from masterly.cli._auth import _IDENTITY_SCOPES, _no_prompt

    more: dict[str, Any] = {} if clock is None else {"clock": clock}
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", _ProcessOnlyWarning)
            store = _KeyringTokenStore(*_entry_key(url, args.tenant, args.client_id))
            held = store.load()
            if held is None or not held.refresh_token:
                raise RemoteError(f"not signed in to {url}: {how}")
            return EntraDeviceCodeCredential(
                args.tenant,
                args.client_id,
                [args.scope, *_IDENTITY_SCOPES],
                base_url=url,
                store=store,
                transport=transport,
                prompt=_no_prompt,
                **more,
            )
    except (ImportError, ValueError) as exc:
        raise RemoteError(str(exc)) from exc


def lint_remote(install: Install, root: Path, local: Format) -> tuple[FileSet, list[Issue], Format]:
    """The repository's files, what the install says of them, and the format that said which
    files are configuration: the install's own, or ``local`` from a release that serves none."""
    from masterly.cli._lint import collect

    format_ = install.format() or local
    found = collect(root, format_)
    return found, install.lint(found.files) if found.files else [], format_


def pull_format(install: Install, root: Path) -> Format:
    """Write the install's format to the repository, whole or not at all."""
    format_ = install.format()
    if format_ is None:
        raise RemoteError(
            f"{install.url} serves no config format; its release is older than the format"
        )
    if not root.is_dir():
        raise RemoteError(f"{root} is not a directory")
    target = root / PULLED_FORMAT
    if target.parent.is_symlink() or target.is_symlink():
        raise RemoteError(f"{PULLED_FORMAT.as_posix()} is behind a symbolic link; not written")
    text = json.dumps(format_.document, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    try:
        target.parent.mkdir(exist_ok=True)
        handle, temporary = tempfile.mkstemp(dir=target.parent, prefix=".config-format-")
        try:
            with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as file:
                file.write(text)
            os.chmod(temporary, 0o644)  # mkstemp's 0600 would follow the file into a checkout
            os.replace(temporary, target)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise
    except OSError as exc:
        raise RemoteError(f"could not write {PULLED_FORMAT.as_posix()}: {exc.strerror}") from exc
    return format_
