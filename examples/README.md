# Demo data generator

[`demo_data.py`](demo_data.py) fills a Masterly Environment with realistic master data —
customers, suppliers and products as they would actually arrive from a CRM, an ERP and a
webshop. Use it to demo the product, to have something to click through while building a
feature, or to load-test an install.

```bash
# bootstrap + generate + ingest against a local install on the dev identity binding
uv run examples/demo_data.py \
    --base-url http://localhost:8001 \
    --dev-login you@example.com \
    --environment env_prod_eu \
    --wait
```

From this checkout, `uv run` picks up the project's own `masterly`. Anywhere else, bring the
client along: `uv run --with 'masterly>=0.2.0' demo_data.py …`, or `pip install masterly`
and `python demo_data.py …`. It needs **0.2.0 or later** — that is the release that carries
the configuration surface it bootstraps with.

The script itself is thin: `client.workspaces`, `client.domains`, `client.data_models` and
`client.sources` build the configuration, `client.sources.ingest` delivers the records. The
only raw HTTP left in it is the pair of calls that happen before a connection exists —
minting a token and asking which Environments you may use.

## What it creates

Against an empty Environment the script is self-sufficient: it creates a Workspace, a
Domain, five published Data Models, and one Source per originating system. Every step is
find-or-create, so running it twice changes nothing about the configuration.

Find-or-create matches on name, and a name is not proof of identity: an Environment can
already hold someone else's `Customer`. So before delivering into a model or source it
found rather than created, the script checks that it is the one it defines — same
attributes, same target model, same natural key — and stops with an explanation instead of
ingesting a batch that would quarantine wholesale. Use a clean Environment, remove the
stale object, or generate for the existing model on its own terms with `--model`.

| Data Model | Kind | Sources | Field names on the wire |
|---|---|---|---|
| Country | reference | `iso-countries`, `erp-countries` | passthrough and SAP-style |
| Contact | entity | none: embedded in a Customer | — |
| Customer | entity | `crm`, `erp`, `webshop` | Salesforce-style, SAP-style, and passthrough |
| Supplier | entity | `erp-suppliers`, `procurement-portal` | SAP-style and portal-style |
| Product | entity | `pim`, `erp-products` | PIM-style and SAP-style |

Each Source carries the field map that conforms its own vocabulary to the model
(`Account_Name`, `NAME1` and `name` all land in `name`), and declares its natural key.
`webshop` is deliberately left as passthrough, so both mapping styles are represented.

### Relationships

The models link to each other, so the Relationships tab, the Data explorer's relationship
columns, a record's related records and the catalog's model map all have something to show.
A relationship in Masterly is an attribute: a `reference` holds the business-key value of a
record in its target model, and a `nested` attribute embeds the child record itself.

| From | Attribute | To | What it shows |
|---|---|---|---|
| Customer, Supplier | `country` | Country | Many to one, onto a reference model |
| Product | `supplier` | Supplier | Many to one, between two entity models |
| Customer | `parent_customer` | Customer | A self-reference: a subsidiary's parent company |
| Customer | `primary_contact` | Contact | Nested: the contact record, embedded |

Each reference holds a key that exists in the same run: a country's ISO code, a supplier's
or a parent company's registration number. Every target model names a **display
attribute** (`name`), so a relationship reads as "Sweden" or "Nordwind Logistik AB" rather
than as the key.

A model links only to models that exist, so `--models customer` still creates Country and
Contact, and delivers records to Customer alone. Products link to suppliers only when the
same run generates suppliers. The links draw from their own random streams, so a `--seed`
still produces exactly the companies, drift and defects it did before the models had them.

A model created by an earlier run of the script, before it had relationships, is brought up
to date: the definition is updated, keeping any attribute someone else added, and published.
Changing `country` from text to a reference is a breaking change, which a production
Environment refuses, and the run stops there and says so.

## What makes the data worth ingesting

The population is generated once, then delivered *through* each system — so the same
company arrives from the CRM, the ERP and the webshop under three different customer
numbers, formatted the way that system formats things:

- **Legal-form drift** — `Nordwind Logistik AB`, `NORDWIND LOGISTIK AB`, `Nordwind
  Logistik Aktiebolag`, `Nordwind Logistik`
