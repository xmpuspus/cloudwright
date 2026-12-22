"""Tests for the Pulumi format dispatch in cloudwright.exporter.export_spec.

Verifies that ``export_spec(spec, "pulumi-ts", output_dir=...)`` writes a
TypeScript Pulumi project and ``export_spec(spec, "pulumi-python", ...)``
writes a Python Pulumi project.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest
import yaml
from cloudwright.exporter import FORMATS, export_spec
from cloudwright.exporter.pulumi import supports_all_components
from cloudwright.registry import ServiceRegistry
from cloudwright.spec import ArchSpec, Component


def _demo_spec() -> ArchSpec:
    return ArchSpec(
        name="Demo",
        provider="aws",
        region="us-east-1",
        components=[
            Component(id="bk", service="s3", provider="aws", label="Bucket", tier=3),
            Component(id="db", service="rds", provider="aws", label="DB", tier=3),
        ],
    )


def test_pulumi_ts_in_supported_formats():
    assert "pulumi-ts" in FORMATS


def test_pulumi_python_in_supported_formats():
    assert "pulumi-python" in FORMATS


def test_pulumi_ts_returns_ts_string():
    spec = _demo_spec()
    out = export_spec(spec, "pulumi-ts")
    assert 'import * as aws from "@pulumi/aws";' in out
    assert "aws.s3.Bucket(" in out


def test_pulumi_python_returns_python_string():
    spec = _demo_spec()
    out = export_spec(spec, "pulumi-python")
    assert "import pulumi_aws as aws" in out
    assert "aws.s3.Bucket(" in out


@pytest.mark.parametrize(("target", "prefix"), [("pulumi-python", "#"), ("pulumi-ts", "//")])
@pytest.mark.parametrize(
    ("provider", "notice"),
    [
        ("aws", "Unsupported AWS service"),
        ("azure", "Unsupported Azure service"),
        ("gcp", "Unsupported GCP service"),
        ("internal", "Unsupported provider"),
    ],
)
def test_unsupported_pulumi_resource_uses_a_fixed_notice(target, prefix, provider, notice):
    spec = _demo_spec()
    spec.components.append(
        Component(
            id="archive",
            service="legacy_storage",
            provider=provider,
            label="Archive label\nRetention details",
        )
    )

    output = export_spec(spec, target)

    assert [line for line in output.splitlines() if "Unsupported" in line] == [f"{prefix} {notice}"]
    assert all(value not in output for value in ("legacy_storage", "Archive label", "Retention details"))
    assert "aws.s3.Bucket(" in output
    if target == "pulumi-python":
        ast.parse(output)


@pytest.mark.parametrize(("target", "runtime"), [("pulumi-python", "python"), ("pulumi-ts", "nodejs")])
@pytest.mark.parametrize(
    ("name", "project_slug"),
    [
        ("Storage: Primary", "storage-primary"),
        ("Storage: Primary\nRetention", "storage-primary-retention"),
        ("existing_stack", "existing-stack"),
        # Pulumi accepts these names, so a deployed stack can already use them.
        ("App-", "app-"),
        ("_internal", "-internal"),
        ("Acme-Inc.", "acme-inc."),
        ("App # primary", "app"),
        (" App\t#2 ", "app"),
        (" App- ", "app-"),
        ('"App-"', "app-"),
        ('"app\\x2dprod"', "app-prod"),
        ("a: b", "a-b"),
        ("{a: b}", "a-b"),
        ("[" * 5000, "cloudwright-stack"),
        ("#1 App", "1-app"),
        ("!!!", "cloudwright-stack"),
    ],
)
def test_pulumi_manifest_serializes_the_authored_description(tmp_path, target, runtime, name, project_slug):
    spec = _demo_spec()
    spec.name = name
    export_spec(spec, target, output_dir=str(tmp_path))

    assert yaml.safe_load((tmp_path / "Pulumi.yaml").read_text()) == {
        "name": project_slug,
        "runtime": runtime,
        "description": name,
    }
    if target == "pulumi-ts":
        assert json.loads((tmp_path / "package.json").read_text())["name"] == project_slug


@pytest.mark.parametrize("additional_providers", [[], [("aws", "s3"), ("azure", "blob_storage")]])
def test_pulumi_imports_the_shared_sdk_once(additional_providers):
    spec = ArchSpec(
        name="Storage",
        provider="gcp",
        region="us-central1",
        components=[
            Component(id=f"{provider}_storage", service=service, provider=provider, label="Storage")
            for provider, service in [("gcp", "cloud_storage"), *additional_providers]
        ],
    )

    python = export_spec(spec, "pulumi-python")
    assert python.splitlines().count("import pulumi") == 1
    assert "pulumi.export(" in python
    ast.parse(python)
    ts = export_spec(spec, "pulumi-ts")
    assert ts.splitlines().count('import * as pulumi from "@pulumi/pulumi";') == 1
    assert ts.count("const dbUsername =") == bool(additional_providers)


def test_pulumi_resource_names_do_not_shadow_the_shared_sdk():
    spec = ArchSpec(
        name="Storage",
        provider="gcp",
        region="us-central1",
        components=[
            Component(id=identifier, service="cloud_storage", provider="gcp", label="Storage")
            for identifier in ("pulumi", "_cw_pulumi")
        ],
    )
    ts = export_spec(spec, "pulumi-ts")
    assert 'const _cw_pulumi = new gcp.storage.Bucket("pulumi", {' in ts
    assert 'const _cw__cw_pulumi = new gcp.storage.Bucket("_cw_pulumi", {' in ts
    assert "const pulumi =" not in ts

    python = export_spec(spec, "pulumi-python")
    bindings = {
        node.targets[0].id
        for node in ast.parse(python).body
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
    }
    assert {"_cw_pulumi", "_cw__cw_pulumi"} <= bindings
    assert "pulumi" not in bindings
    assert "pulumi.export(" in python


@pytest.mark.parametrize(
    ("target", "typescript", "notice"),
    [
        ("pulumi-python", False, "# Unsupported "),
        ("pulumi-ts", True, "// Unsupported "),
    ],
)
def test_pulumi_preview_support_matches_the_exported_catalog(target, typescript, notice):
    registry = ServiceRegistry()
    for provider in registry.list_providers():
        services = [definition.service_key for definition in registry.list_services(provider)]
        for service in [*services, "legacy_storage"]:
            spec = ArchSpec(
                name="Service preview",
                provider=provider,
                region="us-east-1",
                components=[Component(id="workload", label="Workload", service=service, provider=provider)],
            )
            emitted = not any(line.startswith(notice) for line in export_spec(spec, target).splitlines())
            assert supports_all_components(spec, typescript=typescript) == emitted, (provider, service)


@pytest.mark.parametrize(
    ("target", "vpc_lookup", "subnet_lookup", "subnet_reference", "ami_lookup", "ami_reference"),
    [
        (
            "pulumi-python",
            "get_vpc_output",
            "get_subnets_output",
            "default_subnets.ids",
            "get_parameter_output",
            "amazon_linux_ami.value",
        ),
        (
            "pulumi-ts",
            "getVpcOutput",
            "getSubnetsOutput",
            "defaultSubnets.ids",
            "getParameterOutput",
            "amazonLinuxAmi.value",
        ),
    ],
)
@pytest.mark.parametrize(
    ("service", "config", "needs_subnets"),
    [
        ("s3", {}, False),
        ("ec2", {}, False),
        ("alb", {}, True),
        ("nlb", {}, True),
        ("eks", {}, True),
        ("ecs", {}, True),
        ("ecs", {"launch_type": "EC2"}, False),
    ],
)
def test_aws_pulumi_only_emits_lookups_used_by_resources(
    target, vpc_lookup, subnet_lookup, subnet_reference, ami_lookup, ami_reference, service, config, needs_subnets
):
    spec = _demo_spec()
    spec.components = [Component(id="fixture", service=service, provider="aws", label="Fixture", config=config)]

    output = export_spec(spec, target)

    assert (vpc_lookup in output) == needs_subnets
    assert (subnet_lookup in output) == needs_subnets
    assert (subnet_reference in output) == needs_subnets
    if needs_subnets:
        assert output.index(subnet_lookup) < output.index(subnet_reference)
    assert (ami_lookup in output) == (service == "ec2")
    assert (ami_reference in output) == (service == "ec2")
    if service == "ec2":
        assert output.index(ami_lookup) < output.index(ami_reference)


@pytest.mark.parametrize(
    ("target", "secret_call"),
    [("pulumi-python", 'require_secret("dbPassword")'), ("pulumi-ts", 'requireSecret("dbPassword")')],
)
def test_aws_pulumi_only_requires_db_password_for_rds(target, secret_call):
    spec = _demo_spec()
    mixed_output = export_spec(spec, target)
    assert "aws.rds.Instance(" in mixed_output
    assert mixed_output.count(secret_call) == 1

    spec.components = spec.components[:1]
    bucket_output = export_spec(spec, target)
    assert "aws.s3.Bucket(" in bucket_output
    assert secret_call not in bucket_output


@pytest.mark.parametrize(
    ("target", "secret_call"),
    [("pulumi-python", 'require_secret("dbPassword")'), ("pulumi-ts", 'requireSecret("dbPassword")')],
)
@pytest.mark.parametrize(
    ("service", "uses_password"), [("blob_storage", False), ("virtual_machines", True), ("azure_sql", True)]
)
def test_azure_pulumi_needs_db_password_only_for_resources_that_use_it(target, secret_call, service, uses_password):
    spec = ArchSpec(
        name="Azure fixture",
        provider="azure",
        region="eastus",
        components=[Component(id="fixture", provider="azure", service=service, label="Fixture")],
    )

    output = export_spec(spec, target)

    assert output.count(secret_call) == int(uses_password)
    assert "Unsupported Azure service" not in output


def test_pulumi_ts_typescript_alias_works():
    spec = _demo_spec()
    out = export_spec(spec, "pulumi-typescript")
    assert 'import * as aws from "@pulumi/aws";' in out


def test_pulumi_py_alias_works():
    spec = _demo_spec()
    out = export_spec(spec, "pulumi-py")
    assert "import pulumi_aws as aws" in out


def test_pulumi_ts_writes_project_files_to_directory(tmp_path: Path):
    spec = _demo_spec()
    out_dir = tmp_path / "infra"
    export_spec(spec, "pulumi-ts", output_dir=str(out_dir))
    files = sorted(p.name for p in out_dir.iterdir())
    assert files == ["Pulumi.yaml", "index.ts", "package.json", "tsconfig.json"]
    index_ts = (out_dir / "index.ts").read_text()
    assert 'import * as aws from "@pulumi/aws";' in index_ts
    assert "@pulumi/aws" in (out_dir / "package.json").read_text()
    assert "runtime: nodejs" in (out_dir / "Pulumi.yaml").read_text()


def test_pulumi_python_writes_project_files_to_directory(tmp_path: Path):
    spec = _demo_spec()
    out_dir = tmp_path / "infra"
    export_spec(spec, "pulumi-python", output_dir=str(out_dir))
    files = sorted(p.name for p in out_dir.iterdir())
    assert files == ["Pulumi.yaml", "__main__.py", "requirements.txt"]
    main_py = (out_dir / "__main__.py").read_text()
    assert "import pulumi_aws as aws" in main_py
    assert "pulumi-aws" in (out_dir / "requirements.txt").read_text()
    assert "runtime: python" in (out_dir / "Pulumi.yaml").read_text()


def test_pulumi_ts_writes_to_single_file_when_output_is_file(tmp_path: Path):
    spec = _demo_spec()
    out_file = tmp_path / "stack.ts"
    export_spec(spec, "pulumi-ts", output=str(out_file))
    assert out_file.exists()
    assert 'import * as aws from "@pulumi/aws";' in out_file.read_text()


def test_pulumi_python_writes_to_single_file_when_output_is_file(tmp_path: Path):
    spec = _demo_spec()
    out_file = tmp_path / "stack.py"
    export_spec(spec, "pulumi-python", output=str(out_file))
    assert out_file.exists()
    assert "import pulumi_aws as aws" in out_file.read_text()


def test_unknown_format_still_rejects():
    spec = _demo_spec()
    with pytest.raises(ValueError, match="Unknown export format"):
        export_spec(spec, "pulumi-bogus")


def test_pulumi_ts_multi_provider_renders_all_three(tmp_path: Path):
    spec = ArchSpec(
        name="Multi",
        provider="aws",
        region="us-east-1",
        components=[
            Component(id="bk", service="s3", provider="aws", label="B", tier=3),
            Component(id="vm", service="compute_engine", provider="gcp", label="VM", tier=2),
            Component(id="azv", service="virtual_machines", provider="azure", label="A", tier=2),
        ],
    )
    out = export_spec(spec, "pulumi-ts")
    assert "@pulumi/aws" in out
    assert "@pulumi/gcp" in out
    assert "@pulumi/azure-native" in out


def test_pulumi_python_multi_provider_renders_all_three(tmp_path: Path):
    spec = ArchSpec(
        name="Multi",
        provider="aws",
        region="us-east-1",
        components=[
            Component(id="bk", service="s3", provider="aws", label="B", tier=3),
            Component(id="vm", service="compute_engine", provider="gcp", label="VM", tier=2),
            Component(id="azv", service="virtual_machines", provider="azure", label="A", tier=2),
        ],
    )
    out = export_spec(spec, "pulumi-python")
    assert "pulumi_aws" in out
    assert "pulumi_gcp" in out
    assert "pulumi_azure_native" in out
