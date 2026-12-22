"""``masterly config lint``: check a configuration repository against the configuration format,
offline.

It applies the JSON Schema of each file's kind and the rules the format document carries about
directories, duplicates, the schema version, deprecations and renames. It is not the server's
linter: a rule a schema cannot state, a reference to a record and everything about an
Environment are the server's to judge, and every report says so.

One rule governs the severities: **an error here is an error at the server of the format's
release.** A kind, a key or a value the format does not know may be known to a newer release, so
each is a warning. So is anything under a schema the format marks advisory, which the server does
not enforce. ``tests/test_cli_lint.py`` holds this against the server's own answers, in the
conformance corpus vendored beside the format.

Files are read with PyYAML because the server reads them with it: the two agree on what
``yes``, ``010`` and a repeated key mean, and where they did not, this command would report
errors the server does not.
"""

from __future__ import annotations

import difflib
import json
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal

from masterly.cli._format import (
    CONFIG_SUFFIXES,
    MODULES_FILE,
    ROOT_FILES,
    SCHEMA_VERSION_FILE,
    Format,
    FormatError,
    Kind,
    children,
    resolve,
    variants,
)

Severity = Literal["error", "warning"]
At = tuple[Any, ...]

#: The longest file the server parses, in characters.
MAX_FILE_CHARS = 8 * 1024 * 1024
#: How much a file's aliases may expand it, in characters and nodes: the server's own budget.
ALIAS_BUDGET = 1_000_000

NOT_CHECKED = (
    "whether the records a file refers to exist",
    "rules a schema cannot state, such as a pipeline's step order",
    "anything about the Environment itself",
)


class LintError(Exception):
    """A reason the repository cannot be linted at all, in a sentence for the terminal."""


@dataclass(frozen=True)
class Issue:
    path: str
    line: int | None
    severity: Severity
    code: str
    message: str
    #: The command that explains the kind or the field, when the format knows it.
    explain: str | None = None


@dataclass(frozen=True)
class FileSet:
    """What a walk of the repository found: the configuration files, and an issue per file that
    is not read."""

    files: tuple[tuple[str, str], ...]
    issues: tuple[Issue, ...]


# --- the repository ----------------------------------------------------------------------------


def path_refusal(path: str) -> str | None:
    """Why Masterly does not read a file at ``path`` although it sits in a kind's directory."""
    if path != path.strip():
        return "its path starts or ends with a space"
    if any(ord(char) < 32 or ord(char) == 127 for char in path):
        return "its path holds a control character"
    if "\\" in path:
        return "its path holds a backslash"
    if not path.endswith(CONFIG_SUFFIXES):
        return "it is not a .yaml or .yml file"
    return None


def collect(root: Path, format_: Format) -> FileSet:
    """Every configuration file under ``root``, sorted. A symbolic link is reported, never
    followed: it can lead out of the repository. A YAML file at no kind's directory is reported,
    since a misspelt directory looks exactly like that; hidden directories are left alone."""
    if not root.is_dir():
        raise LintError(f"{root} is not a directory")
    files: list[tuple[str, str]] = []
    issues: list[Issue] = []

    def skip(path: str, code: str, why: str) -> None:
        issues.append(Issue(path, None, "warning", code, f"Masterly does not read this: {why}"))

    for current, directories, names in os.walk(root, followlinks=False):
        here = Path(current)
        kept = []
        for name in sorted(directories):
            path = (here / name).relative_to(root).as_posix()
            if name.startswith(".") or name == "node_modules":
                continue
            if (here / name).is_symlink():
                if format_.route(f"{path}/") is not None or _leads_to_a_kind(format_, path):
                    skip(path, "CFG-PATH-REFUSED", "it is a symbolic link")
                continue
            kept.append(name)
        directories[:] = kept
        for name in sorted(names):
            file = here / name
            path = file.relative_to(root).as_posix()
            if name.startswith("."):
                continue
            if path not in ROOT_FILES and format_.route(path) is None:
                if name.endswith(CONFIG_SUFFIXES):
                    skip(path, "CFG-PATH-UNKNOWN", _unrouted(format_, path))
                continue
            refusal = None if path in ROOT_FILES else path_refusal(path)
            if file.is_symlink():
                refusal = "it is a symbolic link"
            if refusal is not None:
                skip(path, "CFG-PATH-REFUSED", refusal)
                continue
            try:
                files.append((path, file.read_text(encoding="utf-8")))
            except UnicodeDecodeError:
                issues.append(
                    Issue(path, None, "error", "CFG-YAML-INVALID", "The file is not UTF-8 text")
                )
            except OSError as exc:
                raise LintError(f"cannot read {path}: {exc.strerror}") from exc
    if not files and not issues:
        raise LintError(
            f"{root} does not look like a Masterly configuration repository: no "
            f"{SCHEMA_VERSION_FILE}, no {MODULES_FILE} and no configuration directory"
        )
    return FileSet(tuple(sorted(files)), tuple(issues))


