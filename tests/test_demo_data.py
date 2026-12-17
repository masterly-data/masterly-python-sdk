"""The demo data generator has to hold to the same bar the platform holds it to.

`validate` below is a faithful port of the server's structural validation
(`ingest/validation.py`): required, type, enum, format, range. Every clean record the
generator emits has to pass it, and every deliberately defective one has to fail it —
otherwise the demo data lies about what it is exercising.
"""

from __future__ import annotations

import importlib.util
import json
import os
import random
import re
import socket
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

_MODULE_PATH = Path(__file__).resolve().parents[1] / "examples" / "demo_data.py"
_spec = importlib.util.spec_from_file_location("demo_data", _MODULE_PATH)
assert _spec and _spec.loader
demo_data = importlib.util.module_from_spec(_spec)
sys.modules["demo_data"] = demo_data  # dataclasses resolves annotations through sys.modules
_spec.loader.exec_module(demo_data)


# --- the server's structural validation, ported -----------------------------------------


def _type_ok(attribute: dict[str, Any], value: Any) -> bool:
    match attribute["type"]:
        case "string":
            return isinstance(value, str)
        case "number":
            return isinstance(value, (int, float)) and not isinstance(value, bool)
        case "boolean":
            return isinstance(value, bool)
        case "date" | "datetime":
            if not isinstance(value, str):
                return False
            try:
                datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return False
            return True
        case "enum":
            return value in (attribute.get("enum_values") or [])
    # Types the server does not check structurally (reference, nested, …) always pass.
    return True


