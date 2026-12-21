# Validate or preview exported infrastructure

Terraform validation checks configuration and provider schemas. Initialization can download providers or modules. A Terraform plan or Pulumi preview can contact provider APIs and require cloud credentials. Both are read-only operations.

```sh
cloudwright --json plan spec.yaml --no-plan
cloudwright --json plan spec.yaml
cloudwright --json plan spec.yaml --target pulumi-python
```

The CLI runs a preview by default. Use `--no-plan` for Terraform validation. This is the default mode of the MCP `plan_infrastructure` tool. Set `run_plan=true` in MCP to request a preview. Pulumi Python and TypeScript return a structured unsupported result for validate-only requests.

Terraform and Pulumi block preview with `unsupported_components` if the export leaves out a component. Terraform can still validate the generated configuration.

The CLI emits a `data` object even when the requested check fails and exits with status 1 for an unsuccessful result. The API returns the result from `POST /api/plan` and uses `run_plan` to select the mode. The web canvas shows the result of each step.

| Field | Meaning |
|---|---|
| `available` | The target executable was found. |
| `validated` | Standalone validation succeeded. |
| `plan_ran` | The requested preview completed. |
| `ok` | The requested operation succeeded. A completed validation can have a blocked preview and `ok: false`. |
| `initialization`, `validation`, `preview` | Each attempted or applicable step reports its status, a reason code, a human-readable message, and elapsed seconds if measured. |
| `summary` | Resource counts when available. A confirmed empty Terraform plan returns zero counts. |

For example, missing variables can leave Terraform validation passed and preview blocked with reason `missing_variables`. A deliberate validate-only run produces a skipped preview with reason `validate_only`. A successful Pulumi preview has no standalone validation result. A preview describes intended changes. Deployment requires a separate operation.

Previews support up to 200 VM instances across the architecture. A larger preview request returns `resource_limit` before initialization. Terraform validation-only remains available for those architectures.

Run `make test-preview` from the repository root after installing the Python test dependencies and populating the npm cache. It runs the planner and client fixtures in separate Python processes and compares the locked frontend build with the packaged files.

Put Terraform 1.9.8 on PATH as `terraform` for the four provider-free integration cases in `make test-preview`. The target uses the bundled model cost map and ignores project dotenv files and local Terraform mirror and lock settings. Run the AWS export and cold registry cases separately with the mirror setup below.

## Use a pinned provider mirror

Prepare a provider mirror in a workspace that has the same provider sources and pinned versions as the export. Generate the lock from the provider registry to retain the publisher's checksums. Choose the platform for the machine that runs validation. The commands below use Terraform 1.9.8 and the repository's HashiCorp Random 3.6.3 fixture. Use `linux_amd64` in place of `darwin_arm64` on x86-64 Linux.

```sh
fixture="$PWD/packages/core/tests/fixtures/terraform_preview/random-provider"
mirror_run="$(mktemp -d)"
mkdir "$mirror_run/project" "$mirror_run/mirror"
cp "$fixture/main.tf" "$fixture/.terraform.lock.hcl" "$mirror_run/project/"
terraform -chdir="$mirror_run/project" providers mirror -platform=darwin_arm64 "$mirror_run/mirror"
CLOUDWRIGHT_TEST_TF_MIRROR="$mirror_run/mirror" \
  python3 -m pytest packages/core/tests/test_planner.py -k cold_and_mirrored -q -s
```

The test compares cold registry initialization with a warm mirror and measures validation and preview separately. It also verifies the failure reported for an empty offline mirror. It uses a local Random provider that needs no cloud account. The built-in resource test exercises Terraform without external provider packages.

For a Cloudwright export, set `CLOUDWRIGHT_TF_LOCK_FILE` to the lock file and `CLOUDWRIGHT_TF_MIRROR` to an absolute path to the mirror. Cloudwright copies the lock into the temporary workspace, runs initialization with a read-only lock, and installs providers only from that mirror. The selected Terraform or OpenTofu binary determines the provider registry paths. Prepopulate the mirror and lock for that binary and its platform. Provider mirroring covers provider packages. Exported modules may have separate download requirements.

See [Terraform provider mirrors](https://developer.hashicorp.com/terraform/cli/commands/providers/mirror) and [dependency lock files](https://developer.hashicorp.com/terraform/language/files/dependency-lock).