def _leads_to_a_kind(format_: Format, path: str) -> bool:
    return any(p.startswith(f"{path}/") for kind in format_.kinds for p in kind.prefixes)


def _unrouted(format_: Format, path: str) -> str:
    known = [prefix for kind in format_.kinds for prefix in kind.prefixes]
    directory = f"{path.rpartition('/')[0]}/"
    near = difflib.get_close_matches(directory, known, n=1, cutoff=0.75)
    meant = f"; did you mean {near[0]}?" if near else ""
    return f"release {format_.release} has no kind of document here{meant}"


# --- YAML --------------------------------------------------------------------------------------


class _Unreadable(Exception):
    def __init__(self, message: str, line: int | None = None) -> None:
        super().__init__(message)
        self.line = line


class Document:
    """A YAML file as the server's parser reads it, with the line each part was written on."""

    def __init__(self, content: str) -> None:
        yaml = _yaml()
        if len(content) > MAX_FILE_CHARS:
            raise _Unreadable(f"the file is longer than {MAX_FILE_CHARS} characters")
        self._yaml = yaml
        loader = None
        try:
            loader = yaml.SafeLoader(content)
            self._node = loader.get_single_node()
            if self._node is not None:
                _bound_aliases(self._node, yaml)
            self.value = None if self._node is None else loader.construct_document(self._node)
        except yaml.YAMLError as exc:
            mark = getattr(exc, "problem_mark", None)
            raise _Unreadable(
                getattr(exc, "problem", None) or "could not parse",
                None if mark is None else mark.line + 1,
            ) from exc
        except RecursionError as exc:
            raise _Unreadable("the file nests its collections too deep") from exc
        except (ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError) as exc:
            # A tag whose value cannot be built, such as `!!int x`.
            raise _Unreadable("a value cannot be read as its tag says") from exc
        finally:
            if loader is not None:
                loader.dispose()

    def line(self, at: At) -> int | None:
        """The 1-based line ``at`` is written on, or that of its nearest parent in the file."""
        node, line = self._node, None
        for part in at:
            if isinstance(node, self._yaml.MappingNode):
                pair = next((p for p in node.value if p[0].value == str(part)), None)
                if pair is None:
                    break
                line, node = pair[0].start_mark.line + 1, pair[1]
            elif isinstance(node, self._yaml.SequenceNode) and isinstance(part, int):
                if part >= len(node.value):
                    break
                node = node.value[part]
                line = node.start_mark.line + 1
            else:
                break
        return line


def _yaml() -> Any:
    try:
        import yaml
    except ImportError as exc:
        raise LintError(
            "masterly config lint needs the cli extra: pip install 'masterly[cli]'"
        ) from exc
    return yaml


