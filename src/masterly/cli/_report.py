"""How a lint report is printed: as text, as JSON or as SARIF 2.1.0.

The JSON shape is a contract scripts read: ``format`` (``release`` and ``source``), ``checked``
(``offline`` or ``remote``), ``not_checked``, ``errors``, ``warnings`` and ``issues``, each with
``path``, ``line`` (or null), ``severity``, ``code``, ``message`` and ``explain`` (or null).
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import quote

from masterly import __version__
from masterly.cli._engine import _printable, _quote_path
from masterly.cli._lint import Issue

_SARIF_SCHEMA = "https://json.schemastore.org/sarif-2.1.0.json"
_DOCUMENTATION = "https://masterlydata.com/docs/reference/gitops-repository/"


@dataclass(frozen=True)
class Report:
    issues: tuple[Issue, ...]
    files: int
    checked: str
    release: str
    source: str
    codes: dict[str, str]
    not_checked: tuple[str, ...] = ()

    @property
    def errors(self) -> int:
        return sum(issue.severity == "error" for issue in self.issues)

    @property
    def warnings(self) -> int:
        return len(self.issues) - self.errors

    @property
    def exit_code(self) -> int:
        return 1 if self.errors else 0

    def render(self, style: str) -> str:
        if style == "json":
            return json.dumps(self._json(), indent=2, ensure_ascii=False)
        if style == "sarif":
            return json.dumps(self._sarif(), indent=2, ensure_ascii=False)
        return self._text()

    def _text(self) -> str:
        lines: list[str] = []
        for issue in self.issues:
            place = _quote_path(issue.path) + (f":{issue.line}" if issue.line else "")
            lines.append(f"{place}: {issue.severity} {issue.code}: {_printable(issue.message)}")
            if issue.explain is not None and issue.severity == "error":
                lines.append(f"    {_printable(issue.explain)}")
        if lines:
            lines.append("")
        lines.append(
            f"{_count(self.files, 'file')} checked: {_count(self.errors, 'error')}, "
            f"{_count(self.warnings, 'warning')}."
        )
        lines.append(f"Checked against {self._against()}.")
        if self.not_checked:
            lines.append(f"Not checked offline: {'; '.join(self.not_checked)}.")
            lines.append(
                "`masterly config lint --remote` checks these too. If the Environment runs a "
                "newer release than this format, `masterly config format pull` fetches its own."
            )
        return "\n".join(lines)

    def _against(self) -> str:
        if self.checked == "remote":
            return self.source
        return f"the config format of release {self.release} ({self.source})"

    def _json(self) -> dict[str, Any]:
        return {
            "checked": self.checked,
            "format": {"release": self.release or None, "source": self.source},
            "not_checked": list(self.not_checked),
            "files": self.files,
            "errors": self.errors,
            "warnings": self.warnings,
            "issues": [asdict(issue) for issue in self.issues],
        }

    def _sarif(self) -> dict[str, Any]:
        used = sorted({issue.code for issue in self.issues})
        about = [f"Checked against {self._against()}."]
        if self.not_checked:
            about.append(f"Not checked offline: {'; '.join(self.not_checked)}.")
        return {
            "$schema": _SARIF_SCHEMA,
            "version": "2.1.0",
            "runs": [
                {
                    "tool": {
                        "driver": {
                            "name": "masterly config lint",
                            "version": __version__,
                            "informationUri": _DOCUMENTATION,
                            "rules": [
                                {
                                    "id": code,
                                    "shortDescription": {"text": self.codes.get(code, code)},
                                }
                                for code in used
                            ],
                        }
                    },
                    "invocations": [
                        {
                            "executionSuccessful": True,
                            "toolExecutionNotifications": [
                                {"level": "note", "message": {"text": text}} for text in about
                            ],
                        }
                    ],
                    "results": [_sarif_result(issue, used) for issue in self.issues],
                }
            ],
        }


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _sarif_result(issue: Issue, rules: list[str]) -> dict[str, Any]:
    place: dict[str, Any] = {"artifactLocation": {"uri": quote(issue.path)}}
    if issue.line:
        place["region"] = {"startLine": issue.line}
    text = issue.message + (f" (see `{issue.explain}`)" if issue.explain else "")
    return {
        "ruleId": issue.code,
        "ruleIndex": rules.index(issue.code),
        "level": issue.severity,
        "message": {"text": text},
        "locations": [{"physicalLocation": place}],
    }
