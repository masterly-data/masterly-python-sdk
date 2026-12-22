"""``masterly config lint``: the server's conformance corpus, the severities, the walk of the
repository, the three outputs and the exit codes."""

from __future__ import annotations

import json
import socket
from datetime import date
from importlib import resources
from pathlib import Path
from typing import Any

import pytest

from masterly.cli import main
from masterly.cli._format import Format, load_format, parse_format
from masterly.cli._lint import Issue, lint_files

CORPUS = json.loads(
    (resources.files("masterly.cli") / "_vendored" / "config-lint-corpus.json").read_text(
        encoding="utf-8"
    )
)
TODAY = date(2026, 12, 22)
VENDORED = load_format(Path("/nonexistent"))


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Offline lint opens no connection: any socket fails the test that made it."""

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("offline lint opened a socket")

    monkeypatch.setattr(socket, "socket", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    write(tmp_path, "masterly.yaml", "schema_version: 1\n")
    write(tmp_path, "workspaces/sales.yaml", "name: Sales\n")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def write(root: Path, path: str, text: str) -> None:
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_text(text, encoding="utf-8")


def lint(path: str, text: str, format_: Format = VENDORED, today: date = TODAY) -> list[Issue]:
    return lint_files([(path, text)], format_, today)


def widget_format(schema: dict[str, Any]) -> Format:
    document = {
        "format_version": 1,
        "release": "9.9.9",
        "schema_version": 1,
        "advisory_mark": "x-masterly-advisory",
        "sections": [
            {"section": "widgets", "path_prefix": "widgets/", "path_aliases": [], "schema": schema}
        ],
    }
    return parse_format(json.dumps(document), "test")


# --- the server's answers ----------------------------------------------------------------------


@pytest.mark.parametrize("case", CORPUS["cases"], ids=lambda case: case["name"])
def test_no_error_the_server_does_not_report(case: dict[str, Any]) -> None:
    issues = lint_files(
        [(file["path"], file["content"]) for file in case["files"]],
        VENDORED,
        date.fromisoformat(CORPUS["as_of"]),
    )
    refused = {issue["path"] for issue in case["issues"] if issue["severity"] == "error"}
    assert {issue.path for issue in issues if issue.severity == "error"} <= refused
    assert {issue.code for issue in issues} <= VENDORED.lint_codes.keys()


def test_the_corpus_is_not_passed_by_reporting_nothing() -> None:
    """The errors a schema can state are found, not only never invented."""
    found = set()
    for case in CORPUS["cases"]:
        files = [(file["path"], file["content"]) for file in case["files"]]
        issues = lint_files(files, VENDORED, date.fromisoformat(CORPUS["as_of"]))
        if any(issue.severity == "error" for issue in issues):
            found.add(case["name"])
    assert found == {
        "invalid-yaml",
        "list-under-both-folders",
        "missing-key",
        "model-refuses-glossary-term",
        "modules-shape",
        "not-a-mapping",
        "wrong-type-in-nested-document",
    }


@pytest.mark.parametrize(
    "text",
    [
        "name: Sales\nname: Marketing\n",  # a repeated key: the last one counts
        "name: Sales\ndescription: &d text\ndisplay_name: *d\n",
    ],
)
def test_yaml_the_server_reads_is_read(text: str) -> None:
    assert lint("workspaces/sales.yaml", text) == []


def test_yes_is_a_boolean_as_on_the_server() -> None:
    text = "applies_to: data_model\nkey: k\nlabel: L\nkind: text\nrequired: yes\n"
    assert not any("required" in issue.message for issue in lint("structure-fields/k.yaml", text))


# --- what is unknown is a warning --------------------------------------------------------------


def test_an_unknown_key_is_a_warning_naming_the_release_and_the_near_key() -> None:
    (issue,) = lint("workspaces/s.yaml", "name: Sales\ndescripton: x\n")
    assert (issue.severity, issue.code, issue.line) == ("warning", "CFG-KEY-UNKNOWN", 2)
    assert f"release {VENDORED.release}" in issue.message
    assert "did you mean 'description'" in issue.message


def test_an_unknown_key_deep_in_a_document_is_a_warning() -> None:
    text = (
        "name: A\nkind: entity\nstatus: draft\ndomain: {workspace: W, name: D}\n"
        "definition:\n  attributes:\n    - name: id\n      type: string\n      requird: true\n"
    )
    (issue,) = lint("data-models/a.yaml", text)
    assert (issue.severity, issue.code, issue.line) == ("warning", "CFG-MODEL-KEY-UNKNOWN", 9)
    assert "did you mean 'required'" in issue.message
    assert issue.explain == "masterly config explain data_models.definition.attributes"


def test_an_unknown_enum_value_is_a_warning() -> None:
    text = (
        "name: A\nkind: entity\nstatus: draft\ndomain: {workspace: W, name: D}\n"
        "definition:\n  attributes:\n    - name: id\n      type: hologram\n"
    )
    (issue,) = lint("data-models/a.yaml", text)
    assert (issue.severity, issue.code, issue.line) == ("warning", "CFG-SCHEMA", 8)
    assert '"hologram" is not a value' in issue.message
    assert '"string"' in issue.message


def test_an_unknown_member_of_a_tagged_union_is_a_warning() -> None:
    text = (
        "model: M\nconfig:\n  rules:\n    - id: r\n      name: R\n      dimension: validity\n"
        "      predicate:\n        kind: telepathy\n        attribute: a\n"
    )
    (issue,) = lint("rules/data-quality/m.yaml", text)
    assert (issue.severity, issue.line) == ("warning", 8)
    assert '"telepathy"' in issue.message and "not_null" in issue.message


def test_an_error_in_a_known_union_member_is_told_as_that_member_s() -> None:
    text = (
        "model: M\nconfig:\n  rules:\n    - id: r\n      name: R\n      dimension: validity\n"
        "      predicate:\n        kind: not_null\n"
    )
    (issue,) = lint("rules/data-quality/m.yaml", text)
    assert issue.severity == "error"
    assert "predicate: the required key 'attribute' is missing" in issue.message


def test_an_unknown_directory_and_a_newer_schema_version_are_warnings() -> None:
    (issue,) = lint("workspace/sales.yaml", "name: Sales\n")
    assert (issue.severity, issue.code) == ("warning", "CFG-PATH-UNKNOWN")
    assert "did you mean workspaces/" in issue.message
    (issue,) = lint("masterly.yaml", "schema_version: 99\n")
    assert (issue.severity, issue.code) == ("warning", "CFG-SCHEMA-VERSION")


@pytest.mark.parametrize("value", ["yes", "two", "0", "1.5"])
def test_a_schema_version_that_is_not_one_is_an_error(value: str) -> None:
    (issue,) = lint("masterly.yaml", f"schema_version: {value}\n")
    assert (issue.severity, issue.code) == ("error", "CFG-SCHEMA-VERSION")


def test_a_finding_under_an_advisory_schema_is_a_warning_and_quotes_no_value() -> None:
    inner = {
        "type": "object",
        "x-masterly-advisory": True,
        "properties": {
            "key": {"type": "string", "enum": ["a", "b"]},
            "size": {"$ref": "#/$defs/Size"},
        },
    }
    format_ = widget_format(
        {"type": "object", "properties": {"doc": inner}, "$defs": {"Size": {"type": "integer"}}}
    )
    issues = lint("widgets/w.yaml", "doc:\n  key: hunter2\n  size: hunter2\n", format_)
    assert [issue.severity for issue in issues] == ["warning", "warning"]
    assert "hunter2" not in repr(issues)


def test_a_value_in_the_wrong_shape_is_never_quoted() -> None:
    format_ = widget_format(
        {
            "type": "object",
            "properties": {
                "secret": {"type": "string", "pattern": r"^\$\{secret:.+\}$"},
                "short": {"type": "string", "maxLength": 3},
                "number": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
            },
        }
    )
    text = "secret: hunter2\nshort: hunter2\nnumber: hunter2\n"
    issues = lint("widgets/w.yaml", text, format_)
    assert [issue.severity for issue in issues] == ["error"] * 3
    assert "hunter2" not in repr(issues)
    assert "expected integer or null, got string" in issues[2].message


def test_an_unquoted_date_is_explained() -> None:
    (issue,) = lint("workspaces/s.yaml", "name: 2026-01-01\n")
    assert issue.severity == "error"
    assert "quote it" in issue.message


# --- deprecations, renames, duplicates ---------------------------------------------------------

SCAN = "model: M\nconfig:\n  rules: []\n  scan_minutes: 30\n"


def test_a_deprecation_is_a_warning_until_its_cutover_or_its_schema_version() -> None:
    path = "rules/data-quality/m.yaml"
    assert [i.severity for i in lint(path, SCAN, today=date(2027, 3, 1))] == ["warning"]
    assert [i.severity for i in lint(path, SCAN, today=date(2027, 3, 2))] == ["error"]
    files = [("masterly.yaml", "schema_version: 2\n"), (path, SCAN)]
    (issue,) = lint_files(files, VENDORED, TODAY)
    assert (issue.severity, issue.code, issue.line) == ("error", "CFG-DEPRECATED", 4)
    assert "masterly config migrate" in issue.message


def test_a_renamed_field_is_a_warning_on_its_line() -> None:
    text = (
        "model: M\nconfig:\n  rules:\n    - id: r\n      name: R\n      dimension: validity\n"
        "      predicate:\n        kind: in_reference\n        attribute: a\n"
        "        reference_list: L\n"
    )
    (issue,) = lint("rules/data-quality/m.yaml", text)
    assert (issue.severity, issue.code, issue.line) == ("warning", "CFG-RENAMED", 10)
    assert lint("rules/data-quality/m.yaml", text.replace("reference_list", "code_list")) == []


def test_one_uid_under_both_directories_is_a_duplicate() -> None:
    record = "list: {}\nuid: rl_1\ndocument:\n  codes: []\n"
    files = [("code-lists/a.yaml", record.format("A")), ("reference/b.yaml", record.format("B"))]
    issues = [i for i in lint_files(files, VENDORED, TODAY) if i.code == "CFG-DUPLICATE"]
    assert [(i.path, i.severity) for i in issues] == [("code-lists/a.yaml", "error")]


# --- files that cannot be read -----------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "name: [Account\n",
        "name: !!int x\n",
        "name: !!python/object/apply:os.system ['true']\n",
        "name: &a [*a]\n",
        "[" * 5000,
        "a: &a [x,x,x,x,x,x,x,x,x,x]\n"
        + "".join(
            f"{b}: &{b} [*{a},*{a},*{a},*{a},*{a},*{a},*{a},*{a},*{a},*{a}]\n"
            for a, b in zip("abcdefgh", "bcdefghi", strict=False)
        ),
    ],
    ids=["syntax", "tag", "python-tag", "self-alias", "nesting", "alias-bomb"],
)
def test_a_file_that_cannot_be_read_is_one_error(text: str) -> None:
    (issue,) = lint("workspaces/s.yaml", text)
    assert (issue.severity, issue.code) == ("error", "CFG-YAML-INVALID")


# --- the repository ----------------------------------------------------------------------------


def test_the_walk_reads_configuration_and_leaves_the_rest(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write(repo, "README.md", "# Hello")
    write(repo, "AGENTS.md", "# Agents")
    write(repo, ".github/workflows/ci.yaml", "on: push\n")
    write(repo, "workspaces/.gitkeep", "")
    write(repo, "workspaces/notes.txt", "x")
    write(repo, "workspcaes/typo.yaml", "name: X\n")
    assert main(["config", "lint", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["files"] == 2
    assert [(i["path"], i["code"]) for i in report["issues"]] == [
        ("workspaces/notes.txt", "CFG-PATH-REFUSED"),
        ("workspcaes/typo.yaml", "CFG-PATH-UNKNOWN"),
    ]


def test_a_symbolic_link_is_reported_and_not_followed(
    repo: Path, tmp_path_factory: pytest.TempPathFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    outside = tmp_path_factory.mktemp("outside")
    write(outside, "secret.yaml", "password: hunter2\n")
    (repo / "workspaces" / "link.yaml").symlink_to(outside / "secret.yaml")
    (repo / "domains").symlink_to(outside)
    (repo / "rules").symlink_to(outside)
    assert main(["config", "lint", "--json"]) == 0
    out = capsys.readouterr().out
    assert [i["path"] for i in json.loads(out)["issues"]] == [
        "domains",
        "rules",
        "workspaces/link.yaml",
    ]
    assert "password" not in out


def test_a_directory_that_is_no_configuration_repository_exits_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write(tmp_path, "README.md", "x")
    assert main(["config", "lint", str(tmp_path)]) == 2
    assert "does not look like" in capsys.readouterr().err
    assert main(["config", "lint", str(tmp_path / "absent")]) == 2


def test_the_repository_is_found_from_a_subdirectory(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(repo / "workspaces")
    assert main(["config", "lint"]) == 0
    assert "2 files checked" in capsys.readouterr().out


# --- output and exit codes ---------------------------------------------------------------------


def test_a_clean_run_says_what_it_used_and_what_it_did_not_check(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["config", "lint"]) == 0
    out = capsys.readouterr().out
    assert "2 files checked: 0 errors, 0 warnings." in out
    assert f"release {VENDORED.release} (vendored" in out
    assert "Not checked offline: whether the records a file refers to exist" in out
    assert "lint --remote" in out and "format pull" in out


def test_warnings_exit_0_and_errors_exit_1(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write(repo, "workspaces/sales.yaml", "name: Sales\ncolour: blue\n")
    assert main(["config", "lint"]) == 0
    assert "workspaces/sales.yaml:2: warning CFG-KEY-UNKNOWN: colour:" in capsys.readouterr().out
    write(repo, "workspaces/sales.yaml", "name: 3\n")
    assert main(["config", "lint"]) == 1
    out = capsys.readouterr().out
    assert "workspaces/sales.yaml:1: error CFG-SCHEMA: name: expected string, got integer" in out
    assert "    masterly config explain workspaces.name" in out


def test_json_output(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write(repo, "workspaces/sales.yaml", "name: 3\n")
    assert main(["config", "lint", "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["checked"] == "offline"
    assert report["format"] == {
        "release": VENDORED.release,
        "source": "vendored with this client",
    }
    assert report["not_checked"]
    assert (report["errors"], report["warnings"]) == (1, 0)
    assert report["issues"] == [
        {
            "path": "workspaces/sales.yaml",
            "line": 1,
            "severity": "error",
            "code": "CFG-SCHEMA",
            "message": "name: expected string, got integer",
            "explain": "masterly config explain workspaces.name",
        }
    ]


def test_sarif_output(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write(repo, "workspaces/my sales.yaml", "name: 3\ncolour: x\n")
    write(repo, "modules.yaml", "activated: all\n")
    assert main(["config", "lint", "--sarif"]) == 1
    log = json.loads(capsys.readouterr().out)
    assert log["version"] == "2.1.0" and log["$schema"].endswith("sarif-2.1.0.json")
    (run,) = log["runs"]
    rules = run["tool"]["driver"]["rules"]
    assert {rule["id"] for rule in rules} == {
        "CFG-MODULES-SHAPE",
        "CFG-SCHEMA",
        "CFG-KEY-UNKNOWN",
    }
    for result in run["results"]:
        assert rules[result["ruleIndex"]]["id"] == result["ruleId"]
        assert result["level"] in ("error", "warning")
        assert result["message"]["text"]
    places = [result["locations"][0]["physicalLocation"] for result in run["results"]]
    assert places[0] == {"artifactLocation": {"uri": "modules.yaml"}}
    assert places[1] == {
        "artifactLocation": {"uri": "workspaces/my%20sales.yaml"},
        "region": {"startLine": 1},
    }
    (invocation,) = run["invocations"]
    notes = [note["message"]["text"] for note in invocation["toolExecutionNotifications"]]
    assert VENDORED.release in notes[0] and "Not checked" in notes[1]


def test_json_and_sarif_are_one_or_the_other(repo: Path) -> None:
    with pytest.raises(SystemExit) as stopped:
        main(["config", "lint", "--json", "--sarif"])
    assert stopped.value.code == 2


def test_a_name_and_a_key_reach_the_terminal_escaped(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write(repo, "workspaces/a\x1b[2J.yaml", "name: X\n")
    write(repo, "workspaces/sales.yaml", 'name: Sales\n"\\e[2J": x\n')
    main(["config", "lint"])
    assert "\x1b" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object", "properties": {"name": {"$ref": "https://example.com/s.json"}}},
        {"type": "object", "properties": {"name": {"$ref": "#/$defs/Absent"}}},
        {"type": "object", "properties": {"name": {"pattern": "("}}},
        {"type": 3},
        {"$ref": "#"},
    ],
    ids=["url-ref", "dangling-ref", "bad-pattern", "bad-type", "loop"],
)
def test_a_format_that_cannot_be_used_exits_2_and_fetches_nothing(
    repo: Path, capsys: pytest.CaptureFixture[str], schema: dict[str, Any]
) -> None:
    (repo / "f.json").write_text(json.dumps(widget_format(schema).document))
    write(repo, "widgets/w.yaml", "name: x\n")
    assert main(["config", "lint", "--format", "f.json"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "schema" in captured.err


def test_a_missing_cli_extra_says_so(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import sys

    monkeypatch.setitem(sys.modules, "yaml", None)
    assert main(["config", "lint"]) == 2
    assert "pip install 'masterly[cli]'" in capsys.readouterr().err
