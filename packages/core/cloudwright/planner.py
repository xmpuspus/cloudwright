"""Validate exported Terraform configuration or preview exported infrastructure."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from time import perf_counter
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from collections.abc import Iterator

    from cloudwright.spec import ArchSpec

_PLAN_RE = re.compile(r"^Plan:\s+(\d+) to add,\s+(\d+) to change,\s+(\d+) to destroy\.?$", re.MULTILINE)
_NO_RESOURCE_CHANGES_RE = re.compile(r"^(No changes\.|Changes to Outputs:)", re.MULTILINE)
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
_TERRAFORM_TEXT_DIAGNOSTIC_RE = re.compile(
    r"^[ \t│]*(?P<severity>Error|Warning):[ \t]*(?P<title>[^\r\n]+?)[ \t]*\r?$", re.MULTILINE
)
# Terraform and Pulumi quote names and source from the spec near an error. That
# text must never select the reason.
_TERRAFORM_SOURCE_LINE_RE = re.compile(
    r"^(?:│ ?)?+[ \t]*+(?:on .* line \d+.*|with [\w-]+\..*,|\d+:.*|[├│].*)$",
    re.MULTILINE,
)
_PULUMI_RESOURCE_LINE_RE = re.compile(r"^[ \t]+[\w-]+:[\w/.-]+:[\w-]+ \(.*\):[ \t]*$", re.MULTILINE)
_INVALID_CONFIG_RE = re.compile(
    r"Argument definition required|Unsupported argument|Invalid block definition|"
    r"Missing required argument|Unsupported block type|configuration is invalid|"
    r"Reference to undeclared|Incorrect attribute value type|Invalid value for",
    re.I,
)
_SAFE_TERRAFORM_ERROR_TITLES = frozenset(
    (
        *_INVALID_CONFIG_TITLES,
        *_PROVIDER_SCHEMA_TITLES,
        "Error in function call",
        "Invalid for_each argument",
        "Invalid function argument",
        "Invalid index",
    )
)
_PROVIDER_SCHEMA_RE = re.compile("|".join(map(re.escape, _PROVIDER_SCHEMA_TITLES)), re.I)
_VARIABLES_RE = re.compile(r"No value for required variable|not set, and has no\s*default", re.I)
_PULUMI_CONFIG_RE = re.compile(
    r"^[ \t]*(?:error|(?:pulumi\.config\.)?ConfigMissingError):[ \t]+Missing required configuration variable\b",
    re.I | re.MULTILINE,
)
_REQUIRED_VARIABLE_RE = re.compile(
    r'\AThe root module input variable "([a-zA-Z_][a-zA-Z0-9_-]{0,127})" is not set, and has no default value\.'
)
_CREDENTIALS_RE = re.compile(r"\bcredential\w*\b|authenticat\w*|access key|accessdenied|unauthorized|forbidden", re.I)
_SETUP_AUTH_RE = re.compile(r"\b(?:E40[13]|HTTP(?:/\d(?:\.\d)?)?\s+40[13])\b", re.I)
_NETWORK_RE = re.compile(
    r"dial tcp|network is unreachable|connection (?:refused|reset)|no such host|"
    r"tls handshake timeout|context deadline exceeded|i/o timeout|request timed out",
    re.I,
)
_PROVIDER_RE = re.compile(r"\b(?:registry\.terraform\.io|registry\.opentofu\.org)/[\w.-]+/[\w.-]+\b")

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
    r"PULUMI_(?:ACCESS_TOKEN|CONFIG_PASSPHRASE|CONFIG_PASSPHRASE_FILE|HOME)"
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
        capture_output=True,
        text=True,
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
    return PlanResult(
        tool=tool,
        available=available,
        validated=validation.status == "passed",
        plan_ran=preview.status == "passed",
        ok=(preview if run_plan else validation).status == "passed",
        summary=summary,
        messages=[step.message for step in (initialization, validation, preview) if step],
        output_tail=_tail(output),
        initialization=initialization,
        validation=validation,
        preview=preview,
    )


def _validate_only() -> PlanStep:
    return PlanStep("skipped", "Preview skipped in validate-only mode.", "validate_only")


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


def _terraform_json_events(output: str) -> Iterator[dict[str, Any]]:
    content = output.lstrip()
    if content.startswith("{"):
        try:
            document, _ = json.JSONDecoder().raw_decode(content)
        except ValueError:
            document = None
        if (
            isinstance(document, dict)
            and isinstance(document.get("format_version"), str)
            and type(document.get("valid")) is bool
        ):
            yield {"type": "validation_report"}
            if isinstance(diagnostics := document.get("diagnostics"), list):
                for diagnostic in diagnostics:
                    yield {"type": "diagnostic", "diagnostic": diagnostic}
            return
    for line in output.splitlines():
        if not line.lstrip().startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


def _terraform_machine_event(event: dict[str, Any]) -> bool:
    event_type = event.get("type")
    return (
        event_type in ("validation_report", "change_summary")
        or (event_type == "diagnostic" and isinstance(event.get("diagnostic"), dict))
        or event.get("@module") == "terraform.ui"
        or (event_type == "version" and "ui" in event)
    )


def _terraform_text_failure_evidence(output: str) -> tuple[str, set[str]]:
    diagnostics = list(_TERRAFORM_TEXT_DIAGNOSTIC_RE.finditer(output))
    if not diagnostics:
        return output, set()
    errors = []
    titles = set()
    for index, diagnostic in enumerate(diagnostics):
        if diagnostic["severity"] != "Error":
            continue
        end = diagnostics[index + 1].start() if index + 1 < len(diagnostics) else len(output)
        errors.append(_TERRAFORM_SOURCE_LINE_RE.sub("", output[diagnostic.start() : end]))
        titles.add(diagnostic["title"])
    return "\n".join(errors), titles


def _pulumi_failure_evidence(output: str) -> str:
    _, _, diagnostics = output.rpartition("\nDiagnostics:\n")
    return _PULUMI_RESOURCE_LINE_RE.sub("", diagnostics)


def _terraform_failure_evidence(output: str) -> tuple[str, set[str]]:
    machine_output = False
    fields: list[str] = []
    titles: set[str] = set()
    for event in _terraform_json_events(output):
        machine_output = machine_output or _terraform_machine_event(event)
        diagnostic = event.get("diagnostic")
        if (
            event.get("type") != "diagnostic"
            or not isinstance(diagnostic, dict)
            or diagnostic.get("severity") != "error"
        ):
            continue
        if isinstance(title := diagnostic.get("summary"), str):
            titles.add(title)
            fields.append(title)
        if isinstance(detail := diagnostic.get("detail"), str):
            fields.append(detail)
    if machine_output:
        return "\n".join(fields), titles
    return _terraform_text_failure_evidence(output)


def _diagnostic(name: str, output: str, seconds: float, *, provider_mirror: bool, setup: bool) -> PlanStep:
    if name.startswith("terraform "):
        output, titles = _terraform_failure_evidence(output)
        if titles.intersection(_INVALID_CONFIG_TITLES):
            return PlanStep(
                "failed", f"{name} failed: generated configuration is invalid.", "invalid_configuration", seconds
            )
        if titles.intersection(_PROVIDER_SCHEMA_TITLES):
            return PlanStep(
                "unavailable", f"{name} could not load the provider schemas.", "provider_schema_unavailable", seconds
            )
    elif name == "pulumi preview":
        output = _pulumi_failure_evidence(output)
    if _VARIABLES_RE.search(output):
        return PlanStep(
            "blocked", f"{name} requires input variables. See the tool output.", "missing_variables", seconds
        )
    if name == "pulumi preview" and _PULUMI_CONFIG_RE.search(output):
        return PlanStep("blocked", "Pulumi preview needs stack configuration.", "missing_configuration", seconds)
    if _NETWORK_RE.search(output):
        return PlanStep("unavailable", f"{name} could not reach a network dependency.", "network", seconds)
    credentials = _CREDENTIALS_RE.search(output)
    if setup and (credentials or _SETUP_AUTH_RE.search(output)):
        return PlanStep(
            "blocked",
            f"{name} needs authentication for its dependency or initialization service.",
            "setup_authentication",
            seconds,
        )
    if credentials:
        return PlanStep("blocked", f"{name} needs valid provider credentials or permissions.", "credentials", seconds)
    if _PROVIDER_SCHEMA_RE.search(output):
        return PlanStep(
            "unavailable", f"{name} could not load the provider schemas.", "provider_schema_unavailable", seconds
        )
    if _INVALID_CONFIG_RE.search(output):
        return PlanStep(
            "failed", f"{name} failed: generated configuration is invalid.", "invalid_configuration", seconds
        )
    if provider_mirror:
        providers = ", ".join(sorted(set(_PROVIDER_RE.findall(output))))
        if providers:
            return PlanStep(
                "unavailable",
                f"{name} could not install the pinned provider from the configured mirror: {providers}.",
                "provider_unavailable",
                seconds,
            )
    return PlanStep("failed", f"{name} did not complete. See the tool output.", "tool_failure", seconds)


def _process_text(output: str | bytes | None) -> str:
    return output.decode(errors="replace") if isinstance(output, bytes) else output or ""


def _run_step(
    name: str,
    command: list[str],
    tmp: str,
    timeout: int,
    env: dict[str, str],
    *,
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
        return _diagnostic(name, output, seconds, provider_mirror=provider_mirror, setup=setup), output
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
        # Terraform quoted strings treat these as template openings.
        path = json.dumps(str(mirror_path).replace("${", "$${").replace("%{", "%%{"), ensure_ascii=False)
        config.write_text(f"provider_installation {{\n  filesystem_mirror {{\n    path = {path}\n  }}\n}}\n")
        env["TF_CLI_CONFIG_FILE"] = str(config)
        env.pop("TF_PLUGIN_CACHE_DIR", None)
    return args


def _terraform_json_summary(output: str) -> tuple[dict[str, int] | None, bool, list[str], list[str]]:
    """Read counts, known error titles, and input names from machine UI events."""
    machine_output = False
    summary = None
    missing_variables: list[str] = []
    error_titles: list[str] = []
    for event in _terraform_json_events(output):
        machine_output = machine_output or _terraform_machine_event(event)
        event_type = event.get("type")
        if event_type == "diagnostic":
            diagnostic = event.get("diagnostic")
            if not isinstance(diagnostic, dict) or diagnostic.get("severity") != "error":
                continue
            title = diagnostic.get("summary")
            if title == "No value for required variable":
                detail = diagnostic.get("detail")
                match = _REQUIRED_VARIABLE_RE.match(detail) if isinstance(detail, str) else None
                if match and match[1] not in missing_variables and len(missing_variables) < 8:
                    missing_variables.append(match[1])
            if (
                isinstance(title, str)
                and title in _SAFE_TERRAFORM_ERROR_TITLES
                and title not in error_titles
                and len(error_titles) < 8
            ):
                error_titles.append(title)
        if event_type != "change_summary":
            continue
        changes = event.get("changes")
        if isinstance(changes, dict) and changes.get("operation") == "plan":
            counts = {
                key: changes.get(field) for key, field in (("add", "add"), ("change", "change"), ("destroy", "remove"))
            }
            if all(type(count) is int and count >= 0 for count in counts.values()):
                summary = counts
    return summary, machine_output, missing_variables, error_titles


def _terraform_machine_result(
    action: str, step: PlanStep, missing_variables: list[str], error_titles: list[str]
) -> tuple[PlanStep, str]:
    if step.reason == "tool_failure":
        step = replace(step, message=f"Terraform {action} did not complete.")
    elif step.reason == "missing_variables":
        step = replace(step, message=f"Terraform {action} requires input variables.")
    if step.reason == "missing_variables" and missing_variables:
        return step, "Required variable has no value: " + ", ".join(missing_variables)
    if step.status != "passed" and error_titles:
        return step, "Terraform reported: " + ", ".join(error_titles)
    return step, step.message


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
                provider_mirror=bool(env.get("CLOUDWRIGHT_TF_MIRROR")),
                setup=True,
            )
        if initialization.status != "passed":
            _, machine_output, missing_variables, error_titles = _terraform_json_summary(init_output)
            if machine_output:
                initialization, init_output = _terraform_machine_result(
                    "init", initialization, missing_variables, error_titles
                )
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

        validation, output = _run_step("terraform validate", [tf, "validate", "-no-color"], tmp, timeout, env)
        if not run_plan or validation.status != "passed":
            _, machine_output, missing_variables, error_titles = _terraform_json_summary(output)
            if machine_output:
                validation, output = _terraform_machine_result("validate", validation, missing_variables, error_titles)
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
            accepted_codes=(0, 2),
        )
        json_summary, machine_output, missing_variables, error_titles = _terraform_json_summary(output)
        summary = None
        if preview.status == "passed":
            if machine_output:
                summary = json_summary
            elif match := _PLAN_RE.search(output):
                summary = dict(zip(("add", "change", "destroy"), map(int, match.groups()), strict=True))
            elif _NO_RESOURCE_CHANGES_RE.search(output):
                summary = {"add": 0, "change": 0, "destroy": 0}
            if summary is None:
                preview = PlanStep(
                    "failed", "Terraform plan returned no recognizable result.", "invalid_output", preview.seconds
                )
        if machine_output:
            preview, output = _terraform_machine_result("plan", preview, missing_variables, error_titles)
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
        env.update(
            {
                "PULUMI_HOME": home,
                "PULUMI_BACKEND_URL": backend.as_uri(),
                "PULUMI_CONFIG_PASSPHRASE": env.get("PULUMI_CONFIG_PASSPHRASE", ""),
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
            step, output = _run_step(name, command, tmp, timeout, env, setup=True)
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
