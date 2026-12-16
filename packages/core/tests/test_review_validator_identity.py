"""Paired policy preserves individual validator finding identities."""

from pathlib import Path

import pytest
from cloudwright.change_review import ChangeReviewOptions, review_change
from cloudwright.spec import ArchSpec, Component, Constraints

FIXTURE = Path(__file__).parents[3] / "examples/change-review/with-controls.yaml"


@pytest.mark.parametrize(
    ("framework", "approved_regions", "deployment_region", "rule"),
    [
        ("fedramp", ["us-east-1", "us-east-2"], "eu-west-1", "FedRAMP Moderate:authorized_regions"),
        ("gdpr", ["eu-west-1", "eu-central-1"], "us-east-1", "GDPR:data_residency"),
    ],
)
def test_deployment_move_evaluates_actual_region(framework, approved_regions, deployment_region, rule):
    base = ArchSpec.from_file(FIXTURE)
    base.region = approved_regions[0]
    base.constraints = Constraints(regions=approved_regions)
    head = base.model_copy(update={"region": deployment_region})
    report = review_change(
        base, head, ChangeReviewOptions(compliance=[framework], requirements=["no-introduced-blockers"])
    )

    assert report.decision == "violated"
    assert any(
        row.introduced_blocker and row.after and row.after.rule_id == f"{rule}:{deployment_region}"
        for row in report.findings
    )


def test_gdpr_pairs_each_unauthorized_region():
    base = ArchSpec.from_file(FIXTURE)
    base.constraints = Constraints(regions=["us-east-1", "eu-west-1"])
    head = base.model_copy(update={"constraints": Constraints(regions=["us-east-1", "eu-west-1", "us-west-2"])})
    report = review_change(
        base, head, ChangeReviewOptions(compliance=["gdpr"], requirements=["no-introduced-blockers"])
    )

    assert report.decision == "violated"
    assert {
        (row.after.rule_id, row.disposition, row.introduced_blocker)
        for row in report.findings
        if row.after and row.after.code == "GDPR:data_residency"
    } == {
        ("GDPR:data_residency:us-east-1", "existing", False),
        ("GDPR:data_residency:us-west-2", "introduced", True),
    }


@pytest.mark.parametrize("removed_control", ["waf", "authentication", "encryption_at_rest"])
def test_well_architected_new_control_failure_is_a_blocker(removed_control):
    base = ArchSpec.from_file(FIXTURE)
    if removed_control == "waf":
        base.components = [component for component in base.components if component.id != "iam"]
        base.components.append(Component(id="waf", service="waf", provider="aws", label="WAF"))
    head = base.model_copy(deep=True)
    if removed_control == "encryption_at_rest":
        next(component for component in head.components if component.id == "db").config["encryption"] = False
    else:
        removed_id = "iam" if removed_control == "authentication" else "waf"
        head.components = [component for component in head.components if component.id != removed_id]
    review = review_change(
        base, head, ChangeReviewOptions(well_architected=True, requirements=["no-introduced-blockers"])
    )

    assert review.decision == "violated"
    existing_control = "authentication" if removed_control == "waf" else "waf"
    assert {
        (row.after.code, row.after.component, row.disposition, row.introduced_blocker)
        for row in review.findings
        if row.after and row.after.code.startswith("Well-Architected:")
    } >= {
        (f"Well-Architected:{existing_control}", None, "existing", False),
        (
            f"Well-Architected:{removed_control}",
            "db" if removed_control == "encryption_at_rest" else None,
            "introduced",
            True,
        ),
    }


def test_well_architected_pairs_each_unencrypted_store():
    base = ArchSpec.from_file(FIXTURE)
    next(component for component in base.components if component.id == "db").config["encryption"] = False
    head = base.model_copy(deep=True)
    head.components.append(Component(id="backup", service="s3", provider="aws", label="Backup"))
    review = review_change(
        base, head, ChangeReviewOptions(well_architected=True, requirements=["no-introduced-blockers"])
    )

    assert review.decision == "violated"
    assert {
        (row.after.component, row.disposition, row.introduced_blocker)
        for row in review.findings
        if row.after and row.after.code == "Well-Architected:encryption_at_rest"
    } == {("db", "existing", False), ("backup", "introduced", True)}


@pytest.mark.parametrize(
    ("framework", "rule"),
    [
        ("hipaa", "HIPAA:encryption_at_rest"),
        ("pci-dss", "PCI-DSS:encryption"),
        ("fedramp", "FedRAMP Moderate:fips_encryption"),
        ("gdpr", "GDPR:encryption_at_rest"),
    ],
)
def test_paired_storage_controls_keep_distinct_component_findings(framework, rule):
    base = ArchSpec(
        name="Two stores",
        components=[
            Component(id="existing", service="s3", provider="aws", label="Existing store"),
            Component(
                id="changed",
                service="s3",
                provider="aws",
                label="Changed store",
                config={"encryption": True},
            ),
        ],
    )
    head = base.model_copy(deep=True)
    head.components[1].config["encryption"] = False
    review = review_change(base, head, ChangeReviewOptions(compliance=[framework]))
    assert {
        (row.after.component, row.disposition, row.introduced_blocker)
        for row in review.findings
        if row.after and row.after.code == rule
    } == {("existing", "existing", False), ("changed", "introduced", True)}


def test_hipaa_baa_findings_keep_distinct_component_ids():
    base = ArchSpec(
        name="BAA eligibility",
        components=[Component(id="baseline", service="custom_service", provider="aws", label="Baseline service")],
    )
    head = base.model_copy(deep=True)
    head.components.append(Component(id="added", service="custom_service", provider="aws", label="Added service"))
    review = review_change(base, head, ChangeReviewOptions(compliance=["hipaa"]))
    assert {
        (row.after.component, row.disposition, row.introduced_blocker)
        for row in review.findings
        if row.after and row.after.code == "HIPAA:baa_eligible"
    } == {("baseline", "existing", False), ("added", "introduced", True)}
