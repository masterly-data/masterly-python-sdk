"""``masterly config migrate``: move a configuration repository to a newer schema version as an
edit the customer reviews rather than authors (ADR 0082, rule 5).

The command reads the repository's declared schema version (``masterly.yaml``; none means the
version that predates the declaration), applies every migration between it and the target to
each configuration document the repository holds, writes the declaration, and prints the
unified diff of what it changed. The working tree is the customer's; the commit is theirs.

Two things about how it edits:

- **Only the documents a step reaches are rewritten, and only when the step changed them.**
  A file no step touches is not reparsed and rewritten — a reserialised YAML file is a diff
  with no change in it, which is exactly the noise a reviewer cannot review past.
- **A rewritten document keeps its comments, key order, quoting and indentation style.** The
  round-trip parser (``ruamel.yaml``) preserves the first three; the indentation of block
  sequences — ``- item`` flush under its key, or indented two spaces as the product writes a
  pipeline file — is read off the file itself before it is re-emitted.

A file name, and a key decoded from a YAML escape, is the repository's, not this command's, so
nothing it prints lets one reach the terminal as a control character or a line of its own: a
name with a character that is not printable is quoted as git quotes it, and the text of a note
or a parser message has such characters escaped.
"""

from __future__ import annotations

import copy
import difflib
import io
import os
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from masterly.cli import _schema
from masterly.cli._schema import (
    CURRENT_SCHEMA_VERSION,
    SCHEMA_VERSION_FILE,
    SCHEMA_VERSION_KEY,
    UNDECLARED_SCHEMA_VERSION,
    DropKey,
    Migration,
    RenameKey,
    RenameRule,
    Rewrite,
)


class MigrateError(Exception):
    """A reason the repository cannot be migrated as asked, in a sentence for the terminal."""


@dataclass(frozen=True)
class Change:
    """One file the migration rewrites: its path, the text before and after, and the notes the
    steps left about what they could not do mechanically.

    A rename can move the file: ``moved_from`` is then the path it leaves, ``path`` is where it
    lands, and ``before`` is its text at the old path. ``renames`` are the ids of the renames
    (not version steps) behind the change, so a pending rename can be told from a pending
    migration."""

    path: str
    before: str | None
    after: str
    notes: tuple[str, ...] = ()
    moved_from: str | None = None
    renames: tuple[str, ...] = ()

    @property
    def is_edit(self) -> bool:
        """Whether applying it changes the working tree; a note on its own does not."""
        return self.moved_from is not None or self.after != self.before

    def unified_diff(self) -> str:
        """The change as ``git diff`` would show it, so the terminal and the commit agree. A
        move is git's rename: the header, and a hunk only if the text changed with it."""
        to_file = _quote_path(f"b/{self.path}")
        if self.moved_from is not None:
            same = self.after == self.before
            from_file = _quote_path(f"a/{self.moved_from}")
            header = (
                f"diff --git {from_file} {to_file}\n"
                f"similarity index {100 if same else 99}%\n"
                f"rename from {_quote_path(self.moved_from)}\n"
                f"rename to {_quote_path(self.path)}\n"
            )
            if same:
                return header
            return header + "".join(
                difflib.unified_diff(
                    (self.before or "").splitlines(keepends=True),
                    self.after.splitlines(keepends=True),
                    fromfile=from_file,
                    tofile=to_file,
                )
            )
        before = self.before.splitlines(keepends=True) if self.before is not None else []
        lines = difflib.unified_diff(
            before,
            self.after.splitlines(keepends=True),
            fromfile=_quote_path(f"a/{self.path}") if self.before is not None else "/dev/null",
            tofile=to_file,
        )
        return "".join(lines)


