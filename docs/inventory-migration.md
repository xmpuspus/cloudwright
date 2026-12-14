# Import dated inventory into a migration project

Import a local inventory snapshot with a migration project that defines target assets and the evidence window. The draft includes the observed source assets, stable source IDs, collection scope and dependency evidence. The import does not contact infrastructure providers.

```sh
inventory=packages/core/tests/fixtures/inventory/timed-estate.json
project=examples/migrations/manufacturing-erp-project.yaml
snapshot=2026-11-01T00:00:00Z

cloudwright --json migrate inventory "$inventory" "$project" --observed-at "$snapshot"
cloudwright migrate inventory "$inventory" "$project" --observed-at "$snapshot" \
  --review packages/core/tests/fixtures/inventory/reviewed.yaml --output inventory-project.yaml
cloudwright migrate plan inventory-project.yaml
```

Review each inferred dependency using the ID beside its source and target. The review file pairs the exact snapshot digest with confirmed or rejected dependencies and target mappings. The manufacturing example confirms the inferred frontend-to-database dependency, retains the second frontend, and supplies rollback instructions for the rehost and replatform actions. Its resulting plan places the database before the first frontend.

Measured dependencies can enter the draft when both endpoints were observed. Inferred dependencies need explicit confirmation. Unobserved endpoints, unsupported resource types, unmapped assets and incomplete collection remain visible in the intake. A denied collection with no observed resources returns intake details and a null project. A later snapshot requires its own review.

## API and MCP

Send `POST /api/migration/inventory` a JSON object with `inventory`, the source `project` template, an optional timezone-aware `observed_at`, and an optional `review`. When `observed_at` is omitted, the import selects the latest snapshot. The response contains `intake` and `project`. Use `intake.dependencies` for source, target, origin, decision and endpoint coverage. The project is a portable `MigrationProject`.

The MCP tool `import_migration_inventory` takes `inventory_json`, `project_json`, and optional `observed_at` and `review_json` in the `migration` tool group. Use the same project with `plan_migration` or with `POST /api/migration/plan`. Migration evidence still goes through the existing verification workflow after planning.
