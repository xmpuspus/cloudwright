"""Tests for the compliance validator."""

import pytest
from cloudwright.spec import ArchSpec, Component, Connection, Constraints
from cloudwright.validator import Validator


def _hipaa_compliant_spec() -> ArchSpec:
    return ArchSpec(
        name="HIPAA App",
        provider="aws",
        region="us-east-1",
        constraints=Constraints(compliance=["hipaa"]),
        components=[
            Component(id="alb", service="alb", provider="aws", label="ALB", tier=1),
            Component(
                id="web",
                service="ec2",
                provider="aws",
                label="Web",
                tier=2,
                config={"encryption": True},
            ),
            Component(
                id="db",
                service="rds",
                provider="aws",
                label="RDS",
                tier=3,
                config={"encryption": True, "multi_az": True, "engine": "postgres"},
            ),
            Component(id="logs", service="cloudwatch", provider="aws", label="CloudWatch", tier=4),
            Component(id="auth", service="cognito", provider="aws", label="Auth", tier=0),
        ],
        connections=[
            Connection(source="alb", target="web", protocol="HTTPS", port=443),
            Connection(source="web", target="db", protocol="TCP", port=5432),
        ],
    )


def _minimal_spec() -> ArchSpec:
    return ArchSpec(
        name="Minimal",
        provider="aws",
        region="us-east-1",
        components=[
            Component(id="web", service="ec2", provider="aws", label="Web", tier=2),
        ],
        connections=[],
    )


class TestHIPAAValidation:
    def test_compliant_spec_passes(self):
        from cloudwright.validator import Validator

        v = Validator()
        results = v.validate(_hipaa_compliant_spec(), compliance=["hipaa"])
        assert len(results) == 1
        hipaa = results[0]
        assert hipaa.framework == "HIPAA"
        # Should have checks
        assert len(hipaa.checks) > 0

    def test_minimal_spec_has_failures(self):
        from cloudwright.validator import Validator

        v = Validator()
        results = v.validate(_minimal_spec(), compliance=["hipaa"])
        hipaa = results[0]
        failed = [c for c in hipaa.checks if not c.passed]
        assert len(failed) > 0  # minimal spec can't be HIPAA compliant


class TestWellArchitected:
    def test_well_architected_review(self):
        from cloudwright.validator import Validator

        v = Validator()
        results = v.validate(_hipaa_compliant_spec(), well_architected=True)
        wa = [r for r in results if r.framework == "Well-Architected"]
        assert len(wa) == 1
        assert len(wa[0].checks) > 0

    def test_minimal_has_recommendations(self):
        from cloudwright.validator import Validator

        v = Validator()
        results = v.validate(_minimal_spec(), well_architected=True)
        wa = [r for r in results if r.framework == "Well-Architected"][0]
        failed = [c for c in wa.checks if not c.passed]
        assert len(failed) > 0


class TestMultipleFrameworks:
    def test_multiple_compliance_frameworks(self):
        from cloudwright.validator import Validator

        v = Validator()
        results = v.validate(_hipaa_compliant_spec(), compliance=["hipaa", "soc2"])
        assert len(results) == 2
        frameworks = {r.framework for r in results}
        assert "HIPAA" in frameworks
        assert "SOC 2" in frameworks

    @pytest.mark.parametrize(
        ("listed", "checked", "uncovered"),
        [
            (["SOC-2", "soc 2 type ii"], ["SOC 2"], []),
            (["PCI", "PCI_DSS", "pcidss"], ["PCI-DSS"], []),
            (["FedRAMP Moderate", " gdpr "], ["FedRAMP Moderate", "GDPR"], []),
            (["iso 27001", "hipaa", "House rules", " "], ["HIPAA"], ["ISO27001", "House rules"]),
        ],
    )
    def test_each_spelling_of_a_framework_is_checked_or_listed_as_uncovered(self, listed, checked, uncovered):
        from cloudwright.validator import Validator, uncovered_frameworks

        results = Validator().validate(_minimal_spec(), compliance=listed)
        assert [result.framework for result in results] == checked
        assert uncovered_frameworks(listed) == uncovered

    @pytest.mark.parametrize(
        ("passed", "checks", "label"),
        [
            (True, [True, True], "PASS"),
            (True, [True, False, False], "PARTIAL, 2 of 3 checks failed"),
            (False, [True, False], "FAIL"),
        ],
    )
    def test_a_result_is_a_pass_only_if_every_check_passed(self, passed, checks, label):
        from cloudwright.spec import ValidationCheck, ValidationResult
        from cloudwright.validator import result_label

        rows = [ValidationCheck(name="rule", category="any", passed=ok, severity="low", detail="") for ok in checks]
        result = ValidationResult(framework="HIPAA", passed=passed, score=0.5, checks=rows)
        assert result_label(result) == label


@pytest.mark.parametrize("availability", ["ZONAL", "REGIONAL"])
def test_well_architected_reads_the_cloud_sql_availability_type(availability):
    spec = ArchSpec(
        name="Database",
        provider="gcp",
        components=[
            Component(id="lb", provider="gcp", service="cloud_load_balancing", label="LB"),
            Component(
                id="db",
                provider="gcp",
                service="cloud_sql",
                label="DB",
                config={"availability_type": availability, "multi_az": True},
            ),
        ],
    )
    [result] = Validator().validate(spec, well_architected=True)
    checks = {check.name: check.passed for check in result.checks}
    regional = availability == "REGIONAL"
    assert (checks["multi_az"], checks["no_single_point_of_failure"]) == (regional, regional)


NEW_AWS = """athena codebuild codecommit codepipeline config direct_connect dms ebs ecr efs eventbridge fsx glue guardduty
inspector kinesis security_hub shield step_functions""".split()
NEW_GOOGLE = "alloydb app_engine artifact_registry cloud_build cloud_interconnect dataflow".split()


@pytest.mark.parametrize(("provider", "services"), [("aws", NEW_AWS), ("gcp", NEW_GOOGLE)])
def test_hipaa_counts_each_service_of_the_public_list(provider, services):
    parts = [Component(id=name.replace("_", "-"), service=name, provider=provider, label=name) for name in services]
    for main in ("aws", "gcp"):  # The cloud of each component decides, also in a design on two clouds.
        [result] = Validator().validate(ArchSpec(name="Clinic", provider=main, components=parts), compliance=["hipaa"])
        assert next(check for check in result.checks if check.name == "baa_eligible").passed