@dataclass(frozen=True)
class Plan:
    """What a migration would do: the versions it moves between and the files it rewrites."""

    root: Path
    from_version: int
    to_version: int
    declared: bool
    changes: tuple[Change, ...] = field(default_factory=tuple)
    skipped: tuple[str, ...] = ()
    """Symbolic links under the layout's directories, relative to ``root``. They are neither
    read nor written: a link can lead out of the repository."""

    @property
    def is_noop(self) -> bool:
        return not self.changes

    def pending_renames(self) -> list[RenameRule]:
        """The renames behind the plan's changes, in the table's order."""
        ids = {rename for change in self.changes for rename in change.renames}
        return [rule for rule in _schema.RENAMES if rule.id in ids]

    def blocks_check(self, today: date) -> bool:
        """Whether ``--check`` should fail: any pending migration, or a rename once its cutover
        has passed. Before it the server only warns, so a rename is listed and does not fail."""
        if any(not change.renames for change in self.changes):
            return True
        return any(today > rule.cutover for rule in self.pending_renames())


def plan(root: Path, *, to_version: int | None = None) -> Plan:
    """Compute the migration of the repository at ``root`` to ``to_version`` (the newest this
    client knows by default) without writing anything."""
    yaml = _load_yaml()
    root = root.resolve()
    if not root.is_dir():
        raise MigrateError(f"{_quote_path(str(root))} is not a directory")
    _guard(root, root / SCHEMA_VERSION_FILE)
    declared_value, declared = _declared_version(root, yaml)
    from_version = _resolve_version(declared_value)
    target = CURRENT_SCHEMA_VERSION if to_version is None else to_version
    if target > CURRENT_SCHEMA_VERSION:
        raise MigrateError(
            f"this client migrates up to schema version {CURRENT_SCHEMA_VERSION}; "
            f"{target} needs a newer release — pip install -U 'masterly[cli]'"
        )
    if target < from_version:
        raise MigrateError(
            f"the repository is on schema version {from_version} and a migration only moves "
            f"forward; schema version {target} is behind it"
        )
    documents, skipped = _scan(root)
    if not documents and not skipped and not declared and not (root / "modules.yaml").is_file():
        raise MigrateError(
            f"{_quote_path(str(root))} does not look like a Masterly configuration repository: no "
            f"{SCHEMA_VERSION_FILE}, no modules.yaml and no configuration directory"
        )
    try:
        migrations = _schema.migrations_between(from_version, target)
    except LookupError as exc:
        raise MigrateError(str(exc)) from exc

    changes: list[Change] = []
    for relative, section in documents:
        steps = [step for m in migrations for step in m.steps if step.section == section]
        if not steps:
            continue
        before = (root / relative).read_text(encoding="utf-8")
        after, notes = _apply_steps(before, steps, yaml, relative)
        if after != before or notes:
            changes.append(Change(relative, before, after, tuple(notes)))
    changes.extend(_rename_changes(root, documents, changes, yaml))
    if target != from_version or not declared:
        changes.append(_declaration_change(root, target, yaml))
    return Plan(root, from_version, target, declared, tuple(changes), skipped)


def write(plan_: Plan) -> None:
    """Perform the plan: write every changed file and make every move. The caller reviews and
    commits. A move creates its target exclusively and deletes the source only once the target
    reads back the same, so nothing is overwritten and nothing is lost. Every path is checked
    again right before it is touched: a file swapped for a symbolic link since the plan is
    refused."""
    root = plan_.root
    for change in plan_.changes:  # refuse before the first write, not halfway through
        _guard(root, root / change.path)
        if change.moved_from is not None:
            _guard(root, root / change.moved_from)
    for change in plan_.changes:
        target = root / change.path
        if change.moved_from is None:
            if change.is_edit:
                _guard(root, target)
                target.write_text(change.after, encoding="utf-8")
            continue
        source = root / change.moved_from
        _guard(root, source)
        if change.after == change.before:
            data = source.read_bytes()  # byte-identical, whatever its line endings
        else:
            data = change.after.encode("utf-8")
        _guard(root, target)
        target.parent.mkdir(parents=True, exist_ok=True)
        _guard(root, target)
        try:
            with target.open("xb") as handle:
                handle.write(data)
        except FileExistsError as exc:
            raise MigrateError(
                f"{_quote_path(change.path)} appeared since the plan; not moved"
            ) from exc
        # target is under the root the user named on the command line, and _guard checked it
        if target.read_bytes() != data:  # pragma: no cover - a disk that reads back differently
            raise MigrateError(
                f"{_quote_path(change.path)} did not read back as written; kept the source"
            )
        _guard(root, source)
        source.unlink()
        parent = source.parent
        while parent != root:  # leave no empty directory where the files were
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent


def describe(plan_: Plan, migrations: list[Migration] | None = None) -> str:
    """The summary printed under the diff: what moved, what each step was for, and every note
    a step left about something it did not do."""
    skipped = _describe_skipped(plan_)
    if plan_.is_noop:
        return (
            f"{SCHEMA_VERSION_FILE} declares schema version {plan_.from_version}; "
            "nothing to migrate." + skipped
        )
    declares = any(change.path == SCHEMA_VERSION_FILE for change in plan_.changes)
    if plan_.to_version != plan_.from_version:
        moved = f"schema version {plan_.from_version} -> {plan_.to_version}"
    elif declares:
        moved = f"schema version {plan_.to_version}, now declared in {SCHEMA_VERSION_FILE}"
    else:
        moved = f"schema version {plan_.to_version}"
    lines = [f"{moved}: {len(plan_.changes)} file(s) changed"]
    steps = [
        step
        for m in (migrations or _schema.migrations_between(plan_.from_version, plan_.to_version))
        for step in m.steps
    ]
    for step in steps:
        lines.append(f"  - {step.id}: {step.why}")
    for rule in plan_.pending_renames():
        lines.append(
            f"  - {rule.id}: {rule.why} "
            f"(export writes the new name after {rule.cutover.isoformat()})"
        )
    notes = [(change.path, note) for change in plan_.changes for note in change.notes]
    if notes:
        lines.append("Not done mechanically — review by hand:")
        lines.extend(f"  {_quote_path(path)}: {_printable(note)}" for path, note in notes)
    return "\n".join(lines) + skipped


def _describe_skipped(plan_: Plan) -> str:
    if not plan_.skipped:
        return ""
    lines = ["Skipped — a symbolic link, so the migration neither reads nor writes it:"]
    lines.extend(f"  {_quote_path(path)}" for path in plan_.skipped)
    return "\n" + "\n".join(lines)


# ---------------------------------------------------------------------------------------------


_C_ESCAPES = {
    "\a": "\\a",
    "\b": "\\b",
    "\t": "\\t",
    "\n": "\\n",
    "\v": "\\v",
    "\f": "\\f",
    "\r": "\\r",
    '"': '\\"',
    "\\": "\\\\",
}


def _quote_path(path: str) -> str:
    """``path`` to print, as git prints a name: unchanged when every character in it is
    printable, otherwise in double quotes, with C escapes for the usual controls, ``\\"`` and
    ``\\\\``, and the bytes of any other character that is not printable in octal. A file name
    is the repository's, so this keeps one from reaching the terminal as an escape sequence or
    from starting a line of its own."""
    if path.isprintable():
        return path
    quoted: list[str] = []
    for char in path:
        if char in _C_ESCAPES:
            quoted.append(_C_ESCAPES[char])
        elif char.isprintable():
            quoted.append(char)
        else:
            try:
                data = os.fsencode(char)  # a byte os.walk could not decode comes back as itself
            except UnicodeEncodeError:
                data = char.encode("utf-8", "surrogatepass")
            quoted.append("".join(f"\\{byte:03o}" for byte in data))
    return '"' + "".join(quoted) + '"'


def _printable(text: str) -> str:
    """``text`` with every character that is not printable written as its escape (``\\x1b``,
    ``\\n``, ``\\u202e``): a note quotes keys the parser decoded from YAML escapes, which can hold
    any character."""
    if text.isprintable():
        return text
    return "".join(char if char.isprintable() else repr(char)[1:-1] for char in text)


