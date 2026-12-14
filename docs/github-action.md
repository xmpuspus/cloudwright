# Cloudwright GitHub Action — PR Preview

The `cloudwright-pr-preview` workflow writes an architecture summary on pull requests that match its path filters. The summary can show:

- Monthly cost delta (base → head, with annual rollup)
- Architecture diff (added, removed, and changed components)
- Compliance change set (e.g. SOC 2: pass/fail and which checks flipped)

Automatic comments use the separate `cloudwright-pr-comment-publish` workflow. Keep it on the default branch. It posts when the preview workflow uploads an attempt-specific report named `cloudwright-pr-review-v1-<attempt>`. The legacy preview produces a job summary and works without the comment workflow.

## Install the preview

1. Copy `.github/workflows/cloudwright-pr-preview.yml` and `.github/actions/cloudwright-pr-comment/` from this repo into your own repo.
2. Edit `spec-path:` in the workflow YAML to point at your spec file (default: `cloudwright.yaml`).
3. Open a PR that changes a matching file. Find the preview in the GitHub Actions job summary.

## Example preview

```markdown
## Cloudwright PR Preview

Spec: `cloudwright.yaml`
Workload profile: `medium`

### Cost
- Monthly: $541.59 → **$721.59** (+$180.00/mo, +$2,160.00/yr)

### Architecture diff
- + **Session cache** (elasticache, aws) ($180.00/mo)

### Compliance
- **SOC 2**: failed → failed (score 0.45 → 0.52)
  - resolved: `encryption_at_rest`
```

## Inputs

| Input | Required | Default | Notes |
|-------|----------|---------|-------|
| `spec-path` | yes | — | Path to your ArchSpec YAML, e.g. `cloudwright.yaml` |
| `compliance` | no | `''` | Comma-separated frameworks: `hipaa,soc2,pci-dss` |
| `workload-profile` | no | `''` | One of `small`, `medium`, `large`, `enterprise` |
| `base-ref` | no | PR base SHA | Override the diff baseline (rarely needed) |
| `marker` | no | `<!-- cloudwright-pr-comment -->` | HTML marker used to find the comment for in-place updates |
| `python-version` | no | `3.12` | Python runtime for the action |

## Outputs

| Output | Notes |
|--------|-------|
| `comment-body` | Filesystem path of the rendered Markdown |
| `cost-delta-monthly` | Computed monthly delta (head − base) in USD |

## Privacy note

The preview runs cost and validation locally in GitHub Actions. Those checks do not require a model API key. The separate comment workflow receives only the report artifact from a matching run.

## Customizing the trigger

Out of the box the workflow runs on PRs that change:

- `**/*.tf`, `**/*.tfstate`
- `cloudwright.yaml`, `spec.yaml` (and `**/` variants)

Add or remove globs in the workflow file's `paths:` block to match your layout. If you keep your spec inside a service directory (e.g. `services/api/cloudwright.yaml`), point `spec-path` at it directly and add the matching glob.

## Pinning the cloudwright version

The action installs the latest `cloudwright-ai[cli]`. To pin a specific version, fork the action and replace the install line in `action.yml`:

```yaml
pip install 'cloudwright-ai[cli]==1.4.0'
```

## Troubleshooting

- **No preview**: check the path filter and make sure `spec-path` points to the architecture file.
- **No compliance section**: set a framework such as `compliance: soc2`.
- **No comment**: check that the default branch has the publisher and the source run uploaded its report. The job summary is available independently.

## Reference

- Action source: `.github/actions/cloudwright-pr-comment/`
- Renderer: `.github/actions/cloudwright-pr-comment/render_comment.py`
- Workflow template: `.github/workflows/cloudwright-pr-preview.yml`
- Publisher workflow: `.github/workflows/cloudwright-pr-comment-publish.yml`