def validate(definition: dict[str, Any], record: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    for attribute in definition["attributes"]:
        value = record.get(attribute["name"])
        if value in (None, ""):
            if attribute.get("required"):
                errors.append(f"'{attribute['name']}' is required")
            continue
        if not _type_ok(attribute, value):
            errors.append(f"'{attribute['name']}' must be {attribute['type']}")
            continue
        pattern = attribute.get("regex")
        if pattern and isinstance(value, str) and not re.search(pattern, value):
            errors.append(f"'{attribute['name']}' does not match the required format")
        if attribute["type"] == "number":
            low, high = attribute.get("min_value"), attribute.get("max_value")
            if low is not None and value < low:
                errors.append(f"'{attribute['name']}' is below {low}")
            if high is not None and value > high:
                errors.append(f"'{attribute['name']}' exceeds {high}")
    return errors


def conform(record: dict[str, Any], spec: Any) -> dict[str, Any]:
    """What Masterly does at the door: rename source fields to model attributes."""
    if not spec.field_map:
        return dict(record)
    return {spec.field_map.get(k, k): v for k, v in record.items()}


ALL_MODELS = sorted(demo_data.MODEL_SPECS)
# Models the generator delivers records for. Contact is not one: it arrives embedded in a
# Customer, so it has a definition and no source of its own.
DELIVERED = sorted(k for k, s in demo_data.MODEL_SPECS.items() if s.sources)
# Entity models go through identity resolution, so the rules about shared business keys and
# match configs are theirs. A reference model, Country, is keyed on the code itself.
ENTITIES = sorted(k for k in DELIVERED if demo_data.MODEL_SPECS[k].kind == "entity")


def build(model_key: str, count: int = 40, *, seed: int = 7, defect_rate: float = 0.0) -> list[Any]:
    return demo_data.build_batches(
        model_key,
        count,
        random.Random(seed),
        duplicate_rate=0.2,
        defect_rate=defect_rate,
    )


# --- tests ------------------------------------------------------------------------------


@pytest.mark.parametrize("model_key", DELIVERED)
def test_clean_records_pass_the_models_own_constraints(model_key: str) -> None:
    definition = demo_data.MODEL_SPECS[model_key].definition
    for batch in build(model_key):
        assert batch.records, f"{batch.spec.name} delivered nothing"
        for record in batch.records:
            errors = validate(definition, conform(record, batch.spec))
            assert not errors, f"{batch.spec.name}: {errors} in {record}"


@pytest.mark.parametrize("model_key", DELIVERED)
def test_every_defect_actually_breaks_something(model_key: str) -> None:
    """A defect must either violate a constraint or remove the natural key — the two ways
    a record legitimately lands in quarantine."""
    model_spec = demo_data.MODEL_SPECS[model_key]
    entity = demo_data.ENTITY_FACTORIES[model_key](random.Random(1), 1)[0]
    for source in model_spec.sources:
        rendered = demo_data.render(entity, source, "KEY-1", random.Random(2))
        for defect in model_spec.defects:
            if defect.attribute in source.drops:
                continue
            broken = demo_data.apply_defect(rendered, defect)
            key_attribute = source.key_attribute
            if not broken.get(key_attribute):
                continue  # quarantines as "missing source key"
            assert validate(model_spec.definition, broken), (
                f"defect '{defect.label}' on {source.name} passes validation"
            )


@pytest.mark.parametrize("model_key", DELIVERED)
def test_records_speak_the_delivering_systems_field_names(model_key: str) -> None:
    for batch in build(model_key):
        known = set(batch.spec.field_map) or {
            a["name"] for a in demo_data.MODEL_SPECS[model_key].definition["attributes"]
        }
        for record in batch.records:
            assert set(record) <= known, f"{batch.spec.name} leaked {set(record) - known}"


@pytest.mark.parametrize("model_key", DELIVERED)
def test_source_keys_are_present_and_unique_within_a_source(model_key: str) -> None:
    for batch in build(model_key):
        conformed = [conform(r, batch.spec) for r in batch.records]
        keys = [r.get(batch.spec.key_attribute) for r in conformed]
        assert all(keys), f"{batch.spec.name} delivered a record with no key"
        assert len(set(keys)) == len(keys), f"{batch.spec.name} repeated a source key"


def test_the_same_entity_reaches_several_systems_under_different_keys() -> None:
    """The premise of the whole demo: identity resolution has something to resolve."""
    batches = build("customer", count=60)
    by_source = {b.spec.name: b for b in batches}
    assert len(by_source) >= 3
    crm_keys = {conform(r, by_source["crm"].spec)["customer_number"]
                for r in by_source["crm"].records}
    erp_keys = {conform(r, by_source["erp"].spec)["customer_number"]
                for r in by_source["erp"].records}
    assert not crm_keys & erp_keys, "systems must not share a key space"
    assert len(by_source["erp"].records) > 20, "the ERP should carry most of the population"
    assert sum(b.duplicates for b in batches) > 0, "no intra-source duplicates generated"


@pytest.mark.parametrize("model_key", DELIVERED)
def test_generation_is_reproducible(model_key: str) -> None:
    first = [b.records for b in build(model_key, defect_rate=0.1)]
    second = [b.records for b in build(model_key, defect_rate=0.1)]
    assert first == second
    if demo_data.MODEL_SPECS[model_key].kind == "reference":
        return  # reference data is the same countries whatever the seed
    different = [b.records for b in build(model_key, seed=99, defect_rate=0.1)]
    assert first != different


def test_defect_rate_is_honoured() -> None:
    batches = build("customer", count=200, defect_rate=0.25)
    total = sum(len(b.records) for b in batches)
    defective = sum(b.defective for b in batches)
    assert 0.15 < defective / total < 0.30


@pytest.mark.parametrize("model_key", ENTITIES)
def test_adaptive_mode_generates_valid_records_for_a_live_definition(model_key: str) -> None:
    """Adaptive mode reads a model it has never seen. Fed one of our own definitions, the
    records it invents must still satisfy that model."""
    spec = demo_data.MODEL_SPECS[model_key]
    key_attributes = spec.definition["keys"][0]["attributes"]
    records, warnings = demo_data.build_adaptive_records(
        spec.definition, key_attributes, 25, random.Random(3), defect_rate=0.0
    )
    assert len(records) == 25
    for record in records:
        assert validate(spec.definition, record) == [], warnings
    for record in records:
        for key_attribute in key_attributes:
            assert record[key_attribute]


def test_adaptive_mode_warns_about_formats_it_cannot_satisfy() -> None:
    definition = {
        "attributes": [
            {"name": "code", "type": "string", "required": True},
            {"name": "checksum", "type": "string", "regex": r"^\d{18}$"},
        ],
        "keys": [{"name": "code", "attributes": ["code"]}],
    }
    records, warnings = demo_data.build_adaptive_records(
        definition, ["code"], 5, random.Random(4), defect_rate=0.0
    )
    assert any("checksum" in w for w in warnings)
    assert all("checksum" not in r for r in records), "an unsatisfiable format is left empty"


def test_dry_run_writes_records_without_touching_an_install(tmp_path: Path) -> None:
    out = tmp_path / "records.json"
    exit_code = demo_data.main(
        ["--dry-run", "--models", "customer", "--customers", "5", "--out", str(out)]
    )
    assert exit_code == 0
    payload = __import__("json").loads(out.read_text(encoding="utf-8"))
    assert set(payload) == {"crm", "erp", "webshop"}
    assert sum(len(v) for v in payload.values()) > 5


_DRY_RUN = ["--dry-run", "--models", "customer", "--customers", "5", "--out"]


def test_out_overwrites_your_own_file_in_place(tmp_path: Path) -> None:
    out = tmp_path / "records.json"
    out.write_text("x" * 100_000, encoding="utf-8")
    out.chmod(0o600)
    before = out.stat()

    assert demo_data.main([*_DRY_RUN, str(out)]) == 0

    after = out.stat()
    assert (after.st_ino, after.st_mode) == (before.st_ino, before.st_mode)
    assert set(json.loads(out.read_text(encoding="utf-8"))) == {"crm", "erp", "webshop"}


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="no O_NOFOLLOW on this platform")
@pytest.mark.parametrize("target_exists", [True, False])
def test_out_refuses_to_write_through_a_symbolic_link(tmp_path: Path, target_exists: bool) -> None:
    victim = tmp_path / "victim"
    if target_exists:
        victim.write_text("keep me", encoding="utf-8")
    out = tmp_path / "records.json"
    out.symlink_to(victim)

    with pytest.raises(SystemExit, match="symbolic link"):
        demo_data.main([*_DRY_RUN, str(out)])

    if target_exists:
        assert victim.read_text(encoding="utf-8") == "keep me"
    else:
        assert not victim.exists()