def _bound_aliases(root: Any, yaml: Any) -> None:
    """Refuse a file whose aliases expand it past the budget, or refer to themselves, as the
    server does: a few lines of nested aliases stand for more values than a check can visit.
    Each node is measured once, however often it is referred to."""
    sizes: dict[int, int] = {}
    open_: set[int] = set()
    written = 0
    stack = [(root, False)]
    while stack:
        node, measured = stack.pop()
        inner: list[Any] = []
        if isinstance(node, yaml.SequenceNode):
            inner = list(node.value)
        elif isinstance(node, yaml.MappingNode):
            inner = [part for pair in node.value for part in pair]
        own = 1 + len(node.value) if isinstance(node, yaml.ScalarNode) else 1
        if measured:
            open_.discard(id(node))
            sizes[id(node)] = own + sum(sizes[id(child)] for child in inner)
            continue
        if id(node) in sizes:
            continue
        if id(node) in open_:
            raise _Unreadable("an alias refers to its own anchor", node.start_mark.line + 1)
        open_.add(id(node))
        written += own
        stack.append((node, True))
        stack.extend((child, False) for child in inner)
    if sizes[id(root)] - written > ALIAS_BUDGET:
        raise _Unreadable(f"aliases expand the file past {ALIAS_BUDGET} characters")


# --- the rules ---------------------------------------------------------------------------------


def lint_files(
    files: list[tuple[str, str]] | tuple[tuple[str, str], ...], format_: Format, today: date
) -> list[Issue]:
    """The issues of a file set, in path order. Pure: it reads no file and no clock."""
    linter = _Linter(format_, today)
    return linter.run(sorted(files))