def _parse_failure(exc: Exception) -> str:
    """The parser's message for ``exc``, safe to print. The parser's own sentences quote keys and
    values it decoded (a duplicate key, say), so each of those is escaped whole, line breaks
    included; the message keeps its own lines, and each of those is made printable as well."""
    shown: Exception = exc
    fields = {
        name: value
        for name in ("context", "problem")
        if isinstance(value := getattr(exc, name, None), str)
    }
    if fields:
        try:
            shown = copy.copy(exc)
            for name, value in fields.items():
                setattr(shown, name, _printable(value))
        except Exception:  # noqa: BLE001 - an exception that does not copy is escaped whole
            return _printable(str(exc))
    return "\n".join(_printable(line) for line in str(shown).split("\n"))


def _load_yaml() -> Any:
    try:
        from ruamel.yaml import YAML
    except ImportError as exc:  # pragma: no cover - exercised by the console script
        raise MigrateError(
            "masterly config migrate needs the cli extra: pip install 'masterly[cli]'"
        ) from exc
    yaml = YAML()
    yaml.preserve_quotes = True
    # ruamel folds any line past `width` (default 80) when it dumps, so a long description or
    # flow sequence the migration never touched would come back re-wrapped and show in the
    # diff. Effectively unbounded: a line is emitted as wide as it was read.
    yaml.width = 1 << 20
    return yaml


