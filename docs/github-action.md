# Architecture review on GitHub

Cloudwright’s PR Preview compares the configured ArchSpec at the pull request’s exact base and head commits. PR Preview and Architecture Review run with read-only tokens and publish a job summary and redacted JSON artifact. The separate Publish Cloudwright PR Comment workflow runs from the default branch and updates one comment with the marker `<!-- cloudwright-pr-comment -->` for an eligible PR.

## Set up a review

1. Copy `.github/workflows/cloudwright-pr-preview.yml` and `.github/actions/cloudwright-pr-comment/` into your repository. To use the Architecture Check adapter, copy `.github/actions/cloudwright/` as well. For automated comments, add `.github/workflows/cloudwright-pr-comment-publish.yml` to the default branch before running the candidate workflow on a PR.
2. Set `spec-path` to the repository-relative ArchSpec path. Cloudwright’s own workflows use `CLOUDWRIGHT_SPEC_PATH` when set. Otherwise they look for a changed architecture path and use the packaged three-tier template as a fallback.
3. Use `install-source: release` and a published `release-version` in a repository that consumes the action. Cloudwright’s own workflows set `install-source: candidate` to build and install both core and CLI from the checkout. For a local action, check out the PR head with base history available. Use `persist-credentials: false` for that checkout.
4. Give the candidate jobs read-only permissions and use `comment: 'false'`. The comment publisher alone receives `pull-requests: write`. Use the artifact name `cloudwright-pr-review-v1-${{ github.run_attempt }}` with the supplied publisher. Fork and Dependabot runs use the summary and artifact.

The paired check runs locally in the job using the installed Cloudwright packages, catalog, and compliance framework. It requires no model-provider credentials. Use the default-branch publisher as the sole writer for its marker. It verifies the candidate workflow, same-repository PR and current revisions against GitHub, then renders permitted fields from the bounded candidate artifact. If a revision advances during the write, the publisher replaces its just-written report with a pending message. The candidate summary and artifact remain available.

## What the job assessed

The comment identifies the base and head commits, the configured spec, current cost estimates and their monthly difference, structured architecture changes, and the finding lifecycle and policy result. The artifact keeps the redacted data for the same assessment. A missing baseline or head keeps the paired cost delta unknown. If Git identifies a rename, the workflow follows the old path at base and the new path at head. ArchSpecs may be YAML or JSON. On runs outside pull requests, a previous step can generate the architecture file inside the workspace. The report labels the checkout commit as the workspace commit when assessing those files.

The supplied workflows trigger for changes to YAML, JSON, Terraform, Terraform-state paths and action files. Discovery checks the paths changed from the PR merge base to the head. It recognizes root `cloudwright.yaml`, names with `arch`, `architecture`, `spec` or `archspec` as distinct words, and specs under `examples/change-review/`. It excludes Terraform JSON and `.github/`, chooses the first matching path in sorted order, and reports how many matched. With no matches, it uses tracked root `cloudwright.yaml` when available, then the workflow fallback.

Set `CLOUDWRIGHT_SPEC_PATH` to assess a specific file. The report applies to the named spec and shows Terraform-related changes. Terraform-only changes can receive a plan review, and mixed changes can report both architecture and Terraform evidence. The supplied workflows leave preview evidence unavailable unless a saved plan is supplied. A required preview fails when its evidence is missing.

When Architecture Check uses a custom policy, it evaluates the policy file from the base revision and reports proposed changes to that file. Its optional head-only checks report aggregate results. Published comments and artifacts contain selected comparison values, field changes, finding counts, status codes and provenance. Raw plans, specs, policy files, field values outside the display allowlist, and detailed subprocess diagnostics stay on the runner.

## Supply an existing Terraform plan

Pass `terraform-plan` and `terraform-plan-metadata` from an earlier trusted step in the same job. Put both files in the workspace or the runner's temporary directory. The metadata must contain `producer` set to `terraform`, `producer_version` equal to the plan's Terraform version, `source_revision` with the full reviewed Git SHA, and `digest` with the SHA-256 of the exact plan bytes. Configure `require: preview` to fail when the evidence is absent, stale, or incomplete. Cloudwright reads the saved plan JSON directly and reports coverage and action counts. GitHub artifacts and comments receive only the redacted result.

## Check an approved CALM pattern

Install the pinned FINOS CALM validator in an earlier step and set `CLOUDWRIGHT_CALM_BIN` to its executable. Use `calm: 'true'` for advisory schema and pattern checking. Set `calm-pattern-path` and the independently approved `calm-pattern-sha256` to enforce a fixed rule, with `calm-map-path` for stable relationship identities. The action reads those files at the baseline revision. Set `require: calm-pattern` to enforce the pattern and fail when its evidence cannot be evaluated. CALM schema, pattern, pricing, and Terraform preview each retain their own result.

