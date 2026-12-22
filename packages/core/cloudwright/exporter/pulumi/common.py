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

import keyword
import re
from collections import Counter
from functools import cache, lru_cache
from typing import TYPE_CHECKING

import yaml

from cloudwright.exporter.replicas import ReplicaNames
from cloudwright.exporter.text import comment_text, quoted
from cloudwright.providers import VM_SERVICES, vm_count

if TYPE_CHECKING:
    from cloudwright.spec import ArchSpec, Component

# Component ids allow dashes, which neither language allows in a name.
_TS_PY_VAR = re.compile(r"[^a-zA-Z0-9_]")

TS_EXPORT_NAME = "architectureName"

# The last four belong to the CommonJS module that tsc emits.
_JS_RESERVED = frozenset(
    """
    arguments await break case catch class const continue debugger default delete do else enum eval export extends
    false finally for function if implements import in instanceof interface let new null package private protected
    public return static super switch this throw true try typeof var void while with yield
    exports require module Object
    """.split()
)
_PYTHON_RESERVED = frozenset(keyword.kwlist)

# The services that bind names besides the plain one, with the word each name adds.
_DERIVED_PARTS = {
    ("aws", "s3"): ("bucket",),
    ("aws", "ecs"): ("cluster", "service"),
    ("azure", "virtual_machines"): ("nic",),
    ("azure", "azure_sql"): ("server", "db"),
    ("azure", "azure_functions"): ("plan",),
}


def _ts_string(value: object) -> str:
    """Safely-quoted TypeScript string literal for ``value``."""
    return quoted(value).replace("`", "\\`")


def _py_string(value: object) -> str:
    """Safely-quoted Python string literal for ``value``."""
    return quoted(value)


@cache
def _reserved_names(typescript: bool) -> frozenset[str]:
    """The keywords, and every name that a header or preamble binds."""
    # Imported here because each provider module imports this one.
    from cloudwright.exporter.pulumi import aws_python, aws_ts, azure_python, azure_ts, gcp_python, gcp_ts
    from cloudwright.spec import ArchSpec

    spec = ArchSpec(name="preamble")
    header, aws, gcp, azure = (
        (header_ts, aws_ts, gcp_ts, azure_ts) if typescript else (header_py, aws_python, gcp_python, azure_python)
    )
    source = "\n".join(
        [
            *header(""),
            *aws.render_aws_preamble(needs_default_subnets=True, needs_default_ami=True),
            *gcp.render_gcp_preamble(spec),
            *azure.render_azure_preamble(spec),
        ]
    )
    if typescript:
        bound = re.findall(r"^(?:const|import \* as) (\w+)", source, flags=re.MULTILINE)
        return _JS_RESERVED | {TS_EXPORT_NAME, *bound}
    bound = re.findall(r"^(?:import (?:\w+ as )?(\w+)$|(\w+) =)", source, flags=re.MULTILINE)
    return _PYTHON_RESERVED | {imported or assigned for imported, assigned in bound}


@lru_cache(maxsize=4)
def _var_names(components: tuple[tuple[str, str, str, bool], ...], typescript: bool) -> list[str]:
    """One free variable name for each (provider, service, id, looped) of a whole program.

    Components claim names in spec order. A component keeps its id as its name
    unless that name, or a name derived from it, is reserved or already claimed.
    Node, tsc and Python bind names that start with two underscores, so those
    are reserved as a group.
    """
    taken = set(_reserved_names(typescript))
    # The number of prefixes already tried for an id, so that equal ids do not try them again.
    tried: Counter[tuple[str, tuple[str, ...], bool]] = Counter()
    names = []
    for provider, service, identifier, looped in components:
        plain = _TS_PY_VAR.sub("_", identifier)
        parts = _DERIVED_PARTS.get((provider, service), ())
        while True:
            count = tried[plain, parts, looped]
            name = plain if count == 0 else f"_cw{count if count > 1 else ''}_{plain}"
            claimed = {name, *(name + part.capitalize() if typescript else f"{name}_{part}" for part in parts)}
            if looped:
                # The loop index has this form in both languages.
                claimed.add(f"{name}_replica")
            if not claimed & taken and not name.startswith("__"):
                break
            tried[plain, parts, looped] += 1
        names.append(name)
        taken |= claimed
    return names