class _Linter:
    def __init__(self, format_: Format, today: date) -> None:
        self.format = format_
        self.today = today
        self.issues: list[Issue] = []
        self._validators: dict[str, Any] = {}

    def run(self, files: list[tuple[str, str]]) -> list[Issue]:
        documents: dict[str, Document] = {}
        for path, content in files:
            if path not in ROOT_FILES:
                if self.format.route(path) is None:
                    self.add(
                        path,
                        None,
                        "warning",
                        "CFG-PATH-UNKNOWN",
                        f"Masterly does not read this: {_unrouted(self.format, path)}",
                    )
                    continue
                refusal = path_refusal(path)
                if refusal is not None:
                    self.add(
                        path,
                        None,
                        "warning",
                        "CFG-PATH-REFUSED",
                        f"Masterly does not read this: {refusal}",
                    )
                    continue
            try:
                documents[path] = Document(content)
            except _Unreadable as exc:
                self.add(path, exc.line, "error", "CFG-YAML-INVALID", f"Invalid YAML: {exc}")
        version = self._schema_version(documents.get(SCHEMA_VERSION_FILE))
        for path, document in documents.items():
            if path == MODULES_FILE:
                self._modules(path, document)
            elif path != SCHEMA_VERSION_FILE:
                self._record(path, document, version)
        self._duplicates(documents)
        return sorted(self.issues, key=lambda issue: (issue.path, issue.line or 0))

    def add(
        self,
        path: str,
        line: int | None,
        severity: Severity,
        code: str,
        message: str,
        explain: str | None = None,
    ) -> None:
        issue = Issue(path, line, severity, code, message, explain)
        if issue not in self.issues[-50:]:
            self.issues.append(issue)

    def _schema_version(self, document: Document | None) -> int:
        """The schema version the files are judged on. One newer than the format knows is a
        warning, as anything a newer release may know is."""
        undeclared = self.format.undeclared_schema_version
        value = document.value if document is not None else None
        declared = value.get("schema_version") if isinstance(value, dict) else None
        if document is None or declared is None:
            return undeclared
        newest = self.format.schema_version
        line = document.line(("schema_version",))
        report = (SCHEMA_VERSION_FILE, line)
        if isinstance(declared, bool) or not isinstance(declared, int) or declared < 1:
            self.add(
                *report,
                "error",
                "CFG-SCHEMA-VERSION",
                "schema_version must be a whole number from 1",
            )
            return undeclared
        if declared > newest:
            self.add(
                *report,
                "warning",
                "CFG-SCHEMA-VERSION",
                f"schema_version {declared} is newer than release {self.format.release} "
                f"validates (up to {newest})",
            )
            return undeclared
        return declared

    def _modules(self, path: str, document: Document) -> None:
        value = document.value
        if not isinstance(value, dict) or not isinstance(value.get("activated", []), list):
            self.add(
                path,
                None,
                "error",
                "CFG-MODULES-SHAPE",
                "modules.yaml must be a mapping with an 'activated' list",
                f"masterly config explain {MODULES_FILE}",
            )

    def _record(self, path: str, document: Document, version: int) -> None:
        routed = self.format.route(path)
        value = document.value
        if routed is None or value is None:  # an empty file is one not written yet
            return
        prefix, kind = routed
        if not isinstance(value, dict):
            self.add(
                path,
                None,
                "error",
                "CFG-NOT-MAPPING",
                "Expected a YAML mapping",
                f"masterly config explain {kind.section}",
            )
            return
        for finding in self._findings(kind, value):
            self.add(
                path,
                document.line(finding.at),
                finding.severity,
                finding.code,
                f"{_location(finding.at)}{finding.message}",
                _explain_hint(kind, finding.at),
            )
        self._announcements(path, prefix, kind, document, version)

    def _findings(self, kind: Kind, value: dict[Any, Any]) -> list[_Finding]:
        found: list[_Finding] = []
        try:
            validator = self._validator(kind)
            for error in validator.iter_errors(value):
                advisory = self._is_advisory(kind, error)
                for finding in _read_error(error, self.format, quote=not advisory):
                    if advisory:
                        finding = replace(finding, severity="warning")
                    found.append(finding)
            told = {finding.at for finding in found}
            found += [
                finding
                for finding in _open_unknowns(value, [kind.schema], kind.schema, (), self.format)
                if finding.at not in told
            ]
        except RecursionError as exc:
            raise FormatError(
                f"the {self.format.described} has a schema that refers to itself"
            ) from exc
        except Exception as exc:
            if type(exc).__module__.startswith(("jsonschema", "referencing")) or isinstance(
                exc, re.error
            ):
                raise FormatError(
                    f"the {self.format.described} has a schema for {kind.section} that cannot be "
                    "used"
                ) from exc
            raise
        return found

    def _validator(self, kind: Kind) -> Any:
        if kind.section not in self._validators:
            try:
                import jsonschema
                import referencing
            except ImportError as exc:
                raise LintError(
                    "masterly config lint needs the cli extra: pip install 'masterly[cli]'"
                ) from exc
            # An explicit, empty registry: without one, jsonschema fetches a `$ref` that names
            # a URL, and this command opens no connection whatever the format says.
            jsonschema.Draft202012Validator.check_schema(kind.schema)
            self._validators[kind.section] = jsonschema.Draft202012Validator(
                kind.schema, registry=referencing.Registry()
            )
        return self._validators[kind.section]

    def _is_advisory(self, kind: Kind, error: Any) -> bool:
        """Whether the schema that failed sits under one the format marks advisory."""
        mark = self.format.advisory_mark
        schema: Any = kind.schema
        for part in error.absolute_schema_path:
            if isinstance(schema, dict):
                if schema.get(mark):
                    return True
                schema = resolve(schema, kind.schema) if part == "$ref" else schema.get(part)
            elif isinstance(schema, list) and isinstance(part, int):
                schema = schema[part]
            else:
                break
        return isinstance(schema, dict) and bool(schema.get(mark))

    def _announcements(
        self, path: str, prefix: str, kind: Kind, document: Document, version: int
    ) -> None:
        command = self.format.document.get("migrate_command", "masterly config migrate")
        for entry in self.format.deprecations(kind.section):
            gone = version >= entry["removed_in"] or self.today.isoformat() > entry["cutover"]
            for at in _shapes(document.value, entry["path"].split("."), ()):
                shape = _location(at).removesuffix(": ")
                verb = "is no longer valid" if gone else "is deprecated"
                last = "It stopped" if gone else "It stops"
                self.add(
                    path,
                    document.line(at),
                    "error" if gone else "warning",
                    "CFG-DEPRECATED",
                    f"{shape} {verb}: {entry['replacement']}. {last} validating after "
                    f"{entry['cutover']} and in schema version {entry['removed_in']}; run "
                    f"`{command}` ({entry['id']})",
                    _explain_hint(kind, at),
                )
        for entry in self.format.renames(kind.section):
            text = (
                f"{entry['old']!r} is the old name of {entry['new']!r}; both are read, and run "
                f"`{command}` to move to the new one ({entry['id']})"
            )
            if entry["shape"] == "path_prefix" and prefix == entry["old"]:
                self.add(path, None, "warning", "CFG-RENAMED", text)
            elif entry["shape"] == "field":
                for at in _keys(document.value, entry["old"], ()):
                    self.add(
                        path,
                        document.line(at),
                        "warning",
                        "CFG-RENAMED",
                        f"{_location(at)}{text}",
                        _explain_hint(kind, at),
                    )

    def _duplicates(self, documents: dict[str, Document]) -> None:
        """A record held under two of its kind's directories: the same file name, or one uid."""
        groups: dict[tuple[str, str, str], dict[str, str]] = {}
        for path, document in documents.items():
            routed = self.format.route(path) if path not in ROOT_FILES else None
            if routed is None or len(routed[1].prefixes) < 2:
                continue
            prefix, kind = routed
            name = path[len(prefix) :].rpartition(".")[0]
            groups.setdefault((kind.section, "file name", name), {})[path] = prefix
            uid = document.value.get("uid") if isinstance(document.value, dict) else None
            if isinstance(uid, str) and uid:
                groups.setdefault((kind.section, "uid", uid), {})[path] = prefix
        told: set[tuple[str, ...]] = set()
        for (_section, same, _key), held in groups.items():
            paths = tuple(sorted(held))
            if len(set(held.values())) < 2 or paths in told:
                continue
            told.add(paths)
            self.add(
                paths[0],
                None,
                "error",
                "CFG-DUPLICATE",
                f"{' and '.join(paths)} hold the same record (the same {same}); keep one",
            )