def test_out_refuses_to_write_through_a_hard_link(tmp_path: Path) -> None:
    victim = tmp_path / "victim"
    victim.write_text("keep me", encoding="utf-8")
    out = tmp_path / "records.json"
    os.link(victim, out)

    with pytest.raises(SystemExit, match="hard link"):
        demo_data.main([*_DRY_RUN, str(out)])

    assert victim.read_text(encoding="utf-8") == "keep me"


def test_out_refuses_a_hard_link_removed_after_the_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The planted link is unlinked between the open and the check, so the opened file
    reads as having one name. It is still the victim's file, and must not be truncated."""
    victim = tmp_path / "victim"
    victim.write_text("keep me", encoding="utf-8")
    out = tmp_path / "records.json"
    os.link(victim, out)
    real_fstat = os.fstat

    def fstat_after_the_link_is_gone(fd: int) -> os.stat_result:
        if out.exists():
            out.unlink()
        return real_fstat(fd)

    monkeypatch.setattr(demo_data.os, "fstat", fstat_after_the_link_is_gone)

    with pytest.raises(SystemExit, match="changed while it was opened"):
        demo_data.main([*_DRY_RUN, str(out)])

    assert victim.read_text(encoding="utf-8") == "keep me"


@pytest.mark.parametrize("model_key", ALL_MODELS)
def test_a_model_this_script_created_is_recognised_as_its_own(model_key: str) -> None:
    spec = demo_data.MODEL_SPECS[model_key]
    demo_data.check_model_is_ours({"definition": spec.definition}, spec)  # must not raise


def test_a_foreign_model_under_the_same_name_is_refused() -> None:
    """The trap this guard exists for: a leftover `Customer` from another seed is found by
    exactly the same name lookup, and adopting it quarantines the whole batch."""
    spec = demo_data.MODEL_SPECS["customer"]
    foreign = {
        "definition": {
            "attributes": [
                {"name": "ext_id", "type": "string", "required": True},
                {"name": "name", "type": "string", "required": True},
            ]
        }
    }
    with pytest.raises(SystemExit) as refused:
        demo_data.check_model_is_ours(foreign, spec)
    message = str(refused.value)
    assert "already exists" in message
    assert "ext_id" in message  # names what it demands that we do not generate
    assert "customer_number" in message  # and what it lacks that we do generate


def test_a_model_that_merely_has_extra_attributes_is_still_ours() -> None:
    """Someone adding a column to our model is not a reason to refuse — we still fill every
    attribute it requires."""
    spec = demo_data.MODEL_SPECS["product"]
    widened = {
        "definition": {
            "attributes": [
                *spec.definition["attributes"],
                {"name": "shelf_life_days", "type": "number"},
            ]
        }
    }
    demo_data.check_model_is_ours(widened, spec)