def _var_name(component: Component, spec: ArchSpec, *, typescript: bool) -> str:
    """The variable name for ``component``, free in the whole program that ``spec`` renders to."""
    keys = []
    for c in spec.components:
        provider = c.provider.lower()
        keys.append((provider, c.service, c.id, VM_SERVICES.get(provider) == c.service and vm_count(c.config) != 1))
    names = _var_names(tuple(keys), typescript)
    return next(name for other, name in zip(spec.components, names, strict=True) if other is component)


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


def _dns_name(component_id: str) -> str:
    """DNS-safe label (lowercase, dash-separated) for resource ``name`` props."""
    return component_id.replace("_", "-").lower()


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


def header_ts(spec_name: str) -> list[str]:
    """Top-of-file comment for a generated index.ts."""
    return [
        "// Generated by Cloudwright (https://github.com/xmpuspus/cloudwright)",
        f"// Architecture: {comment_text(spec_name)}",
        "",
        'import * as pulumi from "@pulumi/pulumi";',
    ]


def header_py(spec_name: str) -> list[str]:
    """Top-of-file comment for a generated __main__.py."""
    return [
        "# Generated by Cloudwright (https://github.com/xmpuspus/cloudwright)",
        # Python reads an encoding declaration from lines 1 and 2, so user text starts on line 3.
        "#",
        f"# Architecture: {comment_text(spec_name)}",
        "",
        "import pulumi",
    ]


# ---------------------------------------------------------------------------
# Project file templates (Pulumi.yaml, package.json, requirements.txt).
# ---------------------------------------------------------------------------


def _project_name(spec_name: str) -> str:
    # Pulumi stores this name in each stack, so a name that worked in 1.10.0 must stay the same.
    # That release wrote the name without quotes, so read it as YAML does. Pulumi refuses more than 100 characters.
    name = _dns_name(comment_text(spec_name))
    try:
        stored = yaml.load(f"name: {name[:1000]}", Loader=yaml.BaseLoader)["name"]
    except (yaml.YAMLError, RecursionError):
        stored = None
    if isinstance(stored, str) and re.fullmatch(r"[A-Za-z0-9._-]+", stored):
        return stored
    return re.sub(r"[^a-z0-9.-]+", "-", name).strip("-.") or "cloudwright-stack"


def _pulumi_yaml(spec_name: str, runtime: str) -> str:
    # A JSON string is also a YAML string, and it keeps names such as "123" or "true" as text.
    name, description = quoted(_project_name(spec_name)), quoted(spec_name or "cloudwright-stack")
    return f"name: {name}\nruntime: {runtime}\ndescription: {description}\n"


def pulumi_yaml_ts(spec_name: str) -> str:
    """Pulumi.yaml for a TypeScript project."""
    return _pulumi_yaml(spec_name, "nodejs")


def pulumi_yaml_python(spec_name: str) -> str:
    """Pulumi.yaml for a Python project."""
    return _pulumi_yaml(spec_name, "python")


def package_json(spec_name: str, providers: set[str]) -> str:
    """package.json declaring the @pulumi/* SDK deps for the given providers."""
    safe_name = _project_name(spec_name)
    deps = {
        "@pulumi/pulumi": "^3.130.0",
    }
    if "aws" in providers:
        deps["@pulumi/aws"] = "^6.56.0"
    if "gcp" in providers:
        deps["@pulumi/gcp"] = "^8.10.0"
    if "azure" in providers:
        deps["@pulumi/azure-native"] = "^2.70.0"

    dep_lines = ",\n".join(f'    "{k}": "{v}"' for k, v in sorted(deps.items()))
    return (
        "{\n"
        f'  "name": "{safe_name}",\n'
        '  "main": "index.ts",\n'
        '  "devDependencies": {\n'
        '    "@types/node": "^20"\n'
        "  },\n"
        '  "dependencies": {\n'
        f"{dep_lines}\n"
        "  }\n"
        "}\n"
    )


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