# --- schema errors, in words -------------------------------------------------------------------


@dataclass(frozen=True)
class _Finding:
    at: At
    severity: Severity
    code: str
    message: str


def _read_error(error: Any, format_: Format, *, quote: bool) -> list[_Finding]:
    """A JSON Schema failure as findings. ``quote`` says whether a value may be shown: never
    under an advisory schema, whose values can be credentials."""
    at: At = tuple(error.absolute_path)
    rule, instance = error.validator, error.instance
    schema = error.schema if isinstance(error.schema, dict) else {}
    release = f"release {format_.release}"
    if rule == "additionalProperties" and error.validator_value is False:
        known = [str(name) for name in schema.get("properties", {})]
        patterns = schema.get("patternProperties", {})
        return [
            _unknown_key((*at, key), key, known, format_, "CFG-SCHEMA" if at else "CFG-KEY-UNKNOWN")
            for key in instance
            if key not in known and not any(re.search(p, str(key)) for p in patterns)
        ]
    if rule in ("enum", "const") and not isinstance(instance, (dict, list, date)):
        values = error.validator_value if rule == "enum" else [error.validator_value]
        allowed = ", ".join(_json(value) for value in values)
        shown = f"{_json(instance)} is" if quote else "the value is"
        return [
            _Finding(at, "warning", "CFG-SCHEMA", f"{shown} not a value {release} knows: {allowed}")
        ]
    if rule in ("anyOf", "oneOf") and error.context:
        return _read_union(error, format_, quote=quote)
    if rule == "required":
        missing = [name for name in error.validator_value if name not in instance]
        named = next((name for name in missing if repr(name) in error.message), missing[0])
        return [
            _Finding(
                at,
                "error",
                "CFG-SCHEMA" if at else "CFG-KEY-MISSING",
                f"the required key {named!r} is missing",
            )
        ]
    return [_Finding(at, "error", "CFG-SCHEMA", _rule_message(rule, error, schema))]