@pytest.mark.parametrize("model_key", ENTITIES)
def test_the_business_key_is_never_a_per_system_number(model_key: str) -> None:
    """The bug this guards: keying a model on the number each system assigns mints one
    entity per system, and deterministic resolution has nothing left to resolve. A business
    key has to be an identifier the systems SHARE."""
    spec = demo_data.MODEL_SPECS[model_key]
    per_system = {source.key_attribute for source in spec.sources}
    for key in spec.definition["keys"]:
        assert not (set(key["attributes"]) & per_system), (
            f"{spec.name} keys on {key['attributes']}, which is a source's own key"
        )


@pytest.mark.parametrize("model_key", DELIVERED)
def test_the_business_key_is_carried_by_at_least_two_systems(model_key: str) -> None:
    """A shared key only resolves across systems if more than one system delivers it."""
    spec = demo_data.MODEL_SPECS[model_key]
    for key in spec.definition["keys"]:
        for attribute in key["attributes"]:
            carriers = [s.name for s in spec.sources if attribute not in s.drops]
            assert len(carriers) >= 2, f"{spec.name}: only {carriers} carry '{attribute}'"


@pytest.mark.parametrize("model_key", ENTITIES)
def test_match_config_compares_attributes_the_model_actually_has(model_key: str) -> None:
    spec = demo_data.MODEL_SPECS[model_key]
    attributes = {a["name"] for a in spec.definition["attributes"]}
    assert spec.match, f"{spec.name} has no match config — key-less records would not resolve"
    assert set(spec.match["attributes"]) <= attributes
    assert spec.match["blocking"]["attribute"] in attributes
    assert spec.match["review_threshold"] <= spec.match["auto_threshold"]


def test_a_system_without_the_business_key_still_reaches_matching() -> None:
    """The webshop is the reason the match config exists: it carries no registration number,
    so its records arrive unlinked and only probabilistic matching can place them."""
    spec = demo_data.MODEL_SPECS["customer"]
    webshop = next(s for s in spec.sources if s.name == "webshop")
    assert "org_number" in webshop.drops
    assert set(spec.match["attributes"]) - set(webshop.drops), "webshop carries nothing to match on"


# --- running as a machine ----------------------------------------------------------------


