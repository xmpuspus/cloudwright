# Architecture review on GitHub

Cloudwright’s PR Preview compares the configured ArchSpec at the pull request’s exact base and head commits. The Architecture Review workflow runs a separate summary with a read-only token. The PR Preview workflow owns the comment. It creates one comment with `<!-- cloudwright-pr-comment -->` and updates that comment after a new commit. The job summary and redacted JSON artifact are available for every completed assessment, including runs with comment writes disabled.

## Set up a review

1. Copy `.github/workflows/cloudwright-pr-preview.yml` and `.github/actions/cloudwright-pr-comment/` into your repository. To use the Architecture Check adapter, copy `.github/actions/cloudwright/` as well.
2. Set `spec-path` to the repository-relative ArchSpec path. Cloudwright’s own workflows read `CLOUDWRIGHT_SPEC_PATH` or use `packages/core/cloudwright/data/templates/three_tier_web.yaml`.
3. Use `install-source: release` and a published `release-version` in a repository that consumes the action. Cloudwright’s own workflows set `install-source: candidate` to build and install both core and CLI from the checkout. For a local action, check out the PR head with base history available. Use `persist-credentials: false` for that checkout.
4. Give the review job `contents: read`. For comment delivery from trusted same-repository branches, add `pull-requests: write`. Use `comment: 'false'` with a read-only job. Fork and Dependabot runs use the summary and artifact.

The paired check runs locally in the job using the installed Cloudwright packages, catalog, and compliance framework. It requires no model-provider credentials. Put all jobs that write the same comment marker in the same repository-wide concurrency group, keyed by PR number. The action verifies both PR revisions before and after each write. If either revision advances during the write, delivery fails and the summary and artifact remain available.

## What the job assessed

The comment identifies the base and head commits, the configured spec, current cost estimates and their monthly difference, structured architecture changes, and the finding lifecycle and policy result. The artifact keeps the redacted data for the same assessment. A missing baseline or head keeps the paired cost delta unknown. If Git identifies a rename, the workflow follows the old path at base and the new path at head. ArchSpecs may be YAML or JSON. On runs outside pull requests, a previous step can generate the architecture file inside the workspace. The report labels the checkout commit as the workspace commit when assessing those files.

The supplied workflows trigger for changes to YAML, Terraform or Terraform-state paths and action files. Configure the spec path for the architecture you want assessed. An assessment of that architecture applies only to the named spec. The report identifies Terraform-related changes and marks preview evidence unavailable. A required preview fails if its evidence is missing. The workflow operates on the ArchSpec and reports coverage for Terraform changes based on their paths.

When Architecture Check uses a custom policy, it evaluates the policy file from the base revision and reports proposed changes to that file. Its optional head-only checks report aggregate results. Published comments and artifacts contain selected comparison values, field changes, finding counts, status codes and provenance. Raw plans, specs, policy files, field values outside the display allowlist, and detailed subprocess diagnostics stay on the runner.

## Advisory and enforcing modes

By default PR Preview is advisory. It reports findings and unavailable checks and completes when the paired review runs successfully. Invalid input and execution failures still fail the job.

Add `require: no-introduced-blockers` to reject introduced blockers, or add `preview` when your policy requires preview evidence. Separate multiple requirements with commas. Required violations or missing evidence exit 1. Invalid input or execution failures exit 2. When pricing fails, the report retains the available architecture changes and findings alongside the failed pricing check. Use an empty `require` to return to advisory mode. If the Architecture Check adapter enforces a selected head-only check and the head spec is missing, the job exits 1. Use `fail-on: none` to return that check to advisory mode. These settings apply to the workflow job.

## Action inputs

| Input | Default | Purpose |
|---|---|---|
| `spec-path` (PR Preview) or `spec-file` (Architecture Check) | Required | Repository-relative ArchSpec path |
| `compliance` | `soc2` | Comma-separated frameworks |
| `require` | Empty | Comma-separated `no-introduced-blockers` and `preview` requirements |
| `install-source` | `release` | Install a release or the checked-out candidate |
| `release-version` | `1.11.0` | Exact version to install in release mode |
| `comment` | `true` | Enable comment delivery for eligible PR jobs |
| `marker` | `<!-- cloudwright-pr-comment -->` | Reuse the comment with this first-line marker |
| `github-token` | Job token | Token for the optional comment step |
| `comment-author` | `github-actions[bot]` | Comment owner to match when using a custom token |
| `python-version` | `3.12` | Python runtime |
| `workload-profile` (PR Preview) | Empty | Set the same workload profile on both estimates |
| `base-ref` (PR Preview) | Previous commit on non-PR runs | Select a baseline Git reference on a non-PR run |
| `old-spec-file` (Architecture Check) | Empty | Local baseline spec for a non-PR run |
| `checks` (Architecture Check) | `validate,cost,score,lint` | Optional supplemental checks. Paired cost and comparison use the shared check. |
| `policy-file` (Architecture Check) | Empty | Custom policy to use from the base, with `checks: policy` |
| `fail-on` (Architecture Check) | `error` | Threshold for optional single-spec checks, `error`, `warning` or `none` |

Both actions expose `comment-body` and `review-artifact` as runner file paths, `cost-delta-monthly` as an empty string for an unknown comparison or a number for a known difference, and `exit-code` as the recorded result.

## Run the action checks locally

Install the candidate CLI and core packages in your project environment. The second command exercises the controlled pass and fail policies against the installed candidate and the tracked fixtures. The first exercises the other adapter and its legacy validation and policy inputs.

```sh
python -m pytest .github/actions/cloudwright/tests/ -x -q
CLOUDWRIGHT_CHECK_CANDIDATE=1 python -m pytest .github/actions/cloudwright-pr-comment/tests/ -x -q
```

Check the PR job summary for the assessed commits and the failed command class. A comment from an earlier push can remain visible while a newer job runs; its head commit tells you which comparison it describes.
