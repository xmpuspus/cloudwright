"""Validate exported Terraform configuration or preview exported infrastructure."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from time import perf_counter
from typing import TYPE_CHECKING, Any, Literal

from cloudwright.providers import VM_SERVICES, vm_count

if TYPE_CHECKING:
    from cloudwright.spec import ArchSpec

# Terraform indents each line of a value in a plan. Its own result starts at the left edge.
_PLAN_RESULT_RE = re.compile(
    r"^(?:Plan: (\d+) to add, (\d+) to change, (\d+) to destroy\.?$|No changes\.|Changes to Outputs:)", re.MULTILINE
)
_INVALID_CONFIG_TITLES = (
    "Argument definition required",
    "Incorrect attribute value type",
    "Invalid block definition",
    "Invalid value for input variable",
    "Missing required argument",
    "Reference to undeclared input variable",
    "Unsupported argument",
    "Unsupported block type",
)
_PROVIDER_SCHEMA_TITLES = (
    "Failed to load plugin schemas",
    "Failed to obtain provider schema",
    "Could not load the schema for provider",
    "Unrecognized remote plugin message",
    "Failed to instantiate provider",
    "Failed to load provider",
)
_TERRAFORM_DIAGNOSTIC_RE = re.compile(r"^(?:│ )?(Error|Warning): (.+)$", re.MULTILINE)
# A line break in a value, or the word wrap of the tool, can put such a word at the left edge.
_HEADER_IN_VALUE_RE = re.compile(r"(?:error|warning|diagnostics):", re.IGNORECASE)
# A warning ends at the next message. With an indent, it also ends at the next resource, which has two spaces before it.
_PULUMI_WARNING_RE = re.compile(
    r"^warning: .*?(?=^(?:error|warning): |\Z)|^ +warning: .*?(?=^ *(?:error|warning): |^ {0,2}\S|\Z)",
    re.MULTILINE | re.DOTALL,
)
_STACK_CONFIG_MESSAGE = "Pulumi preview needs stack configuration. Set PULUMI_OPTION_CONFIG_FILE to a readable file."
# A reason pattern matches ASCII text only, because _letters keeps only ASCII letters and digits.
_TOOL_TEXT = re.ASCII | re.IGNORECASE
_INVALID_CONFIG_RE = re.compile(
    r"Argument definition required|Unsupported argument|Invalid block definition|"
    r"Missing required argument|Unsupported block type|configuration is invalid|"
    r"Reference to undeclared|Incorrect attribute value type|Invalid value for",
    _TOOL_TEXT,
)
_PROVIDER_SCHEMA_RE = re.compile("|".join(map(re.escape, _PROVIDER_SCHEMA_TITLES)), _TOOL_TEXT)
_VARIABLES_RE = re.compile(r"No value for required variable|not set, and has no\s*default", _TOOL_TEXT)
_PULUMI_CONFIG_RE = re.compile(r"Missing required configuration variable", _TOOL_TEXT)
# Without credentials, the AWS provider looks for a role on an EC2 host. The timeout of that search is not an outage.
_NO_CREDENTIALS_RE = re.compile(r"no EC2 IMDS role found", _TOOL_TEXT)
_CREDENTIALS_RE = re.compile(
    r"\bcredential|authenticat|access key|accessdenied|unauthorized|forbidden|"
    r"build authorizer|subscription_id. is a required",
    _TOOL_TEXT,
)
_SETUP_AUTH_RE = re.compile(r"\b(?:E40[13]|HTTP(?:/\d(?:\.\d)?)?\s+40[13])\b", _TOOL_TEXT)
_NETWORK_RE = re.compile(
    r"dial tcp|network is unreachable|connection (?:refused|reset)|no such host|"
    r"tls handshake timeout|context deadline exceeded|i/o timeout|request timed out",
    _TOOL_TEXT,
)
# The text after a provider name can join it, so the export must not contain the host.
_PROVIDER_RE = re.compile(r"\b(registry\.terraform\.io|registry\.opentofu\.org)/[\w.-]+/[\w.-]+\b", _TOOL_TEXT)

# LLM/app secrets that terraform and pulumi never need. Kept out of the
# subprocess environment so they cannot surface in provider error output.
_APP_SECRET_KEYS = frozenset({"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "CLOUDWRIGHT_API_KEY"})
# Only credential-shaped keys are merged from a project .env into the subprocess.
_CLOUD_CRED_PREFIXES = (
    "AWS_",
    "GOOGLE_",
    "GCLOUD_",
    "CLOUDSDK_",
    "AZURE_",
    "ARM_",
    "DATABRICKS_",
    "TF_VAR_",
    "TF_",
    "PULUMI_",
)
# A tool setting can narrow a run, as TF_CLI_ARGS_plan=-target=... does. Only the
# settings below pass, so a partial run cannot report a complete preview.
_TOOL_SETTING_RE = re.compile(
    r"TF_(?:VAR_.+|TOKEN_.+|REGISTRY_.+|CLI_CONFIG_FILE|PLUGIN_CACHE_DIR)|"
    r"PULUMI_(?:ACCESS_TOKEN|CONFIG_.+|HOME|OPTION_CONFIG_FILE)"
)
_SECRET_KEY_RE = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL", re.I)


def _secret_values() -> set[str]:
    """Values of every secret-shaped env var, for redacting subprocess output."""
    vals: set[str] = set()
    for env in (dict(os.environ), _subprocess_env()):
        for key, val in env.items():
            if val and len(val) >= 8 and _SECRET_KEY_RE.search(key):
                vals.add(val)
    return vals


def _scrub(text: str) -> str:
    """Redact any secret-shaped env value that leaked into subprocess output."""
    if not text:
        return text
    for val in _secret_values():
        text = text.replace(val, "***REDACTED***")
    return text


@dataclass(frozen=True)
class PlanStep:
    status: Literal["passed", "failed", "skipped", "blocked", "unavailable", "unsupported"]
    message: str
    reason: str | None = None
    seconds: float | None = None


@dataclass
class PlanResult:
    tool: str  # "terraform" | "pulumi-python" | "pulumi-ts"
    available: bool  # the required binary is installed
    validated: bool  # config is syntactically/semantically valid
    plan_ran: bool  # a real plan/preview executed (needs credentials)
    ok: bool  # all operations requested by the caller succeeded
    summary: dict[str, int] | None = None  # {"add": x, "change": y, "destroy": z}
    messages: list[str] = field(default_factory=list)
    output_tail: str = ""
    initialization: PlanStep | None = None
    validation: PlanStep | None = None
    preview: PlanStep | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "available": self.available,
            "validated": self.validated,
            "plan_ran": self.plan_ran,
            "ok": self.ok,
            "summary": self.summary,
            "messages": self.messages,
            "output_tail": self.output_tail,
            "initialization": asdict(self.initialization) if self.initialization else None,
            "validation": asdict(self.validation) if self.validation else None,
            "preview": asdict(self.preview) if self.preview else None,
        }


def _tail(text: str, n: int = 40) -> str:
    lines = (text or "").strip().splitlines()
    try:
        return _scrub("\n".join(lines[-n:]))
    except (OSError, UnicodeError):
        # Keep the structured result and omit output if secrets cannot be read.
        return ""


def _run(cmd: list[str], cwd: str, timeout: int, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        cwd=cwd,
        # Text mode turns a carriage return inside a value into a line break.
        capture_output=True,
        timeout=timeout,
        env=env,
        check=False,
    )


def _passes_to_tool(key: str) -> bool:
    if key in _APP_SECRET_KEYS:
        return False
    return not key.startswith(("TF_", "PULUMI_")) or _TOOL_SETTING_RE.fullmatch(key) is not None


def _subprocess_env() -> dict[str, str]:
    """Process env (minus LLM/app secrets) plus cloud creds from a project .env.

    terraform/pulumi never need the LLM API key, so app secrets are stripped from
    the subprocess environment to keep them out of any provider error output, and
    only credential-shaped keys are merged from a project ``.env``. Terraform and
    Pulumi settings pass only when they cannot change the scope of a run.
    """
    env = {k: v for k, v in os.environ.items() if _passes_to_tool(k)}
    if env.get("PYTHON_DOTENV_DISABLED") == "1":
        return env
    for base in (Path.cwd(), Path(__file__).resolve().parents[3]):
        dotenv = base / ".env"
        if dotenv.is_file():
            for line in dotenv.read_text().splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                key = key.strip()
                if not key or key in env or not _passes_to_tool(key):
                    continue
                if key.startswith(_CLOUD_CRED_PREFIXES):
                    env[key] = val.strip().strip('"').strip("'")
            break
    return env


def _terraform_binary() -> tuple[str | None, str]:
    """Resolve the IaC binary, preferring OpenTofu.

    OpenTofu (`tofu`) is a drop-in for the same generated HCL, so honour it when
    present (or when CLOUDWRIGHT_TF_BINARY points at one). Falls back to
    `terraform`. Returns (path_or_None, tool_label).
    """
    override = os.environ.get("CLOUDWRIGHT_TF_BINARY", "").strip()
    if override:
        path = shutil.which(override) or (override if Path(override).is_file() else None)
        return path, ("opentofu" if "tofu" in override else "terraform")
    tofu = shutil.which("tofu")
    if tofu:
        return tofu, "opentofu"
    return shutil.which("terraform"), "terraform"


def _result(
    tool: str,
    validation: PlanStep,
    preview: PlanStep,
    *,
    run_plan: bool,
    available: bool = True,
    initialization: PlanStep | None = None,
    summary: dict[str, int] | None = None,
    output: str = "",
) -> PlanResult:
    steps = [step for step in (initialization, validation, preview) if step]
    # The CLI of 1.10.1 prints only the first message, so it must say what stopped the run.
    steps.sort(key=lambda step: step.status == ("unsupported" if run_plan else "skipped"))
    return PlanResult(
        tool=tool,
        available=available,
        validated=validation.status == "passed",
        plan_ran=preview.status == "passed",
        ok=(preview if run_plan else validation).status == "passed",
        summary=summary,
        messages=[step.message for step in steps],
        output_tail=_tail(output),
        initialization=initialization,
        validation=validation,
        preview=preview,
    )


def _validate_only() -> PlanStep:
    return PlanStep("skipped", "Preview skipped in validate-only mode.", "validate_only")


_MAX_PREVIEW_VM_INSTANCES = 200


def _preview_vm_limit(spec: ArchSpec) -> PlanStep | None:
    remaining = _MAX_PREVIEW_VM_INSTANCES
    for component in spec.components:
        if VM_SERVICES.get(component.provider.lower()) != component.service:
            continue
        try:
            remaining -= vm_count(component.config)
        except ValueError:
            # Let the exporter report invalid counts with its existing configuration error.
            continue
        if remaining < 0:
            message = f"Preview supports at most {_MAX_PREVIEW_VM_INSTANCES} VM instances across the architecture."
            return PlanStep("blocked", message, "resource_limit")
    return None


def _preview_after_failure(run_plan: bool, reason: str, message: str) -> PlanStep:
    return PlanStep("blocked", message, reason) if run_plan else _validate_only()


def _workspace_failure(
    tool: str,
    *,
    run_plan: bool,
    validation: PlanStep | None = None,
) -> PlanResult:
    reason = "workspace_setup_failed"
    return _result(
        tool,
        validation or PlanStep("blocked", "Validation needs a local workspace.", reason),
        _preview_after_failure(run_plan, reason, "Preview needs a local workspace."),
        run_plan=run_plan,
        initialization=PlanStep("failed", "Could not prepare the local workspace.", reason),
    )


def _letters(text: str) -> str:
    """The ASCII letters and digits of a text, without the escapes that an exporter writes."""
    return re.sub(r"\\\\|\\u[0-9a-f]{4}|\\[a-z]|[^a-z0-9]", "", text.lower())


def _exported_text(folder: str) -> str:
    files = (path for path in sorted(Path(folder).rglob("*")) if path.is_file())
    return "\n".join(path.read_text(errors="replace") for path in files)


def _terraform_errors(output: str) -> tuple[str, list[str]]:
    """The text of all errors without the warnings, and the title of each error."""
    headers = list(_TERRAFORM_DIAGNOSTIC_RE.finditer(output))
    if not headers:
        return output, []
    ends = [header.start() for header in headers[1:]] + [len(output)]
    errors = [(header, end) for header, end in zip(headers, ends, strict=True) if header[1] == "Error"]
    text = "\n".join(output[header.start() : end] for header, end in errors)
    return text, [header[2].strip() for header, _ in errors]


def _diagnostic(
    name: str, output: str, seconds: float, *, exported: str, provider_mirror: bool = False, setup: bool = False
) -> PlanStep:
    """Find the reason why a command failed.

    A tool repeats names, labels and values from the export in its messages. So a word that the export contains
    is not evidence. The first cause with a match decides, and the step gets the general reason if only such words
    support that cause.
    """
    general = PlanStep("failed", f"{name} did not complete. See the tool output.", "tool_failure", seconds)
    if _HEADER_IN_VALUE_RE.search(exported):
        return general
    exported = _letters(exported)
    titles: list[str] = []
    if name.startswith("terraform "):
        output, titles = _terraform_errors(output)
    elif name == "pulumi preview":
        output = _PULUMI_WARNING_RE.sub("", output.rpartition("\nDiagnostics:\n")[2])
    # Terraform wraps long lines, so a line break can split a phrase.
    output = re.sub(r"[\s│]+", " ", output)

    def found(pattern: re.Pattern[str]) -> list[str]:
        return [match[match.lastindex or 0] for match in pattern.finditer(output)]

    invalid = PlanStep(
        "failed", f"{name} failed: generated configuration is invalid.", "invalid_configuration", seconds
    )
    no_schemas = PlanStep(
        "unavailable", f"{name} could not load the provider schemas.", "provider_schema_unavailable", seconds
    )
    credentials = PlanStep(
        "blocked", f"{name} needs valid provider credentials or permissions.", "credentials", seconds
    )
    causes = [
        ([title for title in titles if title in _INVALID_CONFIG_TITLES], invalid),
        ([title for title in titles if title in _PROVIDER_SCHEMA_TITLES], no_schemas),
        (
            found(_VARIABLES_RE),
            PlanStep("blocked", f"{name} requires input variables. See the tool output.", "missing_variables", seconds),
        ),
        (
            found(_PULUMI_CONFIG_RE) if name == "pulumi preview" else [],
            PlanStep("blocked", _STACK_CONFIG_MESSAGE, "missing_configuration", seconds),
        ),
        (found(_NO_CREDENTIALS_RE), credentials),
        (
            found(_NETWORK_RE),
            PlanStep("unavailable", f"{name} could not reach a network dependency.", "network", seconds),
        ),
        (
            found(_CREDENTIALS_RE) + found(_SETUP_AUTH_RE) if setup else [],
            PlanStep(
                "blocked",
                f"{name} needs authentication for its dependency or initialization service.",
                "setup_authentication",
                seconds,
            ),
        ),
        (found(_CREDENTIALS_RE), credentials),
        (found(_PROVIDER_SCHEMA_RE), no_schemas),
        (found(_INVALID_CONFIG_RE), invalid),
    ]
    for matches, step in causes:
        if matches:
            return step if any(_letters(match) not in exported for match in matches) else general
    hosts = found(_PROVIDER_RE)
    if provider_mirror and hosts and not any(_letters(host) in exported for host in hosts):
        providers = ", ".join(sorted({match[0] for match in _PROVIDER_RE.finditer(output)}))
        return PlanStep(
            "unavailable",
            f"{name} could not install the pinned provider from the configured mirror: {providers}.",
            "provider_unavailable",
            seconds,
        )
    return general


def _process_text(output: str | bytes | None) -> str:
    text = output.decode(errors="replace") if isinstance(output, bytes) else output or ""
    return text.replace("\r\n", "\n")


def _run_step(
    name: str,
    command: list[str],
    tmp: str,
    timeout: int,
    env: dict[str, str],
    *,
    exported: str,
    provider_mirror: bool = False,
    setup: bool = False,
    accepted_codes: tuple[int, ...] = (0,),
) -> tuple[PlanStep, str]:
    started = perf_counter()
    try:
        completed = _run(command, tmp, timeout, env)
    except subprocess.TimeoutExpired as exc:
        output = "\n".join((_process_text(exc.stdout), _process_text(exc.stderr)))
        return PlanStep("failed", f"{name} timed out.", "timeout", perf_counter() - started), output
    except FileNotFoundError as exc:
        return PlanStep(
            "unavailable", f"{name} executable was not found.", "missing_binary", perf_counter() - started
        ), str(exc)
    except Exception as exc:
        return PlanStep("failed", f"{name} could not run.", "execution_error", perf_counter() - started), str(exc)

    seconds = perf_counter() - started
    output = "\n".join((_process_text(completed.stdout), _process_text(completed.stderr)))
    if completed.returncode not in accepted_codes:
        step = _diagnostic(name, output, seconds, exported=exported, provider_mirror=provider_mirror, setup=setup)
        return step, output
    return PlanStep("passed", f"{name} succeeded.", seconds=seconds), output


def _terraform_init_args(tmp: str, env: dict[str, str]) -> list[str]:
    args = ["init", "-backend=false", "-input=false", "-no-color"]
    mirror = env.get("CLOUDWRIGHT_TF_MIRROR")
    lock = env.get("CLOUDWRIGHT_TF_LOCK_FILE")
    if mirror and not lock:
        raise ValueError("Set CLOUDWRIGHT_TF_LOCK_FILE to the provider lock file for the configured mirror.")
    try:
        lock_path = Path(lock).expanduser() if lock else None
        mirror_path = Path(mirror).expanduser().resolve() if mirror else None
        if lock_path is not None and not lock_path.is_file():
            raise ValueError("The provider lock file at CLOUDWRIGHT_TF_LOCK_FILE is unavailable.")
        if mirror_path is not None and not mirror_path.is_dir():
            raise ValueError("The provider mirror at CLOUDWRIGHT_TF_MIRROR is unavailable.")
        lock_data = lock_path.read_bytes() if lock_path is not None else None
    except (OSError, RuntimeError) as exc:
        raise ValueError("Could not access the configured Terraform provider lock file or mirror.") from exc
    if lock_data is not None:
        (Path(tmp) / ".terraform.lock.hcl").write_bytes(lock_data)
        args.append("-lockfile=readonly")
    if mirror_path is not None:
        config = Path(tmp) / "cloudwright.tfrc"
        path = json.dumps(str(mirror_path), ensure_ascii=False)
        config.write_text(f"provider_installation {{\n  filesystem_mirror {{\n    path = {path}\n  }}\n}}\n")
        env["TF_CLI_CONFIG_FILE"] = str(config)
        env.pop("TF_PLUGIN_CACHE_DIR", None)
    return args


def plan_terraform(
    spec: ArchSpec,
    *,
    run_plan: bool = True,
    timeout: int = 180,
) -> PlanResult:
    """Initialize and validate exported Terraform, then optionally request a plan."""
    from cloudwright.exporter import export_spec
    from cloudwright.exporter.terraform import supports_all_components

    tf, tool = _terraform_binary()
    if not tf:
        return _result(
            tool,
            PlanStep("unavailable", "Install OpenTofu or Terraform to validate the export.", "missing_binary"),
            _preview_after_failure(run_plan, "missing_binary", "Preview requires OpenTofu or Terraform."),
            available=False,
            run_plan=run_plan,
        )

    if run_plan and (over_limit := _preview_vm_limit(spec)):
        blocked = PlanStep("blocked", "Validation did not run because of the VM limit.", "resource_limit")
        skipped = PlanStep("skipped", "Initialization did not run.", "resource_limit")
        return _result(tool, blocked, over_limit, run_plan=True, initialization=skipped)

    try:
        env = _subprocess_env()
        # AzureRM can register providers when it starts, including during a plan.
        env["ARM_RESOURCE_PROVIDER_REGISTRATIONS"] = "none"
        workspace = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    except (OSError, UnicodeError):
        return _workspace_failure(tool, run_plan=run_plan)
    with workspace as tmp:
        try:
            export_spec(spec, "terraform", output_dir=tmp)
            exported = _exported_text(tmp)
            has_full_coverage = not run_plan or supports_all_components(spec)
        except OSError:
            return _workspace_failure(tool, run_plan=run_plan)
        except Exception as exc:
            return _result(
                tool,
                PlanStep("failed", "Terraform export failed.", "export_failed"),
                _preview_after_failure(run_plan, "export_failed", "Preview requires a Terraform export."),
                run_plan=run_plan,
                output=str(exc),
            )

        try:
            init_args = _terraform_init_args(tmp, env)
        except ValueError as exc:
            initialization = PlanStep("unavailable", str(exc), "provider_unavailable")
            init_output = ""
        except OSError:
            return _workspace_failure(tool, run_plan=run_plan)
        else:
            initialization, init_output = _run_step(
                "terraform init",
                [tf, *init_args],
                tmp,
                timeout,
                env,
                exported=exported,
                provider_mirror=bool(env.get("CLOUDWRIGHT_TF_MIRROR")),
                setup=True,
            )
        if initialization.status != "passed":
            return _result(
                tool,
                PlanStep("blocked", "Validation requires successful initialization.", "initialization_failed"),
                _preview_after_failure(
                    run_plan, "initialization_failed", "Preview requires successful initialization."
                ),
                run_plan=run_plan,
                initialization=initialization,
                output=init_output,
            )

        validation, output = _run_step(
            "terraform validate", [tf, "validate", "-no-color"], tmp, timeout, env, exported=exported
        )
        if not run_plan or validation.status != "passed":
            return _result(
                tool,
                validation,
                _preview_after_failure(run_plan, "validation_failed", "Preview requires successful validation."),
                run_plan=run_plan,
                initialization=initialization,
                output=output,
            )

        if not has_full_coverage:
            return _result(
                tool,
                validation,
                PlanStep("blocked", "Terraform preview cannot include all components.", "unsupported_components"),
                run_plan=run_plan,
                initialization=initialization,
            )

        preview, output = _run_step(
            "terraform plan",
            [tf, "plan", "-no-color", "-input=false", "-lock=false", "-refresh=false", "-detailed-exitcode"],
            tmp,
            timeout,
            env,
            exported=exported,
            accepted_codes=(0, 2),
        )
        summary = None
        if preview.status == "passed":
            if result := _PLAN_RESULT_RE.search(output):
                counts = (int(count or 0) for count in result.groups())
                summary = dict(zip(("add", "change", "destroy"), counts, strict=True))
            else:
                preview = PlanStep(
                    "failed", "Terraform plan returned no recognizable result.", "invalid_output", preview.seconds
                )
        return _result(
            tool, validation, preview, run_plan=run_plan, initialization=initialization, summary=summary, output=output
        )


def _pulumi_home(tmp: str, env: dict[str, str]) -> str:
    """Keep the login in the workspace and reuse the provider plugins on this machine."""
    home = Path(tmp) / ".pulumi-home"
    home.mkdir()
    try:
        plugins = Path(env.get("PULUMI_HOME") or Path.home() / ".pulumi").expanduser().resolve() / "plugins"
        if plugins.is_dir():
            (home / "plugins").symlink_to(plugins, target_is_directory=True)
    except (OSError, RuntimeError):
        # Pulumi downloads the plugins when it cannot reuse them.
        pass
    return str(home)


def plan_pulumi(
    spec: ArchSpec,
    *,
    language: str = "python",
    run_plan: bool = True,
    timeout: int = 240,
) -> PlanResult:
    """Preview the exported Pulumi program against a temporary local backend."""
    from cloudwright.exporter import export_spec
    from cloudwright.exporter.pulumi import supports_all_components

    tool = "pulumi-ts" if language in ("ts", "typescript") else "pulumi-python"
    pulumi = shutil.which("pulumi")
    validation = PlanStep("unsupported", "Pulumi targets do not support standalone validation.", "unsupported_target")
    if not run_plan:
        return _result(tool, validation, _validate_only(), available=bool(pulumi), run_plan=False)
    if not pulumi:
        return _result(
            tool,
            validation,
            PlanStep("unavailable", "Install Pulumi to preview this target.", "missing_binary"),
            available=False,
            run_plan=True,
        )
    if over_limit := _preview_vm_limit(spec):
        skipped = PlanStep("skipped", "Initialization did not run.", "resource_limit")
        return _result(tool, validation, over_limit, run_plan=True, initialization=skipped)
    if not supports_all_components(spec, typescript=tool == "pulumi-ts"):
        return _result(
            tool,
            validation,
            PlanStep("blocked", "Pulumi preview cannot include all components.", "unsupported_components"),
            run_plan=True,
        )

    try:
        env = _subprocess_env()
        workspace = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    except (OSError, UnicodeError):
        return _workspace_failure(tool, run_plan=True, validation=validation)
    with workspace as tmp:
        try:
            export_spec(spec, tool, output_dir=tmp)
            exported = _exported_text(tmp)
        except OSError:
            return _workspace_failure(tool, run_plan=True, validation=validation)
        except Exception as exc:
            return _result(
                tool,
                validation,
                PlanStep("blocked", "Pulumi export failed.", "export_failed"),
                run_plan=True,
                output=str(exc),
            )

        backend = Path(tmp) / ".pulumi-state"
        try:
            backend.mkdir()
            home = _pulumi_home(tmp, env)
        except OSError:
            return _workspace_failure(tool, run_plan=True, validation=validation)
        if config := env.pop("PULUMI_OPTION_CONFIG_FILE", None):
            try:
                # Pulumi writes a salt into this file, so it gets a copy that it can change.
                shutil.copyfile(config, Path(tmp) / "Pulumi.dev.yaml")
            except OSError:
                step = PlanStep("blocked", _STACK_CONFIG_MESSAGE, "missing_configuration")
                return _result(tool, validation, step, run_plan=True)
        if passphrase_file := env.get("PULUMI_CONFIG_PASSPHRASE_FILE"):
            # Pulumi runs in the temporary workspace, so a relative path must start at the folder of the user.
            env["PULUMI_CONFIG_PASSPHRASE_FILE"] = str(Path(passphrase_file).absolute())
        else:
            env.setdefault("PULUMI_CONFIG_PASSPHRASE", "")
        env.update(
            {
                "PULUMI_HOME": home,
                "PULUMI_BACKEND_URL": backend.as_uri(),
                "PULUMI_PYTHON_CMD": str(
                    Path(tmp) / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
                ),
                "PULUMI_SKIP_UPDATE_CHECK": "true",
            }
        )
        setup = [("pulumi login", [pulumi, "login", backend.as_uri(), "--non-interactive"])]
        if tool == "pulumi-python":
            setup.extend(
                [
                    ("Python environment setup", [sys.executable, "-m", "venv", ".venv"]),
                    (
                        "Pulumi dependency install",
                        [env["PULUMI_PYTHON_CMD"], "-m", "pip", "install", "-q", "-r", "requirements.txt"],
                    ),
                ]
            )
        else:
            setup.append(("Pulumi dependency install", [shutil.which("npm") or "npm", "install"]))
        setup.append(("pulumi stack init", [pulumi, "stack", "init", "dev", "--non-interactive"]))

        started = perf_counter()
        for name, command in setup:
            step, output = _run_step(name, command, tmp, timeout, env, exported=exported, setup=True)
            if step.status != "passed":
                return _result(
                    tool,
                    validation,
                    PlanStep("blocked", "Preview requires successful setup.", "initialization_failed"),
                    run_plan=True,
                    initialization=step,
                    output=output,
                )
        initialization = PlanStep("passed", "Pulumi local setup succeeded.", seconds=perf_counter() - started)
        preview, output = _run_step(
            "pulumi preview",
            [pulumi, "preview", "--non-interactive", "--diff", "--refresh=false"],
            tmp,
            timeout,
            env,
            exported=exported,
        )
        return _result(tool, validation, preview, run_plan=True, initialization=initialization, output=output)


def plan(
    spec: ArchSpec,
    target: str = "terraform",
    *,
    run_plan: bool = True,
    timeout: int = 180,
    allow_terraform_modules: bool = True,
) -> PlanResult:
    """Dispatch to the right planner for the given target."""
    target = target.lower().strip()
    if target in ("terraform", "tf"):
        if not allow_terraform_modules:
            from cloudwright.exporter.terraform import has_module_blocks

            if has_module_blocks(spec):
                raise ValueError("Terraform module declarations require planning from a trusted local file.")
        return plan_terraform(spec, run_plan=run_plan, timeout=timeout)
    if target in ("pulumi-python", "pulumi-py", "pulumi"):
        return plan_pulumi(spec, language="python", run_plan=run_plan, timeout=timeout)
    if target in ("pulumi-ts", "pulumi-typescript"):
        return plan_pulumi(spec, language="typescript", run_plan=run_plan, timeout=timeout)
    raise ValueError(f"Unknown plan target {target!r}. Use terraform, pulumi-python, or pulumi-ts.")


def plan_untrusted(spec: ArchSpec, target: str, *, run_plan: bool, timeout: int) -> PlanResult:
    """Plan a request without loading Terraform module declarations from it."""
    return plan(spec, target, run_plan=run_plan, timeout=timeout, allow_terraform_modules=False)