- **Address drift** — `Storgatan 12` vs `Storg. 12`, `111 22` vs `11122`
- **Phone formats** — `+46 8 123 45 67`, `08123 45 67`, `4681234567`
- **Keying slips** — transposed, dropped and doubled characters; trailing whitespace from
  a spreadsheet paste
- **Coverage gaps** — the ERP holds no website or employee count, the webshop holds no
  registration number, and optional fields go missing at random
- **Intra-source duplicates** — the same company entered twice in one system under two
  keys, never byte-identical (`--duplicate-rate`)
- **Structural defects** — malformed e-mail, country spelled out, unknown enum value,
  empty required field, negative amount, a number delivered as text, and a record with no
  natural key at all (`--defect-rate`)

The defects are the ones the platform actually rejects, so they land in the source's
quarantine with a real reason rather than passing through unnoticed. `tests/test_demo_data.py`
holds the generator to that: clean records must satisfy the model's own constraints, and
every defect must break one.

Everything is seeded — the same `--seed` produces the same records, and re-delivery
upserts by source key, so running twice never doubles the mastered data. (Quarantine rows
do accumulate: each delivery of a bad record is its own quarantine entry.)

## Common runs

```bash
# look at the records without an install
uv run examples/demo_data.py --dry-run --customers 5

# write them to a file instead
uv run examples/demo_data.py --dry-run --out records.json

# a bigger population, customers only
uv run examples/demo_data.py --base-url … --dev-login … --models customer --customers 5000

# messier data, for the stewardship queues
uv run examples/demo_data.py --base-url … --dev-login … --defect-rate 0.2 --duplicate-rate 0.3

# configuration already exists — just deliver more records (the token is in MASTERLY_TOKEN)
uv run examples/demo_data.py --base-url … --no-bootstrap

# ingest into a model of your own, generated from its live definition
uv run examples/demo_data.py --base-url … --model "Customer 360" --source crm --records 500

# as a machine — a service account, delivering into the Sources its scope names
# (the token is in MASTERLY_SERVICE_ACCOUNT_TOKEN)
uv run examples/demo_data.py --base-url … --source-id crm=src_7f3c9a
```

`--model` reads the model's definition from the install and invents values that fit it —
types, enum values, ranges, and a guess from each attribute's name (`*_email` gets an
e-mail, `*_city` a city, `*_date` a date). The natural key comes from the Source's own
`source_key`. Where an attribute has a format constraint the generator cannot satisfy, it
says so and leaves the attribute empty rather than quarantining every record.

## Authenticating

- `--dev-login EMAIL` mints a session on installs running the **dev identity binding**
  (local development, the demo install). It sends the credential as `dev:<email>`.
