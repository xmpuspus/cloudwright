"""Shared helpers for the Pulumi exporters.

The Pulumi exporters emit two dialects from the same ArchSpec:

- TypeScript (``@pulumi/aws``, ``@pulumi/gcp``, ``@pulumi/azure-native``)
- Python    (``pulumi_aws``, ``pulumi_gcp``, ``pulumi_azure_native``)

Every user-controlled string field (``c.id``, ``c.label``, ``spec.region``,
``spec.metadata.gcp_project``...) is interpolated via :func:`_ts_string` or
:func:`_py_string` so that hostile values cannot break out of their string
literal and inject arbitrary Pulumi code. These mirror ``_hcl_quote`` in the
Terraform exporter.

The same safe-by-default posture as the v1.3 Terraform exporter applies:
S3 public access blocked, RDS encrypted with backups, EC2 IMDSv2, DynamoDB
SSE+PITR, etc.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING

import yaml

from cloudwright.exporter.comments import line_comment as _safe_comment
from cloudwright.exporter.replicas import ReplicaNames
from cloudwright.providers import vm_count

if TYPE_CHECKING:
    from cloudwright.spec import ArchSpec

# TypeScript identifier safety: must start with a letter/underscore/dollar and
# may contain letters, digits, underscores, dollars. We additionally lowercase
# and replace dashes with underscores so that user-supplied component IDs
# (which already pass ``[a-zA-Z_][a-zA-Z0-9_-]*``) become valid var names.
_TS_PY_VAR = re.compile(r"[^a-zA-Z0-9_]")


def _ts_string(value: object) -> str:
    """Safely-quoted TypeScript string literal for ``value``.

    Escapes backslashes, double quotes, backticks, and newlines so that
    user-controlled fields cannot escape the string literal.
    """
    s = "" if value is None else str(value)
    escaped = s.replace("\\", "\\\\").replace('"', '\\"').replace("`", "\\`").replace("\r", "\\r").replace("\n", "\\n")
    return f'"{escaped}"'


def _py_string(value: object) -> str:
    """Safely-quoted Python string literal for ``value``.

    ``repr()`` produces a Python literal with all required escaping, but for
    consistency we always emit double-quoted strings.
    """
    s = "" if value is None else str(value)
    escaped = s.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "\\r").replace("\n", "\\n")
    return f'"{escaped}"'


def _var_name(component_id: str, spec: "ArchSpec | None" = None) -> str:
    """Translate a component id into a safe TypeScript / Python identifier.

    Component ids match ``[a-zA-Z_][a-zA-Z0-9_-]*``; we just convert dashes to
    underscores. We also fall back to a prefixed name if the id begins with a
    digit (which ``_ID_PATTERN`` already disallows, but the cost of being
    defensive is one ``re.match`` call).
    """
    name = _TS_PY_VAR.sub("_", component_id)
    if not name or not re.match(r"^[a-zA-Z_]", name):
        name = f"r_{name}"
    if spec is not None and name in {"pulumi", "aws", "gcp", "azure", "azure_native"}:
        used = {_var_name(component.id) for component in spec.components}
        name = f"_cloudwright_{name}"
        while name in used:
            name = f"_{name}"
    return name


def _dns_name(component_id: str) -> str:
    """DNS-safe label (lowercase, dash-separated) for resource ``name`` props."""
    return component_id.replace("_", "-").lower()


def python_replica_name(name: str, count: int, index: str, replicas: ReplicaNames) -> str:
    primary = _py_string(name)
    if count == 1:
        return primary
    prefix = _py_string(replicas.prefix(name))
    return f'{primary} if {index} == 0 else {prefix} + "{{}}".format({index} + 1)'


def ts_replica_name(name: str, count: int, index: str, replicas: ReplicaNames) -> str:
    primary = _ts_string(name)
    if count == 1:
        return primary
    prefix = _ts_string(replicas.prefix(name))
    return f"{index} === 0 ? {primary} : {prefix} + ({index} + 1)"


def python_replicas(lines: list[str], count: int, index: str) -> list[str]:
    if count == 1:
        return lines
    return [
        f"{index} = 0",
        f"while {index} < {count}:",
        *(f"    {line}" if line else "" for line in lines),
        f"    {index} += 1",
    ]


def ts_replicas(lines: list[str], count: int, index: str) -> list[str]:
    if count == 1:
        return lines
    return [
        f"for (let {index} = 0; {index} < {count}; {index}++) {{",
        *(f"  {line}" if line else "" for line in lines),
        "}",
    ]


def aws_preamble_lookups(spec: ArchSpec) -> tuple[bool, bool]:
    """Report whether the AWS resources use the default subnets and AMI."""
    components = [component for component in spec.components if component.provider.lower() == "aws"]
    needs_default_subnets = any(
        component.service in ("alb", "nlb", "eks")
        or (component.service == "ecs" and component.config.get("launch_type", "FARGATE") == "FARGATE")
        for component in components
    )
    needs_default_ami = any(component.service == "ec2" and vm_count(component.config) > 0 for component in components)
    return needs_default_subnets, needs_default_ami


def header_ts(spec_name: str, *, uses_pulumi: bool) -> list[str]:
    """Top-of-file comment for a generated index.ts."""
    return [
        "// Generated by Cloudwright (https://github.com/xmpuspus/cloudwright)",
        f"// Architecture: {_safe_comment(spec_name)}",
        "",
        *(['import * as pulumi from "@pulumi/pulumi";', ""] if uses_pulumi else []),
    ]


def header_py(spec_name: str) -> list[str]:
    """Top-of-file comment for a generated __main__.py."""
    return [
        "# Generated by Cloudwright (https://github.com/xmpuspus/cloudwright)",
        f"# Architecture: {_safe_comment(spec_name)}",
        "",
        "import pulumi",
        "",
    ]


# ---------------------------------------------------------------------------
# Project file templates (Pulumi.yaml, package.json, requirements.txt).
# ---------------------------------------------------------------------------


def _project_name(spec_name: str) -> str:
    legacy_name = _dns_name(_safe_comment(spec_name))
    return re.sub(r"[^a-z0-9._-]+", "-", legacy_name).strip("-._") or "cloudwright-stack"


def _pulumi_yaml(spec_name: str, runtime: str) -> str:
    return yaml.safe_dump(
        {"name": _project_name(spec_name), "runtime": runtime, "description": spec_name or "cloudwright-stack"},
        sort_keys=False,
        allow_unicode=True,
    )


def pulumi_yaml_ts(spec_name: str) -> str:
    """Pulumi.yaml for a TypeScript project."""
    return _pulumi_yaml(spec_name, "nodejs")


def pulumi_yaml_python(spec_name: str) -> str:
    """Pulumi.yaml for a Python project."""
    return _pulumi_yaml(spec_name, "python")


def package_json(spec_name: str, providers: set[str]) -> str:
    """package.json declaring the @pulumi/* SDK deps for the given providers."""
    deps = {"@pulumi/pulumi": "^3.130.0"}
    if "aws" in providers:
        deps["@pulumi/aws"] = "^6.56.0"
    if "gcp" in providers:
        deps["@pulumi/gcp"] = "^8.10.0"
    if "azure" in providers:
        deps["@pulumi/azure-native"] = "^2.70.0"

    package = {
        "name": _project_name(spec_name),
        "main": "index.ts",
        "devDependencies": {"@types/node": "^20"},
        "dependencies": dict(sorted(deps.items())),
    }
    return json.dumps(package, indent=2) + "\n"


def requirements_txt(providers: set[str]) -> str:
    """requirements.txt for a Python Pulumi project."""
    deps = ["pulumi>=3.130.0,<4.0.0"]
    if "aws" in providers:
        deps.append("pulumi-aws>=6.56.0,<7.0.0")
    if "gcp" in providers:
        deps.append("pulumi-gcp>=8.10.0,<9.0.0")
    if "azure" in providers:
        deps.append("pulumi-azure-native>=2.70.0,<3.0.0")
    return "\n".join(deps) + "\n"


def tsconfig_json() -> str:
    """Minimal tsconfig.json for a Pulumi TypeScript project."""
    return (
        "{\n"
        '  "compilerOptions": {\n'
        '    "strict": true,\n'
        '    "outDir": "bin",\n'
        '    "target": "es2020",\n'
        '    "module": "commonjs",\n'
        '    "moduleResolution": "node",\n'
        '    "sourceMap": true,\n'
        '    "experimentalDecorators": true,\n'
        '    "pretty": true,\n'
        '    "noFallthroughCasesInSwitch": true,\n'
        '    "noImplicitReturns": true,\n'
        '    "forceConsistentCasingInFileNames": true\n'
        "  },\n"
        '  "files": ["index.ts"]\n'
        "}\n"
    )
