"""The vendored configuration format, the loader's precedence, and ``config schema`` /
``config explain``."""

from __future__ import annotations

import hashlib
import json
import sys
from importlib import resources
from pathlib import Path
from typing import Any

import pytest

from masterly.cli import main
from masterly.cli._format import FormatError, load_format, parse_format

VENDORED = Path(str(resources.files("masterly.cli") / "_vendored"))
PROVENANCE = json.loads((VENDORED / "provenance.json").read_text(encoding="utf-8"))


def _format(release: str, **section: Any) -> dict[str, Any]:
    return {
        "format_version": 1,
        "release": release,
        "schema_version": 1,
        "sections": [
            {
                "section": "widgets",
                "path_prefix": "widgets/",
                "path_aliases": [],
                "schema": {"type": "object", "properties": {"name": {"type": "string"}}},
                **section,
            }
        ],
    }


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "masterly.yaml").write_text("schema_version: 1\n")
    monkeypatch.chdir(tmp_path)
    return tmp_path


# --- the vendored files ------------------------------------------------------------------------


def test_every_vendored_byte_is_the_release_s() -> None:
    held = {
        path.relative_to(VENDORED).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in VENDORED.rglob("*")
        if path.is_file() and path.name != "provenance.json"
    }
    assert held == PROVENANCE["files"]


def test_the_vendored_files_name_the_release_they_came_from() -> None:
    release = PROVENANCE["tag"].removeprefix("v")
    for name in ("config-format.json", "config-lint-corpus.json"):
        assert json.loads((VENDORED / name).read_text(encoding="utf-8"))["release"] == release


def test_every_agent_file_on_the_path_list_is_vendored() -> None:
    folder = VENDORED / "agent-files"
    listed = json.loads((folder / "agent-file-paths.json").read_text(encoding="utf-8"))["paths"]
    assert len(listed) == 4
    assert all((folder / path).is_file() for path in listed)


# --- which copy is read ------------------------------------------------------------------------


def test_the_vendored_copy_is_the_default(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["config", "explain", "data_models"]) == 0
    assert f"release {PROVENANCE['tag'].removeprefix('v')} (vendored" in capsys.readouterr().out


def test_the_repository_copy_wins_over_the_vendored_one(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    (repo / ".masterly").mkdir()
    (repo / ".masterly" / "config-format.json").write_text(json.dumps(_format("7.0.0")))
    (repo / "widgets").mkdir()
    monkeypatch.chdir(repo / "widgets")  # found from a subdirectory too
    assert main(["config", "explain", "widgets"]) == 0
    assert "release 7.0.0 (.masterly/config-format.json)" in capsys.readouterr().out


def test_the_format_option_wins_over_the_repository_copy(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / ".masterly").mkdir()
    (repo / ".masterly" / "config-format.json").write_text(json.dumps(_format("7.0.0")))
    (repo / "mine.json").write_text(json.dumps(_format("8.0.0")))
    assert main(["config", "explain", "widgets", "--format", "mine.json"]) == 0
    assert "release 8.0.0 (file mine.json)" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("{", "not JSON"),
        ("[" * 200_000, "not JSON"),
        ("[]", "no format_version"),
        (json.dumps({"format_version": 1}), "no format_version and release"),
        (json.dumps({**_format("1"), "format_version": 2}), "upgrade"),
        (json.dumps({**_format("1"), "sections": [{"section": "x"}]}), "damaged"),
        (json.dumps({**_format("1"), "sections": 3}), "damaged"),
        (json.dumps({**_format("1"), "renames": [{"id": 1}]}), "damaged"),
        (json.dumps(_format("1\x1b[2J")), "damaged"),
    ],
)
def test_a_document_that_is_not_a_format_is_refused(text: str, said: str) -> None:
    with pytest.raises(FormatError, match=said):
        parse_format(text, "test")


