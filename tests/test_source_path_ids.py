"""Ids the caller passes travel as one path segment each: a Source id, record id or load id
carrying ``/``, ``..``, ``?``, ``#`` or ``:`` stays inside its own segment and cannot move the
request to another route, such as a Source's ``:delete``."""

from __future__ import annotations

import socket
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest

from masterly import Client


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Every request goes to the mock transport: a name lookup or a socket connect fails the
    test."""
    touched: list[str] = []

    def refuse(what: str) -> Callable[..., Any]:
        def stub(*args: Any, **kwargs: Any) -> Any:
            touched.append(what)
            raise AssertionError(f"unexpected {what}")

        return stub

    monkeypatch.setattr(socket, "getaddrinfo", refuse("name lookup"))
    monkeypatch.setattr(socket, "gethostbyname", refuse("name lookup"))
    monkeypatch.setattr(socket.socket, "connect", refuse("connect"))
    yield touched
    assert touched == []


def _client(handler: Callable[[httpx.Request], httpx.Response]) -> Client:
    return Client(
        base_url="https://192.0.2.10",
        token="tok",
        environment="env_test",
        transport=httpx.MockTransport(handler),
    )


def _recording(seen: list[httpx.Request], body: dict[str, Any]) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=body)

    return handler


def _never(request: httpx.Request) -> httpx.Response:  # pragma: no cover - never reached
    raise AssertionError(f"the request must not be sent: {request.method} {request.url}")


@pytest.mark.parametrize(
    ("record_id", "segment"),
    [
        ("../../src_victim:delete?", "..%2F..%2Fsrc_victim%3Adelete%3F"),
        ("rec_1/../../../src_victim:delete#", "rec_1%2F..%2F..%2F..%2Fsrc_victim%3Adelete%23"),
        ("rec_1#", "rec_1%23"),
        ("rec_1?force=1", "rec_1%3Fforce%3D1"),
    ],
)
def test_restore_keeps_a_crafted_record_id_inside_its_segment(record_id: str, segment: str) -> None:
    seen: list[httpx.Request] = []
    _client(_recording(seen, {"job_id": "job_9"})).sources.restore("src_a", record_id)
    assert len(seen) == 1
    assert seen[0].method == "POST"
    assert seen[0].url.raw_path == f"/v1/sources/src_a/records/{segment}:restore".encode()
    assert seen[0].url.query == b""


@pytest.mark.parametrize(
    ("source", "segment"),
    [
        ("src_victim:delete#", "src_victim%3Adelete%23"),
        ("src_a/../src_victim:delete?", "src_a%2F..%2Fsrc_victim%3Adelete%3F"),
    ],
)
def test_a_crafted_source_id_stays_inside_its_segment(source: str, segment: str) -> None:
    seen: list[httpx.Request] = []
    client = _client(_recording(seen, {"job_id": "job_9", "status": "completed", "items": []}))

    client.sources.restore(source, "rec_1")
    list(client.sources.history(source, "rec_1"))
    client.sources.get_load(source, "load_1")
    client.sources.deactivate(source)

    assert [(r.method, r.url.raw_path.partition(b"?")[0]) for r in seen] == [
        ("POST", f"/v1/sources/{segment}/records/rec_1:restore".encode()),
        ("GET", f"/v1/sources/{segment}/records/rec_1/history".encode()),
        ("GET", f"/v1/sources/{segment}/loads/load_1".encode()),
        ("POST", f"/v1/sources/{segment}:deactivate".encode()),
    ]
    assert [dict(r.url.params) for r in seen] == [{}, {"limit": "200"}, {}, {}]


def test_history_and_get_load_keep_crafted_ids_inside_their_segment() -> None:
    seen: list[httpx.Request] = []
    client = _client(_recording(seen, {"status": "completed", "items": []}))

    list(client.sources.history("src_a", "../../../data-products#"))
    client.sources.get_load("src_a", "../../src_victim:delete?")

    assert [r.url.raw_path for r in seen] == [
        b"/v1/sources/src_a/records/..%2F..%2F..%2Fdata-products%23/history?limit=200",
        b"/v1/sources/src_a/loads/..%2F..%2Fsrc_victim%3Adelete%3F",
    ]


def test_a_full_load_keeps_a_crafted_source_id_inside_its_segment() -> None:
    seen: list[httpx.Request] = []
    client = _client(_recording(seen, {"load_id": "load_1"}))

    with pytest.raises(ValueError, match="at least one record"):
        with client.sources.full_load("src_victim:delete#"):
            pass  # nothing sent, so the load is abandoned

    assert [(r.method, r.url.raw_path) for r in seen] == [
        ("POST", b"/v1/sources/src_victim%3Adelete%23/loads"),
        ("POST", b"/v1/sources/src_victim%3Adelete%23/loads/load_1:abandon"),
    ]


def test_a_full_load_encodes_the_load_id_the_server_issued() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/v1/ingest":
            return httpx.Response(202, json={"job_id": "job_1"})
        return httpx.Response(200, json={"load_id": "load/../1?x", "status": "completed"})

    with _client(handler).sources.full_load("src_a") as load:
        load.send([{"id": "1"}])

    assert [(r.method, r.url.raw_path) for r in seen] == [
        ("POST", b"/v1/sources/src_a/loads"),
        ("POST", b"/v1/ingest"),
        ("POST", b"/v1/sources/src_a/loads/load%2F..%2F1%3Fx:complete"),
        ("GET", b"/v1/sources/src_a/loads/load%2F..%2F1%3Fx"),
    ]


@pytest.mark.parametrize("bad", ["", ".", ".."])
def test_an_id_that_is_not_one_segment_is_refused_before_anything_is_sent(bad: str) -> None:
    sources = _client(_never).sources
    with pytest.raises(ValueError, match="is not a valid record_id"):
        sources.restore("src_a", bad)
    with pytest.raises(ValueError, match="is not a valid record_id"):
        sources.history("src_a", bad)
    with pytest.raises(ValueError, match="is not a valid load_id"):
        sources.get_load("src_a", bad)
    with pytest.raises(ValueError, match="is not a valid load_id"):
        sources.wait_for_load("ERP", bad)  # a name: refused before it is looked up
