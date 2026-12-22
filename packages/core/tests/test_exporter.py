"""Tests for all exporters — terraform, cloudformation, mermaid, sbom, aibom, compliance."""

import json
import re

import pytest
import yaml
from cloudwright.spec import (
    ArchSpec,
    Boundary,
    Component,
    Connection,
    Constraints,
    ValidationCheck,
    ValidationResult,
)


def _spec_with_boundaries() -> ArchSpec:
    return ArchSpec(
        name="Bounded App",
        components=[
            Component(id="web", service="ec2", provider="aws", label="Web", tier=2),
            Component(id="db", service="rds", provider="aws", label="DB", tier=3),
        ],
        connections=[Connection(source="web", target="db")],
        boundaries=[
            Boundary(id="vpc_main", kind="vpc", label="Main VPC", component_ids=["web", "db"]),
        ],
    )


def _sample_spec() -> ArchSpec:
    return ArchSpec(
        name="Test Web App",
        provider="aws",
        region="us-east-1",
        components=[
            Component(id="cdn", service="cloudfront", provider="aws", label="CDN", tier=0),
            Component(
                id="alb",
                service="alb",
                provider="aws",
                label="Load Balancer",
                tier=1,
            ),
            Component(
                id="web",
                service="ec2",
                provider="aws",
                label="Web Servers",
                tier=2,
                config={"instance_type": "m5.large", "count": 2},
            ),
            Component(
                id="db",
                service="rds",
                provider="aws",
                label="PostgreSQL",
                tier=3,
                config={"engine": "postgres", "instance_class": "db.r5.large", "multi_az": True},
            ),
        ],
        connections=[
            Connection(source="cdn", target="alb", label="HTTPS", protocol="HTTPS", port=443),
            Connection(source="alb", target="web", label="HTTP", protocol="HTTP", port=80),
            Connection(source="web", target="db", label="PostgreSQL", protocol="TCP", port=5432),
        ],
    )


