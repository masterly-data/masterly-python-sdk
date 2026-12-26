"""`masterly config migrate` (ADR 0082, rule 5): the mechanical edit as a diff the customer
reviews, over a customer-shaped multi-file repository.

The real version 2 removes one field, a rule set's `scan_minutes`, and its edit is a retirement,
so its migration has no steps. The tests of the steps therefore run a SYNTHETIC migration — a
1 -> 2 step set patched into the table: the `historized` attribute flag dropped, a key renamed,
and a rewrite that reports what it cannot place. The renames (ADR 0146 §4) are not versions;
their tests, and those of version 2 and its retirement, run the real tables.
"""

from __future__ import annotations

import subprocess
import sys
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from masterly.cli import _engine, _schema, main

# A repository as `config:export` writes it and a customer then edits: comments, quoted
# strings, flush block sequences in the sorted-key files, indented ones and one-line flow
# mappings in the pipeline file, and files that are the customer's own.
_FILES: dict[str, str] = {
    "README.md": "# Config for prod-eu\n",
    ".github/workflows/lint.yml": "on: pull_request\n",
    "modules.yaml": "activated:\n- platform\n- configuration\n- data-quality\n",
    "workspaces/customer-master.yaml": "description: null\nname: Customer master\n",
    "domains/customer-master/sales.yaml": (
        "defaults: null\ndescription: null\nname: Sales\nworkspace: Customer master\n"
    ),
    "data-models/account.yaml": (
        "# The account master — keep the keys in sync with the CRM extract.\n"
        "definition:\n"
        "  description: The legal entity we invoice, as the CRM extract names it, one row per"
        " registered company number and trading country.\n"
        "  attributes:\n"
        "  - name: account_number\n"
        "    type: string\n"
        "    historized: false   # retired flag, left by an old export\n"
        "  - name: name\n"
        "    type: string\n"
        "    historized: true\n"
        "  - name: 'segment'\n"
        "    type: enum\n"
        '    values: ["SMB", "Mid-market", "Enterprise", "Public sector", "Strategic", "Partner"]\n'
        "  keys:\n"
        "  - attributes: [account_number]\n"
        "    name: business\n"
        "domain:\n"
        "  name: Sales\n"
        "  workspace: Customer master\n"
        "kind: entity\n"
        "name: Account\n"
        "status: published\n"
    ),
    "data-models/contact.yaml": (
        "definition:\n"
        "  attributes:\n"
        "  - name: email\n"
        "    type: string\n"
        "domain:\n"
        "  name: Sales\n"
        "  workspace: Customer master\n"
        "kind: entity\n"
        "name: Contact\n"
        "status: draft\n"
    ),
    "data-models/costcenter.yaml": (
        "definition:\n"
        "  attributes:\n"
        "  - name: code\n"
        "    type: string\n"
        "  - name: parent\n"
        "    type: reference\n"
        "    target_model: CostCenter\n"
        "  relationships:\n"
        "  - kind: hierarchy\n"
        "    target_model: CostCenter\n"
        "  - kind: reference\n"
        "    target_model: Nowhere\n"
        "domain:\n"
        "  name: Sales\n"
        "  workspace: Customer master\n"
        "kind: entity\n"
        "name: CostCenter\n"
        "status: published\n"
    ),
    "sources/crm.yaml": (
        "mapping:\n"
        "  field_map:\n"
        "    ACCNO: account_number\n"
        "  source_key: account_number\n"
        "mode: push\n"
        "name: crm\n"
        "system_type: rest\n"
        "target_model: Account\n"
    ),
    "pipelines/nightly-master-refresh.yaml": (
        "name: Nightly master refresh\n"
        "description: Resolve, score and refresh the supplier directory every night, then scan"
        " it, so the morning extract carries a fresh score.\n"
        "definition:\n"
        "  triggers:\n"
        "    cron: 0 2 * * *\n"
        "  steps:\n"
        "    - id: resolve-suppliers\n"
        "      kind: golden.resolve\n"
        "      params: {model: Supplier}\n"
        "    - id: scan-suppliers\n"
        "      kind: dq.scan\n"
        "      params: {model: Supplier}\n"
        "      depends_on: [resolve-suppliers, resolve-customers, resolve-products,"
        " resolve-sites]\n"
    ),
    "rules/match/account.yaml": (
        "config:\n  rules:\n  - attributes: [account_number]\n    kind: exact\nmodel: Account\n"
    ),
    "settings/environment.yaml": (
        "document:\n  locale: en-GB\n  timezone: Europe/Stockholm\ntype: environment-settings\n"
    ),
}


def _write_repo(root: Path, files: dict[str, str] | None = None) -> Path:
    for path, content in (files or _FILES).items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return root


def _move_relationships(record: Any) -> list[str]:
    """The ADR 0095 §4 rule, as a Rewrite: a retired `relationships` entry whose target matches
    exactly one reference attribute moves onto that attribute as `cardinality`; one that
    matches none is reported, not guessed."""
    definition = record.get("definition")
    if definition is None or "relationships" not in definition:
        return []
    notes: list[str] = []
    attributes = [a for a in definition.get("attributes", []) if a.get("type") == "reference"]
    for entry in definition["relationships"]:
        matches = [a for a in attributes if a.get("target_model") == entry.get("target_model")]
        if len(matches) == 1:
            matches[0]["cardinality"] = "many-to-one"
        else:
            notes.append(
                f"relationships entry targeting {entry.get('target_model')!r} matches "
                f"{len(matches)} reference attribute(s); place its cardinality by hand"
            )
    del definition["relationships"]
    return notes


_SYNTHETIC = _schema.Migration(
    to_version=2,
    steps=(
        _schema.DropKey(
            id="data_models.attribute.historized",
            section="data_models",
            path="definition.attributes[].historized",
            why="history is always kept, so the flag is dropped",
        ),
        _schema.RenameKey(
            id="pipelines.triggers.cron",
            section="pipelines",
            path="definition.triggers.cron",
            to="schedule",
            why="the trigger key is named for what it holds",
        ),
        _schema.Rewrite(
            id="data_models.definition.relationships",
            section="data_models",
            why="a relationship is its reference attribute's cardinality",
            apply=_move_relationships,
        ),
    ),
)


@pytest.fixture
def announced(monkeypatch: pytest.MonkeyPatch) -> _schema.Migration:
    monkeypatch.setattr(_schema, "MIGRATIONS", (_SYNTHETIC,))
    monkeypatch.setattr(_schema, "CURRENT_SCHEMA_VERSION", 2)
    monkeypatch.setattr(_engine, "CURRENT_SCHEMA_VERSION", 2)
    return _SYNTHETIC


def test_the_table_is_contiguous_and_each_step_names_a_section_and_a_path() -> None:
    """The ledger over the real table: one migration per version after the first, in order,
    every step on a known section with a path in the shared language, and the client never
    claims a version it has no migration to."""
    versions = [m.to_version for m in _schema.MIGRATIONS]
    assert versions == list(range(2, _schema.CURRENT_SCHEMA_VERSION + 1))
    sections = {section for _, section in _schema.PREFIX_TO_SECTION}
    for migration in _schema.MIGRATIONS:
        for step in migration.steps:
            assert step.section in sections, step.id
            assert step.id.startswith(f"{step.section}."), step.id
            if not isinstance(step, _schema.Rewrite):
                _schema.parse_path(step.path)
    assert _schema.migrations_between(1, _schema.CURRENT_SCHEMA_VERSION) == list(_schema.MIGRATIONS)
    with pytest.raises(LookupError):
        _schema.migrations_between(1, _schema.CURRENT_SCHEMA_VERSION + 1)
    for bad in ("", "a..b", "attributes[]", "a[0].b"):
        with pytest.raises(ValueError):
            _schema.parse_path(bad)


def test_the_layout_routes_exactly_the_files_the_server_reads() -> None:
    assert _schema.section_of("data-models/account.yaml") == "data_models"
    assert _schema.section_of("rules/golden-profiles/company/sales.yml") == "golden_profiles"
    assert _schema.section_of("access/policies/mask.yaml") == "access_policies"
    assert _schema.section_of("dq/library/x.yaml") == "dq_library"
    assert _schema.section_of("modules.yaml") is None
    assert _schema.section_of("masterly.yaml") is None
    assert _schema.section_of("data-models/notes.txt") is None
    assert _schema.section_of("src/data-models/x.yaml") is None


def test_code_lists_are_read_under_their_new_directory_and_their_old_one(tmp_path: Path) -> None:
    """ADR 0146 renamed the reference list the code list: `code-lists/` is the directory now,
    and `reference/`, the old one, still routes, so a repository laid out either way (or half
    moved) has every code list walked. Both land in the server's one section for them,
    `reference_lists`, which its deprecation ids name, so a step on it visits both."""
    assert _schema.section_of("code-lists/x.yaml") == "reference_lists"
    assert _schema.section_of("code-lists/iso/countries.yml") == "reference_lists"
    assert _schema.section_of("reference/x.yaml") == "reference_lists"
    assert _schema.section_of("code-lists/README.md") is None

    root = _write_repo(
        tmp_path,
        {
            "modules.yaml": "activated: []\n",
            "code-lists/currencies.yaml": "name: currencies\ncodes: []\n",
            "reference/countries.yaml": "name: countries\ncodes: []\n",
        },
    )
    assert _engine._documents(root) == [
        ("code-lists/currencies.yaml", "reference_lists"),
        ("reference/countries.yaml", "reference_lists"),
    ]


