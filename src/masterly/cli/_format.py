"""The configuration format the ``masterly config`` commands read, and where it came from.

The format is one JSON document the server generates from its own validators: every kind of
configuration document with its repository directory and JSON Schema, the deprecations and
renames in force, and the lint issue codes. Nothing here restates it. Three copies can be used,
the first that exists winning:

1. the file named by ``--format``;
2. ``.masterly/config-format.json`` in the configuration repository;
3. the copy vendored in this package (``_vendored/``), taken unedited from the server release
   that ``_vendored/provenance.json`` names.

Each command says which one it used and which release that copy describes. This module needs the
standard library only, so ``schema`` and ``explain`` run without the ``cli`` extra.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cached_property
from importlib import resources
from pathlib import Path
from typing import Any

#: The version of the document's own shape this client reads.
FORMAT_VERSION = 1

#: The repository's own copy, relative to its root.
PULLED_FORMAT = Path(".masterly") / "config-format.json"

CONFIG_SUFFIXES = (".yaml", ".yml")
SCHEMA_VERSION_FILE = "masterly.yaml"
MODULES_FILE = "modules.yaml"
ROOT_FILES = (SCHEMA_VERSION_FILE, MODULES_FILE)


#: A kind's directory: named segments, each ending in a slash. Never empty and never hidden, so a
#: format cannot claim a whole repository, or its CI, as configuration to read and send.
_DIRECTORY = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*/)+")


class FormatError(Exception):
    """A reason the format, or a name looked up in it, cannot be used, for the terminal."""


@dataclass(frozen=True)
class Kind:
    """One kind of configuration document."""

    section: str
    path_prefix: str
    path_aliases: tuple[str, ...]
    file_pattern: str
    schema: dict[str, Any]

    @property
    def prefixes(self) -> tuple[str, ...]:
        return (self.path_prefix, *self.path_aliases)


@dataclass(frozen=True)
class Format:
    """A loaded format document and where it was read from."""

    document: dict[str, Any]
    source: str

    @property
    def release(self) -> str:
        return str(self.document["release"])

    @property
    def described(self) -> str:
        return f"config format of release {self.release} ({self.source})"

    @property
    def schema_version(self) -> int:
        return int(self.document["schema_version"])

    @property
    def undeclared_schema_version(self) -> int:
        return int(self.document.get("undeclared_schema_version", 1))

    @property
    def advisory_mark(self) -> str:
        return str(self.document.get("advisory_mark", "x-masterly-advisory"))

    @property
    def lint_codes(self) -> dict[str, str]:
        return dict(self.document.get("lint_codes", {}))

    @cached_property
    def kinds(self) -> tuple[Kind, ...]:
        return tuple(
            Kind(
                section=entry["section"],
                path_prefix=entry["path_prefix"],
                path_aliases=tuple(entry.get("path_aliases", ())),
                file_pattern=entry.get("file_pattern", f"{entry['path_prefix']}<name>.yaml"),
                schema=entry["schema"],
            )
            for entry in self.document["sections"]
        )

    def deprecations(self, section: str) -> list[dict[str, Any]]:
        return [d for d in self.document.get("deprecations", ()) if d["section"] == section]

    def renames(self, section: str) -> list[dict[str, Any]]:
        return [r for r in self.document.get("renames", ()) if r["section"] == section]

    def route(self, path: str) -> tuple[str, Kind] | None:
        """The directory and the kind that claim a repository-relative path. The longest
        matching directory wins, as on the server."""
        claims = [
            (prefix, kind)
            for kind in self.kinds
            for prefix in kind.prefixes
            if path.startswith(prefix)
        ]
        return max(claims, key=lambda claim: len(claim[0])) if claims else None

    def kind(self, name: str) -> Kind | None:
        """The kind called ``name``: its section (``data_models``, or ``data-models``), its
        directory (``rules/match``), or the new name of a renamed section."""
        wanted = name.strip("/")
        for kind in self.kinds:
            names = {kind.section, *(prefix.rstrip("/") for prefix in kind.prefixes)}
            names |= {r["new"] for r in self.renames(kind.section) if r["shape"] == "section"}
            if wanted in names or wanted.replace("-", "_") in names:
                return kind
        return None

    def kind_names(self) -> str:
        return ", ".join(kind.section for kind in self.kinds)


def load_format(root: Path, explicit: str | None = None) -> Format:
    """The format to use for the repository at ``root``: ``explicit`` when given, else the
    repository's own copy, else the vendored one."""
    if explicit is not None:
        return _read(Path(explicit), f"file {explicit}")
    pulled = root / PULLED_FORMAT
    if pulled.is_file():
        return _read(pulled, PULLED_FORMAT.as_posix())
    vendored = resources.files("masterly.cli") / "_vendored" / "config-format.json"
    return parse_format(vendored.read_text(encoding="utf-8"), "vendored with this client")


def _read(path: Path, source: str) -> Format:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise FormatError(f"cannot read the config format, {source}: {_reason(exc)}") from exc
    return parse_format(text, source)