- `MASTERLY_TOKEN` (or `--token`) takes a session token from any install — use this on
  Stytch or OIDC bindings. Prefer the variable: a command line is visible to every other
  user on the host. Issue one from the app you are signed in to, as described under
  [A session token](../README.md#a-session-token): it is a session, not a long-lived
  credential, so it expires an hour after it is issued. A run that outlives it stops with a
  `401`; rerun with a fresh token — re-delivery upserts by source key, so nothing doubles.
  `--base-url` and `--environment` also read `MASTERLY_BASE_URL` / `MASTERLY_ENVIRONMENT`.

Bootstrapping needs `workspace:create`, `domain:create`, `data-model:create`,
`data-model:update`, `source:create` and `ingest:run` in the target Environment — the
**Modeler** preset role covers all six. With `--no-bootstrap` or `--model`, an
**Integrator** is enough.

### Running it as a machine

`MASTERLY_SERVICE_ACCOUNT_TOKEN` (or `--service-account-token`) runs the seeder as a
**service account** rather than as a person — a scheduled top-up, or a pipeline that keeps a
demo Environment stocked without anybody's session sitting in it. See [Two token
personas](../README.md#two-token-personas) for what a service account is and how one is
created.

It does one thing in that persona: deliver records. Configuration is a session's work, so
the Environment must already hold the models and Sources — bootstrap is skipped, and the run
says so. And because a service account cannot list an Environment, it is handed the Source
ids its `ingest` scope names:

```bash
# MASTERLY_SERVICE_ACCOUNT_TOKEN holds the service account's token
uv run examples/demo_data.py \
    --base-url https://app.example.com \
    --source-id crm=src_7f3c9a --source-id erp=src_31b8d2 \
    --customers 300
```

Sources the run does not name are skipped, with a line saying which. The account is pinned to
its Environment, so `--environment` is not needed — pass it and the run *asserts* it, and the
server refuses the delivery rather than loading a different Environment than the one intended.
`--wait` and `--model` are refused up front: reading a Source's counters, counting golden
entities and reading a Data Model's definition all need a session.

## After the run

`--wait` polls until the pipeline stops moving and prints where the records landed:

```
source                  accepted  quarantined
---------------------------------------------
crm                           53            3
erp                           41            4
webshop                       25            1
...

model                   source records  golden entities
-------------------------------------------------------
Customer                           119               58
Supplier                            32               20
```

**Golden entities well below source records is the point** — that gap is every duplicate
the generator planted, found and merged. From the run above: 106 entities out of 204
records, 71 of them built from more than one record, none left unlinked, and 33 ambiguous
pairs queued for a steward rather than merged silently.

It resolves in two stages, and the generated data is shaped to exercise both:

- **Deterministic (KEY).** Each model's business key is the identifier the systems *share* —
  the registration number for customers and suppliers, the GTIN for products — never the
  customer or article number each system assigns itself. Records carrying it link exactly,
  across systems and across a re-keyed intra-source duplicate.
- **Probabilistic (IDR).** The webshop holds no registration number, and noise drops it from
  a few records elsewhere. Those arrive with no usable key and reach matching, which scores
  them on name, address, e-mail and phone and either auto-links, queues the pair for review,
  or mints a new entity. The script installs that match config as part of bootstrap.

If you key a model on the number each system assigns, deterministic resolution mints one
entity per system and matching never runs — one entity per record, and nothing to show. That
is a modelling mistake, not a tuning problem, and it is worth seeing once.

Ingest is asynchronous. Without `--wait` the script returns as soon as the batches are
accepted, and the records appear a few seconds later.

# Held writes

[`held_writes.py`](held_writes.py) authors one record and says what became of it. Where a
customer has configured a change gate on the model, the write is held for approval rather than
applied — `WriteResult.of` tells the two apart, and the script then reads the pending change and
the workflows gating the model. A second change to a cell that is already waiting raises
`ChangePending`, which names the waiting change. A gate in review mode applies the write at once,
and the script prints the workflow instance that may still reject it. Without a gate the write
simply applies.

```bash
uv run examples/held_writes.py --base-url … \
    --environment env_prod_eu --model Supplier < record.json
```

It needs **0.9.0 or later** and a session token in `MASTERLY_TOKEN`: pending changes and
workflows are a person's reads. `--token` still works, but a command line is visible to every
user on the host, so the variable is the way to pass it. For the same reason the record's values
are read from standard input as a JSON object, and `--values` is refused. `tests/test_held_writes.py` and
`tests/test_workflow_review.py` run it against a mock of each answer.

# Source records a workflow holds

[`source_hold.py`](source_hold.py) is an ERP integration on a service account. It delivers a
supplier's IBAN to a Source, then reads the Source's open quarantine. Where a customer has
configured a source gate, the record waits there with `reason_code` `workflow:<key>` until an
approver decides it, and a payload an approver already rejected is quarantined with
`workflow-rejected:<key>`. `QuarantineReason.of` tells the two apart, and the script prints
only the quarantine ids and the workflow key, never the payload or the `reason`, which names the
value. Without a source gate both lists stay empty.

```bash
# MASTERLY_SERVICE_ACCOUNT_TOKEN and SUPPLIER_IBAN are exported by the job's environment
# or secret store
uv run examples/source_hold.py --base-url … \
    --source src_… --supplier-no S1 --workflow supplier-bank-change
```

The script reads the service account's token from `MASTERLY_SERVICE_ACCOUNT_TOKEN` and the
supplier's IBAN from `SUPPLIER_IBAN`, and refuses `--token` and `--iban`: a process's command
line is visible to every other user on the host, and this is a script meant to run unattended
on integration servers. It stops before connecting when either variable is not set.

`GB82WEST12345698765432`, the IBAN standard's own example account, is a value to try it with. The script needs **0.9.0
or later**, an install on API 0.136.0 or later, and a service account whose `ingest` scope
names the Source. `tests/test_workflow_review.py` runs it against a mock and checks that no
payload value is printed.
