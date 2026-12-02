#!/usr/bin/env python3
# Approved-packages ledger check (masterly-framework ADR 0158).
# canonical: masterly-engineering-platform tools/approved-packages/check_approved_packages.py
#
# Vendored copies (scripts/check_approved_packages.py in each shipping repository) are
# byte-identical to the canonical file. Do not edit a vendored copy in place: change the
# canonical file in masterly-engineering-platform, then re-copy it.
#
# Standard library only, Python 3.11 or later (tomllib). No repository-specific configuration:
# manifests are discovered under the root it is given.
#
#   python3 check_approved_packages.py [--root PATH] [--seed]
#
# Exit 0: the ledger matches. Exit 1: problems, each listed with the action to take.
# Exit 2: the ledger (or a manifest) is missing or unreadable.
# --seed prints a complete ledger and writes nothing. To refresh an existing ledger, write to a
# temporary file first: the shell truncates a `>` target before the script can read it.
"""Check docs/approved-packages.toml against the repository's declared direct dependencies."""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

if sys.version_info < (3, 11):  # noqa: UP036 - a clear message instead of an ImportError
    sys.stderr.write("check_approved_packages.py needs Python 3.11 or later (tomllib).\n")
    sys.exit(2)

import tomllib  # noqa: E402

LEDGER = "docs/approved-packages.toml"
ECOSYSTEMS = ("pypi", "npm", "cargo")
FIELDS = ("ecosystem", "name", "purpose", "where", "approval", "date")
SKIP_DIRS = frozenset({"node_modules", ".venv", "target", ".git"})
NPM_SECTIONS = ("dependencies", "devDependencies", "optionalDependencies")
CARGO_SECTIONS = ("dependencies", "dev-dependencies", "build-dependencies")
NPM_LOCAL_SPECIFIERS = ("workspace:", "file:", "link:")
DEFAULT_HEADER = (
    "# Approved packages: every direct dependency this repository declares (ADR 0158).\n"
    "# Checked in CI by scripts/check_approved_packages.py; regenerate with --seed.\n"
)

_PEP508_NAME = re.compile(r"\s*([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)")
_TODO = re.compile(r"(?i)todo\b")


class UsageError(Exception):
    """The ledger or a manifest is missing or unreadable (exit 2)."""


def normalize_pypi(name: str) -> str:
    """PEP 503: lowercase, runs of -, _ and . collapsed to a single -."""
    return re.sub(r"[-_.]+", "-", name).lower()


def pep508_name(requirement: str) -> str | None:
    """The distribution name of a PEP 508 requirement, extras and specifiers stripped."""
    match = _PEP508_NAME.match(requirement)
    return normalize_pypi(match.group(1)) if match else None


def ledger_key(ecosystem: str, name: str) -> tuple[str, str]:
    return (ecosystem, normalize_pypi(name) if ecosystem == "pypi" else name)


# --- manifest discovery -------------------------------------------------------------------------


def iter_manifests(root: Path) -> Iterator[Path]:
    """pyproject.toml, package.json and Cargo.toml files under root, in a stable order.

    Skips node_modules, .venv, target and .git, and any nested directory holding its own .git
    (another checkout or a git worktree, which is not part of this repository).
    """
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        dirnames[:] = sorted(
            d for d in dirnames if d not in SKIP_DIRS and not (here / d / ".git").exists()
        )
        for name in sorted(filenames):
            if name in ("pyproject.toml", "package.json", "Cargo.toml"):
                yield here / name


@dataclass
class Collected:
    """Declared direct dependencies: (ecosystem, name) -> where each is declared."""

    declared: dict[tuple[str, str], list[str]] = field(default_factory=dict)

    def add(self, ecosystem: str, name: str, where: str) -> None:
        places = self.declared.setdefault(ledger_key(ecosystem, name), [])
        if where not in places:
            places.append(where)