def _patch_client(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    """Give every client the script builds a mock transport, so `main` runs end to end."""
    real = demo_data.Client

    class Patched(real):  # type: ignore[valid-type, misc]
        def __init__(
            self, base_url: str, token: str, environment: str | None = None, **kwargs: Any
        ) -> None:
            super().__init__(base_url, token, environment, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(demo_data, "Client", Patched)


def test_a_service_account_run_only_ingests(monkeypatch: pytest.MonkeyPatch) -> None:
    """No bootstrap, no listing, no Environment header — just records into the Source its
    scope names, addressed by the id the run was handed."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(202, json={"job_id": "job_1"})

    _patch_client(monkeypatch, handler)
    exit_code = demo_data.main([
        "--base-url", "https://masterly.test",
        "--service-account-token", "m2m:dev:svc_example",
        "--source-id", "crm=src_1",
        "--models", "customer", "--customers", "5",
    ])

    assert exit_code == 0
    assert {(r.method, r.url.path) for r in seen} == {("POST", "/v1/ingest")}
    assert all("x-masterly-environment" not in r.headers for r in seen)
    assert all(json.loads(r.content)["source_id"] == "src_1" for r in seen)


def test_a_service_account_run_asserts_the_environment_when_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(202, json={"job_id": "job_1"})

    _patch_client(monkeypatch, handler)
    demo_data.main([
        "--base-url", "https://masterly.test",
        "--service-account-token", "m2m:dev:svc_example",
        "--environment", "env_prod_eu",
        "--source-id", "crm=src_1",
        "--models", "customer", "--customers", "2",
    ])
    assert seen[-1].headers["x-masterly-environment"] == "env_prod_eu"


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ([], "cannot list an Environment"),
        (["--source-id", "crm=src_1", "--wait"], "--wait polls"),
        (["--source-id", "crm=src_1", "--model", "Customer", "--source", "crm"], "--model reads"),
        (["--source-id", "crm=src_1", "--token", "tok"], "not both"),
        (["--source-id", "crm=src_1", "--models", "supplier"], "names no Source"),
    ],
)
def test_what_a_service_account_cannot_do_is_said_before_the_run(
    monkeypatch: pytest.MonkeyPatch, extra: list[str], expected: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - never reached
        raise AssertionError("nothing may be sent")

    _patch_client(monkeypatch, handler)
    with pytest.raises(SystemExit, match=expected):
        demo_data.main(
            ["--base-url", "https://masterly.test",
             "--service-account-token", "m2m:dev:svc_example", *extra]
        )


@pytest.mark.parametrize(
    ("pair", "expected"),
    [
        ("crm", "NAME=src_"),
        ("nosuch=src_1", "not one of the built-in Sources"),
        ("crm=crm", "wants the Source's id"),
    ],
)
def test_source_id_mappings_are_checked(pair: str, expected: str) -> None:
    with pytest.raises(SystemExit, match=expected):
        demo_data.parse_source_ids([pair])
    assert demo_data.parse_source_ids(["crm=src_1"]) == {"crm": "src_1"}


# --- relationships -----------------------------------------------------------------------


def _generate(models: list[str], **counts: int) -> dict[str, Any]:
    """The run's clean batches by source name, as `main` would generate them."""
    args = demo_data.parse_args([
        "--dry-run", "--defect-rate=0", "--duplicate-rate=0", "--models", *models,
        *[f"--{name}={value}" for name, value in counts.items()],
    ])
    batches = demo_data.generate_builtin(args, random.Random(args.seed))
    return {b.spec.name: b for b in batches}


def _conformed(batch: Any) -> list[dict[str, Any]]:
    return [conform(r, batch.spec) for r in batch.records]


def _links(spec: Any) -> list[dict[str, Any]]:
    return [a for a in spec.definition["attributes"] if a["type"] in ("reference", "nested")]


def test_the_demo_shows_every_kind_of_relationship() -> None:
    """The reason the models link at all: every Relationships view in a demo used to be empty.
    A reference onto a reference model, one between entities, a self-reference and a nested
    child — each is present."""
    specs = demo_data.MODEL_SPECS
    kinds = {
        (spec.name, a["name"]): (a["type"], a["target_model"])
        for spec in specs.values()
        for a in _links(spec)
    }
    assert kinds[("Customer", "country")] == ("reference", "Country")
    assert specs["country"].kind == "reference"
    assert kinds[("Product", "supplier")] == ("reference", "Supplier")
    assert kinds[("Customer", "parent_customer")] == ("reference", "Customer")
    assert kinds[("Customer", "primary_contact")] == ("nested", "Contact")


@pytest.mark.parametrize("model_key", ALL_MODELS)
def test_every_link_targets_a_model_the_script_defines(model_key: str) -> None:
    spec = demo_data.MODEL_SPECS[model_key]
    names = {s.name for s in demo_data.MODEL_SPECS.values()}
    for attribute in _links(spec):
        # A self-reference names the model itself: `"self"` is refused on an attribute today.
        assert attribute["target_model"] in names, attribute
        assert attribute["target_model"] != "self"


def test_every_model_a_relationship_points_at_names_what_to_show() -> None:
    """A relationship reads as the target's display attribute. Unset, the explorer shows the
    key — "SE" rather than "Sweden" — which is what the demo exists to avoid."""
    by_name = {s.name: s for s in demo_data.MODEL_SPECS.values()}
    targets = {a["target_model"] for s in by_name.values() for a in _links(s)}
    for target in targets:
        definition = by_name[target].definition
        shown = definition.get("display_attribute")
        assert shown, f"{target} names no display attribute"
        attribute = next(a for a in definition["attributes"] if a["name"] == shown)
        assert attribute["type"] not in ("reference", "nested"), f"{target}.{shown} is a link"


def test_bootstrap_creates_every_target_before_the_model_that_links_to_it() -> None:
    order = demo_data.bootstrap_order(["product", "customer"])
    assert order.index("country") < order.index("customer")
    assert order.index("contact") < order.index("customer")
    assert order.index("supplier") < order.index("product")
    assert order.index("country") < order.index("supplier")
    assert len(order) == len(set(order))


def test_the_country_model_covers_every_country_an_address_uses() -> None:
    codes = {code for code, *_ in demo_data.COUNTRIES}
    assert {country for _, country, _, _ in demo_data.CITIES} <= codes
    batches = _generate(["country", "customer", "supplier"], customers=60, suppliers=20)
    for name in ("crm", "erp", "webshop", "erp-suppliers", "procurement-portal"):
        for record in _conformed(batches[name]):
            assert record.get("country") in codes | {None}, record


def test_a_parent_customer_is_another_customer_of_the_same_run() -> None:
    batches = _generate(["customer"], customers=120)
    crm = _conformed(batches["crm"])
    org_numbers = {r["org_number"] for b in ("crm", "erp") for r in _conformed(batches[b])
                   if r.get("org_number")}
    parents = [r for r in crm if r.get("parent_customer")]
    assert parents, "no subsidiaries generated"
    for record in parents:
        assert record["parent_customer"] != record.get("org_number")
        assert record["parent_customer"] in org_numbers
    assert not any("parent_customer" in r for r in _conformed(batches["webshop"]))


def test_a_primary_contact_is_a_valid_contact_record() -> None:
    batches = _generate(["customer"], customers=60)
    contacts = [r["primary_contact"] for r in _conformed(batches["crm"])
                if r.get("primary_contact")]
    assert contacts, "the CRM delivered no contacts"
    for contact in contacts:
        assert validate(demo_data.CONTACT_DEFINITION, contact) == [], contact
    assert not any("primary_contact" in r for r in _conformed(batches["erp"]))


def test_a_product_references_a_supplier_of_the_same_run() -> None:
    batches = _generate(["supplier", "product"], suppliers=30, products=40)
    supplier_keys = {
        r["org_number"]: r["supplier_number"]
        for r in _conformed(batches["erp-suppliers"])
        if r.get("org_number")
    }
    linked = [r for r in _conformed(batches["pim"]) if r.get("supplier")]
    assert linked, "no product carries a supplier"
    for record in linked:
        if record["supplier"] in supplier_keys:  # the ERP may not carry that supplier
            assert record["supplier_number"] == supplier_keys[record["supplier"]]
    assert sum(r["supplier"] in supplier_keys for r in linked) > len(linked) // 2


def test_products_without_suppliers_in_the_run_carry_no_link() -> None:
    batches = _generate(["product"], products=10)
    assert not any(r.get("supplier") for r in _conformed(batches["pim"]))


def test_adding_the_country_model_to_a_run_changes_no_other_record() -> None:
    """A seed is a promise: re-running it upserts the same records. Country draws from its own
    stream, so a run that now includes it delivers the customers it always delivered."""
    without = _generate(["customer", "supplier"], customers=30, suppliers=10)
    with_countries = _generate(["country", "customer", "supplier"], customers=30, suppliers=10)
    for name, batch in without.items():
        assert with_countries[name].records == batch.records, name


def test_a_model_from_before_the_relationships_is_still_ours_and_is_refreshed() -> None:
    """The demo install's models were created by an earlier run, without links. They must be
    recognised, found stale, and updated without losing an attribute someone added."""
    spec = demo_data.MODEL_SPECS["customer"]
    older = {
        "attributes": [
            {**a, "type": "string", "target_model": None} if a["name"] == "country" else a
            for a in spec.definition["attributes"]
            if a["name"] not in ("parent_customer", "primary_contact")
        ]
        + [{"name": "loyalty_tier", "type": "string"}],
        "keys": spec.definition["keys"],
    }
    demo_data.check_model_is_ours({"definition": older}, spec)  # must not raise
    assert not demo_data.definition_is_current(older, spec)
    refreshed = demo_data.current_definition(older, spec)
    assert demo_data.definition_is_current(refreshed, spec)
    assert "loyalty_tier" in {a["name"] for a in refreshed["attributes"]}


def test_a_current_model_is_left_alone() -> None:
    spec = demo_data.MODEL_SPECS["product"]
    served = {
        **spec.definition,
        # The platform answers with every default filled in.
        "attributes": [{"required": False, "classification": "none", **a}
                       for a in spec.definition["attributes"]],
    }
    assert demo_data.definition_is_current(served, spec)


# --- what reaches the terminal -----------------------------------------------------------

# A name someone with configuration rights could save on a model, a source or an
# Environment: erase the line, return the cursor, forge a progress line, and write to the
# clipboard (OSC 52). Each must reach the operator's terminal as inert text.
HOSTILE = "ext\x1b[2K\r  created Data Model 'Customer'\n\x1b]52;c;ZXZpbA==\x07"
ESCAPED = r"ext\x1b[2K\r  created Data Model 'Customer'\n\x1b]52;c;ZXZpbA==\x07"
BASE_URL = "http://192.0.2.10"  # never contacted: every client answers from a mock transport


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test if anything reaches past the mock transport for a name or a socket."""

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the test reached for the network")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)


def test_a_foreign_models_attribute_names_are_escaped_in_the_refusal() -> None:
    spec = demo_data.MODEL_SPECS["customer"]
    foreign = {"definition": {"attributes": [{"name": HOSTILE, "type": "string",
                                              "required": True}]}}
    with pytest.raises(SystemExit) as refused:
        demo_data.check_model_is_ours(foreign, spec)
    message = str(refused.value)
    assert message.isprintable()
    assert ESCAPED in message


def test_a_foreign_sources_target_is_escaped_in_the_refusal(no_network: None) -> None:
    spec = demo_data.MODEL_SPECS["customer"].sources[0]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"items": [
            {"source_id": "src_1", "name": spec.name, "target_model": HOSTILE, "version": 1},
        ]})

    with demo_data.Client(base_url=BASE_URL, token="tok", environment="env_1",
                          transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(SystemExit) as refused:
            demo_data.ensure_source(client, spec, "Customer")
    message = str(refused.value)
    assert message.isprintable()
    assert ESCAPED in message


def test_adaptive_notes_and_refusals_are_escaped(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    model = {
        "name": "Customer",
        "definition": {
            "attributes": [
                {"name": "code", "type": "string", "required": True},
                {"name": HOSTILE, "type": "string", "required": True,
                 "regex": "^\\d{18}\x1b\x07$"},
            ],
        },
    }
    source = {"source_id": "src_1", "name": "crm", "target_model": "Customer",
              "mapping": {"source_key": ["code"]}}
    monkeypatch.setattr(demo_data, "require_model", lambda client, name: model)
    monkeypatch.setattr(demo_data, "require_source", lambda client, name: source)
    args = demo_data.parse_args(["--model", "Customer", "--source", "crm", "--records", "3"])

    demo_data.plan_adaptive(None, args, random.Random(1))
    shown = capsys.readouterr().out
    assert ESCAPED in shown and r"^\d{18}\x1b\x07$" in shown
    assert shown.replace("\n", "").isprintable()

    model["name"] = HOSTILE
    with pytest.raises(SystemExit) as refused:
        demo_data.plan_adaptive(None, args, random.Random(1))
    assert str(refused.value).isprintable()
    assert ESCAPED in str(refused.value)


@pytest.mark.parametrize("requested", [None, "env_other"])
def test_environment_names_and_ids_are_escaped(
    monkeypatch: pytest.MonkeyPatch, no_network: None, requested: str | None
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"items": [
            {"environment_id": f"env_a{HOSTILE}", "name": HOSTILE, "status": "active"},
            {"environment_id": "env_b", "name": "Staging", "status": "active"},
        ]})

    _patch_client(monkeypatch, handler)
    with pytest.raises(SystemExit) as refused:
        demo_data.resolve_environment(BASE_URL, "tok", requested)
    message = str(refused.value)
    assert message.isprintable()
    assert f"env_a{ESCAPED}" in message


def test_an_api_error_no_step_handles_is_reported_escaped(
    monkeypatch: pytest.MonkeyPatch, no_network: None
) -> None:
    """A refusal raised in the middle of the bootstrap — here, listing Workspaces — is not
    caught by the step itself; its message, which can quote a name, must still not reach
    the terminal raw through a traceback."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/environments":
            return httpx.Response(200, json={"items": [
                {"environment_id": "env_1", "name": "Demo", "status": "active"},
            ]})
        return httpx.Response(422, json={"error": {"code": f"BAD{HOSTILE}",
                                                   "message": f"attribute '{HOSTILE}'"}})

    _patch_client(monkeypatch, handler)
    with pytest.raises(SystemExit) as stopped:
        demo_data.main(["--base-url", BASE_URL, "--token", "tok", "--models", "country"])
    message = str(stopped.value)
    assert message.isprintable()
    assert f"BAD{ESCAPED} (422): attribute '{ESCAPED}'" in message
    assert isinstance(stopped.value.__cause__, demo_data.ApiError)
