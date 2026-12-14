# Reproduce an architecture review from project history

Project history stores approval, input, inventory, review, CALM, migration and restore events in a local SQLite file. Each event records its actor, source, scope and UTC observation time. The record digest covers those fields and the recorded inputs.

An approval can store the ArchSpec needed to reconstruct a design. Input fields can link a Git revision and the SHA-256 digests of policy, pricing, a CALM pattern, a workload and an inventory observation. A review carries its own result and evidence digests. Omit sensitive evidence and mark withheld inputs explicitly. Store decision evidence by digest and keep source material under its existing access controls. The same history records can link CALM decisions and migration milestones. Migration evaluation still uses the migration engine.

## Record and read a review

Prepare a JSON document with a project, scope, actor, source, event kind, observation time and inputs. Use actual evidence digests from the approved design or review.

```sh
cloudwright --json history --project payments --database .cloudwright/history.sqlite record approval.json
cloudwright --json history --project payments --database .cloudwright/history.sqlite record review.json
cloudwright --json history --project payments --database .cloudwright/history.sqlite show "$REVIEW_DIGEST"
cloudwright history --project payments --database .cloudwright/history.sqlite design "$REVIEW_DIGEST"
```

With the CLI's `tui` extra installed, run `cloudwright history --project payments timeline` to browse the same records in a terminal. Use `--scope` after `timeline` to limit the list.

A review reports `matching-inputs` if the active inputs match and its timestamp follows the latest active input event. An intervening approval, policy, price, inventory or restore event keeps earlier reviews `historical`. Record a new review after replaying an earlier design. Withheld inputs produce `incomplete` evidence.

## Read the same records in the canvas, API and MCP

Configure `CLOUDWRIGHT_HISTORY_PROJECT=payments` and `CLOUDWRIGHT_HISTORY_DATABASE=/path/to/history.sqlite` for a local Cloudwright workspace. Open **History** in the canvas and select the record, or use `GET /api/history/payments` and `GET /api/history/payments/{digest}`. The list accepts an optional `scope`. With authorized workspace access, `POST /api/history/payments` records an event and returns its digest. Web and MCP readers show the event metadata and digests. They omit embedded design bytes.

Enable the `history` MCP tool group to use `get_history_record` with a digest. The tool reads only the project configured for that host.

Use a workspace URL available to the PR reviewers to generate a link for the pull request. The link opens the recorded evidence even after a later review changes the project.

```sh
cloudwright --json history --project payments --database .cloudwright/history.sqlite link "$REVIEW_DIGEST" http://localhost:8000/
```

## Restore a backup in a separate directory

The portable JSON backup is versioned. It may contain approved design bytes, so store it with the project files and limit access.

```sh
cloudwright history --project payments --database .cloudwright/history.sqlite export history-backup.json
cloudwright history --project payments --database rollback/history.sqlite restore history-backup.json
cloudwright history --project payments --database rollback/history.sqlite design "$REVIEW_DIGEST"
```

Import uses a transaction and verifies the project and record digests. It accepts observations in any order and leaves duplicate records alone. To replay an earlier state in the active project, record a `restore` event with matching inputs and the earlier record digest, then run the review again. Keep the separate backup for rollback. Cloudwright also continues to read existing 1.x ArchSpec files.