def _load_toml(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as fh:
            return tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise UsageError(f"cannot read manifest {path}: {exc}. Fix the file and re-run.") from exc


def _load_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise UsageError(f"cannot read manifest {path}: {exc}. Fix the file and re-run.") from exc
    return data if isinstance(data, dict) else {}


def _table(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def collect(root: Path) -> Collected:
    """Every direct dependency the repository's manifests declare."""
    pyprojects: list[tuple[str, dict[str, Any]]] = []
    packages: list[tuple[str, dict[str, Any]]] = []
    cargos: list[tuple[str, dict[str, Any]]] = []
    for path in iter_manifests(root):
        rel = path.relative_to(root).as_posix()
        if path.name == "pyproject.toml":
            pyprojects.append((rel, _load_toml(path)))
        elif path.name == "package.json":
            packages.append((rel, _load_json(path)))
        else:
            cargos.append((rel, _load_toml(path)))

    out = Collected()
    _collect_pypi(pyprojects, out)
    _collect_npm(packages, out)
    _collect_cargo(cargos, out)
    return out


def _collect_pypi(manifests: list[tuple[str, dict[str, Any]]], out: Collected) -> None:
    # The repository's own projects (a self-reference such as "pkg[extra]", or a uv workspace
    # member) are not third-party dependencies.
    own = {
        normalize_pypi(name)
        for _, data in manifests
        if isinstance(name := _table(data.get("project")).get("name"), str)
    }

    def add_all(requirements: Any, where: str) -> None:
        if not isinstance(requirements, list):
            return
        for item in requirements:
            if not isinstance(item, str):  # {include-group = "..."} tables
                continue
            name = pep508_name(item)
            if name and name not in own:
                out.add("pypi", name, where)

    for rel, data in manifests:
        project = _table(data.get("project"))
        add_all(project.get("dependencies"), f"{rel} [project.dependencies]")
        for extra, reqs in sorted(_table(project.get("optional-dependencies")).items()):
            add_all(reqs, f"{rel} [project.optional-dependencies.{extra}]")
        for group, reqs in sorted(_table(data.get("dependency-groups")).items()):
            add_all(reqs, f"{rel} [dependency-groups.{group}]")


def _collect_npm(manifests: list[tuple[str, dict[str, Any]]], out: Collected) -> None:
    own = {name for _, data in manifests if isinstance(name := data.get("name"), str)}
    for rel, data in manifests:
        for section in NPM_SECTIONS:
            for name, spec in sorted(_table(data.get(section)).items()):
                if name in own:
                    continue
                if isinstance(spec, str) and spec.startswith(NPM_LOCAL_SPECIFIERS):
                    continue
                out.add("npm", name, f"{rel} [{section}]")


def _collect_cargo(manifests: list[tuple[str, dict[str, Any]]], out: Collected) -> None:
    own = {
        name
        for _, data in manifests
        if isinstance(name := _table(data.get("package")).get("name"), str)
    }

    def add_table(deps: Any, where: str) -> None:
        for key, spec in sorted(_table(deps).items()):
            name = key
            if isinstance(spec, dict):
                if "path" in spec or spec.get("workspace") is True:
                    continue
                if isinstance(spec.get("package"), str):
                    name = spec["package"]
            if name not in own:
                out.add("cargo", name, where)

    for rel, data in manifests:
        for section in CARGO_SECTIONS:
            add_table(data.get(section), f"{rel} [{section}]")
        for cfg, table in sorted(_table(data.get("target")).items()):
            for section in CARGO_SECTIONS:
                add_table(_table(table).get(section), f"{rel} [target.'{cfg}'.{section}]")
        add_table(
            _table(data.get("workspace")).get("dependencies"), f"{rel} [workspace.dependencies]"
        )


# --- the ledger ---------------------------------------------------------------------------------


@dataclass
class Ledger:
    entries: list[dict[str, Any]]
    header: str


def load_ledger(root: Path, *, missing_ok: bool = False) -> Ledger:
    path = root / LEDGER
    try:
        script = os.path.relpath(__file__)
    except ValueError:  # another drive on Windows
        script = __file__
    at_root = root == Path.cwd().resolve()
    target = LEDGER if at_root else str(path)
    root_arg = "" if at_root else f" --root {root}"
    seed_hint = (
        f"Create it with: python3 {script}{root_arg} --seed > {target}\n"
        "then fill in every empty purpose."
    )
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        if missing_ok:
            return Ledger(entries=[], header=DEFAULT_HEADER)
        raise UsageError(f"no ledger at {LEDGER}. {seed_hint}") from exc
    except OSError as exc:
        raise UsageError(f"cannot read {LEDGER}: {exc}") from exc
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise UsageError(
            f"{LEDGER} is not valid TOML: {exc}. Fix the syntax, or move it aside and "
            f"regenerate it. {seed_hint}"
        ) from exc
    entries = data.get("package", [])
    if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        raise UsageError(
            f"{LEDGER} must hold [[package]] tables only. Fix the file, or move it aside and "
            f"regenerate it. {seed_hint}"
        )
    return Ledger(entries=entries, header=_leading_comments(text))


def _leading_comments(text: str) -> str:
    lines: list[str] = []
    for line in text.splitlines():
        if not line.startswith("#"):
            break
        lines.append(line)
    return "\n".join(lines) + "\n" if lines else DEFAULT_HEADER


def _describe(entry: dict[str, Any], index: int) -> str:
    eco, name = entry.get("ecosystem"), entry.get("name")
    if isinstance(eco, str) and isinstance(name, str):
        return f'{eco} "{name}"'
    return f"[[package]] #{index + 1}"


def check(root: Path) -> tuple[list[str], Collected, Ledger]:
    """Problems found, each with the action that fixes it."""
    collected = collect(root)
    ledger = load_ledger(root)
    problems: list[str] = []
    seen: dict[tuple[str, str], int] = {}

    for index, entry in enumerate(ledger.entries):
        label = _describe(entry, index)
        for fld in FIELDS:
            value = entry.get(fld)
            if value is None or (isinstance(value, str) and not value.strip() and fld != "purpose"):
                problems.append(f"{label}: field `{fld}` is missing. Add `{fld} = ...` to it.")
        for fld in ("ecosystem", "name", "where", "approval"):
            value = entry.get(fld)
            if value is not None and not isinstance(value, str):
                problems.append(f'{label}: `{fld}` must be a string. Quote it: {fld} = "..."')
        date = entry.get("date")
        if date is not None and not isinstance(date, datetime.date):
            problems.append(
                f"{label}: `date` must be a TOML date. Write it unquoted, e.g. "
                f"date = {datetime.date.today().isoformat()}"
            )
        purpose = entry.get("purpose")
        if purpose is not None and (
            not isinstance(purpose, str) or not purpose.strip() or _TODO.match(purpose.strip())
        ):
            problems.append(
                f"{label}: `purpose` is empty or TODO. Write one line on what the package is "
                "used for in this repository."
            )

        eco, name = entry.get("ecosystem"), entry.get("name")
        if not isinstance(eco, str) or not isinstance(name, str) or not name.strip():
            continue
        if eco not in ECOSYSTEMS:
            problems.append(
                f'{label}: unknown ecosystem "{eco}". Use one of: {", ".join(ECOSYSTEMS)}.'
            )
            continue
        if eco == "pypi" and name != normalize_pypi(name):
            problems.append(
                f'{label}: pypi names are PEP 503 normalized. Write name = "{normalize_pypi(name)}".'
            )
        key = ledger_key(eco, name)
        if key in seen:
            problems.append(
                f"{label}: duplicate entry (also [[package]] #{seen[key] + 1}). Merge the two "
                "into one entry and delete the other."
            )
            continue
        seen[key] = index
        if key not in collected.declared:
            problems.append(
                f"{label}: no manifest declares this package. Remove the entry from {LEDGER}, "
                "or correct its name or ecosystem if it is misspelled."
            )

    for key in sorted(collected.declared):
        if key not in seen:
            eco, name = key
            where = "; ".join(collected.declared[key])
            problems.append(
                f'{eco} "{name}" (declared in {where}) has no ledger entry. Add a [[package]] '
                f"entry to {LEDGER} (--seed prints it), write its purpose, and set approval to "
                "the card or PR that approved it."
            )
    return problems, collected, ledger


# --- seed ---------------------------------------------------------------------------------------


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return repr(value)
    if isinstance(value, datetime.datetime | datetime.date | datetime.time):
        return value.isoformat()
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    if isinstance(value, dict):
        inner = ", ".join(f"{_toml_key(k)} = {_toml_value(v)}" for k, v in value.items())
        return "{ " + inner + " }" if inner else "{}"
    raise TypeError(f"cannot render {type(value).__name__} as TOML")


def _toml_key(key: str) -> str:
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else json.dumps(key, ensure_ascii=False)


def _sort_key(entry: dict[str, Any]) -> tuple[str, str]:
    eco, name = entry.get("ecosystem"), entry.get("name")
    return ledger_key(eco if isinstance(eco, str) else "", name if isinstance(name, str) else "")


def render(header: str, entries: list[dict[str, Any]]) -> str:
    chunks = [header.rstrip("\n") + "\n"]
    for entry in entries:
        lines = ["[[package]]"]
        keys = [k for k in FIELDS if k in entry] + sorted(k for k in entry if k not in FIELDS)
        lines += [f"{_toml_key(k)} = {_toml_value(entry[k])}" for k in keys]
        chunks.append("\n".join(lines) + "\n")
    return "\n".join(chunks)


def seed(root: Path, today: datetime.date | None = None) -> tuple[str, int, int]:
    """A complete ledger: existing entries unchanged, missing ones added. Writes nothing."""
    collected = collect(root)
    ledger = load_ledger(root, missing_ok=True)
    entries = list(ledger.entries)
    present = {
        ledger_key(e["ecosystem"], e["name"])
        for e in entries
        if isinstance(e.get("ecosystem"), str) and isinstance(e.get("name"), str)
    }
    day = today or datetime.date.today()
    added = 0
    for key in sorted(collected.declared):
        if key in present:
            continue
        eco, name = key
        entries.append(
            {
                "ecosystem": eco,
                "name": name,
                "purpose": "",
                "where": "; ".join(collected.declared[key]),
                "approval": "seed",
                "date": day,
            }
        )
        added += 1
    stale = len(present - collected.declared.keys())
    entries.sort(key=_sort_key)  # stable: duplicates keep their order
    return render(ledger.header, entries), added, stale


# --- CLI ----------------------------------------------------------------------------------------


def _summary(collected: Collected) -> str:
    counts = dict.fromkeys(ECOSYSTEMS, 0)
    for eco, _ in collected.declared:
        counts[eco] += 1
    parts = ", ".join(f"{counts[eco]} {eco}" for eco in ECOSYSTEMS if counts[eco])
    return f"{len(collected.declared)} packages ({parts or 'none declared'})"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check docs/approved-packages.toml against the declared direct dependencies."
    )
    parser.add_argument(
        "--root", type=Path, default=Path.cwd(), help="repository root (default: .)"
    )
    parser.add_argument(
        "--seed",
        action="store_true",
        help="print a complete ledger to stdout (existing entries kept, missing ones added); "
        "writes nothing",
    )
    args = parser.parse_args(argv)
    root: Path = args.root.resolve()

    try:
        if args.seed:
            text, added, stale = seed(root)
            sys.stdout.write(text)
            note = f"approved-packages: seed added {added} entries with an empty purpose to fill in"
            if stale:
                note += f"; kept {stale} entries no manifest declares (the check will flag them)"
            sys.stderr.write(note + ".\n")
            return 0
        problems, collected, _ = check(root)
    except UsageError as exc:
        sys.stderr.write(f"approved-packages: {exc}\n")
        return 2

    if problems:
        print(f"approved-packages: {len(problems)} problem(s) with {LEDGER}:")
        for number, problem in enumerate(problems, start=1):
            print(f"  {number}. {problem}")
        return 1
    print(f"approved-packages: {LEDGER} matches the manifests: {_summary(collected)}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