class TestTerraformExporter:
    def test_renders_hcl(self):
        from cloudwright.exporter.terraform import render

        hcl = render(_sample_spec())
        assert "terraform" in hcl.lower() or "provider" in hcl.lower()
        assert "aws" in hcl

    def test_includes_all_components(self):
        from cloudwright.exporter.terraform import render

        hcl = render(_sample_spec())
        # Should reference all components
        assert "web" in hcl.lower()
        assert "db" in hcl.lower() or "rds" in hcl.lower() or "postgresql" in hcl.lower()

    @pytest.mark.parametrize(
        ("provider", "service"),
        [("aws", "s3"), ("gcp", "cloud_storage"), ("azure", "blob_storage"), ("databricks", "databricks_cluster")],
    )
    def test_a_provider_has_one_name_in_the_export(self, provider, service):
        from cloudwright.exporter.terraform import render

        part = Component(id="part", service=service, provider=provider, label="Part")
        hcl = render(ArchSpec(name="x", provider="aws", region="eu-west-1", components=[part]))
        # Terraform ignores a provider block if required_providers has that provider under another name.
        names = re.findall(r'^provider "(\w+)"', hcl, re.M)
        assert len(names) == 1 and names == re.findall(r"^    (\w+) = \{$", hcl, re.M)

    def test_a_gcp_export_sets_a_project_only_if_the_design_has_one(self):
        from cloudwright.exporter.terraform import render

        part = Component(id="part", service="gke", provider="gcp", label="Part")
        spec = ArchSpec(name="x", provider="gcp", region="us-central1", components=[part])
        assert "  project = " not in render(spec)
        spec.metadata["gcp_project"] = "web-1"
        assert '  project = "web-1"' in render(spec)

    @pytest.mark.parametrize(
        ("region", "metadata", "expected"),
        [
            ("us-east-1", {}, []),
            ("us-east-1", {"gcp_region": "us-west1"}, ["us-west1"]),
            ("europe-west4", {}, ["europe-west4"]),
            ("us-east1", {}, ["us-east1"]),
            ("northamerica-northeast1", {}, ["northamerica-northeast1"]),
            ("eastus", {}, []),
            ("westus2", {}, []),
            ("us-central1-a", {}, ["us-central1"]),
        ],
    )
    def test_the_google_provider_gets_only_a_gcp_region(self, region, metadata, expected):
        from cloudwright.exporter.terraform.common import provider_block

        block = provider_block("gcp", ArchSpec(name="x", provider="aws", region=region, metadata=metadata))
        assert re.findall(r'region  = "(.*)"', block) == expected

    @pytest.mark.parametrize(
        ("fmt", "line"),
        [
            ("terraform", 'identifier              = "orders-db"'),
            ("pulumi-python", 'identifier="orders-db",'),
            ("pulumi-ts", 'identifier: "orders-db",'),
            ("cloudformation", "DBInstanceIdentifier: orders-db\n"),
        ],
    )
    def test_an_aws_database_identifier_has_no_underscore(self, fmt, line):
        from cloudwright.exporter import export_spec

        db = Component(id="orders_db", service="rds", provider="aws", label="Orders")
        assert line in export_spec(ArchSpec(name="x", provider="aws", region="us-east-1", components=[db]), fmt)

    def test_writes_to_dir(self, tmp_path):
        from cloudwright.exporter.terraform import render

        spec = _sample_spec()
        content = render(spec)
        out_dir = tmp_path / "infra"
        out_dir.mkdir()
        (out_dir / "main.tf").write_text(content)
        assert (out_dir / "main.tf").exists()
        assert len((out_dir / "main.tf").read_text()) > 100

    def test_terraform_validate(self, tmp_path):
        """Generated Terraform passes `terraform validate`."""
        import shutil
        import subprocess

        if not shutil.which("terraform"):
            import pytest

            pytest.skip("terraform not installed")

        from cloudwright.exporter.terraform import render

        hcl = render(_sample_spec())
        tf_dir = tmp_path / "tf"
        tf_dir.mkdir()
        (tf_dir / "main.tf").write_text(hcl)

        init = subprocess.run(
            ["terraform", "init", "-backend=false"],
            cwd=str(tf_dir),
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert init.returncode == 0, f"terraform init failed: {init.stderr}"

        validate = subprocess.run(
            ["terraform", "validate"],
            cwd=str(tf_dir),
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert validate.returncode == 0, f"terraform validate failed: {validate.stderr}"


@pytest.mark.parametrize(
    ("service", "config", "expected"),
    [
        ("s3", {}, set()),
        ("ec2", {}, {"aws_vpc", "aws_subnets", "aws_ssm_parameter"}),
        ("alb", {}, {"aws_vpc", "aws_subnets"}),
        ("nlb", {}, {"aws_vpc", "aws_subnets"}),
        ("eks", {}, {"aws_vpc", "aws_subnets"}),
        ("ecs", {}, {"aws_vpc", "aws_subnets"}),
        ("ecs", {"launch_type": "EC2"}, set()),
        ("ebs", {}, {"aws_availability_zones"}),
    ],
)
def test_terraform_declares_only_aws_lookups_used_by_standalone_resources(service, config, expected):
    from cloudwright.exporter.terraform import render

    spec = ArchSpec(
        name="App",
        provider="aws",
        region="us-east-1",
        components=[Component(id="main", service=service, provider="aws", label="App", tier=2, config=config)],
    )

    hcl = render(spec)

    assert set(re.findall(r'^data "(aws_\w+)"', hcl, flags=re.MULTILINE)) == expected
    assert set(re.findall(r"\bdata\.(aws_\w+)\.", hcl)) == expected


def test_terraform_does_not_add_aws_lookups_for_components_replaced_by_modules():
    from cloudwright.exporter.terraform import render

    spec = ArchSpec(
        name="App",
        provider="aws",
        region="us-east-1",
        components=[Component(id="main", service="ec2", provider="aws", label="App", tier=2)],
        metadata={
            "modules": {
                "instances": {
                    "compute": {
                        "approved": True,
                        "component_ids": ["main"],
                        "expected_component_count": 1,
                        "terraform": {"source": "./compute-module"},
                    }
                }
            }
        },
    )

    hcl = render(spec)

    assert 'module "compute"' in hcl
    assert 'resource "aws_instance"' not in hcl
    assert not re.search(r'^data "aws_', hcl, flags=re.MULTILINE)


class TestCloudFormationExporter:
    def test_renders_yaml(self):
        from cloudwright.exporter.cloudformation import render

        cfn = render(_sample_spec())
        assert "AWSTemplateFormatVersion" in cfn
        assert "Resources" in cfn

    def test_skips_non_aws(self):
        from cloudwright.exporter.cloudformation import render

        spec = ArchSpec(
            name="GCP App",
            provider="gcp",
            region="us-central1",
            components=[
                Component(id="vm", service="compute_engine", provider="gcp", label="VM", tier=2),
            ],
            connections=[],
        )
        cfn = render(spec)
        # Should still produce valid template structure even with no AWS components
        assert "AWSTemplateFormatVersion" in cfn


def test_a_cloudformation_component_keeps_the_key_that_it_had():
    from cloudwright.exporter.cloudformation import render

    ids = ["orders_db", "orders-db", "orders_db2"]
    parts = [Component(id=i, service="sqs", provider="aws", label=i) for i in ids]
    resources = yaml.safe_load(render(ArchSpec(name="x", components=parts)))["Resources"]
    named = {key: resource["Properties"]["Tags"][0]["Value"] for key, resource in resources.items()}
    assert named == {"OrdersDb": "orders-db", "OrdersDb3": "orders_db", "OrdersDb2": "orders_db2"}


def test_cloudformation_creates_each_machine_of_a_vm_count():
    from cloudwright.exporter.cloudformation import render

    def machines(label="VM", **counts):
        config = {"machine_type": "m5.large"}
        parts = [
            Component(id=i, service="ec2", provider="aws", label=label, config={**config, "count": count})
            for i, count in counts.items()
        ]
        text = render(ArchSpec(name="x", components=parts))
        assert "&id" not in text
        resources = yaml.safe_load(text)["Resources"]
        assert all(resource["Properties"]["InstanceType"] == "m5.large" for resource in resources.values())
        return list(resources)

    assert machines(web=3) == ["Web", "WebReplica2", "WebReplica3"]
    assert machines(web=0, api=1) == ["Api"]
    assert machines(web=2, web_replica2=1) == ["Web", "WebReplica3", "WebReplica2"]
    assert len(machines(web=500)) == 500
    with pytest.raises(ValueError, match="at most 500 resources and 1 MB"):
        machines(web=10**9)
    with pytest.raises(ValueError, match="only VMs with a count of zero"):
        machines(web=0)


def test_a_cloudformation_template_is_not_refused_for_a_setting_that_it_does_not_hold():
    from cloudwright.exporter.cloudformation import render

    config = {"count": 100, "user_data": "x" * 12_000}
    part = Component(id="web", service="ec2", provider="aws", label="Web", config=config)
    assert len(render(ArchSpec(name="x", components=[part]))) < 50_000


@pytest.mark.parametrize(
    ("name", "component_id", "label", "count"),
    [
        ("x", "web", "x" * 100_000, 400),
        ("x", "w" * 100_000, "Web", 400),
        # The copies have fewer characters than the limit, and more bytes.
        ("x", "web", "é" * 60_000, 9),
        ("x" * 560_000, "web", "Web", 1),
    ],
    ids=["label", "id", "bytes", "name"],
)
def test_a_cloudformation_template_stays_within_one_megabyte(monkeypatch, name, component_id, label, count):
    from cloudwright.exporter import cloudformation

    def export(count, label=label):
        config = {"count": count}
        part = Component(id=component_id, service="ec2", provider="aws", label=label, config=config)
        return cloudformation.render(ArchSpec(name=name, components=[part]))

    if count > 1:
        assert len(export(1)) < 1_000_000
    if count == 400:
        # The refusal comes before the copies fill the memory.
        monkeypatch.setattr(cloudformation.yaml, "dump", None)
    with pytest.raises(ValueError, match="at most 500 resources and 1 MB"):
        export(count)


class TestMermaidExporter:
    @pytest.mark.parametrize(
        "word", ["__proto__", "constructor", "toString", "valueOf", "hasOwnProperty", "__defineGetter__"]
    )
    def test_a_javascript_object_name_is_not_a_node_id(self, word):
        from cloudwright.exporter.mermaid import render

        part = Component(id=word, service="ec2", provider="aws", label="Part")
        assert f"{word}_[" in render(ArchSpec(name="x", components=[part]))

    def test_renders_flowchart(self):
        from cloudwright.exporter.mermaid import render

        mmd = render(_sample_spec())
        assert "flowchart" in mmd.lower() or "graph" in mmd.lower()

    def test_includes_nodes(self):
        from cloudwright.exporter.mermaid import render

        mmd = render(_sample_spec())
        assert "cdn" in mmd.lower() or "CDN" in mmd
        assert "web" in mmd.lower() or "Web" in mmd

    def test_includes_edges(self):
        from cloudwright.exporter.mermaid import render

        mmd = render(_sample_spec())
        assert "-->" in mmd

    def test_includes_classdefs(self):
        from cloudwright.exporter.mermaid import render

        mmd = render(_sample_spec())
        assert "classDef compute" in mmd

    def test_database_cylinder_shape(self):
        from cloudwright.exporter.mermaid import render

        mmd = render(_sample_spec())
        # RDS is database category -> cylinder -> [(Label)] syntax
        assert "db[(" in mmd or "[(PostgreSQL)]" in mmd or "[(DB" in mmd

    def test_serverless_hexagon_shape(self):
        from cloudwright.exporter.mermaid import render

        spec = ArchSpec(
            name="Lambda App",
            components=[
                Component(id="fn", service="lambda", provider="aws", label="Handler", tier=2),
            ],
            connections=[],
        )
        mmd = render(spec)
        # Lambda is serverless -> hexagon -> {{Label}} syntax
        assert "{{" in mmd and "}}" in mmd

    def test_class_assignment(self):
        from cloudwright.exporter.mermaid import render

        mmd = render(_sample_spec())
        assert "class " in mmd

    def test_backward_compat_no_boundaries(self):
        from cloudwright.exporter.mermaid import render

        # Spec without boundaries should still use tier subgraphs
        mmd = render(_sample_spec())
        assert "subgraph" in mmd
        assert "Tier" in mmd

    def test_boundary_rendering(self):
        from cloudwright.exporter.mermaid import render

        mmd = render(_spec_with_boundaries())
        assert "Main VPC" in mmd
        assert "subgraph" in mmd
        # Tier labels should NOT appear when boundaries are used
        assert "Tier 2" not in mmd


class TestSBOMExporter:
    def test_renders_cyclonedx(self):
        from cloudwright.exporter.sbom import render

        sbom = render(_sample_spec())
        data = json.loads(sbom)
        assert data["bomFormat"] == "CycloneDX"
        assert data["specVersion"] == "1.5"

    def test_includes_components(self):
        from cloudwright.exporter.sbom import render

        sbom = render(_sample_spec())
        data = json.loads(sbom)
        assert len(data["components"]) >= 4

    def test_includes_dependencies(self):
        from cloudwright.exporter.sbom import render

        sbom = render(_sample_spec())
        data = json.loads(sbom)
        assert "dependencies" in data


class TestAIBOMExporter:
    def test_renders_aibom(self):
        from cloudwright.exporter.aibom import render

        aibom = render(_sample_spec())
        data = json.loads(aibom)
        assert "aibomVersion" in data
        assert "metadata" in data

    def test_includes_cloudwright_ai(self):
        from cloudwright.exporter.aibom import render

        aibom = render(_sample_spec())
        data = json.loads(aibom)
        assert len(data["aiComponents"]) >= 1
        assert data["aiComponents"][0]["name"] == "Cloudwright Architecture AI"

    def test_detects_ai_services(self):
        from cloudwright.exporter.aibom import render

        spec = ArchSpec(
            name="ML App",
            provider="aws",
            region="us-east-1",
            components=[
                Component(id="ml", service="sagemaker", provider="aws", label="SageMaker", tier=4),
            ],
            connections=[],
        )
        aibom = render(spec)
        data = json.loads(aibom)
        assert len(data["architectureAIServices"]) >= 1


def _sample_validation() -> ValidationResult:
    return ValidationResult(
        framework="HIPAA",
        passed=False,
        score=0.6,
        checks=[
            ValidationCheck(
                name="encryption_at_rest",
                category="data_protection",
                passed=False,
                severity="critical",
                detail="Missing encryption on: db",
                recommendation="Set encryption=true in config for all data stores.",
            ),
            ValidationCheck(
                name="audit_logging",
                category="monitoring",
                passed=True,
                severity="high",
                detail="Audit logging component present",
            ),
            ValidationCheck(
                name="access_control",
                category="identity",
                passed=True,
                severity="high",
                detail="IAM/auth component present",
            ),
        ],
    )


class TestComplianceReportExporter:
    def test_renders_markdown(self):
        from cloudwright.exporter.compliance_report import render

        md = render(_sample_spec(), _sample_validation())
        assert "# Compliance Report" in md
        assert "HIPAA" in md

    def test_includes_summary(self):
        from cloudwright.exporter.compliance_report import render

        md = render(_sample_spec(), _sample_validation())
        assert "Summary" in md
        assert "60%" in md

    def test_includes_pass_fail_markers(self):
        from cloudwright.exporter.compliance_report import render

        md = render(_sample_spec(), _sample_validation())
        assert "[PASS]" in md
        assert "[FAIL]" in md

    def test_includes_recommendation_for_failures(self):
        from cloudwright.exporter.compliance_report import render

        md = render(_sample_spec(), _sample_validation())
        assert "Recommendation" in md
        assert "encryption=true" in md

    def test_includes_component_inventory(self):
        from cloudwright.exporter.compliance_report import render

        md = render(_sample_spec(), _sample_validation())
        assert "Component Inventory" in md
        assert "cdn" in md
        assert "db" in md

    def test_includes_evidence_checklist(self):
        from cloudwright.exporter.compliance_report import render

        md = render(_sample_spec(), _sample_validation())
        assert "Evidence Checklist" in md
        assert "- [ ]" in md

    def test_component_encryption_status(self):
        from cloudwright.exporter.compliance_report import render

        spec = ArchSpec(
            name="Encrypted App",
            provider="aws",
            region="us-east-1",
            components=[
                Component(
                    id="db",
                    service="rds",
                    provider="aws",
                    label="DB",
                    tier=3,
                    config={"encryption": True},
                ),
            ],
            connections=[],
        )
        validation = ValidationResult(
            framework="HIPAA",
            passed=True,
            score=1.0,
            checks=[
                ValidationCheck(
                    name="encryption_at_rest",
                    category="data_protection",
                    passed=True,
                    severity="critical",
                    detail="All data stores have encryption enabled",
                )
            ],
        )
        md = render(spec, validation)
        assert "Yes" in md  # encrypted component shows Yes

    def test_formats_listed_in_formats_tuple(self):
        from cloudwright.exporter import FORMATS

        assert "compliance" in FORMATS


def _databases(*ids):
    parts = [Component(id=i, service="rds", provider="aws", label="DB") for i in ids]
    return ArchSpec(name="x", provider="aws", region="us-east-1", components=parts)


@pytest.mark.parametrize("fmt", ["terraform", "pulumi-python", "pulumi-ts"])
@pytest.mark.parametrize(
    ("ids", "names"),
    [
        (["orders_db", "orders-db"], ["orders-db-2", "orders-db"]),
        (["a-b_c", "a_b-c"], ["a-b-c", "a-b-c-2"]),
        (["Orders_DB", "orders-db"], ["orders-db-2", "orders-db"]),
        (["_main__db_", "OrdersDB"], ["main-db", "ordersdb"]),
        (["_1", "db"], ["db-1", "db"]),
    ],
)
def test_two_databases_never_share_an_aws_identifier(fmt, ids, names):
    from cloudwright.exporter import export_spec

    source = export_spec(_databases(*ids), fmt)
    assert re.findall(r'\bidentifier(?: *=|:) *"(.*)"', source) == names


def test_cloudformation_keeps_the_capitals_of_a_database_identifier():
    from cloudwright.exporter import export_spec

    template = export_spec(_databases("Orders_DB", "OrdersDB2"), "cloudformation")
    assert re.findall(r"DBInstanceIdentifier: (.+)", template) == ["Orders-DB", "OrdersDB2"]


@pytest.mark.parametrize(
    ("frameworks", "reported"),
    [
        (["hipaa", "soc2"], ["HIPAA", "SOC 2"]),
        ([], ["Well-Architected"]),
        (["iso27001"], ["Well-Architected"]),
        (["PCI DSS", "PCI-DSS", "FedRAMP Moderate", " "], ["PCI-DSS", "FedRAMP Moderate"]),
        (["SOC2 Type II", "SOC 2 Type II", "SOC-2"], ["SOC 2"]),
    ],
)
def test_compliance_export_reports_each_framework(tmp_path, frameworks, reported):
    from cloudwright.exporter import export_spec

    spec = _sample_spec()
    spec.constraints = Constraints(compliance=frameworks)
    report = export_spec(spec, "compliance", output=str(tmp_path / "report.md"))
    assert re.findall(r"\*\*Framework:\*\* (.+)", report) == reported
    assert report.startswith("Not covered") is (frameworks == ["iso27001"])
    assert (tmp_path / "report.md").read_text() == report


class TestTerraformSecurity:
    """Verify no hardcoded secrets or fake account IDs in Terraform output."""

    def test_no_hardcoded_ami(self):
        from cloudwright.exporter.terraform import render

        hcl = render(_sample_spec())
        assert "ami-0c55b159" not in hcl, "Hardcoded AMI found in Terraform output"

    def test_no_hardcoded_account_id(self):
        from cloudwright.exporter.terraform import render

        hcl = render(_sample_spec())
        assert "123456789012" not in hcl, "Hardcoded account ID found in Terraform output"

    def test_provider_versions_pinned_exactly(self):
        from cloudwright.exporter.terraform import render

        hcl = render(_sample_spec())
        # Should use exact pin (= X.Y.Z), not ~> range
        assert "~>" not in hcl, "Provider versions should use exact pins, not ~>"

    def test_uses_ssm_parameter_for_ami(self):
        from cloudwright.exporter.terraform import render

        hcl = render(_sample_spec())
        assert "aws_ssm_parameter" in hcl, "Should use SSM parameter for AMI lookup"


class TestCloudFormationSecurity:
    """Verify no plaintext passwords or hardcoded account IDs in CloudFormation output."""

    def test_no_plaintext_password(self):
        from cloudwright.exporter.cloudformation import render

        # Spec with RDS to trigger password reference
        spec = ArchSpec(
            name="CFN Test",
            provider="aws",
            region="us-east-1",
            components=[
                Component(id="db", service="rds", provider="aws", label="DB", tier=3, config={"engine": "postgres"}),
            ],
            connections=[],
        )
        cfn = render(spec)
        assert "changeme" not in cfn.lower(), "Plaintext password found in CloudFormation"
        assert "DBPassword" in cfn, "Should reference DBPassword parameter"

    def test_no_hardcoded_account_id(self):
        from cloudwright.exporter.cloudformation import render

        spec = ArchSpec(
            name="CFN Test",
            provider="aws",
            region="us-east-1",
            components=[
                Component(id="fn", service="lambda", provider="aws", label="Lambda", tier=2, config={}),
                Component(id="cluster", service="eks", provider="aws", label="EKS", tier=2, config={}),
            ],
            connections=[],
        )
        cfn = render(spec)
        assert "ACCOUNT_ID" not in cfn, "Hardcoded ACCOUNT_ID in CloudFormation"
        assert "AWS::AccountId" in cfn, "Should use AWS::AccountId pseudo-parameter"

    def test_db_password_parameter_has_noecho(self):
        import yaml as _yaml
        from cloudwright.exporter.cloudformation import render

        spec = ArchSpec(
            name="CFN Test",
            provider="aws",
            region="us-east-1",
            components=[
                Component(id="db", service="rds", provider="aws", label="DB", tier=3, config={"engine": "postgres"}),
            ],
            connections=[],
        )
        cfn = render(spec)
        template = _yaml.safe_load(cfn)
        assert template["Parameters"]["DBPassword"]["NoEcho"] is True


class TestD2Export:
    """Test D2 diagram exporter."""

    def test_renders_d2(self):
        from cloudwright.exporter.d2 import render

        d2 = render(_sample_spec())
        assert "# Test Web App" in d2
        assert "->" in d2

    def test_includes_tier_containers(self):
        from cloudwright.exporter.d2 import render

        d2 = render(_sample_spec())
        assert "Edge" in d2 or "tier_0" in d2
        assert "Compute" in d2 or "tier_2" in d2

    def test_d2_in_formats(self):
        from cloudwright.exporter import FORMATS

        assert "d2" in FORMATS

    def test_export_spec_dispatches_d2(self):
        from cloudwright.exporter import export_spec

        content = export_spec(_sample_spec(), "d2")
        assert "->" in content
        assert "Test Web App" in content

    def test_includes_theme(self):
        from cloudwright.exporter.d2 import render

        d2 = render(_sample_spec())
        assert "theme-id" in d2

    def test_node_has_shape(self):
        from cloudwright.exporter.d2 import render

        d2 = render(_sample_spec())
        # RDS is database -> cylinder
        assert "shape: cylinder" in d2

    def test_node_has_icon(self):
        from cloudwright.exporter.d2 import render

        d2 = render(_sample_spec())
        assert "icon:" in d2

    def test_boundary_containers(self):
        from cloudwright.exporter.d2 import render

        d2 = render(_spec_with_boundaries())
        assert "Main VPC" in d2
        # Tier containers should NOT appear when boundaries are present
        assert "tier_2" not in d2
        assert "tier_3" not in d2

    def test_backward_compat_tier_grouping(self):
        from cloudwright.exporter.d2 import render

        # Spec without boundaries should fall back to tier containers
        d2 = render(_sample_spec())
        assert "tier_2" in d2 or "Compute" in d2


@pytest.mark.parametrize(
    ("ids", "names"),
    [
        (["Orders", "orders"], ["Orders-2", "orders"]),
        (["main-db", "Main-DB"], ["main-db-2", "Main-DB"]),
        (["a" * 70, "a" * 70 + "b"], ["a" * 63, "a" * 61 + "-2"]),
    ],
)
def test_cloudformation_databases_never_share_an_aws_identifier(ids, names):
    from cloudwright.exporter import export_spec

    template = export_spec(_databases(*ids), "cloudformation")
    assert re.findall(r"DBInstanceIdentifier: (.+)", template) == names


@pytest.mark.parametrize(
    ("frameworks", "line", "reported"),
    [
        (["iso27001", "hipaa", "abc"], "ISO27001, abc", ["HIPAA"]),
        (["nist", "<b>"], "NIST-800-53, &lt;b&gt;", ["Well-Architected"]),
    ],
)
def test_compliance_export_names_the_frameworks_that_it_does_not_cover(frameworks, line, reported):
    from cloudwright.exporter import export_spec

    spec = _sample_spec()
    spec.constraints = Constraints(compliance=frameworks)
    report = export_spec(spec, "compliance")

    assert report.startswith(f"Not covered by this report: {line}.\n\n# Compliance Report")
    assert re.findall(r"\*\*Framework:\*\* (.+)", report) == reported


@pytest.mark.parametrize(("replicas", "passes"), [("2", True), (2, True), (None, False), ("many", False), ("", False)])
def test_a_replica_count_that_is_text_or_empty_does_not_stop_the_review(replicas, passes):
    from cloudwright.validator import Validator

    spec = _sample_spec()
    spec.components[3].config = {"replicas": replicas, "instance_type": replicas}
    checks = Validator().validate(spec, well_architected=True)[0].checks

    assert next(c for c in checks if c.name == "no_single_point_of_failure").passed is passes


def test_the_report_table_reads_encryption_at_rest():
    from cloudwright.exporter import export_spec

    spec = _databases("db")
    spec.components[0].config = {"encryption_at_rest": True}
    spec.constraints = Constraints(compliance=["hipaa"])
    report = export_spec(spec, "compliance")

    assert "| db | rds | aws | 2 | Yes |" in report
    assert "- `db`: encrypts data" in report
    assert "needs encryption" not in report


def test_compliance_export_keeps_the_order_of_the_design():
    from cloudwright.exporter import export_spec

    spec = _sample_spec()
    spec.constraints = Constraints(compliance=["gdpr", "hipaa"])
    report = export_spec(spec, "compliance")
    assert re.findall(r"\*\*Framework:\*\* (.+)", report) == ["GDPR", "HIPAA"]
