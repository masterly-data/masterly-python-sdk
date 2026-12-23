"""The ``masterly`` command line.

``masterly config migrate`` moves a configuration repository to a newer schema version as a
reviewable edit (ADR 0082, rule 5); it needs the ``cli`` extra (``pip install masterly[cli]``),
which pulls in the YAML round-trip parser. ``masterly config lint`` checks a repository against
the configuration format, offline, or with ``--remote`` asks an Environment to, with the same
extra; ``config format pull`` fetches an install's own format; ``config schema`` and ``explain``
print what the configuration format says about a kind or a field (ADR 0160) and need no extra.
``masterly login``, ``logout`` and ``whoami`` sign a
person in to an install with Microsoft Entra ID and keep the sign-in in the operating system's
credential store; they need the ``auth`` extra (``pip install masterly[auth]``). The client
library itself does not depend on this package, and the base ``masterly`` stays a
two-dependency client. Each command imports what it needs when it runs, so ``config migrate``
never loads the credentials or keyring.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from datetime import date, datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from masterly import __version__
from masterly.cli._schema import CURRENT_SCHEMA_VERSION

if TYPE_CHECKING:
    import httpx


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="masterly",
        description="Masterly command line. The Python client is `import masterly`.",
    )
    parser.add_argument("--version", action="version", version=f"masterly {__version__}")
    commands = parser.add_subparsers(dest="command", metavar="<command>")

    config = commands.add_parser("config", help="work on a configuration repository")
    config_commands = config.add_subparsers(dest="config_command", metavar="<subcommand>")

    migrate = config_commands.add_parser(
        "migrate",
        help="move a configuration repository to a newer schema version (needs the `cli` extra)",
        description=(
            "Rewrite the configuration documents in a repository from the schema version it "
            "declares (masterly.yaml; none means the version that predates the declaration) to "
            f"a newer one — the newest this client knows, {CURRENT_SCHEMA_VERSION}, by default — "
            "and print the unified diff of what changed. Only the files a migration step reaches "
            "are rewritten, keeping their comments, key order and indentation; what a step "
            "cannot do mechanically is reported for review. Nothing is committed: review the "
            "diff and commit it yourself. Needs `pip install 'masterly[cli]'`."
        ),
    )
    migrate.add_argument(
        "path",
        nargs="?",
        default=".",
        help="the repository root (default: the current directory)",
    )
    migrate.add_argument(
        "--to",
        type=int,
        default=None,
        metavar="N",
        help=f"the schema version to migrate to (default: {CURRENT_SCHEMA_VERSION})",
    )
    mode = migrate.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="print the diff and write nothing",
    )
    mode.add_argument(
        "--check",
        action="store_true",
        help=(
            "write nothing; exit 1 when a migration is pending (for CI), or a rename after its "
            "cutover; a rename before it is listed and exits 0"
        ),
    )
    lint = config_commands.add_parser(
        "lint",
        help="check a configuration repository against the format (needs the `cli` extra)",
        description=(
            "Check every configuration file in a repository against the configuration format, "
            "offline: no install, no token, no connection. With --remote, send them to the "
            "Environment named instead and report its answer, references included; nothing is "
            "applied. Offline, an error is one the server of the "
            "format's release reports too; a kind, a key or a value the format does not know is a "
            "warning, since a newer release may know it; references between records and "
            "everything about an Environment are not checked, and the report says so. Exits 0 "
            "when there is no error, 1 when there is one, 2 when the check could not run. Needs "
            "`pip install 'masterly[cli]'`."
        ),
    )
    lint.add_argument(
        "path",
        nargs="?",
        default=None,
        help="the repository root (default: the repository the current directory is in)",
    )
    _add_format_option(lint)
    lint.add_argument(
        "--remote",
        action="store_true",
        help="send the configuration files to an Environment and report its own, complete check",
    )
    _add_install_options(lint)
    output = lint.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="print the report as JSON")
    output.add_argument("--sarif", action="store_true", help="print the report as SARIF 2.1.0")

    schema = config_commands.add_parser(
        "schema",
        help="print the JSON Schema of a kind of configuration document",
        description=(
            "Print the JSON Schema a file of the kind must meet, from the configuration format. "
            "Reads the format only: no install, no token, no extra."
        ),
    )
    schema.add_argument("kind", help="the kind, such as data_models or data-models")
    _add_format_option(schema)

    explain = config_commands.add_parser(
        "explain",
        help="say what a kind, a field or a configuration file is",
        description=(
            "Print what the configuration format says about a kind of document (data_models), one "
            "of its fields (data_models.definition.attributes.type) or the kind a file belongs to "
            "(data-models/customer.yaml). Reads the format only: no install, no token, no extra."
        ),
    )
    explain.add_argument("name", metavar="kind|path|kind.field", help="what to explain")
    _add_format_option(explain)

    format_ = config_commands.add_parser(
        "format", help="work with the configuration format the other commands read"
    )
    format_commands = format_.add_subparsers(dest="format_command", metavar="<subcommand>")
    pull = format_commands.add_parser(
        "pull",
        help="fetch an install's own configuration format into the repository",
        description=(
            "Fetch the configuration format of the release an install runs and write it to "
            ".masterly/config-format.json, which lint, explain and schema then read instead of "
            "the copy shipped with this client."
        ),
    )
    pull.add_argument(
        "path",
        nargs="?",
        default=None,
        help="the repository root (default: the repository the current directory is in)",
    )
    _add_install_options(pull)

    login = commands.add_parser(
        "login",
        help="sign in to an install as yourself (needs the `auth` extra)",
        description=(
            "Sign in with Microsoft Entra ID as a person and keep the sign-in in the operating "
            "system's credential store, under the install, tenant and client id, so a script "
            "using the Masterly client refreshes it. By default a browser on this machine is "
            "opened (authorization code with PKCE on 127.0.0.1); --device-code prints a code to "
            "enter on any device instead. It always signs in anew, replacing a cached sign-in. "
            "Needs `pip install 'masterly[auth]'`."
        ),
    )
    _add_entry_options(login)
    _add_scope_option(login)
    login.add_argument(
        "--device-code",
        action="store_true",
        help="use the device-code flow instead of opening a browser",
    )

    logout = commands.add_parser(
        "logout",
        help="forget the cached sign-in for an install (needs the `auth` extra)",
        description=(
            "Delete the sign-in kept for this install, tenant and client id from the operating "
            "system's credential store. Exits 0 when there is none. Other entries are not "
            "touched. Needs `pip install 'masterly[auth]'`."
        ),
    )
    _add_entry_options(logout)

    whoami = commands.add_parser(
        "whoami",
        help="show who is signed in to an install (needs the `auth` extra)",
        description=(
            "Refresh the cached sign-in and print the user, the tenant and when the access token "
            "expires. Never starts a sign-in: with none cached it says so and exits 1. Needs "
            "`pip install 'masterly[auth]'`."
        ),
    )
    _add_entry_options(whoami)
    _add_scope_option(whoami)
    return parser


def _add_format_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--format",
        metavar="FILE",
        help="the configuration format to read (default: .masterly/config-format.json in the "
        "repository, else the copy shipped with this client)",
    )


def _add_install_options(parser: argparse.ArgumentParser) -> None:
    group = parser.add_argument_group(
        "the install",
        "The token is read from MASTERLY_TOKEN. Without it, the sign-in `masterly login` keeps is "
        "used, named by the same --tenant, --client-id and --scope. A token is never an argument.",
    )
    group.add_argument("--url", help="the install's base URL (default: MASTERLY_BASE_URL)")
    group.add_argument("--environment", help="the Environment id (default: MASTERLY_ENVIRONMENT)")
    group.add_argument(
        "--organization",
        help="the Organization id (default: MASTERLY_ORGANIZATION); needed with a kept sign-in",
    )
    group.add_argument("--tenant", help="the Entra tenant of the kept sign-in")
    group.add_argument("--client-id", help="the Entra client id of the kept sign-in")
    group.add_argument("--scope", help="the delegated scope of the kept sign-in")


def _add_entry_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--url", required=True, help="the Masterly install's base URL")
    parser.add_argument("--tenant", required=True, help="the Entra tenant (a GUID)")
    parser.add_argument("--client-id", required=True, help="the Entra app registration's client id")


def _add_scope_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--scope",
        required=True,
        help="the Masterly API's delegated scope, e.g. api://<application id>/user_impersonation "
        "(openid and profile are asked for as well)",
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    today: date | None = None,
    transport: httpx.BaseTransport | None = None,
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
    opener: Callable[[str], object] | None = None,
) -> int:
    """``today`` is the day ``--check`` judges a rename's cutover against (UTC today by
    default); it is a parameter so the cutover can be tested. ``transport``, ``clock``,
    ``sleep`` and ``opener`` are the sign-in commands' HTTP transport, clock, device-code wait
    and browser opener, for the same reason."""
    parser = build_parser()
    given = sys.argv[1:] if argv is None else list(argv)
    if any(arg == "--token" or arg.startswith("--token=") for arg in given):
        # Refused before argparse, whose own refusal would print the value.
        print(
            "masterly: a token is never taken as an argument; set MASTERLY_TOKEN", file=sys.stderr
        )
        return 2
    args = parser.parse_args(given)
    if args.command in ("login", "logout", "whoami"):
        from masterly.cli import _auth

        if args.command == "login":
            return _auth.run_login(
                args, transport=transport, clock=clock, sleep=sleep, opener=opener
            )
        if args.command == "logout":
            return _auth.run_logout(args)
        return _auth.run_whoami(args, transport=transport, clock=clock)
    if args.command == "config" and args.config_command in ("schema", "explain"):
        from masterly.cli import _explain

        run = _explain.run_schema if args.config_command == "schema" else _explain.run_explain
        return run(args)
    if args.command == "config" and args.config_command == "lint":
        if args.remote:
            return _run_lint_remote(args, transport=transport, clock=clock)
        return _run_lint(args, today or datetime.now(timezone.utc).date())
    if args.command == "config" and args.config_command == "format":
        if args.format_command == "pull":
            return _run_format_pull(args, transport=transport, clock=clock)
    if args.command != "config" or args.config_command != "migrate":
        parser.print_help()
        return 2
    return _run_migrate(args, today or datetime.now(timezone.utc).date())


def _run_lint(args: argparse.Namespace, today: date) -> int:
    from masterly.cli import _format, _lint
    from masterly.cli._report import Report

    root = _format.find_root(Path.cwd()) if args.path is None else Path(args.path)
    try:
        format_ = _format.load_format(root, args.format)
        found = _lint.collect(root, format_)
        issues = [*found.issues, *_lint.lint_files(found.files, format_, today)]
    except (_format.FormatError, _lint.LintError) as exc:
        print(f"masterly config lint: {exc}", file=sys.stderr)
        return 2
    report = Report(
        issues=tuple(sorted(issues, key=lambda issue: (issue.path, issue.line or 0))),
        files=len(found.files),
        checked="offline",
        release=format_.release,
        source=format_.source,
        codes=format_.lint_codes,
        not_checked=_lint.NOT_CHECKED,
    )
    print(report.render("json" if args.json else "sarif" if args.sarif else "text"))
    return report.exit_code


def _run_lint_remote(
    args: argparse.Namespace,
    *,
    transport: httpx.BaseTransport | None,
    clock: Callable[[], float] | None,
) -> int:
    from masterly.cli import _format, _lint, _remote
    from masterly.cli._report import Report

    root = _format.find_root(Path.cwd()) if args.path is None else Path(args.path)
    try:
        if args.format is not None:
            raise _remote.RemoteError("--format is for the offline check; --remote uses its own")
        local = _format.load_format(root)
        with _remote.Install(args, transport=transport, clock=clock) as install:
            found, issues, format_ = _remote.lint_remote(install, root, local)
    except (_format.FormatError, _lint.LintError, _remote.RemoteError) as exc:
        print(f"masterly config lint --remote: {exc}", file=sys.stderr)
        return 2
    served = format_ is not local
    report = Report(
        issues=tuple(
            sorted([*found.issues, *issues], key=lambda issue: (issue.path, issue.line or 0))
        ),
        files=len(found.files),
        checked="remote",
        release=format_.release if served else "",
        source=f"the Environment {install.environment} at {install.url}"
        + (f", release {format_.release}" if served else ""),
        codes=format_.lint_codes,
    )
    print(report.render("json" if args.json else "sarif" if args.sarif else "text"))
    return report.exit_code


def _run_format_pull(
    args: argparse.Namespace,
    *,
    transport: httpx.BaseTransport | None,
    clock: Callable[[], float] | None,
) -> int:
    from masterly.cli import _format, _remote

    root = _format.find_root(Path.cwd()) if args.path is None else Path(args.path)
    try:
        with _remote.Install(args, transport=transport, clock=clock) as install:
            format_ = _remote.pull_format(install, root)
    except (_format.FormatError, _remote.RemoteError) as exc:
        print(f"masterly config format pull: {exc}", file=sys.stderr)
        return 2
    print(
        f"Wrote {_format.PULLED_FORMAT.as_posix()}: the config format of release "
        f"{format_.release}, from {install.url}. Commit it so every check of this repository "
        "uses it."
    )
    return 0


def _run_migrate(args: argparse.Namespace, today: date) -> int:
    from masterly.cli import _engine as engine

    try:
        plan = engine.plan(Path(args.path), to_version=args.to)
    except engine.MigrateError as exc:
        print(f"masterly config migrate: {exc}", file=sys.stderr)
        return 2
    for change in plan.changes:
        sys.stdout.write(change.unified_diff())
    if not plan.is_noop and not (args.dry_run or args.check):
        try:
            engine.write(plan)
        except engine.MigrateError as exc:
            print(
                f"masterly config migrate: {exc}; earlier changes in the plan may already be "
                "written, so check `git status` before running it again",
                file=sys.stderr,
            )
            return 2
    summary = engine.describe(plan)
    if args.check and not plan.is_noop:
        if plan.blocks_check(today):
            print(f"{summary}\nPending: run `masterly config migrate` and commit the result.")
            return 1
        print(
            f"{summary}\nPending renames are not an error before their cutover: the old names "
            "are still read. Run `masterly config migrate` to make the change."
        )
        return 0
    if args.dry_run and not plan.is_noop:
        summary += "\nDry run: nothing was written."
    print(summary)
    return 0
