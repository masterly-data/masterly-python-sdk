#!/usr/bin/env python3
"""Author a record and tell an applied write from one a change gate holds for approval.

Where a customer has configured a change gate on a model, ``POST /v1/records`` may answer
``202`` with ``status: pending_approval`` instead of applying, and a second change to the same
cell is refused ``409 CHANGE_PENDING`` until the first is decided. A gate in review mode applies
the write at once and names the workflow instance that may still reject it. Where no gate is
configured, the write applies and this script simply says so.

    # from this checkout: uv run examples/held_writes.py …
    # anywhere else:      uv run --with 'masterly>=0.9.0' held_writes.py …
    # the session token is read from MASTERLY_TOKEN, and the record's values from standard
    # input as JSON: a command line is visible to every user on the host, so keep both off it
    uv run examples/held_writes.py --base-url http://localhost:8001 \
        --environment env_prod_eu --model Supplier < record.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

from masterly import ChangePending, Client, WriteResult


def author(client: Client, model: str, values: dict[str, Any]) -> str:
    """Write one record and say what became of it: ``applied``, ``under_review``, ``held`` or
    ``waiting``."""
    try:
        body = client.request(
            "POST",
            "/v1/records",
            if_none_match=True,
            json={"model_name": model, "values": values},
        )
    except ChangePending as waiting:
        # A change to one of these cells is already waiting for approval. It names that change,
        # never its values; retry once it is decided.
        print(f"a change to these cells is already waiting: {waiting.pending_change_id}")
        return "waiting"
    result = WriteResult.of(body)
    if result.under_review:
        # The change applied, but a review-mode gate's workflow instance may still reject it.
        print(f"applied, under review by instance {result.workflow_instance_id}")
        return "under_review"
    if not result.held:
        print("applied")
        return "applied"
    # Nothing has applied yet. Keep the ids: the pending change says what was proposed, and
    # the workflow instance decides it.
    assert result.pending_change_id is not None  # a held result always names its change
    change = client.pending_changes.get(result.pending_change_id)
    workflows = [w["key"] for w in client.workflows.list(model=model)]
    print(
        f"held for approval as {result.pending_change_id} "
        f"(instance {result.workflow_instance_id}, change {change['status']}, "
        f"gated by {', '.join(workflows) or 'a workflow'})"
    )
    return "held"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--base-url", required=True)
    parser.add_argument(
        "--token",
        default=os.environ.get("MASTERLY_TOKEN"),
        help="a session token (env: MASTERLY_TOKEN). Prefer the variable: other users on the "
        "host can read a command line",
    )
    parser.add_argument("--environment", required=True)
    parser.add_argument("--model", required=True)
    # Still recognised, only so that it can be refused without argparse repeating the value.
    parser.add_argument("--values", help=argparse.SUPPRESS)
    parser.epilog = (
        "The record's values are read from standard input as a JSON object. A record holds "
        "customer data, and a command line is visible to every user on the host."
    )
    args = parser.parse_args(argv)
    if args.values is not None:
        parser.error("--values is not accepted: pipe the record's values to standard input")
    if not args.token:
        parser.error("set MASTERLY_TOKEN to a session token")
    values = read_values(parser)
    with Client(args.base_url, args.token, args.environment) as client:
        author(client, args.model, values)
    return 0


def read_values(parser: argparse.ArgumentParser) -> dict[str, Any]:
    """Read the record's values from standard input. An error never quotes them."""
    if sys.stdin.isatty():
        parser.error("pipe the record's values to standard input as a JSON object")
    try:
        values = json.load(sys.stdin)
    except json.JSONDecodeError as error:
        # The message names a line and column, never the text around them.
        parser.error(f"standard input is not JSON: {error.msg} at line {error.lineno}")
    if not isinstance(values, dict):
        parser.error("standard input must be a JSON object of the record's values")
    return values


if __name__ == "__main__":
    raise SystemExit(main())