def _rule_message(rule: str, error: Any, schema: dict[str, Any]) -> str:
    """What a value breaks, never the value: a report ends up in a CI log, and a value typed in
    the wrong place can be a secret."""
    limit = error.validator_value
    if isinstance(error.instance, (date, datetime)):
        return "an unquoted date, which the format reads as text: quote it ('2026-01-01')"
    refusal = schema.get("x-masterly-refusal")
    if isinstance(refusal, dict) and rule in ("maxLength", "pattern"):
        return f"{refusal.get('code')}: {refusal.get('message')}"
    if rule == "type":
        expected = [limit] if isinstance(limit, str) else list(limit)
        return f"expected {' or '.join(expected)}, got {_type_name(error.instance)}"
    text = {
        "minLength": "must be at least {} characters long",
        "maxLength": "must be at most {} characters long",
        "minimum": "must be at least {}",
        "maximum": "must be at most {}",
        "exclusiveMinimum": "must be more than {}",
        "exclusiveMaximum": "must be less than {}",
        "minItems": "must hold at least {} items",
        "maxItems": "must hold at most {} items",
        "minProperties": "must hold at least {} keys",
        "maxProperties": "must hold at most {} keys",
        "pattern": "must match the pattern {}",
        "format": "must be in the format {}",
        "uniqueItems": "must not repeat an item",
        "enum": "must be one of {}",
        "const": "must be {}",
        "oneOf": "fits more than one of the shapes the format allows, or none",
        "anyOf": "fits none of the shapes the format allows",
    }.get(rule, f"breaks the format's {rule} rule")
    return text.format(limit)


def _read_union(error: Any, format_: Format, *, quote: bool) -> list[_Finding]:
    """The failure of a value to fit any member of a union, told as the failure of the member it
    was meant to be, when that can be told."""
    schema = error.schema
    branches: dict[int, list[Any]] = {}
    for inner in error.context:
        branches.setdefault(inner.schema_path[0], []).append(inner)
    at = tuple(error.absolute_path)
    tag = schema.get("discriminator", {}).get("propertyName")
    if tag is not None and isinstance(error.instance, dict) and tag in error.instance:
        known = schema["discriminator"].get("mapping", {})
        value = error.instance[tag]
        if isinstance(value, str) and known and value not in known:
            shown = _json(value) if quote else "the value"
            near = _near(value, list(known)) if quote else ""
            return [
                _Finding(
                    (*at, tag),
                    "warning",
                    "CFG-SCHEMA",
                    f"{shown} is not a value release {format_.release} knows: "
                    f"{', '.join(sorted(known))}{near}",
                )
            ]
    # A member whose constant differs, or that is of another type altogether, is not the one
    # that was meant.
    meant = [
        found
        for found in branches.values()
        if not any(
            (inner.validator == "const" and len(inner.path) == 1)
            or (inner.validator == "type" and not inner.path)
            for inner in found
        )
    ]
    read = [
        [finding for inner in found for finding in _read_error(inner, format_, quote=quote)]
        for found in (meant or branches.values())
    ]
    for findings in read:
        if all(finding.severity == "warning" for finding in findings):
            return findings
    if meant and len(read) == 1:
        return read[0]
    types = {inner.validator for found in branches.values() for inner in found if not inner.path}
    if types == {"type"}:
        expected = [
            name
            for found in branches.values()
            for inner in found
            for name in (
                [inner.validator_value]
                if isinstance(inner.validator_value, str)
                else inner.validator_value
            )
        ]
        if isinstance(error.instance, (date, datetime)):
            message = _rule_message("type", error, schema)
        else:
            message = (
                f"expected {' or '.join(dict.fromkeys(expected))}, got {_type_name(error.instance)}"
            )
        return [_Finding(at, "error", "CFG-SCHEMA", message)]
    return [_Finding(at, "error", "CFG-SCHEMA", _rule_message(error.validator, error, schema))]


