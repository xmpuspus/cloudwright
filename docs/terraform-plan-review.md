# Review a saved Terraform plan

Use Terraform JSON from a plan that CI already produced. Cloudwright reads the saved artifact and reports its provenance, coverage and proposed resource changes. The review runs locally and is read-only. Keep the raw plan inside the trusted runner or your local workspace.

The producing job supplies a metadata JSON file with four fields.

| Field | Value |
|---|---|
| `producer` | `terraform` |
| `producer_version` | The Terraform version recorded in the plan |
| `source_revision` | The full Git object ID of the source the producing job planned |
| `digest` | The lowercase SHA-256 of the exact plan JSON bytes |

Create the metadata as part of the producing job, where the planned source revision is known. Preserve it with the plan until review. GitHub comments and redacted review artifacts carry the producer, digest, source revision and counts. Resource addresses and unknown attribute paths stay in the local CLI or API result. Sensitive values and settings are excluded from the plan review.

```sh
cloudwright --json check base.yaml proposed.yaml \
  --head-sha "$reviewed_revision" \
  --terraform-plan "$plan_json" --terraform-plan-metadata "$producer_metadata" \
  --require preview

cloudwright --json check --terraform-only --head-sha "$reviewed_revision" \
  --terraform-plan "$plan_json" --terraform-plan-metadata "$producer_metadata" \
  --require preview
```

For `POST /api/review/change`, supply `terraform_plan` as the original UTF-8 JSON text and `terraform_plan_metadata` as a JSON object. Set `head_sha` to the reviewed revision. For a paired architecture review, provide `base` and `head`. For a Terraform-only review with no architecture pair, set `terraform_only` to true. The route uses the web service's request size limit.

A required preview passes when the producer metadata matches the artifact, the plan completed, and its source revision matches the reviewed head. Missing, stale and partial plans leave the requirement unsatisfied. Malformed plans, digest mismatches and unsupported JSON formats produce a distinct evidence status. Counts cover the resource entries in the producing Terraform root. Review each affected root when separate Terraform configurations produce separate plans.