def test_an_unreadable_format_exits_2(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["config", "schema", "data_models", "--format", "absent.json"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "absent.json" in captured.err


# --- schema ------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["data_models", "data-models", "data-models/"])
def test_schema_prints_the_kind_s_schema(
    repo: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    assert main(["config", "schema", name]) == 0
    kind = load_format(repo).kind("data_models")
    assert kind is not None
    assert json.loads(capsys.readouterr().out) == kind.schema


def test_schema_of_an_unknown_kind_lists_the_known_ones(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["config", "schema", "nope"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "data_models" in captured.err and "pipelines" in captured.err


# --- explain -----------------------------------------------------------------------------------


def test_explain_a_kind(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["config", "explain", "reference_lists"]) == 0
    out = capsys.readouterr().out
    assert "Files: reference/<name>.yaml" in out
    assert "Also read from: code-lists/" in out
    assert "document      object, required" in out
    assert "(reference_lists.code-lists)" in out


def test_explain_a_field(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["config", "explain", "data_models.definition.attributes.type"]) == 0
    out = capsys.readouterr().out
    assert "Type: string" in out
    assert "Required: yes" in out
    assert '"enum"' in out and '"nested"' in out


def test_explain_a_field_with_an_index_and_a_description(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["config", "explain", "data_models.definition.attributes[0].code_list"]) == 0
    out = capsys.readouterr().out
    assert "code list" in out
    assert "Type: string or null" in out
    assert "Limits: at least 1 characters; at most 200 characters" in out


def test_explain_a_deprecated_and_a_renamed_field(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["config", "explain", "dq_rules.config.scan_minutes"]) == 0
    assert "2027-03-01 (dq_rules.scan_minutes)" in capsys.readouterr().out
    assert main(["config", "explain", "dq_rules.config.rules.predicate.reference_list"]) == 0
    assert "old name of 'code_list'" in capsys.readouterr().out


@pytest.mark.parametrize(
    "path", ["code-lists/x.yaml", "reference/deep/x.yml", "./reference/x.yaml"]
)
def test_explain_routes_a_file_to_its_kind(
    repo: Path, capsys: pytest.CaptureFixture[str], path: str
) -> None:
    assert main(["config", "explain", path]) == 0
    assert "is one record of the kind reference_lists" in capsys.readouterr().out


def test_explain_a_file_named_from_a_subdirectory(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    (repo / "domains").mkdir()
    (repo / "domains" / "sales.yaml").write_text("name: Sales\n")
    monkeypatch.chdir(repo / "domains")
    assert main(["config", "explain", "sales.yaml"]) == 0
    assert "domains/sales.yaml is one record of the kind domains" in capsys.readouterr().out


def test_explain_a_root_file(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["config", "explain", "modules.yaml"]) == 0
    assert "activated" in capsys.readouterr().out


@pytest.mark.parametrize("name", ["nope", "data_models.nope", "nope/x.yaml", "nope.name"])
def test_explain_an_unknown_name_exits_2(
    repo: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    assert main(["config", "explain", name]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "release" in captured.err


def test_explain_prints_an_example_when_the_format_has_one(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    schema = {
        "type": "object",
        "properties": {"name": {"type": "string"}},
        "x-masterly-examples": [{"name": "Left-handed"}],
    }
    (repo / "f.json").write_text(json.dumps(_format("9", schema=schema)))
    assert main(["config", "explain", "widgets", "--format", "f.json"]) == 0
    assert '"name": "Left-handed"' in capsys.readouterr().out


def test_every_field_of_every_kind_can_be_explained(repo: Path) -> None:
    """No shape in the vendored format makes explain fail, to three levels down."""
    from masterly.cli._explain import _explain
    from masterly.cli._format import children, fields

    format_ = load_format(repo)
    count = 0
    for kind in format_.kinds:
        level = [(kind.section, kind.schema)]
        for _depth in range(3):
            deeper = []
            for at, schema in level:
                for name in fields(schema, kind.schema):
                    assert _explain(format_, f"{at}.{name}", repo)
                    count += 1
                    deeper += [(f"{at}.{name}", c) for c in children(schema, kind.schema, name)]
            level = deeper
    assert count > 300


def test_a_schema_that_refers_to_itself_does_not_hang(repo: Path) -> None:
    from masterly.cli._explain import _explain

    schema = {
        "type": "object",
        "properties": {"tree": {"$ref": "#/$defs/Node"}, "loop": {"$ref": "#/$defs/Loop"}},
        "$defs": {
            "Node": {"properties": {"kids": {"type": "array", "items": {"$ref": "#/$defs/Node"}}}},
            "Loop": {"$ref": "#/$defs/Loop"},
        },
    }
    format_ = parse_format(json.dumps(_format("9", schema=schema)), "test")
    assert _explain(format_, "widgets.tree.kids.kids", repo)
    assert _explain(format_, "widgets.loop", repo)


def test_a_union_that_refers_to_itself_is_refused_not_a_traceback(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    schema = {
        "type": "object",
        "properties": {"x": {"$ref": "#/$defs/U"}},
        "$defs": {"U": {"anyOf": [{"$ref": "#/$defs/U"}]}},
    }
    (repo / "f.json").write_text(json.dumps(_format("9", schema=schema)))
    assert main(["config", "explain", "widgets.x", "--format", "f.json"]) == 2
    assert "refers to itself" in capsys.readouterr().err


def test_neither_command_needs_the_cli_extra(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for module in [name for name in sys.modules if name.split(".")[0] == "ruamel"]:
        monkeypatch.delitem(sys.modules, module)
    monkeypatch.setitem(sys.modules, "ruamel", None)
    monkeypatch.setitem(sys.modules, "ruamel.yaml", None)
    assert main(["config", "schema", "data_models"]) == 0
    assert main(["config", "explain", "data_models.definition"]) == 0