## Advisory and enforcing modes

By default PR Preview is advisory. It reports findings and unavailable checks and completes when the paired review runs successfully. Invalid input and execution failures still fail the job.

Add `require: no-introduced-blockers` to reject introduced blockers. Separate multiple requirements with commas. Required violations or missing evidence exit 1. Invalid input or execution failures exit 2. When pricing fails, the report retains the available architecture changes and findings alongside the failed pricing check. Use an empty `require` to return to advisory mode. If the Architecture Check adapter enforces a selected head-only check and the head spec is missing, the job exits 1. Use `fail-on: none` to return that check to advisory mode. These settings apply to the workflow job.

## Action inputs

| Input | Default | Purpose |
|---|---|---|
| `spec-path` (PR Preview) or `spec-file` (Architecture Check) | Required | Repository-relative ArchSpec path |
| `discover-spec` | `false` | Look for a changed architecture path on a PR and use the configured path if discovery finds none |
| `compliance` | `soc2` | Comma-separated frameworks |
| `require` | Empty | Comma-separated `no-introduced-blockers`, `preview`, and `calm-pattern` requirements |
| `terraform-plan` | Empty | Existing plan JSON produced by an earlier step |
| `terraform-plan-metadata` | Empty | JSON attestation from the trusted plan producer |
| `calm` | `false` | Run CALM checks in advisory mode unless policy requires a pass |
| `calm-pattern-path` and `calm-pattern-sha256` | Empty | Approved baseline pattern path and independently pinned digest |
| `calm-map-path` | Empty | Baseline CALM relationship map |
| `install-source` | `release` | Install a release or the checked-out candidate |
| `release-version` | `1.12.0` | Exact version to install in release mode |
| `comment` | `true` | Enable direct comment delivery in workflows using trusted action code. Serialize those jobs by PR and use one workflow per marker. The supplied PR candidate workflow sets this to `false` and uses the default-branch publisher. |
| `artifact-name` (PR Preview) | Generated name | Use the publisher's expected name with the workflow run attempt suffix. |
| `marker` | `<!-- cloudwright-pr-comment -->` | Reuse the comment with this first-line marker |
| `github-token` | Job token | Token for the optional comment step |
| `comment-author` | `github-actions[bot]` | Comment owner to match when using a custom token |
| `python-version` | `3.12` | Python runtime |
| `workload-profile` (PR Preview) | Empty | Set the same workload profile on both estimates. An empty value uses a supported profile saved on the proposal when present. |
| `base-ref` (PR Preview) | Previous commit on non-PR runs | Select a baseline Git reference on a non-PR run |
| `old-spec-file` (Architecture Check) | Empty | Local baseline spec for a non-PR run |
| `checks` (Architecture Check) | `validate,cost,score,lint` | Optional supplemental checks. Paired cost and comparison use the shared check. |
| `policy-file` (Architecture Check) | Empty | Custom policy to use from the base, with `checks: policy` |
| `fail-on` (Architecture Check) | `error` | Threshold for optional single-spec checks, `error`, `warning` or `none` |

Both actions expose runner file paths in `comment-body` and `review-artifact`. A comparable estimate returns a number in `cost-delta-monthly` and a scope in `cost-delta-basis` of `monthly-total` or `priced-subtotal`. The outputs are empty when the change is unknown. Use `exit-code` for the recorded review result.


## Verify the public billing fixtures

The Billing reconciliation workflow runs the two checked-in AWS FOCUS excerpts from
`examples/finops-reconciliation`. It shows the billed and effective totals in the job summary and
retains redacted JSON reports for seven days. Paths and billing inputs are fixed to the public
fixtures. Use the local CLI or a privately operated API for your own billing data.
[Billing reconciliation](finops-reconciliation.md)

## Run the action checks locally

Install the candidate CLI and core in your project environment. The test suite exercises both adapters, the pinned synthetic Terraform plan, and the trusted comment writer. Set `CLOUDWRIGHT_CALM_BIN` to the pinned validator to include the CALM pass and fail cases.

```sh
python -m pytest .github/actions/cloudwright/tests/ -x -q
CLOUDWRIGHT_CHECK_CANDIDATE=1 python -m pytest .github/actions/cloudwright-pr-comment/tests/ -x -q
```

Check the PR job summary for the assessed commits and the failed command class. A comment from an earlier push can remain visible while a newer job runs; its head commit tells you which comparison it describes.
