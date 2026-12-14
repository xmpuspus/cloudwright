# Compare an approved design with observed infrastructure

Use `cloudwright drift` with a dated inventory to compare actual observations in one provider and region. Set a component's `config.provider_resource_id` when its design ID differs from the stable ID in the inventory.

```sh
cloudwright --json drift approved.yaml inventory.json --format inventory \
  --observed-at 2026-11-02T00:00:00Z --remediate
```

Omit the date to compare the newest snapshot in the inventory. Use `--max-age-hours` to bound freshness. The report distinguishes confirmed changes, unobserved attributes, unsupported resources, and removals identified from complete evidence. It reports configuration values such as zero instances or disabled encryption exactly as observed. A partial or denied observation keeps the report incomplete.

```sh
cloudwright --json drift approved.yaml local.tfstate --format terraform-state \
  --observed-at 2026-11-02T00:00:00Z
```

Terraform state observation reads an allowlisted subset of resource attributes. It uses the supplied collection time and the approved design's provider and region. The state file alone establishes partial coverage. The existing Terraform and CloudFormation import modes return an imported design projection. The inventory remediation option produces a local review summary.