def test_migrate_produces_a_reviewable_diff_over_a_multi_file_repo(
    tmp_path: Path, announced: _schema.Migration, capsys: pytest.CaptureFixture[str]
) -> None:
    """The command rewrites only the files a step changed, keeps every comment, quote, key order
    and indentation style around the edit, declares the new version, reports what it could not
    place, and leaves the customer's own files unread. The diff is `git diff`-shaped so what
    the terminal shows is what the commit will show."""
    root = _write_repo(tmp_path)
    before = {path: (root / path).read_text() for path in _FILES}
    # Lines over 80 characters (a description, a flow sequence) in the files a step rewrites:
    # the dump must not re-wrap them, or the diff carries lines no step edited.
    for path in ("data-models/account.yaml", "pipelines/nightly-master-refresh.yaml"):
        assert sum(len(line) > 80 for line in before[path].splitlines()) == 2, path

    assert main(["config", "migrate", str(root)]) == 0
    out = capsys.readouterr().out

    after = {path: (root / path).read_text() for path in _FILES}
    changed = {path for path in _FILES if after[path] != before[path]}
    assert changed == {
        "data-models/account.yaml",
        "data-models/costcenter.yaml",
        "pipelines/nightly-master-refresh.yaml",
    }
    assert (root / "masterly.yaml").read_text() == "schema_version: 2\n"

    # The dropped flag is the only change in the account file: comments, quotes, the flow
    # sequence and the flush block style all survive.
    assert after["data-models/account.yaml"] == before["data-models/account.yaml"].replace(
        "    historized: false   # retired flag, left by an old export\n", ""
    ).replace("    historized: true\n", "")
    # The pipeline file keeps its indented sequences and its one-line params; the renamed key
    # stays where it was.
    assert after["pipelines/nightly-master-refresh.yaml"] == before[
        "pipelines/nightly-master-refresh.yaml"
    ].replace("    cron: 0 2 * * *\n", "    schedule: 0 2 * * *\n")
    # The rewrite placed the entry it could, dropped the retired section, and reported the rest.
    costcenter = after["data-models/costcenter.yaml"]
    assert "relationships" not in costcenter
    assert "    target_model: CostCenter\n    cardinality: many-to-one\n" in costcenter
    assert "Not done mechanically" in out
    assert "data-models/costcenter.yaml: relationships entry targeting 'Nowhere'" in out

    # The diff is git-shaped, and names only what changed.
    assert "--- a/data-models/account.yaml\n+++ b/data-models/account.yaml\n" in out
    assert "-    historized: true\n" in out
    assert "--- /dev/null\n+++ b/masterly.yaml\n" in out
    assert "+schema_version: 2\n" in out
    assert "contact.yaml" not in out and "README" not in out
    assert "schema version 1 -> 2: 4 file(s) changed" in out
    assert "data_models.attribute.historized: history is always kept" in out

    # Idempotent: a second run has nothing to do, and says so.
    assert main(["config", "migrate", str(root)]) == 0
    assert "nothing to migrate" in capsys.readouterr().out
    assert {path: (root / path).read_text() for path in _FILES} == after


def test_dry_run_and_check_write_nothing(tmp_path: Path, announced: _schema.Migration) -> None:
    root = _write_repo(tmp_path)
    before = {path: (root / path).read_text() for path in _FILES}
    assert main(["config", "migrate", str(root), "--dry-run"]) == 0
    assert main(["config", "migrate", str(root), "--check"]) == 1
    assert {path: (root / path).read_text() for path in _FILES} == before
    assert not (root / "masterly.yaml").exists()
    assert main(["config", "migrate", str(root)]) == 0
    assert main(["config", "migrate", str(root), "--check"]) == 0


# ---------------------------------------------------------------------------------------------
# Renames (ADR 0146 §4): the real table, applied at any declared version.

_COUNTRIES = "# ISO 3166\nname: countries\ncodes:\n- SE\n- NO\n"
_RULE = (
    "name: country-known\n"
    "definition:\n"
    "  checks:\n"
    "  - kind: not_null\n"
    "    column: country\n"
    "  - kind: in_reference\n"
    "    column: country   # the column\n"
    "    reference_list: countries   # the list it resolves in\n"
    "    severity: error\n"
)
_RENAME_REPO = {
    "masterly.yaml": "schema_version: 2\n",
    "modules.yaml": "activated: []\n",
    "README.md": "# Config\n",
    "reference/countries.yaml": _COUNTRIES,
    "rules/data-quality/country-known.yaml": _RULE,
    "rules/data-quality/other.yaml": "name: other\ndefinition:\n  kind: not_null\n",
}
_BEFORE_CUTOVER = date(2027, 11, 15)
_AFTER_CUTOVER = date(2027, 11, 16)


def _tree(root: Path) -> dict[str, bytes]:
    files = (p for p in sorted(root.rglob("*")) if p.is_file())
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in files}


def _listing(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))


def test_the_rename_table_holds_the_servers_ids_and_routes_every_section() -> None:
    """The ledger over the rename table: exactly the ids of the server's `evolution.RENAMES`
    (backend 3efaa95b97), each `<section>.<new name>` on a routed section, the cutover twelve
    months after the announcement, and the one rename a working tree has nothing for marked
    not applicable with its reason."""
    assert {rule.id for rule in _schema.RENAMES} == {
        "reference_lists.code_lists",
        "reference_lists.code-lists",
        "dq_rules.code_list",
        "dq_library.code_list",
    }
    sections = {section for _, section in _schema.PREFIX_TO_SECTION}
    for rule in _schema.RENAMES:
        assert rule.id == f"{rule.section}.{rule.new.rstrip('/')}", rule.id
        assert rule.section in sections, rule.id
        assert rule.announced == date(2026, 11, 15) and rule.cutover == date(2027, 11, 15)
        assert (rule.not_applicable is not None) == (rule.shape == "section"), rule.id
    by_id = {rule.id: rule for rule in _schema.RENAMES}
    assert by_id["reference_lists.code_lists"].not_applicable
    assert by_id["reference_lists.code-lists"].shape == "path_prefix"
    assert by_id["dq_rules.code_list"].where == (("kind", "in_reference"),)
    assert by_id["dq_library.code_list"].where == (("kind", "in_reference"),)


