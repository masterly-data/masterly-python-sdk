"""``masterly config schema`` and ``masterly config explain``: what the configuration format says
about a kind of document or one of its fields, printed from the format alone.

Neither command opens a configuration file or the network. ``explain`` given a file path routes
the path to its kind; the file need not exist.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from masterly.cli._format import (
    CONFIG_SUFFIXES,
    MODULES_FILE,
    SCHEMA_VERSION_FILE,
    Format,
    FormatError,
    Kind,
    children,
    fields,
    find_root,
    load_format,
    resolve,
    variants,
)

_LIMITS = (
    ("minLength", "at least {} characters"),
    ("maxLength", "at most {} characters"),
    ("minimum", "at least {}"),
    ("maximum", "at most {}"),
    ("exclusiveMinimum", "more than {}"),
    ("exclusiveMaximum", "less than {}"),
    ("minItems", "at least {} items"),
    ("maxItems", "at most {} items"),
    ("pattern", "matches {}"),
    ("format", "format {}"),
)


def run_schema(args: argparse.Namespace) -> int:
    try:
        format_ = load_format(find_root(Path.cwd()), args.format)
        kind = format_.kind(args.kind)
        if kind is None:
            raise FormatError(_unknown(format_, f"kind {args.kind!r}"))
    except FormatError as exc:
        return _fail("schema", exc)
    # stdout is the schema and nothing else, so it can be piped; the source goes to stderr.
    print(json.dumps(kind.schema, indent=2, ensure_ascii=False))
    print(f"masterly config schema: from the {format_.described}", file=sys.stderr)
    return 0


def run_explain(args: argparse.Namespace) -> int:
    root = find_root(Path.cwd())
    try:
        format_ = load_format(root, args.format)
        lines = _explain(format_, args.name, root)
    except FormatError as exc:
        return _fail("explain", exc)
    except RecursionError:
        return _fail("explain", "the config format has a schema that refers to itself")
    print("\n".join(lines))
    print(f"\nFrom the {format_.described}.")
    return 0


def _fail(command: str, message: object) -> int:
    print(f"masterly config {command}: {message}", file=sys.stderr)
    return 2


def _unknown(format_: Format, what: str) -> str:
    return (
        f"{what} is unknown to the {format_.described}.\nKnown kinds: {format_.kind_names()}.\n"
        "A newer release may know it: `masterly config format pull` fetches the Environment's own"
    )


def _explain(format_: Format, name: str, root: Path) -> list[str]:
    path = _repository_path(name, root)
    if path in (SCHEMA_VERSION_FILE, MODULES_FILE):
        about = format_.document.get("root_files", {}).get(path, "A file Masterly reads.")
        return [path, "", str(about)]
    if path.endswith(CONFIG_SUFFIXES):
        routed = format_.route(path)
        if routed is None:
            raise FormatError(_unknown(format_, f"the directory of {path!r}"))
        kind = routed[1]
        return [
            f"{path} is one record of the kind {kind.section}.",
            "",
            *_explain_kind(format_, kind),
        ]
    named = format_.kind(name)
    if named is not None:
        return _explain_kind(format_, named)
    head, _, rest = name.partition(".")
    kind_of_field = format_.kind(head)
    if kind_of_field is None or not rest:
        raise FormatError(_unknown(format_, f"{name!r}"))
    return _explain_field(format_, kind_of_field, rest)


def _repository_path(name: str, root: Path) -> str:
    """``name`` relative to the repository when it names a file inside it by an absolute path or
    from a subdirectory; otherwise as given."""
    path = Path(name)
    if path.is_absolute() or path.exists():
        try:
            return path.resolve().relative_to(root).as_posix()
        except ValueError:
            pass
    return path.as_posix() if name else name


def _explain_kind(format_: Format, kind: Kind) -> list[str]:
    schema = kind.schema
    lines = [kind.section]
    if schema.get("description"):
        lines += ["", str(schema["description"])]
    lines += ["", f"Files: {kind.file_pattern}, one record per file"]
    others = [other for other in kind.prefixes if other != kind.path_prefix]
    if others:
        lines.append(f"Also read from: {', '.join(others)}")
    lines += _field_list(schema, schema)
    lines += _notices(format_, kind, None)
    lines += _examples([schema])
    lines += ["", f"One field: masterly config explain {kind.section}.<field>"]
    return lines


def _explain_field(format_: Format, kind: Kind, dotted: str) -> list[str]:
    names = [part.partition("[")[0] for part in dotted.split(".") if not part.isdigit()]
    found: list[dict[str, Any]] = [kind.schema]
    required = False
    at = kind.section
    for name in names:
        deeper: list[dict[str, Any]] = []
        for schema in found:
            deeper += [c for c in children(schema, kind.schema, name) if c not in deeper]
        if not deeper:
            known = sorted({field for schema in found for field in fields(schema, kind.schema)})
            has = f"Its fields: {', '.join(known)}." if known else "It has no fields of its own."
            raise FormatError(f"{at} has no field {name!r} in the {format_.described}.\n{has}")
        required = all(fields(schema, kind.schema).get(name, False) for schema in found)
        found = deeper
        at = f"{at}.{name}"
    lines = [at]
    described: list[str] = []
    for schema in found:
        text = schema.get("description") or resolve(schema, kind.schema).get("description")
        if text and text not in described:
            described.append(str(text))
    for text in described or ["The format gives this field no description."]:
        lines += ["", text]
    types: list[str] = []
    values: list[str] = []
    limits: list[str] = []
    for schema in found:
        for text in _types(schema, kind.schema):
            if text not in types:
                types.append(text)
        for variant in variants(schema, kind.schema):
            for value in [*variant.get("enum", ()), *_const(variant)]:
                shown = json.dumps(value, ensure_ascii=False)
                if shown not in values:
                    values.append(shown)
            for key, template in _LIMITS:
                if key in variant and (text := template.format(variant[key])) not in limits:
                    limits.append(text)
    lines += ["", f"Type: {' or '.join(types) or 'any'}"]
    lines.append(f"Required: {'yes' if required else 'no'}")
    if values:
        lines.append(f"Allowed values: {', '.join(values)}")
    if limits:
        lines.append(f"Limits: {'; '.join(limits)}")
    defaults = [schema["default"] for schema in found if "default" in schema]
    if defaults:
        lines.append(f"Default: {json.dumps(defaults[0], ensure_ascii=False)}")
    if any(schema.get("deprecated") for schema in found):
        lines.append("Deprecated: the format marks this field as deprecated")
    for schema in found[:1] if len(found) == 1 else []:
        lines += _field_list(schema, kind.schema)
    if len(found) > 1:
        names_in_all = sorted({field for schema in found for field in fields(schema, kind.schema)})
        if names_in_all:
            lines += ["", f"Fields, by shape: {', '.join(names_in_all)}"]
    lines += _notices(format_, kind, names)
    lines += _examples(found)
    return lines


def _const(schema: dict[str, Any]) -> list[Any]:
    return [schema["const"]] if "const" in schema else []


def _types(schema: Any, root: dict[str, Any]) -> list[str]:
    found: list[str] = []
    for variant in variants(schema, root):
        declared = variant.get("type")
        names = declared if isinstance(declared, list) else [declared] if declared else []
        if not names and ("enum" in variant or "const" in variant):
            names = ["enum"]
        for name in names:
            if name == "array":
                inner = _types(variant.get("items", {}), root)
                name = f"list of {' or '.join(inner)}" if inner else "list"
            if name not in found:
                found.append(name)
    return found


def _field_list(schema: Any, root: dict[str, Any]) -> list[str]:
    held = fields(schema, root)
    if not held:
        return []
    width = max(len(name) for name in held)
    lines = ["", "Fields:"]
    for name in sorted(held, key=lambda field: (not held[field], field)):
        found = children(schema, root, name)
        types: list[str] = []
        for child in found:
            types += [text for text in _types(child, root) if text not in types]
        needed = ", required" if held[name] else ""
        lines.append(f"  {name.ljust(width)}  {' or '.join(types) or 'any'}{needed}")
    return lines


def _notices(format_: Format, kind: Kind, names: list[str] | None) -> list[str]:
    """The deprecations and renames that name this field; all of the kind's when ``names`` is
    None. A renamed field is matched by its last name, since the format does not say where in a
    record it sits."""
    lines: list[str] = []
    for deprecation in format_.deprecations(kind.section):
        path = deprecation["path"].replace("[]", "").split(".")
        if names is None or path == names:
            lines.append(
                f"Deprecated: {deprecation['path']}: {deprecation['replacement']}. It stops "
                f"validating after {deprecation['cutover']} ({deprecation['id']})"
            )
    for rename in format_.renames(kind.section):
        if names is None or (rename["shape"] == "field" and names[-1] in _both(rename)):
            lines.append(
                f"Renamed: {rename['old']!r} is the old name of {rename['new']!r}; both are read "
                f"({rename['id']})"
            )
    return ["", *lines] if lines else []


def _both(rename: dict[str, Any]) -> tuple[str, str]:
    return rename["old"], rename["new"]


def _examples(schemas: list[dict[str, Any]]) -> list[str]:
    for schema in schemas:
        examples = schema.get("x-masterly-examples")
        if isinstance(examples, list) and examples:
            text = json.dumps(examples[0], indent=2, ensure_ascii=False)
            return ["", "Example:", *(f"  {line}" for line in text.splitlines())]
    return []