def _reason(exc: OSError | UnicodeDecodeError) -> str:
    return (exc.strerror or type(exc).__name__) if isinstance(exc, OSError) else "it is not UTF-8"


def parse_format(text: str, source: str) -> Format:
    """``text`` as a format document, or a FormatError saying why it is not one."""
    try:
        document = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise FormatError(f"the config format, {source}, is not JSON") from exc
    if not isinstance(document, dict) or not {"format_version", "release"} <= document.keys():
        raise FormatError(
            f"the config format, {source}, is not one: it has no format_version and release"
        )
    if document["format_version"] != FORMAT_VERSION:
        raise FormatError(
            f"the config format, {source}, has format_version {document['format_version']!r} and "
            f"this client reads {FORMAT_VERSION}; upgrade with pip install -U masterly"
        )
    if not _well_formed(document):
        raise FormatError(f"the config format, {source}, is damaged: an entry is not as expected")
    return Format(document, source)


def _well_formed(document: dict[str, Any]) -> bool:
    """Whether the document has the entries the commands read, with the types they expect. A
    hand-edited copy is then refused in a sentence rather than failing halfway through a run."""

    def entries(name: str, texts: tuple[str, ...]) -> bool:
        held = document.get(name, [])
        return isinstance(held, list) and all(
            isinstance(entry, dict) and all(isinstance(entry.get(key), str) for key in texts)
            for entry in held
        )

    version = document.get("schema_version")
    return (
        isinstance(document["release"], str)
        and document["release"].isprintable()
        and isinstance(version, int)
        and isinstance(document.get("undeclared_schema_version", 1), int)
        and isinstance(document.get("lint_codes", {}), dict)
        and bool(document.get("sections"))
        and entries("sections", ("section", "path_prefix"))
        and all(
            isinstance(entry.get("schema"), dict)
            and isinstance(entry.get("path_aliases", []), list)
            and all(
                isinstance(prefix, str) and _DIRECTORY.fullmatch(prefix)
                for prefix in [entry["path_prefix"], *entry.get("path_aliases", [])]
            )
            for entry in document["sections"]
        )
        and entries("deprecations", ("id", "section", "path", "replacement", "cutover"))
        and all(isinstance(d.get("removed_in"), int) for d in document.get("deprecations", []))
        and entries("renames", ("id", "section", "shape", "old", "new", "cutover"))
    )


def find_root(start: Path) -> Path:
    """The configuration repository ``start`` sits in: the nearest directory, from ``start`` up,
    that holds a root file, a ``.masterly`` directory or ``.git``; ``start`` when none does."""
    start = start.resolve()
    for directory in (start, *start.parents):
        if any((directory / name).is_file() for name in ROOT_FILES) or any(
            (directory / name).exists() for name in (PULLED_FORMAT.parent, ".git")
        ):
            return directory
    return start


# --- reading a JSON Schema ---------------------------------------------------------------------


def resolve(schema: Any, root: dict[str, Any]) -> Any:
    """``schema`` with a local ``$ref`` at its top followed, keywords beside the ref kept. A ref
    that leaves the document or points nowhere resolves to an empty schema."""
    seen: set[str] = set()
    while isinstance(schema, dict) and isinstance(schema.get("$ref"), str):
        ref = schema["$ref"]
        if ref in seen or not ref.startswith("#/"):
            return {}
        seen.add(ref)
        target: Any = root
        for part in ref[2:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            target = target.get(part) if isinstance(target, dict) else None
        if not isinstance(target, dict):
            return {}
        beside = {key: value for key, value in schema.items() if key != "$ref"}
        schema = {**target, **beside}
    return schema


def variants(schema: Any, root: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """The shapes a value of ``schema`` may take: itself, or each branch of its ``anyOf`` /
    ``oneOf``, resolved, nested unions flattened."""
    schema = resolve(schema, root)
    if not isinstance(schema, dict):
        return
    branches = [*schema.get("anyOf", ()), *schema.get("oneOf", ())]
    if not branches:
        yield schema
    for branch in branches:
        yield from variants(branch, root)


def children(schema: Any, root: dict[str, Any], name: str) -> list[dict[str, Any]]:
    """The schemas of the field ``name`` of a value of ``schema``, looking through a union and
    through the items of a list. More than one when a union's members each have the field."""
    found: list[dict[str, Any]] = []
    for variant in variants(schema, root):
        if isinstance(variant.get("items"), dict):
            found.extend(children(variant["items"], root, name))
        field = variant.get("properties", {}).get(name)
        if isinstance(field, dict) and field not in found:
            found.append(field)
    return found


def fields(schema: Any, root: dict[str, Any]) -> dict[str, bool]:
    """Every field a value of ``schema`` can have, with whether every shape requires it."""
    required: dict[str, bool] = {}
    for variant in variants(schema, root):
        if isinstance(variant.get("items"), dict):
            for name, needed in fields(variant["items"], root).items():
                required[name] = required.get(name, True) and needed
        for name in variant.get("properties", {}):
            required[name] = required.get(name, True) and name in variant.get("required", ())
    return required