def test_a_rename_moves_the_file_and_renames_the_key_and_a_second_run_has_nothing_to_do(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _write_repo(tmp_path, _RENAME_REPO)
    before = _tree(root)

    assert main(["config", "migrate", str(root)]) == 0
    out = capsys.readouterr().out
    after = _tree(root)

    assert "reference/countries.yaml" not in after
    assert after["code-lists/countries.yaml"] == before["reference/countries.yaml"]
    assert not (root / "reference").exists()
    rule = "rules/data-quality/country-known.yaml"
    assert after[rule].decode() == _RULE.replace(
        # the comment keeps its column, so the shorter key pads out to it
        "    reference_list: countries   # the list",
        "    code_list: countries        # the list",
    )
    untouched = set(before) - {"reference/countries.yaml", rule}
    assert {path: after[path] for path in untouched} == {path: before[path] for path in untouched}

    assert "reference_lists.code-lists" in out and "dq_rules.code_list" in out
    assert "reference_lists.code_lists" not in out.replace("reference_lists.code-lists", "")
    assert (
        "diff --git a/reference/countries.yaml b/code-lists/countries.yaml\n"
        "similarity index 100%\n"
        "rename from reference/countries.yaml\nrename to code-lists/countries.yaml\n"
    ) in out
    assert "-    reference_list: countries" in out and "+    code_list: countries" in out
    assert "masterly.yaml" not in out.replace("masterly.yaml declares", "")

    assert main(["config", "migrate", str(root)]) == 0
    assert "nothing to migrate" in capsys.readouterr().out
    assert _tree(root) == after


def test_a_move_keeps_the_bytes_of_a_file_with_windows_line_endings(tmp_path: Path) -> None:
    root = _write_repo(tmp_path, {"masterly.yaml": "schema_version: 1\n"})
    (root / "reference").mkdir()
    data = b"name: countries\r\ncodes:\r\n- SE\r\n"
    (root / "reference/countries.yaml").write_bytes(data)
    assert main(["config", "migrate", str(root)]) == 0
    assert (root / "code-lists/countries.yaml").read_bytes() == data


def test_a_move_never_overwrites_an_existing_target(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    files = {**_RENAME_REPO, "code-lists/countries.yaml": "name: countries\ncodes: [DK]\n"}
    root = _write_repo(tmp_path, files)
    before = _tree(root)

    assert main(["config", "migrate", str(root)]) == 0
    out = capsys.readouterr().out

    after = _tree(root)
    assert after["code-lists/countries.yaml"] == before["code-lists/countries.yaml"]
    assert after["reference/countries.yaml"] == before["reference/countries.yaml"]
    assert "Not done mechanically" in out
    assert "reference/countries.yaml: code-lists/countries.yaml already exists" in out
    assert "lint error" in out


def test_a_move_that_fails_while_writing_is_reported_not_raised(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _write_repo(tmp_path, _RENAME_REPO)
    real_plan = _engine.plan

    def plan_then_appear(*args: Any, **kwargs: Any) -> _engine.Plan:
        planned = real_plan(*args, **kwargs)
        (root / "code-lists").mkdir()
        (root / "code-lists/countries.yaml").write_text("other\n", encoding="utf-8")
        return planned

    monkeypatch.setattr(_engine, "plan", plan_then_appear)
    assert main(["config", "migrate", str(root)]) == 2
    err = capsys.readouterr().err
    assert "masterly config migrate:" in err and "appeared since the plan" in err
    assert (root / "code-lists/countries.yaml").read_text(encoding="utf-8") == "other\n"
    assert (root / "reference/countries.yaml").is_file()


def test_a_dict_with_both_names_keeps_both_and_another_kind_keeps_the_old_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    text = (
        "checks:\n"
        "- kind: in_reference\n"
        "  reference_list: countries\n"
        "  code_list: countries\n"
        "- kind: in_set\n"
        "  reference_list: elsewhere\n"
    )
    root = _write_repo(
        tmp_path,
        {"masterly.yaml": "schema_version: 1\n", "rules/data-quality/both.yaml": text},
    )
    assert main(["config", "migrate", str(root)]) == 0
    out = capsys.readouterr().out
    assert (root / "rules/data-quality/both.yaml").read_text() == text
    assert "Not done mechanically" in out
    assert "rules/data-quality/both.yaml: checks[0] carries both 'reference_list'" in out


def test_dry_run_writes_no_move_and_no_edit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _write_repo(tmp_path, _RENAME_REPO)
    before, listing = _tree(root), _listing(root)
    assert main(["config", "migrate", str(root), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "rename to code-lists/countries.yaml" in out and "Dry run" in out
    assert _tree(root) == before and _listing(root) == listing


def test_check_fails_on_a_pending_rename_only_after_its_cutover(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _write_repo(tmp_path, _RENAME_REPO)
    before, listing = _tree(root), _listing(root)
    for day, code in ((_BEFORE_CUTOVER, 0), (_AFTER_CUTOVER, 1)):
        assert main(["config", "migrate", str(root), "--check"], today=day) == code
        out = capsys.readouterr().out
        assert "reference_lists.code-lists" in out and "dq_rules.code_list" in out
        assert _tree(root) == before and _listing(root) == listing
    assert main(["config", "migrate", str(root)]) == 0
    assert main(["config", "migrate", str(root), "--check"], today=_AFTER_CUTOVER) == 0


# A rule library file (`dq/library/<id>.yaml`): an `{id, config}` envelope, the predicate nested
# in the config.
_LIBRARY_PATH = "dq/library/valid-country.yaml"
_LIBRARY_RULE = (
    "# Shared by every country column.\n"
    "id: valid-country\n"
    "config:\n"
    "  id: valid-country\n"
    "  predicate:\n"
    "    kind: in_reference\n"
    "    attribute: $attribute\n"
    "    reference_list: countries\n"
)
_LIBRARY_REPO = {"masterly.yaml": "schema_version: 2\n", _LIBRARY_PATH: _LIBRARY_RULE}


def test_a_library_rule_has_its_key_renamed_and_a_second_run_has_nothing_to_do(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _write_repo(tmp_path, _LIBRARY_REPO)
    before = _tree(root)

    assert main(["config", "migrate", str(root)]) == 0
    out = capsys.readouterr().out
    after = _tree(root)

    assert after == {
        **before,
        _LIBRARY_PATH: _LIBRARY_RULE.replace(
            "    reference_list: countries\n", "    code_list: countries\n"
        ).encode(),
    }
    assert "dq_library.code_list" in out

    assert main(["config", "migrate", str(root)]) == 0
    assert "nothing to migrate" in capsys.readouterr().out
    assert _tree(root) == after


@pytest.mark.parametrize(
    ("files", "rule_id"),
    [
        (_LIBRARY_REPO, "dq_library.code_list"),
        (
            {"masterly.yaml": "schema_version: 2\n", "rules/data-quality/country.yaml": _RULE},
            "dq_rules.code_list",
        ),
    ],
    ids=["library", "data-quality"],
)
def test_check_treats_a_library_rule_rename_as_it_treats_a_data_quality_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], files: dict[str, str], rule_id: str
) -> None:
    root = _write_repo(tmp_path, files)
    before, listing = _tree(root), _listing(root)
    for day, code in ((_BEFORE_CUTOVER, 0), (_AFTER_CUTOVER, 1)):
        assert main(["config", "migrate", str(root), "--check"], today=day) == code
        assert rule_id in capsys.readouterr().out
        assert _tree(root) == before and _listing(root) == listing
    assert main(["config", "migrate", str(root)]) == 0
    assert main(["config", "migrate", str(root), "--check"], today=_AFTER_CUTOVER) == 0


def test_a_library_rule_of_another_kind_keeps_reference_list(tmp_path: Path) -> None:
    text = _LIBRARY_RULE.replace("kind: in_reference", "kind: in_set")
    root = _write_repo(tmp_path, {**_LIBRARY_REPO, _LIBRARY_PATH: text})
    before = _tree(root)
    assert main(["config", "migrate", str(root)]) == 0
    assert _tree(root) == before


def test_a_library_rule_with_both_names_keeps_both_and_is_reported(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    text = _LIBRARY_RULE + "    code_list: countries\n"
    root = _write_repo(tmp_path, {**_LIBRARY_REPO, _LIBRARY_PATH: text})
    before = _tree(root)
    assert main(["config", "migrate", str(root)]) == 0
    out = capsys.readouterr().out
    assert _tree(root) == before
    assert "Not done mechanically" in out
    assert f"{_LIBRARY_PATH}: config.predicate carries both 'reference_list'" in out


def test_a_pending_migration_still_fails_check_before_the_cutover(
    tmp_path: Path, announced: _schema.Migration
) -> None:
    root = _write_repo(tmp_path, {**_FILES, **_RENAME_REPO, "masterly.yaml": "schema_version: 1\n"})
    assert main(["config", "migrate", str(root), "--check"], today=_BEFORE_CUTOVER) == 1


def test_a_field_rename_builds_on_a_migration_edit_to_the_same_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    migration = _schema.Migration(
        to_version=2,
        steps=(
            _schema.DropKey(
                id="dq_rules.checks.note",
                section="dq_rules",
                path="checks[].note",
                why="the note is retired",
            ),
        ),
    )
    monkeypatch.setattr(_schema, "MIGRATIONS", (migration,))
    monkeypatch.setattr(_schema, "CURRENT_SCHEMA_VERSION", 2)
    monkeypatch.setattr(_engine, "CURRENT_SCHEMA_VERSION", 2)
    path = "rules/data-quality/both-edits.yaml"
    root = _write_repo(
        tmp_path,
        {
            "masterly.yaml": "schema_version: 1\n",
            path: "checks:\n- kind: in_reference\n  reference_list: countries\n  note: old\n",
        },
    )
    assert main(["config", "migrate", str(root)]) == 0
    assert (root / path).read_text() == "checks:\n- kind: in_reference\n  code_list: countries\n"


def test_a_rename_on_reference_lists_visits_both_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rule = _schema.RenameRule(
        id="reference_lists.label",
        section="reference_lists",
        shape="field",
        old="title",
        new="label",
        announced=date(2026, 11, 15),
        why="test",
    )
    monkeypatch.setattr(_schema, "RENAMES", (rule,))
    root = _write_repo(
        tmp_path,
        {
            "masterly.yaml": "schema_version: 1\n",
            "code-lists/a.yaml": "title: A\n",
            "reference/b.yaml": "title: B\n",
        },
    )
    assert main(["config", "migrate", str(root)]) == 0
    assert (root / "code-lists/a.yaml").read_text() == "label: A\n"
    assert (root / "reference/b.yaml").read_text() == "label: B\n"


def test_a_repository_without_a_declaration_gains_one_at_the_current_version(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """With the real tables, the only edit a repository from before the declaration needs, when
    it carries no cadence, is the declaration itself — one new file, nothing else touched."""
    root = _write_repo(tmp_path)
    before = {path: (root / path).read_text() for path in _FILES}
    assert main(["config", "migrate", str(root)]) == 0
    out = capsys.readouterr().out
    assert _schema.CURRENT_SCHEMA_VERSION == 2
    assert (root / "masterly.yaml").read_text() == "schema_version: 2\n"
    assert {path: (root / path).read_text() for path in _FILES} == before
    assert out.count("+++ b/") == 1 and "--- /dev/null\n+++ b/masterly.yaml\n" in out
    assert "schema version 1 -> 2: 1 file(s) changed" in out


def test_a_declaration_with_comments_is_edited_in_place(
    tmp_path: Path, announced: _schema.Migration
) -> None:
    root = _write_repo(tmp_path)
    (root / "masterly.yaml").write_text(
        "# Which Masterly config schema this repo is on.\nschema_version: 1\n"
    )
    plan = _engine.plan(root)
    assert plan.from_version == 1 and plan.to_version == 2 and plan.declared
    declaration = next(c for c in plan.changes if c.path == "masterly.yaml")
    assert (
        declaration.after == "# Which Masterly config schema this repo is on.\nschema_version: 2\n"
    )


def test_refusals_name_the_reason(
    tmp_path: Path, announced: _schema.Migration, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _write_repo(tmp_path)
    # Newer than the client: the fix is an upgrade, not a downgrade of the repository.
    (root / "masterly.yaml").write_text("schema_version: 3\n")
    assert main(["config", "migrate", str(root)]) == 2
    assert "newer than this client understands" in capsys.readouterr().err
    # A migration never moves backwards.
    (root / "masterly.yaml").write_text("schema_version: 2\n")
    assert main(["config", "migrate", str(root), "--to", "1"]) == 2
    assert "only moves forward" in capsys.readouterr().err
    # A typo'd declaration is refused rather than read as some version.
    (root / "masterly.yaml").write_text("schema_version: yes\n")
    assert main(["config", "migrate", str(root)]) == 2
    assert "must be an integer" in capsys.readouterr().err
    # A target the client has no migration for.
    (root / "masterly.yaml").write_text("schema_version: 1\n")
    assert main(["config", "migrate", str(root), "--to", "5"]) == 2
    assert "needs a newer release" in capsys.readouterr().err
    # Not a configuration repository at all.
    assert main(["config", "migrate", str(tmp_path / "elsewhere")]) == 2
    assert "is not a directory" in capsys.readouterr().err
    empty = tmp_path / "empty"
    empty.mkdir()
    assert main(["config", "migrate", str(empty)]) == 2
    assert "does not look like a Masterly configuration repository" in capsys.readouterr().err
    # A document that does not parse names its file.
    (root / "data-models" / "broken.yaml").write_text("x: [1, 2\n")
    assert main(["config", "migrate", str(root)]) == 2
    assert "data-models/broken.yaml does not parse" in capsys.readouterr().err


def test_a_step_that_changes_nothing_leaves_the_file_byte_identical(
    tmp_path: Path, announced: _schema.Migration
) -> None:
    """A document a step reaches but does not change is not reserialised — a file written in a
    style the parser would normalise stays exactly as the customer wrote it."""
    root = _write_repo(
        tmp_path,
        {
            "modules.yaml": "activated: []\n",
            "data-models/odd.yaml": "name:    Odd\ndefinition:\n    attributes: []\n\n\n",
        },
    )
    plan = _engine.plan(root)
    assert [c.path for c in plan.changes] == ["masterly.yaml"]


def test_the_console_script_is_installed_and_says_which_extra_it_needs() -> None:
    """`masterly --version` answers from the installed entry point; the help names the command.
    The import that needs the extra is deferred, so the script starts without it and the error
    is the install line rather than a traceback."""
    answer = subprocess.run(  # noqa: S603 - our own interpreter, literal arguments
        [sys.executable, "-m", "masterly.cli", "--version"], capture_output=True, text=True
    )
    assert answer.returncode == 0 and answer.stdout.startswith("masterly ")
    assert main([]) == 2
    with pytest.raises(SystemExit):
        main(["config", "migrate", "--help"])


# ---------------------------------------------------------------------------------------------
# Symbolic links: never read, written, created through or unlinked; a swap after the plan is
# refused. The "outside" files stand for anything the operator can write.


def _link(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target, target_is_directory=target.is_dir())


def _repo_and_outside(tmp_path: Path) -> tuple[Path, Path]:
    root = _write_repo(tmp_path / "repo", _RENAME_REPO)
    outside = tmp_path / "outside"
    outside.mkdir()
    return root, outside


def test_a_symlinked_file_is_skipped_listed_and_never_written(tmp_path: Path) -> None:
    root, outside = _repo_and_outside(tmp_path)
    victim = outside / "rule.yaml"
    victim.write_text(_RULE, encoding="utf-8")
    _link(root / "rules/data-quality/link.yaml", victim)

    planned = _engine.plan(root)
    assert planned.skipped == ("rules/data-quality/link.yaml",)
    assert all(change.path != "rules/data-quality/link.yaml" for change in planned.changes)
    _engine.write(planned)

    assert victim.read_text(encoding="utf-8") == _RULE
    assert (root / "rules/data-quality/country-known.yaml").read_text().count("code_list:") == 1


def test_describe_and_dry_run_name_each_skipped_link_even_when_nothing_else_changes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _write_repo(tmp_path / "repo", {"masterly.yaml": "schema_version: 2\n"})
    outside = tmp_path / "outside.yaml"
    outside.write_text("name: x\n", encoding="utf-8")
    _link(root / "data-models/b.yaml", outside)
    _link(root / "data-models/a.yaml", outside)

    summary = _engine.describe(_engine.plan(root))
    assert "nothing to migrate" in summary
    assert summary.index("data-models/a.yaml") < summary.index("data-models/b.yaml")
    assert "symbolic link" in summary

    assert main(["config", "migrate", str(root), "--dry-run"]) == 0
    assert "data-models/a.yaml" in capsys.readouterr().out
    assert main(["config", "migrate", str(root), "--check"]) == 0
    assert "data-models/b.yaml" in capsys.readouterr().out
    assert _engine.plan(root).is_noop


def test_symlinked_directories_are_not_walked(tmp_path: Path) -> None:
    root, outside = _repo_and_outside(tmp_path)
    (outside / "sub").mkdir()
    victim = outside / "sub/rule.yaml"
    victim.write_text(_RULE, encoding="utf-8")
    _link(root / "rules/data-quality/nested", outside / "sub")
    _link(root / "data-models", outside / "sub")  # a layout directory that is itself a link

    planned = _engine.plan(root)
    assert planned.skipped == ("data-models", "rules/data-quality/nested")
    assert not any("nested" in change.path for change in planned.changes)
    _engine.write(planned)

    assert victim.read_text(encoding="utf-8") == _RULE


def test_a_symlinked_parent_of_a_layout_directory_is_skipped(tmp_path: Path) -> None:
    root, outside = _repo_and_outside(tmp_path)
    (outside / "data-quality").mkdir()
    (outside / "data-quality/x.yaml").write_text(_RULE, encoding="utf-8")
    (root / "rules/data-quality/country-known.yaml").unlink()
    (root / "rules/data-quality/other.yaml").unlink()
    (root / "rules/data-quality").rmdir()
    (root / "rules").rmdir()
    _link(root / "rules", outside)

    planned = _engine.plan(root)
    assert planned.skipped == ("rules",)
    _engine.write(planned)
    assert (outside / "data-quality/x.yaml").read_text(encoding="utf-8") == _RULE


def test_a_move_through_a_symlinked_directory_creates_and_removes_nothing(
    tmp_path: Path,
) -> None:
    root, outside = _repo_and_outside(tmp_path)
    _link(root / "code-lists", outside)

    planned = _engine.plan(root)
    with pytest.raises(_engine.MigrateError, match="code-lists/countries.yaml"):
        _engine.write(planned)

    assert list(outside.iterdir()) == []
    assert (root / "reference/countries.yaml").read_text(encoding="utf-8") == _COUNTRIES


def test_a_symlinked_declaration_is_refused_and_left_alone(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _write_repo(tmp_path / "repo", {"modules.yaml": "activated: []\n"})
    outside = tmp_path / "outside.yaml"
    outside.write_text("schema_version: 1\n", encoding="utf-8")
    _link(root / "masterly.yaml", outside)

    with pytest.raises(_engine.MigrateError, match="masterly.yaml"):
        _engine.plan(root)
    assert main(["config", "migrate", str(root)]) == 2
    assert "masterly.yaml" in capsys.readouterr().err
    assert outside.read_text(encoding="utf-8") == "schema_version: 1\n"


def test_an_edit_target_swapped_for_a_link_after_the_plan_is_refused(tmp_path: Path) -> None:
    root, outside = _repo_and_outside(tmp_path)
    victim = outside / "secret.yaml"
    victim.write_text("keep: me\n", encoding="utf-8")
    planned = _engine.plan(root)

    rule = root / "rules/data-quality/country-known.yaml"
    rule.unlink()
    _link(rule, victim)

    with pytest.raises(_engine.MigrateError, match="rules/data-quality/country-known.yaml"):
        _engine.write(planned)
    assert victim.read_text(encoding="utf-8") == "keep: me\n"


def test_a_move_source_or_target_swapped_for_a_link_after_the_plan_is_refused(
    tmp_path: Path,
) -> None:
    root, outside = _repo_and_outside(tmp_path)
    victim = outside / "secret.yaml"
    victim.write_text("keep: me\n", encoding="utf-8")
    planned = _engine.plan(root)

    source = root / "reference/countries.yaml"
    source.unlink()
    _link(source, victim)
    with pytest.raises(_engine.MigrateError, match="reference/countries.yaml"):
        _engine.write(planned)
    assert victim.read_text(encoding="utf-8") == "keep: me\n"
    assert not (root / "code-lists").exists()

    source.unlink()
    source.write_text(_COUNTRIES, encoding="utf-8")
    planned = _engine.plan(root)
    _link(root / "code-lists", outside)  # the target's directory becomes a link
    with pytest.raises(_engine.MigrateError, match="code-lists/countries.yaml"):
        _engine.write(planned)
    assert sorted(p.name for p in outside.iterdir()) == ["secret.yaml"]
    assert source.is_file()


# ---------------------------------------------------------------------------------------------
# File names, and keys decoded from YAML escapes, are the repository's. Printed, none of them
# reaches the terminal as a control character or starts a line of its own (where CI reads a
# line beginning `::` as a workflow command). Names are quoted as git quotes them.

_HOSTILE = "a\x1b[2J\n::error::forged‮.yaml"
_HOSTILE_QUOTED = "a\\033[2J\\n::error::forged\\342\\200\\256.yaml"


def _assert_inert(text: str) -> None:
    lines = text.split("\n")
    assert [line for line in lines if not line.isprintable()] == []
    assert not any(line.lstrip().startswith("::") for line in lines)


def test_a_file_name_with_control_characters_is_quoted_as_git_quotes_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _write_repo(
        tmp_path,
        {
            "masterly.yaml": "schema_version: 1\n",
            f"reference/{_HOSTILE}": _COUNTRIES,
            f"rules/data-quality/{_HOSTILE}": _RULE,
        },
    )
    assert main(["config", "migrate", str(root), "--dry-run"]) == 0
    out = capsys.readouterr().out

    _assert_inert(out)
    assert (
        f'diff --git "a/reference/{_HOSTILE_QUOTED}" "b/code-lists/{_HOSTILE_QUOTED}"\n'
        "similarity index 100%\n"
        f'rename from "reference/{_HOSTILE_QUOTED}"\n'
        f'rename to "code-lists/{_HOSTILE_QUOTED}"\n'
    ) in out
    assert (
        f'--- "a/rules/data-quality/{_HOSTILE_QUOTED}"\n'
        f'+++ "b/rules/data-quality/{_HOSTILE_QUOTED}"\n'
    ) in out


def test_a_printable_file_name_prints_as_it_did(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    name = 'a "b" \\c é.yaml'
    root = _write_repo(
        tmp_path, {"masterly.yaml": "schema_version: 1\n", f"reference/{name}": _COUNTRIES}
    )
    assert main(["config", "migrate", str(root), "--dry-run"]) == 0
    assert (
        f"diff --git a/reference/{name} b/code-lists/{name}\n"
        "similarity index 100%\n"
        f"rename from reference/{name}\nrename to code-lists/{name}\n"
    ) in capsys.readouterr().out


def test_skipped_links_notes_and_refusals_print_names_and_decoded_keys_escaped(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _write_repo(
        tmp_path / "repo",
        {
            "masterly.yaml": "schema_version: 1\n",
            # a key spelled with YAML escapes decodes to ESC and a line break
            f"rules/data-quality/{_HOSTILE}": (
                '"\\e[2J\\n::error::key":\n'
                "  kind: in_reference\n"
                "  reference_list: countries\n"
                "  code_list: countries\n"
            ),
        },
    )
    outside = tmp_path / "outside.yaml"
    outside.write_text("name: x\n", encoding="utf-8")
    _link(root / f"data-models/{_HOSTILE}", outside)

    assert main(["config", "migrate", str(root), "--dry-run"]) == 0
    out = capsys.readouterr().out
    _assert_inert(out)
    assert (
        f'  "rules/data-quality/{_HOSTILE_QUOTED}": \\x1b[2J\\n::error::key carries both '
        "'reference_list' and 'code_list'"
    ) in out
    assert f'  "data-models/{_HOSTILE_QUOTED}"\n' in out

    _link(root / f"code-lists/{_HOSTILE}", outside)
    with pytest.raises(_engine.MigrateError) as refused:
        _engine._guard(root, root / f"code-lists/{_HOSTILE}")
    _assert_inert(str(refused.value))
    assert str(refused.value).startswith(f'"code-lists/{_HOSTILE_QUOTED}" is, or sits behind')


def test_a_parse_error_escapes_the_keys_it_quotes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    duplicate = '"\\e[31m\\n::error::dup": 1\n"\\e[31m\\n::error::dup": 2\n'
    root = _write_repo(tmp_path, {"masterly.yaml": duplicate})
    assert main(["config", "migrate", str(root)]) == 2
    err = capsys.readouterr().err
    _assert_inert(err)
    assert "masterly.yaml does not parse" in err
    assert 'found duplicate key "\\x1b[31m\\n::error::dup" with value "2"' in err

    rule = f"rules/data-quality/{_HOSTILE}"
    root = _write_repo(
        tmp_path / "other",
        {"masterly.yaml": "schema_version: 1\n", rule: "reference_list: x\n" + duplicate},
    )
    assert main(["config", "migrate", str(root)]) == 2
    err = capsys.readouterr().err
    _assert_inert(err)
    assert f'"rules/data-quality/{_HOSTILE_QUOTED}" does not parse as YAML' in err
    assert 'found duplicate key "\\x1b[31m\\n::error::dup"' in err


def test_quoting_and_escaping_cover_every_character_that_is_not_printable() -> None:
    assert _engine._quote_path("data-models/é ü.yaml") == "data-models/é ü.yaml"
    assert _engine._quote_path('x\t"\\\x7f.yaml') == '"x\\t\\"\\\\\\177.yaml"'
    undecodable = b"bad\xff.yaml".decode("utf-8", "surrogateescape")  # as os.walk yields it
    assert _engine._quote_path(undecodable) == '"bad\\377.yaml"'

    assert _engine._printable("plain — text") == "plain — text"
    assert _engine._printable("a\x1bb\nc‮d") == "a\\x1bb\\nc\\u202ed"

    class Uncopyable(Exception):
        def __init__(self, *, problem: str) -> None:
            super().__init__()
            self.problem = problem

        def __str__(self) -> str:
            return self.problem

    assert _engine._parse_failure(Uncopyable(problem="a\n::b")) == "a\\n::b"
    assert _engine._parse_failure(ValueError("one\ntwo\x1b")) == "one\ntwo\\x1b"


# ---------------------------------------------------------------------------------------------
# Retired fields (ADR 0155 §2): a rule set's `scan_minutes` becomes a generated scan pipeline.
# The real tables: schema version 2 no longer carries the field, and the edit applies at any
# declared version.

_CUSTOMER_RULES = (
    "# Customer data quality — owned by the MDM team.\n"
    "model: Customer\n"
    "config:\n"
    "  threshold: 0.95   # alert below this\n"
    "  scan_minutes: 15   # how often to scan\n"
    "  notify: ['mdm-team']\n"
    "rules:\n"
    "- name: email-present\n"
    "  kind: not_null\n"
    "  column: email\n"
)
_SCAN_REPO = {
    "masterly.yaml": "schema_version: 1\n",
    "modules.yaml": "activated: []\n",
    "rules/data-quality/customer.yaml": _CUSTOMER_RULES,
}
_GENERATED_CUSTOMER = (
    "name: dq-scan-Customer\n"
    "description: Scheduled data quality scan, migrated from the rule set's scan_minutes"
    " (ADR 0155)\n"
    "definition:\n"
    "  triggers:\n"
    "    cron: 0-59/15 * * * *\n"
    "  steps:\n"
    "    - id: scan\n"
    "      kind: dq.scan\n"
    "      params: {model: Customer}\n"
    "      depends_on: []\n"
)
_HAND_WRITTEN = (
    "name: {name}\n"
    "description: written by hand\n"
    "definition:\n"
    "  triggers:\n"
    "    cron: 0 3 * * *\n"
    "  steps:\n"
    "    - id: resolve\n"
    "      kind: golden.resolve\n"
    "      params: {{model: Customer}}\n"
)
_BEFORE_WINDOW = date(2026, 11, 25)
_AFTER_WINDOW = date(2028, 1, 1)


def _rules(model: str, minutes: str) -> str:
    return f"model: {model}\nconfig:\n  scan_minutes: {minutes}\n  threshold: 0.9\nrules: []\n"


def _safe_load(text: str) -> Any:
    from ruamel.yaml import YAML

    return YAML(typ="safe").load(text)


def test_the_retirement_table_holds_exactly_the_scan_minutes_retirement() -> None:
    """The ledger over the retirement table: exactly `dq_rules.scan_minutes` on `dq_rules`,
    the same id and `removed_in` the server's deprecation has, at a path in the shared language,
    on a routed section, removed in a version this client knows, and with a step in the engine
    that performs it."""
    assert [(rule.id, rule.section, rule.removed_in) for rule in _schema.RETIREMENTS] == [
        ("dq_rules.scan_minutes", "dq_rules", 2)
    ]
    sections = {section for _, section in _schema.PREFIX_TO_SECTION}
    for rule in _schema.RETIREMENTS:
        assert rule.section in sections, rule.id
        assert rule.id == f"{rule.section}.{rule.path.rsplit('.', 1)[-1]}", rule.id
        _schema.parse_path(rule.path)
        assert rule.why
        assert 1 < rule.removed_in <= _schema.CURRENT_SCHEMA_VERSION, rule.id
    assert set(_engine._RETIRE) == {rule.id for rule in _schema.RETIREMENTS}
    assert _schema.RETIREMENTS[0].path == "config.scan_minutes"


@pytest.mark.parametrize(
    ("minutes", "cron", "rounded"),
    [
        (5, "0-59/5 * * * *", False),
        (6, "0-59/6 * * * *", False),
        (10, "0-59/10 * * * *", False),
        (12, "0-59/12 * * * *", False),
        (15, "0-59/15 * * * *", False),
        (20, "0-59/20 * * * *", False),
        (30, "0-59/30 * * * *", False),
        (60, "0 * * * *", False),
        (120, "0 0-23/2 * * *", False),
        (180, "0 0-23/3 * * *", False),
        (240, "0 0-23/4 * * *", False),
        (360, "0 0-23/6 * * *", False),
        (480, "0 0-23/8 * * *", False),
        (720, "0 0-23/12 * * *", False),
        (1440, "0 0 * * *", False),
        (7, "0-59/10 * * * *", True),
        (25, "0-59/30 * * * *", True),
        (31, "0 * * * *", True),
        (45, "0 * * * *", True),
        (61, "0 0-23/2 * * *", True),
        (500, "0 0-23/12 * * *", True),
        (721, "0 0 * * *", True),
        (1439, "0 0 * * *", True),
    ],
)
def test_scan_cron_is_exact_where_a_cron_can_be_and_rounds_up_otherwise(
    minutes: int, cron: str, rounded: bool
) -> None:
    mapped = _schema.scan_cron(minutes)
    assert (mapped.cron, mapped.rounded) == (cron, rounded)
    assert mapped.minutes >= minutes and (mapped.minutes == minutes) is not rounded
    if mapped.minutes > 5:
        assert mapped.shorter_minutes is not None and mapped.shorter_minutes < minutes
        assert mapped.shorter_cron == _schema.scan_cron(mapped.shorter_minutes).cron


def test_scan_cron_names_the_next_shorter_cadence_and_refuses_values_out_of_range() -> None:
    assert _schema.scan_cron(45).shorter_cron == "0-59/30 * * * *"
    assert _schema.scan_cron(7).shorter_cron == "0-59/6 * * * *"
    assert _schema.scan_cron(5).shorter_cron is None
    for bad in (4, 1441):
        with pytest.raises(ValueError):
            _schema.scan_cron(bad)


def test_scan_minutes_becomes_a_generated_scan_pipeline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _write_repo(tmp_path, _SCAN_REPO)
    before = _tree(root)

    assert main(["config", "migrate", str(root)]) == 0
    out = capsys.readouterr().out
    after = _tree(root)

    rules = "rules/data-quality/customer.yaml"
    assert after[rules].decode() == _CUSTOMER_RULES.replace(
        "  scan_minutes: 15   # how often to scan\n", ""
    )
    assert set(after) == set(before) | {"pipelines/dq-scan-Customer.yaml"}
    assert after["masterly.yaml"] == b"schema_version: 2\n"
    assert "schema version 1 -> 2: 3 file(s) changed" in out and "stays at" not in out
    others = set(before) - {rules, "masterly.yaml"}
    assert {p: after[p] for p in others} == {p: before[p] for p in others}

    generated = after["pipelines/dq-scan-Customer.yaml"].decode()
    assert generated == _GENERATED_CUSTOMER
    assert "timezone" not in generated
    pipeline = _safe_load(generated)
    assert pipeline["name"] == "dq-scan-Customer"
    assert pipeline["description"] == (
        "Scheduled data quality scan, migrated from the rule set's scan_minutes (ADR 0155)"
    )
    assert pipeline["definition"]["triggers"] == {"cron": "0-59/15 * * * *"}
    assert pipeline["definition"]["steps"] == [
        {"id": "scan", "kind": "dq.scan", "params": {"model": "Customer"}, "depends_on": []}
    ]

    assert "--- /dev/null\n+++ b/pipelines/dq-scan-Customer.yaml\n" in out
    assert "-  scan_minutes: 15   # how often to scan\n" in out
    assert "dq_rules.scan_minutes: a scheduled scan is a pipeline" in out
    listed = "  pipelines/dq-scan-Customer.yaml: dq-scan-Customer scans Customer on cron "
    assert listed + "'0-59/15 * * * *'" in out
    assert "rounded" not in out


def test_every_generated_pipeline_is_listed_with_its_cron_and_a_rounded_cadence_says_so(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The card's manual check: three rule sets, one name already taken."""
    root = _write_repo(
        tmp_path,
        {
            **_SCAN_REPO,
            "rules/data-quality/supplier.yaml": _rules("Supplier", "45"),
            "rules/data-quality/site.yaml": _rules("Site", "1440"),
            "pipelines/dq-scan-Site.yaml": _HAND_WRITTEN.format(name="dq-scan-Site"),
        },
    )
    before = _tree(root)
    assert main(["config", "migrate", str(root), "--check"]) == 1
    capsys.readouterr()
    assert main(["config", "migrate", str(root), "--dry-run"]) == 0
    dry = capsys.readouterr().out
    assert _tree(root) == before
    assert dry.count("--- /dev/null\n") == 3 and dry.count("-  scan_minutes:") == 3

    assert main(["config", "migrate", str(root)]) == 0
    out = capsys.readouterr().out
    assert "dq-scan-Customer.yaml: dq-scan-Customer scans Customer on cron '0-59/15 * * * *'" in out
    assert (
        "pipelines/dq-scan-Supplier.yaml: dq-scan-Supplier scans Supplier on cron '0 * * * *'"
    ) in out
    assert "pipelines/dq-scan-Site-2.yaml: dq-scan-Site-2 scans Site on cron '0 0 * * *'" in out
    assert (
        "    scan_minutes 45 has no exact cron, so it was rounded up to every 60 minutes; the "
        "next shorter exact cadence is every 30 minutes, cron '0-59/30 * * * *'"
    ) in out
    assert out.count("rounded up") == 1
    assert _tree(root)["pipelines/dq-scan-Site.yaml"] == before["pipelines/dq-scan-Site.yaml"]

    assert main(["config", "migrate", str(root)]) == 0
    assert "nothing to migrate" in capsys.readouterr().out
    assert main(["config", "migrate", str(root), "--check"]) == 0


@pytest.mark.parametrize(
    "taken",
    [
        {"pipelines/dq-scan-Customer.yaml": _HAND_WRITTEN.format(name="Customer refresh")},
        {"pipelines/dq-scan-Customer.yml": _HAND_WRITTEN.format(name="Customer refresh")},
        {"pipelines/refresh.yaml": _HAND_WRITTEN.format(name="dq-scan-Customer")},
        {"pipelines/refresh.yaml": _HAND_WRITTEN.format(name="DQ-Scan-customer")},
    ],
)
def test_a_taken_pipeline_name_gets_the_next_suffix(tmp_path: Path, taken: dict[str, str]) -> None:
    root = _write_repo(tmp_path, {**_SCAN_REPO, **taken})
    assert main(["config", "migrate", str(root)]) == 0
    after = _tree(root)
    new = "pipelines/dq-scan-Customer-2.yaml"
    assert set(after) - set(_SCAN_REPO) - set(taken) == {new}
    assert _safe_load(after[new].decode())["name"] == "dq-scan-Customer-2"
    assert {path: after[path].decode() for path in taken} == taken


def test_with_the_first_suffix_taken_too_the_name_is_the_next(tmp_path: Path) -> None:
    taken = {
        "pipelines/dq-scan-Customer.yaml": _HAND_WRITTEN.format(name="dq-scan-Customer"),
        "pipelines/other.yaml": _HAND_WRITTEN.format(name="dq-scan-Customer-2"),
    }
    root = _write_repo(tmp_path, {**_SCAN_REPO, **taken})
    assert main(["config", "migrate", str(root)]) == 0
    after = _tree(root)
    new = "pipelines/dq-scan-Customer-3.yaml"
    assert set(after) - set(_SCAN_REPO) - set(taken) == {new}
    assert _safe_load(after[new].decode())["name"] == "dq-scan-Customer-3"
    assert {path: after[path].decode() for path in taken} == taken


def test_a_generated_pipeline_is_created_exclusively(tmp_path: Path) -> None:
    root = _write_repo(tmp_path, _SCAN_REPO)
    planned = _engine.plan(root)
    (root / "pipelines").mkdir()
    (root / "pipelines/dq-scan-Customer.yaml").write_text("other\n", encoding="utf-8")

    with pytest.raises(_engine.MigrateError, match="pipelines/dq-scan-Customer.yaml"):
        _engine.write(planned)
    assert (root / "pipelines/dq-scan-Customer.yaml").read_text(encoding="utf-8") == "other\n"
    assert (root / "rules/data-quality/customer.yaml").read_text() == _CUSTOMER_RULES

    # the create itself is exclusive, for a file that appears after the check before it
    with pytest.raises(_engine.MigrateError, match="appeared since the plan"):
        _engine._create(root, "pipelines/dq-scan-Customer.yaml", b"new\n")
    assert (root / "pipelines/dq-scan-Customer.yaml").read_text(encoding="utf-8") == "other\n"


def test_an_existing_scheduled_scan_of_the_model_is_named_and_not_duplicated(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """ADR 0155 §2's apply exception: a pipeline already scans the model on a cron. The field goes;
    no pipeline is written; a note names that pipeline and says to check that it is not paused."""
    supplier = _rules("Supplier", "60")
    nightly = "pipelines/nightly-master-refresh.yaml"
    root = _write_repo(
        tmp_path,
        {**_SCAN_REPO, "rules/data-quality/supplier.yaml": supplier, nightly: _FILES[nightly]},
    )
    assert main(["config", "migrate", str(root)]) == 0
    out = capsys.readouterr().out
    after = _tree(root)
    assert after["rules/data-quality/supplier.yaml"].decode() == supplier.replace(
        "  scan_minutes: 60\n", ""
    )
    assert after[nightly].decode() == _FILES[nightly]
    pipelines = [p for p in after if p.startswith("pipelines/")]
    assert pipelines == ["pipelines/dq-scan-Customer.yaml", nightly]
    assert (
        "rules/data-quality/supplier.yaml: config.scan_minutes removed and no pipeline "
        f"generated: pipeline 'Nightly master refresh' ({nightly}) already scans 'Supplier'"
    ) in out
    assert "it is not paused in the Environment: if it is, the model might not be scanned" in out


@pytest.mark.parametrize(
    "pipeline",
    [
        # switched off
        "name: off\nenabled: false\ndefinition:\n  triggers:\n    cron: 0 2 * * *\n  steps:\n"
        "    - id: s\n      kind: dq.scan\n      params: {model: Supplier}\n",
        # run on demand only: no cron
        "name: manual\ndefinition:\n  steps:\n"
        "    - id: s\n      kind: dq.scan\n      params: {model: Supplier}\n",
        # a scan of another model
        "name: other\ndefinition:\n  triggers:\n    cron: 0 2 * * *\n  steps:\n"
        "    - id: s\n      kind: dq.scan\n      params: {model: Customer}\n",
    ],
)
def test_a_pipeline_that_does_not_scan_the_model_on_a_schedule_does_not_stop_generation(
    tmp_path: Path, pipeline: str
) -> None:
    root = _write_repo(
        tmp_path,
        {
            "masterly.yaml": "schema_version: 1\n",
            "rules/data-quality/supplier.yaml": _rules("Supplier", "60"),
            "pipelines/existing.yaml": pipeline,
        },
    )
    assert main(["config", "migrate", str(root)]) == 0
    after = _tree(root)
    assert "pipelines/dq-scan-Supplier.yaml" in after
    assert after["pipelines/existing.yaml"].decode() == pipeline


def test_a_config_left_empty_stays_a_mapping(tmp_path: Path) -> None:
    """Taking the line out would leave `config:` null; the document is dumped instead."""
    path = "rules/data-quality/r.yaml"
    root = _write_repo(
        tmp_path,
        {"masterly.yaml": "schema_version: 1\n", path: "model: X\nconfig:\n  scan_minutes: 5\n"},
    )
    assert main(["config", "migrate", str(root)]) == 0
    assert (root / path).read_text() == "model: X\nconfig: {}\n"
    assert (root / "pipelines/dq-scan-X.yaml").is_file()


def test_two_rule_sets_for_one_model_generate_one_pipeline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _write_repo(
        tmp_path, {**_SCAN_REPO, "rules/data-quality/customer-more.yaml": _rules("Customer", "30")}
    )
    assert main(["config", "migrate", str(root)]) == 0
    out = capsys.readouterr().out
    tree = _tree(root)
    assert [p for p in tree if p.startswith("pipelines/")] == ["pipelines/dq-scan-Customer.yaml"]
    generated = _safe_load(tree["pipelines/dq-scan-Customer.yaml"].decode())
    assert generated["definition"]["triggers"] == {"cron": "0-59/30 * * * *"}
    assert (
        "scan_minutes 15 in rules/data-quality/customer.yaml was discarded: the longest of the "
        "model's cadences, scan_minutes 30, is kept" in out
    )
    assert (
        "customer.yaml: config.scan_minutes removed: pipeline 'dq-scan-Customer' "
        "(pipelines/dq-scan-Customer.yaml) scans 'Customer' every 30 minutes, from the longest "
        "of the model's rule sets, scan_minutes 30, so its 15 is discarded" in out
    )
    assert "already scans" not in out


def test_the_longest_cadence_wins_whichever_rule_set_comes_first(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The walk reaches `customer-more.yaml` first (`-` sorts before `.`); its 15 still loses to
    `customer.yaml`'s 45, and the note states the 60 minutes that the 45 is rounded up to."""
    root = _write_repo(
        tmp_path,
        {
            **_SCAN_REPO,
            "rules/data-quality/customer.yaml": _rules("Customer", "45"),
            "rules/data-quality/customer-more.yaml": _rules("Customer", "15"),
        },
    )
    assert main(["config", "migrate", str(root)]) == 0
    out = capsys.readouterr().out
    tree = _tree(root)
    assert [p for p in tree if p.startswith("pipelines/")] == ["pipelines/dq-scan-Customer.yaml"]
    generated = _safe_load(tree["pipelines/dq-scan-Customer.yaml"].decode())
    assert generated["definition"]["triggers"] == {"cron": "0 * * * *"}
    assert "on cron '0 * * * *'" in out
    assert "scan_minutes 15 in rules/data-quality/customer-more.yaml was discarded" in out
    assert "scans 'Customer' every 60 minutes, from the longest of the model's rule sets, " in out
    assert "model's rule sets, scan_minutes 45\n" in out and "every 45 minutes" not in out
    for path in ("rules/data-quality/customer.yaml", "rules/data-quality/customer-more.yaml"):
        assert "scan_minutes" not in tree[path].decode()


def test_a_cadence_left_in_place_does_not_count_toward_the_longest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Three rule sets for one model: an out-of-range 2000 is refused and left as written, so
    the longest movable cadence (30) is kept, the 15 is discarded, and an equal 30 is not."""
    refused = _rules("Customer", "2000")
    root = _write_repo(
        tmp_path,
        {
            **_SCAN_REPO,
            "rules/data-quality/customer-a.yaml": refused,
            "rules/data-quality/customer-b.yaml": _rules("Customer", "30"),
            "rules/data-quality/customer-c.yaml": _rules("Customer", "30"),
        },
    )
    assert main(["config", "migrate", str(root)]) == 0
    out = capsys.readouterr().out
    tree = _tree(root)
    assert tree["rules/data-quality/customer-a.yaml"].decode() == refused
    generated = _safe_load(tree["pipelines/dq-scan-Customer.yaml"].decode())
    assert generated["definition"]["triggers"] == {"cron": "0-59/30 * * * *"}
    discarded = [line for line in out.splitlines() if "was discarded" in line]
    assert discarded == [
        "    scan_minutes 15 in rules/data-quality/customer.yaml was discarded: the longest of "
        "the model's cadences, scan_minutes 30, is kept, so the model is never scanned more "
        "often than before"
    ]
    assert "customer-c.yaml: config.scan_minutes removed: pipeline 'dq-scan-Customer'" in out


@pytest.mark.parametrize(
    "text",
    [
        "config:\n  scan_minutes: 15\n",
        "model: 12\nconfig:\n  scan_minutes: 15\n",
        "model: ../x\nconfig:\n  scan_minutes: 15\n",
        "model: a/b\nconfig:\n  scan_minutes: 15\n",
        "model: 'a\\b'\nconfig:\n  scan_minutes: 15\n",
        "model: .hidden\nconfig:\n  scan_minutes: 15\n",
        "model: ''\nconfig:\n  scan_minutes: 15\n",
        f"model: {'x' * 189}\nconfig:\n  scan_minutes: 15\n",  # dq-scan-<model>-999 > 200
        _rules("Customer", "3"),
        _rules("Customer", "2000"),
        _rules("Customer", "true"),
        _rules("Customer", '"15"'),
        _rules("Customer", "15.0"),
    ],
)
def test_a_cadence_that_cannot_be_moved_is_left_alone_with_a_note(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    root = _write_repo(
        tmp_path, {"masterly.yaml": "schema_version: 1\n", "rules/data-quality/r.yaml": text}
    )
    before = _tree(root)
    assert main(["config", "migrate", str(root)]) == 0
    out = capsys.readouterr().out
    assert _tree(root) == before
    assert not (root / "pipelines").exists()
    assert "rules/data-quality/r.yaml: config.scan_minutes left in place: " in out
    assert main(["config", "migrate", str(root), "--check"]) == 1


@pytest.mark.parametrize("held", ["null", "~", ""])
def test_a_null_cadence_is_read_as_absent(tmp_path: Path, held: str) -> None:
    """Export writes `scan_minutes: null` for a rule set with no cadence, and the server reads
    a null key as absent: there is nothing to migrate, to note, or to fail `--check` on, and
    nothing that holds a version 1 repository back from version 2."""
    files = {"masterly.yaml": "schema_version: 2\n", "rules/data-quality/r.yaml": _rules("C", held)}
    assert _engine.plan(_write_repo(tmp_path, files)).is_noop
    assert main(["config", "migrate", str(tmp_path)]) == 0
    assert main(["config", "migrate", str(tmp_path), "--check"], today=_AFTER_WINDOW) == 0
    assert {path: data.decode() for path, data in _tree(tmp_path).items()} == files

    (tmp_path / "masterly.yaml").write_text("schema_version: 1\n", encoding="utf-8")
    assert main(["config", "migrate", str(tmp_path)]) == 0
    assert {path: data.decode() for path, data in _tree(tmp_path).items()} == files


# Version 2 is the version without the cadence: declared once none is left, held back until then.

_IMMOVABLE = _rules("Supplier", "2000")
_SUPPLIER = "rules/data-quality/supplier.yaml"
_LEFT = f"{_SUPPLIER}: config.scan_minutes left in place: 2000 is not a whole number of minutes"
_STAYS = "The schema version stays at 1: version 2 does not carry config.scan_minutes"


def _declared(root: Path) -> str:
    return (root / "masterly.yaml").read_text(encoding="utf-8")


@pytest.mark.parametrize("config", ["  threshold: 0.9\n", "  scan_minutes: null\n"])
def test_a_repository_on_version_2_without_a_cadence_has_nothing_to_migrate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], config: str
) -> None:
    """What the server exports once no cadence remains is what this client has nothing to do for."""
    root = _write_repo(
        tmp_path,
        {
            "masterly.yaml": "schema_version: 2\n",
            "modules.yaml": "activated: []\n",
            "rules/data-quality/r.yaml": f"model: C\nconfig:\n{config}rules: []\n",
        },
    )
    before = _tree(root)
    for flags in ([], ["--check"]):
        assert main(["config", "migrate", str(root), *flags]) == 0
        assert "declares schema version 2; nothing to migrate" in capsys.readouterr().out
        assert _tree(root) == before


@pytest.mark.parametrize("to", [[], ["--to", "2"]])
def test_a_cadence_left_in_place_holds_the_version_and_the_others_still_move(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], to: list[str]
) -> None:
    """The server refuses a cadence on version 2 at once, and accepts it on version 1 through its
    window, so the declaration waits for the last one."""
    root = _write_repo(tmp_path, {**_SCAN_REPO, _SUPPLIER: _IMMOVABLE})
    assert main(["config", "migrate", str(root), *to]) == 0
    out = capsys.readouterr().out
    after = _tree(root)
    assert "scan_minutes" not in after["rules/data-quality/customer.yaml"].decode()
    assert after["pipelines/dq-scan-Customer.yaml"].decode() == _GENERATED_CUSTOMER
    assert after[_SUPPLIER].decode() == _IMMOVABLE
    assert _declared(root) == "schema_version: 1\n" and "masterly.yaml" not in out
    assert _LEFT in out and out.count(_STAYS) == 1

    assert main(["config", "migrate", str(root), *to, "--check"]) == 1
    out = capsys.readouterr().out
    assert _LEFT in out and _STAYS in out
    assert _tree(root) == after

    # Settled by hand, the repository moves on.
    (root / _SUPPLIER).write_text(_IMMOVABLE.replace("2000", "1440"), encoding="utf-8")
    assert main(["config", "migrate", str(root), *to]) == 0
    assert _declared(root) == "schema_version: 2\n"
    assert main(["config", "migrate", str(root), *to, "--check"]) == 0


@pytest.mark.parametrize(("left", "version"), [(False, 2), (True, 1)])
def test_a_new_declaration_names_the_version_the_repository_is_valid_on(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], left: bool, version: int
) -> None:
    files = {"rules/data-quality/customer.yaml": _CUSTOMER_RULES}
    root = _write_repo(tmp_path, {**files, _SUPPLIER: _IMMOVABLE} if left else files)
    assert main(["config", "migrate", str(root)]) == 0
    out = capsys.readouterr().out
    assert _declared(root) == f"schema_version: {version}\n"
    assert (root / "pipelines/dq-scan-Customer.yaml").is_file()
    assert (_STAYS in out) is left
    assert ("schema version 1, now declared in masterly.yaml" in out) is left


def test_a_repository_on_version_2_still_has_its_cadences_moved_and_is_never_moved_back(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _write_repo(
        tmp_path, {**_SCAN_REPO, "masterly.yaml": "schema_version: 2\n", _SUPPLIER: _IMMOVABLE}
    )
    assert main(["config", "migrate", str(root)]) == 0
    out = capsys.readouterr().out
    assert "scan_minutes" not in (root / "rules/data-quality/customer.yaml").read_text()
    assert (root / "pipelines/dq-scan-Customer.yaml").read_text() == _GENERATED_CUSTOMER
    assert (root / _SUPPLIER).read_text() == _IMMOVABLE
    assert _declared(root) == "schema_version: 2\n"
    assert _LEFT in out and "stays at" not in out
    assert main(["config", "migrate", str(root), "--check"]) == 1

    (root / _SUPPLIER).unlink()
    assert main(["config", "migrate", str(root), "--check"]) == 0


def test_to_1_moves_a_cadence_and_keeps_the_declared_version(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """For an install that does not read version 2 yet."""
    root = _write_repo(tmp_path, _SCAN_REPO)
    assert main(["config", "migrate", str(root), "--to", "1"]) == 0
    assert "stays at" not in capsys.readouterr().out
    assert "scan_minutes" not in (root / "rules/data-quality/customer.yaml").read_text()
    assert (root / "pipelines/dq-scan-Customer.yaml").read_text() == _GENERATED_CUSTOMER
    assert _declared(root) == "schema_version: 1\n"

    migrated = _tree(root)
    for flags in ([], ["--check"]):
        assert main(["config", "migrate", str(root), "--to", "1", *flags]) == 0
        assert "nothing to migrate" in capsys.readouterr().out
        assert _tree(root) == migrated
    # Without it the version is still to be declared, so the check fails until it is.
    assert main(["config", "migrate", str(root), "--check"]) == 1


def test_a_version_newer_than_the_real_tables_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _write_repo(tmp_path, {**_SCAN_REPO, "masterly.yaml": "schema_version: 3\n"})
    before = _tree(root)
    for flags in ([], ["--check"]):
        assert main(["config", "migrate", str(root), *flags]) == 2
        assert "newer than this client understands (2)" in capsys.readouterr().err
    assert _tree(root) == before


def test_a_held_version_does_not_run_the_steps_of_the_version_it_does_not_declare(
    tmp_path: Path, announced: _schema.Migration
) -> None:
    root = _write_repo(tmp_path, {**_FILES, _SUPPLIER: _IMMOVABLE})
    planned = _engine.plan(root)
    assert planned.to_version == 1 and planned.held_by == _schema.RETIREMENTS
    assert [change.path for change in planned.changes] == [_SUPPLIER, "masterly.yaml"]
    assert planned.changes[-1].after == "schema_version: 1\n"


def test_a_rule_set_with_windows_line_endings_keeps_them(tmp_path: Path) -> None:
    """Only the field's line goes, also when a rename left a note on the file first, and a
    document that has to be dumped is CRLF again."""
    rules = tmp_path / "rules/data-quality"
    rules.mkdir(parents=True)
    crlf = _CUSTOMER_RULES.replace("\n", "\r\n").encode()
    noted = crlf + b"- {kind: in_reference, reference_list: a, code_list: a}\r\n"
    emptied = b"# X\r\nmodel: X\r\nconfig:\r\n  scan_minutes: 5\r\nrules:\r\n  - kind: not_null\r\n"
    files = {"customer.yaml": crlf, "noted.yaml": noted, "x.yaml": emptied}
    for name, data in files.items():
        (rules / name).write_bytes(data)
    assert any(c.renames and c.notes and c.verbatim for c in _engine.plan(tmp_path).changes)
    assert main(["config", "migrate", str(tmp_path)]) == 0
    line = b"  scan_minutes: 15   # how often to scan\r\n"
    for name in ("customer.yaml", "noted.yaml"):
        assert (rules / name).read_bytes() == files[name].replace(line, b"")
    assert (rules / "x.yaml").read_bytes() == emptied.replace(b":\r\n  scan_minutes: 5", b": {}")


def test_a_new_declaration_is_still_written_last(tmp_path: Path) -> None:
    """Only a generated pipeline is written first: an edit that fails leaves no declaration."""
    rules = "rules/data-quality/customer.yaml"
    root = _write_repo(tmp_path, {rules: _CUSTOMER_RULES})
    planned = _engine.plan(root)
    (root / rules).unlink()
    (root / rules).mkdir()  # the edit can no longer be written
    with pytest.raises(OSError):
        _engine.write(planned)
    written = _listing(root)
    assert "pipelines/dq-scan-Customer.yaml" in written and "masterly.yaml" not in written


def test_an_existing_declaration_is_edited_last(tmp_path: Path) -> None:
    """A rule set edit that fails leaves the repository declaring the version it was on."""
    rules = "rules/data-quality/customer.yaml"
    root = _write_repo(tmp_path, _SCAN_REPO)
    planned = _engine.plan(root)
    assert planned.changes[-1].after == "schema_version: 2\n"
    (root / rules).unlink()
    (root / rules).mkdir()  # the edit can no longer be written
    with pytest.raises(OSError):
        _engine.write(planned)
    assert (root / "pipelines/dq-scan-Customer.yaml").is_file()
    assert (root / "masterly.yaml").read_text() == "schema_version: 1\n"


def test_a_second_run_on_a_migrated_repository_has_nothing_to_do(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _write_repo(tmp_path, _SCAN_REPO)
    assert main(["config", "migrate", str(root)]) == 0
    capsys.readouterr()
    migrated, listing = _tree(root), _listing(root)

    assert _engine.plan(root).is_noop
    assert main(["config", "migrate", str(root)]) == 0
    assert "nothing to migrate" in capsys.readouterr().out
    assert main(["config", "migrate", str(root), "--check"], today=_AFTER_WINDOW) == 0
    assert _tree(root) == migrated and _listing(root) == listing


def test_dry_run_and_check_create_and_edit_nothing_and_check_fails_on_any_date(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _write_repo(tmp_path, _SCAN_REPO)
    before, listing = _tree(root), _listing(root)

    assert main(["config", "migrate", str(root), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "+++ b/pipelines/dq-scan-Customer.yaml" in out and "Dry run" in out
    assert _tree(root) == before and _listing(root) == listing

    for day in (_BEFORE_WINDOW, _AFTER_WINDOW):
        assert main(["config", "migrate", str(root), "--check"], today=day) == 1
        out = capsys.readouterr().out
        assert "dq_rules.scan_minutes" in out and "Pending" in out
        assert _tree(root) == before and _listing(root) == listing


def test_a_retirement_and_a_rename_in_one_file_land_as_one_change_and_fail_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    text = _RULE.replace("name: country-known\n", "model: Customer\nconfig:\n  scan_minutes: 30\n")
    root = _write_repo(
        tmp_path, {"masterly.yaml": "schema_version: 1\n", "rules/data-quality/c.yaml": text}
    )
    planned = _engine.plan(root)
    edits = [c for c in planned.changes if c.path == "rules/data-quality/c.yaml"]
    assert len(edits) == 1
    assert edits[0].renames == ("dq_rules.code_list",)
    assert edits[0].retirements == ("dq_rules.scan_minutes",)
    assert planned.blocks_check(_BEFORE_CUTOVER)
    assert main(["config", "migrate", str(root)]) == 0
    migrated = (root / "rules/data-quality/c.yaml").read_text()
    assert "scan_minutes" not in migrated and "code_list: countries" in migrated
    assert (root / "pipelines/dq-scan-Customer.yaml").is_file()


def test_a_symlinked_pipelines_directory_is_never_written_through(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _write_repo(tmp_path / "repo", _SCAN_REPO)
    outside = tmp_path / "outside"
    outside.mkdir()
    _link(root / "pipelines", outside)
    before = _tree(root)

    assert main(["config", "migrate", str(root)]) == 0
    out = capsys.readouterr().out
    assert list(outside.iterdir()) == []
    assert _tree(root) == before
    assert "config.scan_minutes left in place: pipelines/ is, or holds, a symbolic link" in out
    assert "Skipped — a symbolic link" in out


def test_a_generated_target_swapped_for_a_link_after_the_plan_is_refused(tmp_path: Path) -> None:
    root = _write_repo(tmp_path / "repo", _SCAN_REPO)
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "victim.yaml"
    victim.write_text("keep: me\n", encoding="utf-8")

    planned = _engine.plan(root)
    _link(root / "pipelines/dq-scan-Customer.yaml", victim)
    with pytest.raises(_engine.MigrateError, match="pipelines/dq-scan-Customer.yaml"):
        _engine.write(planned)
    assert victim.read_text(encoding="utf-8") == "keep: me\n"

    (root / "pipelines/dq-scan-Customer.yaml").unlink()
    (root / "pipelines").rmdir()
    planned = _engine.plan(root)
    _link(root / "pipelines", outside)  # the directory it would be created in becomes a link
    with pytest.raises(_engine.MigrateError, match="pipelines/dq-scan-Customer.yaml"):
        _engine.write(planned)
    assert sorted(p.name for p in outside.iterdir()) == ["victim.yaml"]
    assert (root / "rules/data-quality/customer.yaml").read_text() == _CUSTOMER_RULES


def test_a_model_name_with_control_characters_reaches_the_output_escaped(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    hostile_rules = '"model": "\\e[2J\\n::error::forged\\u202e"\nconfig:\n  scan_minutes: 15\n'
    root = _write_repo(
        tmp_path,
        {"masterly.yaml": "schema_version: 1\n", f"rules/data-quality/{_HOSTILE}": hostile_rules},
    )
    assert main(["config", "migrate", str(root)]) == 0
    out = capsys.readouterr().out
    _assert_inert(out)
    assert (
        f'"rules/data-quality/{_HOSTILE_QUOTED}": config.scan_minutes left in place: the model '
        "'\\x1b[2J\\n::error::forged\\u202e' cannot name a file"
    ) in out
    assert not (root / "pipelines").exists()
