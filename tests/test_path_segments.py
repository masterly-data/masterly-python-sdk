"""Every id or name the caller passes outside ``client.sources`` travels as one path segment
too: a Data Model, Environment, data product, job, pending change or workflow key carrying
``/``, ``..``, ``?``, ``#`` or ``:`` stays inside its own segment, and a value that is no
segment at all (empty, ``.`` or ``..``) is refused before anything is sent. The Sources'
own ids are covered in ``test_source_path_ids.py``."""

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


def test_a_crafted_data_model_id_stays_inside_its_segment() -> None:
    seen: list[httpx.Request] = []
    client = _client(_recording(seen, {"model_id": "dm_a"}))
    model = "dm_a/../../sources/src_victim:delete#"
    segment = b"dm_a%2F..%2F..%2Fsources%2Fsrc_victim%3Adelete%23"

    client.data_models.get(model)
    client.data_models.update(model, if_match=3, description="d")
    client.data_models.publish(model)

    # the name lookup lists the models first, even for an id; that listing is not addressed
    addressed = [r for r in seen if r.url.raw_path != b"/v1/data-models?limit=200"]
    assert [(r.method, r.url.raw_path) for r in addressed] == [
        ("GET", b"/v1/data-models/" + segment),
        ("PATCH", b"/v1/data-models/" + segment),
        ("POST", b"/v1/data-models/" + segment + b":publish"),
    ]


def test_a_crafted_promotion_target_stays_inside_its_segment() -> None:
    seen: list[httpx.Request] = []
    _client(_recording(seen, {"diff": {}})).config.promote("env_a/../env_b?x=1#", source="env_c")
    assert [(r.method, r.url.raw_path) for r in seen] == [
        ("POST", b"/v1/environments/env_a%2F..%2Fenv_b%3Fx%3D1%23/config:promote-from"),
    ]


def test_a_crafted_data_product_id_stays_inside_its_segment() -> None:
    seen: list[httpx.Request] = []
    client = _client(_recording(seen, {"items": [], "next_cursor": None}))
    product = "dp_a/../../data-models/dm_b:publish?"
    segment = b"dp_a%2F..%2F..%2Fdata-models%2Fdm_b%3Apublish%3F"

    list(client.products.read(product))
    list(client.products.read(product, filters={"country": "SE"}))
    list(client.products.changes(product))

    assert [(r.method, r.url.raw_path.partition(b"?")[0]) for r in seen] == [
        ("GET", b"/v1/consume/products/" + segment),
        ("POST", b"/v1/consume/products/" + segment + b":read"),
        ("GET", b"/v1/consume/products/" + segment + b"/changes"),
    ]


def test_crafted_job_pending_change_and_workflow_ids_stay_inside_their_segment() -> None:
    seen: list[httpx.Request] = []
    client = _client(_recording(seen, {"status": "succeeded", "results": []}))

    client.jobs.get("job_1/../../sources/src_victim:delete#")
    client.pending_changes.get("pc_1/../x?")
    client.workflows.get("supplier/../x#")
    client.workflows.start("supplier/../x:start?", ["rec_1"])

    assert [(r.method, r.url.raw_path) for r in seen] == [
        ("GET", b"/v1/jobs/job_1%2F..%2F..%2Fsources%2Fsrc_victim%3Adelete%23"),
        ("GET", b"/v1/pending-changes/pc_1%2F..%2Fx%3F"),
        ("GET", b"/v1/workflows/supplier%2F..%2Fx%23"),
        ("POST", b"/v1/workflows/supplier%2F..%2Fx%3Astart%3F:start"),
    ]


@pytest.mark.parametrize("bad", ["", ".", ".."])
def test_an_id_that_is_not_one_segment_is_refused_before_anything_is_sent(bad: str) -> None:
    client = _client(_never)
    with pytest.raises(ValueError, match="is not a valid job_id"):
        client.jobs.get(bad)
    with pytest.raises(ValueError, match="is not a valid job_id"):
        client.jobs.wait(bad)
    with pytest.raises(ValueError, match="is not a valid pending_change_id"):
        client.pending_changes.get(bad)
    with pytest.raises(ValueError, match="is not a valid workflow key"):
        client.workflows.get(bad)
    with pytest.raises(ValueError, match="is not a valid workflow key"):
        client.workflows.start(bad, ["rec_1"])
    with pytest.raises(ValueError, match="is not a valid environment id"):
        client.config.promote(bad, source="env_c")


@pytest.mark.parametrize("bad", [".", ".."])
def test_a_target_model_that_is_not_one_segment_is_refused_before_anything_is_sent(
    bad: str,
) -> None:
    """``targets/..`` resolves to the Source itself, so an update or removal of that target
    would have been a ``PATCH`` or ``DELETE`` of the Source."""
    targets = _client(_never).sources.targets
    with pytest.raises(ValueError, match="is not a valid model name"):
        targets.get("src_a", bad)
    with pytest.raises(ValueError, match="is not a valid model name"):
        targets.update("src_a", bad, mapping={"source_key": "id"}, if_match=1)
    with pytest.raises(ValueError, match="is not a valid model name"):
        targets.remove("src_a", bad, if_match=1)