def _open_unknowns(
    value: Any, schemas: list[Any], root: dict[str, Any], at: At, format_: Format
) -> Iterator[_Finding]:
    """Every key the format does not name in a place its schema leaves open. The server drops
    such a key without refusing the file, which is how a misspelt setting comes to do nothing."""
    shapes = [shape for schema in schemas for shape in variants(schema, root)]
    if isinstance(value, list):
        items = [shape["items"] for shape in shapes if isinstance(shape.get("items"), dict)]
        for index, item in enumerate(value) if items else ():
            yield from _open_unknowns(item, items, root, (*at, index), format_)
    if not isinstance(value, dict):
        return
    objects = [s for s in shapes if "properties" in s or "additionalProperties" in s]
    chosen = [s for s in objects if _tags_match(s, value)] or objects
    if not chosen:
        return
    known = {str(name) for shape in chosen for name in shape.get("properties", {})}
    is_open = any(
        shape.get("additionalProperties") not in (None, False) or "patternProperties" in shape
        for shape in chosen
    )
    for key, inner in value.items():
        below = [s["properties"][key] for s in chosen if key in s.get("properties", {})]
        if not below:
            below = [
                s["additionalProperties"]
                for s in chosen
                if isinstance(s.get("additionalProperties"), dict)
            ]
            if not is_open:
                yield _unknown_key((*at, key), key, sorted(known), format_, "CFG-MODEL-KEY-UNKNOWN")
        if below:
            yield from _open_unknowns(inner, below, root, (*at, key), format_)


def _tags_match(shape: dict[str, Any], value: dict[Any, Any]) -> bool:
    """Whether a union member's constants agree with the value: it is the member meant."""
    return all(
        value.get(name) == field["const"]
        for name, field in shape.get("properties", {}).items()
        if isinstance(field, dict) and "const" in field and name in value
    )


def _unknown_key(at: At, key: Any, known: list[str], format_: Format, code: str) -> _Finding:
    return _Finding(
        at,
        "warning",
        code,
        f"release {format_.release} does not know this key{_near(str(key), known)}",
    )


def _near(name: str, known: list[str]) -> str:
    near = difflib.get_close_matches(name, known, n=1, cutoff=0.7)
    return f"; did you mean {near[0]!r}?" if near else ""


def _json(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return "a value"


def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    names: tuple[tuple[type, str], ...] = (
        (bool, "boolean"),
        (int, "integer"),
        (float, "number"),
        (str, "string"),
        (dict, "object"),
        (list, "array"),
    )
    return next((name for type_, name in names if isinstance(value, type_)), "another type")


def _location(at: At) -> str:
    text = ""
    for part in at:
        text += f"[{part}]" if isinstance(part, int) else f".{part}" if text else str(part)
    return f"{text}: " if text else ""


def _explain_hint(kind: Kind, at: At) -> str:
    """The explain command for ``at``, cut to the deepest field the format knows."""
    name, found = kind.section, [kind.schema]
    for part in at:
        if isinstance(part, int):
            continue
        deeper = [c for schema in found for c in children(schema, kind.schema, str(part))]
        if not deeper:
            break
        name, found = f"{name}.{part}", deeper
    return f"masterly config explain {name}"


def _shapes(value: Any, segments: list[str], at: At) -> Iterator[At]:
    """Every place a deprecation's path (``definition.attributes[].historized``) holds a value.
    A null holds none: it is how a store that writes every field spells "not set"."""
    key, each = segments[0].removesuffix("[]"), segments[0].endswith("[]")
    if not isinstance(value, dict) or value.get(key) is None:
        return
    here, inner = (*at, key), value[key]
    if len(segments) == 1:
        yield here
    elif not each:
        yield from _shapes(inner, segments[1:], here)
    elif isinstance(inner, list):
        for index, item in enumerate(inner):
            yield from _shapes(item, segments[1:], (*here, index))


def _keys(value: Any, name: str, at: At) -> Iterator[At]:
    if isinstance(value, dict):
        for key, inner in value.items():
            if key == name:
                yield (*at, key)
            yield from _keys(inner, name, (*at, key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _keys(item, name, (*at, index))