def _declared_version(root: Path, yaml: Any) -> tuple[Any, bool]:
    """(the declared value, whether the file is there). The value is raw, judged next."""
    path = root / SCHEMA_VERSION_FILE
    if not path.is_file():
        return None, False
    try:
        loaded = yaml.load(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - every parser fault reads the same to the user
        raise MigrateError(f"{SCHEMA_VERSION_FILE} does not parse: {_parse_failure(exc)}") from exc
    if loaded is None:
        return None, True
    if not hasattr(loaded, "get"):
        raise MigrateError(f"{SCHEMA_VERSION_FILE} must be a mapping with {SCHEMA_VERSION_KEY}")
    return loaded.get(SCHEMA_VERSION_KEY), True


def _resolve_version(declared: Any) -> int:
    if declared is None:
        return UNDECLARED_SCHEMA_VERSION
    if isinstance(declared, bool) or not isinstance(declared, int):
        raise MigrateError(
            f"{SCHEMA_VERSION_FILE}: {SCHEMA_VERSION_KEY} must be an integer, got {declared!r}"
        )
    if declared < 1:
        raise MigrateError(
            f"{SCHEMA_VERSION_FILE}: {SCHEMA_VERSION_KEY} {declared} is not a schema version"
        )
    if declared > CURRENT_SCHEMA_VERSION:
        raise MigrateError(
            f"{SCHEMA_VERSION_FILE} declares schema version {declared}, newer than this client "
            f"understands ({CURRENT_SCHEMA_VERSION}) — pip install -U 'masterly[cli]'"
        )
    return declared


def _guard(root: Path, path: Path) -> None:
    """Refuse a ``path`` the migration must not read or write: a symbolic link, one with a link
    between it and ``root``, or one that resolves outside ``root``. Components that do not
    exist yet are fine. Called again right before each change, since a plan can go stale."""
    relative = path.relative_to(root)
    shown = _quote_path(relative.as_posix())
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise MigrateError(
                f"{shown} is, or sits behind, a symbolic link; "
                "the migration does not read or write through links"
            )
    if not path.resolve().is_relative_to(root):
        raise MigrateError(f"{shown} resolves outside the repository")


def _documents(root: Path) -> list[tuple[str, str]]:
    """The documents of ``_scan``, without the links it skipped."""
    return _scan(root)[0]


def _scan(root: Path) -> tuple[list[tuple[str, str]], tuple[str, ...]]:
    """Every configuration document under ``root`` as (relative path, section), sorted, and the
    symbolic links skipped, sorted. Only the layout's own directories are walked, so the
    customer's other files are never read, and a link is never followed: it can lead out of
    the repository."""
    found: list[tuple[str, str]] = []
    skipped: set[str] = set()
    for prefix, section in _schema.PREFIX_TO_SECTION:
        directory = root / prefix.rstrip("/")
        link = next(
            (p for p in (directory, *directory.parents) if p != root and p.is_symlink()), None
        )
        if link is not None:  # the directory, or a parent of it, is a link
            skipped.add(link.relative_to(root).as_posix())
            continue
        if not directory.is_dir():
            continue
        for current, dirnames, filenames in os.walk(directory, followlinks=False):
            here = Path(current)
            for name in list(dirnames):
                if (here / name).is_symlink():
                    skipped.add((here / name).relative_to(root).as_posix())
                    dirnames.remove(name)
            for name in filenames:
                file = here / name
                relative = file.relative_to(root).as_posix()
                if _schema.section_of(relative) != section:
                    continue
                if file.is_symlink() or not file.resolve().is_relative_to(root):
                    skipped.add(relative)
                else:
                    found.append((relative, section))
    return sorted(set(found)), tuple(sorted(skipped))


def _rename_changes(
    root: Path, documents: list[tuple[str, str]], made: list[Change], yaml: Any
) -> list[Change]:
    """The changes the renames make, after the migrations'. A file a migration step already
    rewrote is carried into its move, not moved from the text on disk."""
    changes: list[Change] = []
    for rule in _schema.RENAMES:
        if rule.shape == "path_prefix":
            changes.extend(_moves(root, rule, documents, made))
        elif rule.shape == "field":
            for relative, section in documents:
                if section == rule.section:
                    earlier = next((c for c in made if c.path == relative), None)
                    change = _rename_field_in(root, relative, rule, yaml, earlier)
                    if change is not None:
                        if earlier is not None:
                            made.remove(earlier)
                        changes.append(change)
        # `section` renames a bundle key; a working tree has none (see its `not_applicable`).
    return changes


def _moves(
    root: Path, rule: RenameRule, documents: list[tuple[str, str]], made: list[Change]
) -> list[Change]:
    moves: list[Change] = []
    for relative, section in documents:
        if section != rule.section or not relative.startswith(rule.old):
            continue
        target = rule.new + relative[len(rule.old) :]
        before = (root / relative).read_bytes().decode("utf-8", errors="replace")
        if (root / target).exists():
            note = (
                f"{_quote_path(target)} already exists, so this file was not moved and nothing was "
                "overwritten; the server reads a list under both directories as a lint "
                "error — merge the two by hand and delete one"
            )
            moves.append(Change(relative, before, before, (note,), renames=(rule.id,)))
            continue
        earlier = next((c for c in made if c.path == relative), None)
        if earlier is not None:
            made.remove(earlier)
        after, notes = (earlier.after, earlier.notes) if earlier is not None else (before, ())
        moves.append(Change(target, before, after, notes, moved_from=relative, renames=(rule.id,)))
    return moves


def _rename_field_in(
    root: Path, relative: str, rule: RenameRule, yaml: Any, earlier: Change | None = None
) -> Change | None:
    """The field rename of one file. A migration's earlier change to it is carried on: the
    rename starts from that text, and the two edits land as one change."""
    text = earlier.after if earlier is not None else (root / relative).read_text(encoding="utf-8")
    if rule.old not in text:
        return None  # the file cannot carry the field: leave it unread
    try:
        document = yaml.load(text)
    except Exception as exc:  # noqa: BLE001 - every parser fault reads the same to the user
        raise MigrateError(
            f"{_quote_path(relative)} does not parse as YAML: {_parse_failure(exc)}"
        ) from exc
    notes: list[str] = []
    changed = _rename_fields(document, rule, "", notes)
    if not changed and not notes:
        return None
    after = _dump(document, yaml, text) if changed else text
    if earlier is None:
        return Change(relative, text, after, tuple(notes), renames=(rule.id,))
    return Change(relative, earlier.before, after, (*earlier.notes, *notes), renames=(rule.id,))


def _rename_fields(value: Any, rule: RenameRule, at: str, notes: list[str]) -> bool:
    """Rename ``rule.old`` to ``rule.new`` in every dict under ``value`` that carries each
    ``where`` pair, at any depth through dicts and lists, as the server walks it. A dict that
    already has both names keeps both, and a note says where."""
    changed = False
    if isinstance(value, dict):
        if all(value.get(key) == expected for key, expected in rule.where) and rule.old in value:
            if rule.new in value:
                notes.append(
                    f"{at or '<document>'} carries both '{rule.old}' and '{rule.new}'; both "
                    f"kept — drop '{rule.old}' by hand"
                )
            else:
                _rename_in_place(value, rule.old, rule.new)
                changed = True
        for key, inner in list(value.items()):
            there = f"{at}.{key}" if at else str(key)
            changed = _rename_fields(inner, rule, there, notes) or changed
    elif isinstance(value, list):
        for index, item in enumerate(value):
            changed = _rename_fields(item, rule, f"{at}[{index}]", notes) or changed
    return changed


def _apply_steps(
    text: str, steps: list[_schema.Step], yaml: Any, path: str
) -> tuple[str, list[str]]:
    try:
        document = yaml.load(text)
    except Exception as exc:  # noqa: BLE001 - every parser fault reads the same to the user
        raise MigrateError(
            f"{_quote_path(path)} does not parse as YAML: {_parse_failure(exc)}"
        ) from exc
    if document is None or not hasattr(document, "keys"):
        return text, []  # an empty or non-mapping file is the linter's to report
    notes: list[str] = []
    changed = False
    for step in steps:
        if isinstance(step, DropKey):
            for holder, key in _schema.holders(document, step.path):
                del holder[key]
                changed = True
        elif isinstance(step, RenameKey):
            for holder, key in _schema.holders(document, step.path):
                _rename_in_place(holder, key, step.to)
                changed = True
        elif isinstance(step, Rewrite):
            before = _dump(document, yaml, text)
            notes.extend(step.apply(document))
            changed = changed or _dump(document, yaml, text) != before
    if not changed:
        return text, notes
    return _dump(document, yaml, text), notes


def _rename_in_place(holder: Any, key: str, to: str) -> None:
    """Rename ``key`` to ``to`` keeping its position among the holder's keys — a reviewer reads
    a renamed line, not a line removed here and added at the bottom."""
    if to in holder:
        del holder[key]  # the new key is already there: the old one simply goes
        return
    if hasattr(holder, "insert"):
        position = list(holder.keys()).index(key)
        value = holder.pop(key)
        holder.insert(position, to, value)
        comments = getattr(getattr(holder, "ca", None), "items", None)
        if comments is not None and key in comments:
            comments[to] = comments.pop(key)  # the trailing comment stays on the renamed line
    else:  # pragma: no cover - a plain dict never reaches here from the round-trip loader
        holder[to] = holder.pop(key)


_SEQUENCE_STYLE = re.compile(r"^( *)[^ #\n][^\n]*:[ \t]*(?:#[^\n]*)?\n( *)- +(\S)", re.MULTILINE)


def _dump(document: Any, yaml: Any, original: str) -> str:
    """Serialise ``document`` in the indentation style ``original`` was written in."""
    match = _SEQUENCE_STYLE.search(original)
    if match is not None:
        # All three columns relative to the key the sequence hangs under: where the dash
        # sits (`offset`) and where the item's content starts (`sequence`), in ruamel's terms.
        key_indent, dash_indent = len(match.group(1)), len(match.group(2))
        offset = dash_indent - key_indent
        content = match.start(3) - match.start(2) - key_indent
        yaml.indent(mapping=2, sequence=max(content, offset + 2), offset=max(offset, 0))
    else:
        yaml.indent(mapping=2, sequence=2, offset=0)
    buffer = io.StringIO()
    yaml.dump(document, buffer)
    return buffer.getvalue()


def _declaration_change(root: Path, version: int, yaml: Any) -> Change:
    path = root / SCHEMA_VERSION_FILE
    if not path.is_file():
        return Change(SCHEMA_VERSION_FILE, None, f"{SCHEMA_VERSION_KEY}: {version}\n")
    before = path.read_text(encoding="utf-8")
    loaded = yaml.load(before)
    if loaded is None or not hasattr(loaded, "keys"):
        return Change(SCHEMA_VERSION_FILE, before, f"{SCHEMA_VERSION_KEY}: {version}\n")
    loaded[SCHEMA_VERSION_KEY] = version
    return Change(SCHEMA_VERSION_FILE, before, _dump(loaded, yaml, before))
