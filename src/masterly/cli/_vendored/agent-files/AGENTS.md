<!-- masterly-agent-file version=1 release=0.149.0 sha256=9f5d12934378c580b05b9e957cd3c93a21fac506689b4fa536f0be2edfdacac5 x-release-please-version -->
# Masterly configuration repository

This repository holds Masterly configuration as code: the data models, sources, rules, products
and settings of one or more Masterly Environments, one YAML file per record. Masterly reads it
and applies it; nothing here is master data.

## The rules

- **Data never goes into configuration.** No customer records, golden records, matching
  decisions or extracts, not even as an example. Code lists hold reference values; treat them
  with the care the organization gives that data.
- **Every change is a pull request.** Never push to the tracked branch.
- **Never guess a field.** Run `masterly config explain <kind | path | kind.field>` and use what
  it says. Run `masterly config schema <kind>` for the full schema of a kind.
- **Lint before every commit**: `masterly config lint`. It runs offline and says which format
  release it checked against. Fix each issue by its code.
- **Lint against the Environment before merge**: `masterly config lint --remote`. Only that
  check knows what the Environment holds, such as whether a referenced record exists.
- When lint names a deprecation, run `masterly config migrate` rather than rewriting the files
  by hand, and review what it changed.
- Do not hand-edit generated or migrated files without saying so in the pull request.

## The layout

- `masterly.yaml` declares the schema version the repository is written in.
- `modules.yaml` lists the modules activated in the Environment.
- Every other file sits in the folder of its kind, one record per file. Records refer to one
  another by name, not by id. `masterly config explain <path>` tells you the kind of any file
  and what it refers to.
- Files outside those folders are ignored by Masterly, these agent files included.

## The format

The format belongs to the Masterly release the Environment runs. If lint reports a kind, field
or value as unknown to its format, run `masterly config format pull` to fetch the Environment's
format, then lint again.

## Agents and models

Which agent and which model may read this repository is the organization's decision. Nothing
in this kit sends the repository anywhere: `masterly config` talks only to the Masterly install
you name, and only for `--remote` and `format pull`.

The `masterly-config` skill in this repository has the step-by-step method.
