"""``masterly config lint --remote`` and ``config format pull`` against a mock install: what is
sent and where, how the token is found, that it is never printed, and the exit codes."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import MemoryKeyring
from test_delegated import (
    ACCESS_A,
    API,
    CLIENT_ID,
    REFRESH_A,
    REFRESH_B,
    SCOPE,
    TENANT,
    _Clock,
    _Entra,
    _error,
    _issued,
)

from masterly.cli import main
from masterly.cli._format import PULLED_FORMAT, load_format

TOKEN = "session-token-3f9c1d"  # noqa: S105 - made up for these tests
VENDORED = load_format(Path("/nonexistent"))
SIGN_IN = ["--tenant", TENANT, "--client-id", CLIENT_ID, "--scope", SCOPE]


def served(**changes: Any) -> dict[str, Any]:
    return {**VENDORED.document, "release": "1.2.3", **changes}


class Server:
    """The two calls an install answers, recording every request."""

    def __init__(self, issues: Any = (), format_: dict[str, Any] | None = None) -> None:
        self.issues = issues
        self.format = served() if format_ is None else format_
        self.requests: list[httpx.Request] = []
        self.answer: Callable[[httpx.Request], httpx.Response] | None = None
        self.transport = httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.answer is not None:
            return self.answer(request)
        if request.url.path == "/v1/config/format":
            return httpx.Response(200, json=self.format)
        assert (request.method, request.url.path) == ("POST", "/v1/config:lint")
        return httpx.Response(200, json={"ok": not self.issues, "issues": list(self.issues)})

    def sent(self) -> list[str]:
        (post,) = [r for r in self.requests if r.method == "POST"]
        return [file["path"] for file in json.loads(post.content)["files"]]


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    files = {
        "masterly.yaml": "schema_version: 1\n",
        "workspaces/sales.yaml": "name: Sales\n",
        "README.md": "private notes",
        "AGENTS.md": "agents",
        ".claude/skills/masterly-config/SKILL.md": "skill",
        ".github/workflows/ci.yaml": "on: push\n",
        "deploy/values.yaml": "password: hunter2\n",
        ".env": "SECRET=1",
    }
    for path, text in files.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MASTERLY_TOKEN", TOKEN)
    monkeypatch.setenv("MASTERLY_BASE_URL", API)
    monkeypatch.setenv("MASTERLY_ENVIRONMENT", "env_1")
    monkeypatch.delenv("MASTERLY_ORGANIZATION", raising=False)
    return tmp_path


def issue(severity: str = "error", **more: Any) -> dict[str, Any]:
    return {
        "path": "workspaces/sales.yaml",
        "line": 1,
        "severity": severity,
        "code": "CFG-REF",
        "message": "no such domain",
        **more,
    }


def test_it_sends_configuration_files_only_to_the_install_named(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = Server()
    assert main(["config", "lint", "--remote"], transport=server.transport) == 0
    assert server.sent() == ["masterly.yaml", "workspaces/sales.yaml"]
    assert {str(r.url).removesuffix(r.url.path) for r in server.requests} == {API}
    assert {r.headers["Authorization"] for r in server.requests} == {f"Bearer {TOKEN}"}
    out, err = capsys.readouterr()
    assert "Environment env_1" in out and "release 1.2.3" in out
    assert "Not checked offline" not in out
    assert TOKEN not in out + err


def test_a_directory_only_the_install_knows_is_sent(repo: Path) -> None:
    (repo / "gadgets").mkdir()
    (repo / "gadgets" / "g.yaml").write_text("name: g\n")
    kind = {"section": "gadgets", "path_prefix": "gadgets/", "path_aliases": [], "schema": {}}
    server = Server(format_=served(sections=[*VENDORED.document["sections"], kind]))
    main(["config", "lint", "--remote"], transport=server.transport)
    assert "gadgets/g.yaml" in server.sent()


@pytest.mark.parametrize("prefix", ["", "/", ".github/", "../", "a/../", "deploy"])
def test_a_format_that_claims_more_than_a_directory_is_refused(repo: Path, prefix: str) -> None:
    kind = {"section": "all", "path_prefix": prefix, "path_aliases": [], "schema": {}}
    server = Server(format_=served(sections=[kind]))
    assert main(["config", "lint", "--remote"], transport=server.transport) == 2
    assert [r.method for r in server.requests] == ["GET"]


def test_the_servers_issues_reach_every_output(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = Server([issue(), issue("warning", code="CFG-RENAMED", line=None)])
    assert main(["config", "lint", "--remote"], transport=server.transport) == 1
    assert "workspaces/sales.yaml:1: error CFG-REF: no such domain" in capsys.readouterr().out
    assert main(["config", "lint", "--remote", "--json"], transport=server.transport) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["checked"] == "remote" and report["not_checked"] == []
    assert report["format"]["release"] == "1.2.3"
    assert {i["code"] for i in report["issues"] if i["severity"] == "error"} == {"CFG-REF"}
    assert main(["config", "lint", "--remote", "--sarif"], transport=server.transport) == 1
    results = json.loads(capsys.readouterr().out)["runs"][0]["results"]
    assert {"CFG-REF", "CFG-RENAMED"} <= {result["ruleId"] for result in results}


def test_server_warnings_exit_0_and_an_unknown_severity_is_an_error(repo: Path) -> None:
    command = ["config", "lint", "--remote"]
    assert main(command, transport=Server([issue("warning")]).transport) == 0
    assert main(command, transport=Server([issue("fatal")]).transport) == 1


def test_an_install_that_serves_no_format_is_still_asked(repo: Path) -> None:
    server = Server()

    def answer(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(404, json={"error": {"code": "not_found", "message": "no"}})
        return httpx.Response(200, json={"ok": True, "issues": []})

    server.answer = answer
    assert main(["config", "lint", "--remote"], transport=server.transport) == 0
    assert server.sent() == ["masterly.yaml", "workspaces/sales.yaml"]
    assert main(["config", "format", "pull"], transport=server.transport) == 2


# --- failures ----------------------------------------------------------------------------------


def _unreachable(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError(f"refused {request.headers['Authorization']}")


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        (_unreachable, "could not reach"),
        (lambda r: httpx.Response(401, json={"error": {"code": "unauthorized"}}), "401"),
        (lambda r: httpx.Response(403, json={"error": {"code": "forbidden"}}), "permission"),
        (lambda r: httpx.Response(302, headers={"Location": "https://evil.example/"}), "check"),
        (lambda r: httpx.Response(200, text="<html>"), "check the URL"),
        (lambda r: httpx.Response(200, json=[]), "format"),
    ],
    ids=["connection", "401", "403", "redirect", "html", "other-json"],
)
@pytest.mark.parametrize("command", [["lint", "--remote"], ["format", "pull"]])
def test_a_failure_exits_2_and_prints_no_token(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    answer: Callable[[httpx.Request], httpx.Response],
    said: str,
    command: list[str],
) -> None:
    server = Server()
    server.answer = answer
    assert main(["config", *command], transport=server.transport) == 2
    out, err = capsys.readouterr()
    assert said in err and out == ""
    assert TOKEN not in err and "Traceback" not in err
    assert {r.url.host for r in server.requests} == {httpx.URL(API).host}
    assert not (repo / PULLED_FORMAT).exists()


@pytest.mark.parametrize("answer", [{"ok": True}, {"issues": ["x"]}, []])
def test_an_answer_that_is_no_report_is_not_a_pass(repo: Path, answer: Any) -> None:
    server = Server()
    server.answer = lambda r: httpx.Response(200, json=served() if r.method == "GET" else answer)
    assert main(["config", "lint", "--remote"], transport=server.transport) == 2


@pytest.mark.parametrize(
    "url",
    ["http://app.example.com", "ftp://x", "app.example.com", "https://u:p@x.example", "https://["],
)
def test_a_url_the_token_must_not_go_to_is_refused(repo: Path, url: str) -> None:
    server = Server()
    assert main(["config", "lint", "--remote", "--url", url], transport=server.transport) == 2
    assert server.requests == []


@pytest.mark.parametrize("name", ["MASTERLY_BASE_URL", "MASTERLY_ENVIRONMENT", "MASTERLY_TOKEN"])
def test_a_missing_setting_is_named(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    monkeypatch.delenv(name)
    server = Server()
    assert main(["config", "lint", "--remote"], transport=server.transport) == 2
    assert name in capsys.readouterr().err
    assert server.requests == []


@pytest.mark.parametrize("argument", [["--token", TOKEN], [f"--token={TOKEN}"]])
def test_a_token_argument_is_refused_unprinted(
    repo: Path, capsys: pytest.CaptureFixture[str], argument: list[str]
) -> None:
    assert main(["config", "lint", "--remote", *argument]) == 2
    out, err = capsys.readouterr()
    assert "MASTERLY_TOKEN" in err and TOKEN not in out + err


@pytest.mark.parametrize("token", ["two words", "caf\u00e9-token", "a\nb"])
def test_a_token_that_is_no_header_is_refused_unprinted(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], token: str
) -> None:
    monkeypatch.setenv("MASTERLY_TOKEN", token)
    assert main(["config", "lint", "--remote"], transport=Server().transport) == 2
    assert token not in capsys.readouterr().err


def test_a_format_file_and_remote_do_not_mix(repo: Path) -> None:
    server = Server()
    command = ["config", "lint", "--remote", "--format", "x.json"]
    assert main(command, transport=server.transport) == 2
    assert server.requests == []


# --- the kept sign-in --------------------------------------------------------------------------


def _combined(entra: _Entra, server: Server) -> httpx.MockTransport:
    """An install that, as the server does, refuses a person's Entra token when the request does
    not name exactly one Organization."""

    def handle(request: httpx.Request) -> httpx.Response:
        if not str(request.url).startswith(API):
            return entra.handler(request)
        if request.headers.get_list("X-Masterly-Organization") != ["org_1"]:
            return httpx.Response(422, json={"error": {"code": "ORGANIZATION_REQUIRED"}})
        return server.handle(request)

    return httpx.MockTransport(handle)


@pytest.mark.parametrize("by", ["argument", "variable"])
@pytest.mark.parametrize("command", [["lint", "--remote"], ["format", "pull"]])
def test_the_kept_sign_in_is_refreshed_and_none_is_started(
    by: str,
    command: list[str],
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    keyring_backend: MemoryKeyring,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("MASTERLY_TOKEN")
    keyring_backend.entries[(f"masterly:{API}:{TENANT}", CLIENT_ID)] = json.dumps(
        {"v": 1, "refresh_token": REFRESH_A}
    )
    entra, server = _Entra(refreshes=[_issued(ACCESS_A, REFRESH_B)]), Server()
    command = ["config", *command, *SIGN_IN]
    if by == "argument":
        command += ["--organization", "org_1"]
    else:
        monkeypatch.setenv("MASTERLY_ORGANIZATION", "org_1")
    assert main(command, transport=_combined(entra, server), clock=_Clock()) == 0
    assert entra.kinds() == ["discovery", "refresh"]
    assert {r.headers["Authorization"] for r in server.requests} == {f"Bearer {ACCESS_A}"}
    out, err = capsys.readouterr()
    assert not any(secret in out + err for secret in (ACCESS_A, REFRESH_A, REFRESH_B))


def test_an_expired_or_absent_sign_in_exits_2(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    keyring_backend: MemoryKeyring,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("MASTERLY_TOKEN")
    monkeypatch.setenv("MASTERLY_ORGANIZATION", "org_1")
    command, server = ["config", "lint", "--remote", *SIGN_IN], Server()
    assert main(command, transport=_combined(_Entra(), server), clock=_Clock()) == 2
    assert "masterly login" in capsys.readouterr().err
    keyring_backend.entries[(f"masterly:{API}:{TENANT}", CLIENT_ID)] = json.dumps(
        {"v": 1, "refresh_token": REFRESH_A}
    )
    entra = _Entra(refreshes=[_error("invalid_grant")])
    assert main(command, transport=_combined(entra, server), clock=_Clock()) == 2
    err = capsys.readouterr().err
    assert "sign-in" in err and REFRESH_A not in err and "Traceback" not in err
    assert "device" not in entra.kinds() and server.requests == []


def test_a_kept_sign_in_without_an_organization_is_refused_before_any_call(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    keyring_backend: MemoryKeyring,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("MASTERLY_TOKEN")
    keyring_backend.entries[(f"masterly:{API}:{TENANT}", CLIENT_ID)] = json.dumps(
        {"v": 1, "refresh_token": REFRESH_A}
    )
    entra, server = _Entra(), Server()
    command = ["config", "lint", "--remote", *SIGN_IN]
    assert main(command, transport=_combined(entra, server), clock=_Clock()) == 2
    assert "MASTERLY_ORGANIZATION" in capsys.readouterr().err
    assert entra.requests == [] and server.requests == []


@pytest.mark.parametrize("given", [None, "org_1"])
def test_with_a_token_the_organization_is_optional(repo: Path, given: str | None) -> None:
    server = Server()
    command = ["config", "lint", "--remote", *(["--organization", given] if given else [])]
    assert main(command, transport=server.transport) == 0
    assert {r.headers.get("X-Masterly-Organization") for r in server.requests} == {given}


# --- format pull -------------------------------------------------------------------------------


def test_pull_writes_the_format_the_other_commands_then_read(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = Server()
    assert main(["config", "format", "pull"], transport=server.transport) == 0
    assert [(r.method, r.url.path) for r in server.requests] == [("GET", "/v1/config/format")]
    assert "release 1.2.3" in capsys.readouterr().out
    assert json.loads((repo / PULLED_FORMAT).read_text(encoding="utf-8")) == served()
    assert [p.name for p in (repo / ".masterly").iterdir()] == ["config-format.json"]
    assert main(["config", "lint", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["format"]["release"] == "1.2.3"


def test_a_bad_format_leaves_the_pulled_one_as_it_was(repo: Path) -> None:
    (repo / ".masterly").mkdir()
    (repo / PULLED_FORMAT).write_text("before")
    server = Server(format_=served(format_version=99))
    assert main(["config", "format", "pull"], transport=server.transport) == 2
    assert (repo / PULLED_FORMAT).read_text() == "before"


def test_pull_does_not_write_through_a_link(
    repo: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    outside = tmp_path_factory.mktemp("outside")
    (repo / ".masterly").symlink_to(outside)
    assert main(["config", "format", "pull"], transport=Server().transport) == 2
    assert list(outside.iterdir()) == []
