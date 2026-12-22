---
name: masterly-config
description: Author, check and explain Masterly configuration as code in this repository. Use when adding or changing a Masterly data model, source, rule, product, setting or any other configuration file, when lint reports an issue, or when asked what a configuration file or field means.
metadata:
  masterly-agent-file-version: "1"
  masterly-agent-file-release: "0.149.0" # x-release-please-version
  masterly-agent-file-sha256: "f0387ab62e2d39605445728e229cf2faac253330ef6912705fe8244f0cf8df08"
---
# Working on Masterly configuration

Follow these steps for every change. Read `AGENTS.md` first if you have not.

## 1. Understand the request

Restate what should change in Masterly terms: which kinds of record, and which records. If the
request asks you to put customer records, extracts or other master data into a file, stop and
say that data never goes into configuration.

## 2. Learn the kinds involved

For each kind, run `masterly config explain <kind>`; for each field you will set, run
`masterly config explain <kind>.<field>`. To find the kind of an existing file, run
`masterly config explain <path>`. Use only what these commands print. If a command says the
kind or field is unknown, run `masterly config format pull` and ask again before going on.

## 3. Make the smallest edit

Change or add the fewest files that do the job. Keep each record in its own file, in its kind's
folder, and refer to other records by name.

## 4. Lint and fix by code

Run `masterly config lint`. Each issue carries a code; fix the cause the code names, then lint
again until it reports no errors. Warnings that say something is unknown to the format are
settled by `masterly config format pull` or by step 6, not by deleting the value.

## 5. Migrate deprecations

When lint names a deprecation, run `masterly config migrate`, review its diff, and lint again.

## 6. Check against the Environment

Run `masterly config lint --remote`. This is the authoritative check: it knows the
Environment's records and the exact release. Fix what it reports and repeat.

## 7. Open the pull request

Open a pull request with the change, and put the last lint result in its description. Never
push to the tracked branch, and never merge your own pull request.

## Refuse

- Putting master data of any kind into a configuration file.
- Editing a file you were not asked to change, or a generated or migrated file without review.
- Inventing a field, a kind or a value the commands did not show you.
