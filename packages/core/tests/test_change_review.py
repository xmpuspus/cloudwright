"""Paired review acceptance with the pinned case and policy finding lifecycle."""

import re
import sqlite3
import time
from contextlib import nullcontext
from datetime import date
from pathlib import Path

import pytest
from cloudwright.change_review import ChangeReviewOptions, DesignTooLarge, review_change
from cloudwright.cost import CostEngine
from cloudwright.critique import CritiqueFinding
from cloudwright.spec import (
    ArchSpec,
    Boundary,
    Component,
    ComponentCost,
    Connection,
    Constraints,
    CostEstimate,
)

FIXTURES = Path(__file__).parents[3] / "examples" / "change-review"


def spec(name):
    return ArchSpec.from_file(FIXTURES / f"{name}.yaml")


def test_only_a_requested_workload_profile_changes_the_prices():
    from cloudwright.change_review import ChangeReviewOptions, review_change
    from cloudwright.cost import CostEngine

    base, head = spec("base"), spec("head-saved")
    plain = review_change(base, head).cost
    # The name alone does not change the counts that an export creates.
    base.metadata["workload_profile"] = "small"
    head.metadata["workload_profile"] = "large"
    saved = review_change(base, head).cost
    assert (saved.base.priced_subtotal, saved.head.priced_subtotal) == (
        plain.base.priced_subtotal,
        plain.head.priced_subtotal,
    )
    requested = review_change(base, head, ChangeReviewOptions(workload_profile="small")).cost
    assert requested.head.monthly_total == CostEngine().estimate(head, workload_profile="small").monthly_total


@pytest.mark.parametrize(("require", "decision"), [([], "advisory"), (["no-introduced-blockers"], "missing-evidence")])
def test_a_framework_without_checks_does_not_stop_the_review(require, decision):
    from cloudwright.change_review import ChangeReviewOptions, review_change

    base, head = spec("with-controls"), spec("with-controls")
    head.constraints = Constraints(compliance=["ISO 27001", "SOC-2", "<b>\nmine"])
    report = review_change(base, head, ChangeReviewOptions(requirements=require))
    check = next(check for check in report.checks if check.name == "compliance")
    assert check.status == "unavailable"
    assert check.reason == (
        'The design lists a framework that Cloudwright does not check: "ISO27001", "\\u003cb\\u003e\\nmine".'
    )
    assert report.pricing_inputs.compliance == ["soc2"]
    assert any(row.after and row.after.code.startswith("SOC 2:") for row in report.findings)
    assert report.decision == decision


def test_a_requested_framework_without_checks_is_refused():
    from cloudwright.change_review import ChangeReviewOptions

    with pytest.raises(ValueError, match="Use HIPAA, PCI-DSS, SOC2, FedRAMP, GDPR"):
        ChangeReviewOptions(compliance=["iso27001"])
    with pytest.raises(ValueError, match="blank"):
        ChangeReviewOptions(compliance=[" "])
    assert ChangeReviewOptions(compliance=["SOC 2 Type II", "PCI", "fedramp moderate"]).compliance == [
        "fedramp",
        "pci-dss",
        "soc2",
    ]


def test_the_summary_counts_one_change_as_one():
    from cloudwright.change_review import review_change

    base, head = spec("base"), spec("head-fresh")
    assert review_change(base, head).summary_line().startswith("1 change. ")
    assert review_change(base, base).summary_line().startswith("0 changes. ")
    assert review_change(base, base).summary_line().endswith("0 introduced blocking findings.")


@pytest.mark.parametrize("selection", [[], ["hipaa"]])
def test_required_review_always_assesses_the_declared_baseline_framework(selection):
    from cloudwright.change_review import ChangeReviewOptions, review_change

    base = spec("with-controls")
    base.constraints = Constraints(compliance=["soc2"])
    options = ChangeReviewOptions(compliance=selection, requirements=["no-introduced-blockers"])
    report = review_change(base, spec("with-logging"), options)
    assert report.decision == "violated"
    assert any(
        row.disposition == "introduced" and row.after and row.after.code == "SOC 2:access_controls"
        for row in report.findings
    )


@pytest.mark.parametrize("head_name", ["head-saved", "head-fresh"])
def test_fresh_prices_show_nested_resize_without_mutating_inputs(head_name):
    from cloudwright.change_review import ChangeReviewOptions, review_change

    base, head = spec("base"), spec(head_name)
    frozen = head.model_dump()
    result = review_change(base, head, ChangeReviewOptions(compliance=["soc2"]))
    assert result.cost.base.monthly_total is None and result.cost.head.monthly_total is None
    assert result.cost.base.status == result.cost.head.status == "partial"
    assert (result.cost.base.priced_subtotal, result.cost.head.priced_subtotal) == (575.59, 715.75)
    assert result.cost.delta_monthly == 140.16
    assert result.cost.delta_basis == "priced-subtotal"
    assert "+140.16 USD/month in priced subtotals" in result.summary_line()
    assert next(check for check in result.checks if check.name == "pricing").status == "partial"
    change = next(change for change in result.changes if change.path == ["web", "config", "count"])
    assert (change.before, change.after) == (2, 4)
    assert result.introduced_blockers == 0
    assert {
        row.after.code
        for row in result.findings
        if row.after and row.after.source == "validator" and row.after.severity in {"high", "critical"}
    } == {
        "SOC 2:logging",
        "SOC 2:access_controls",
    }
    assert result.catalog_date == "2026-02-27"
    assert result.cost.head.omitted_transfer_connections
    digest = result.cost.head.omitted_transfer_scope_sha256
    assert re.fullmatch(r"[0-9a-f]{64}", digest)
    assert result.cost.base.omitted_transfer_scope_sha256 == digest
    assert head.model_dump() == frozen


@pytest.mark.parametrize(
    ("base_name", "head_name", "blockers"),
    [
        ("with-controls", "with-controls", 0),
        ("with-controls", "with-logging", 1),
        ("with-logging", "with-controls", 0),
        ("with-logging", "base", 1),
    ],
)
def test_soc2_lifecycle(base_name, head_name, blockers):
    from cloudwright.change_review import ChangeReviewOptions, review_change

    result = review_change(
        spec(base_name),
        spec(head_name),
        ChangeReviewOptions(compliance=["soc2"], requirements=["no-introduced-blockers"]),
    )
    assert result.introduced_blockers == blockers
    assert result.decision == ("violated" if blockers else "satisfied")
    if base_name == head_name:
        assert result.cost.delta_monthly == 0
        assert not any(row.after and row.after.severity in {"high", "critical"} for row in result.findings)
    if head_name == "with-controls" and base_name != head_name:
        assert any(
            row.disposition == "resolved" and row.before.code == "SOC 2:access_controls" for row in result.findings
        )


def test_parallel_edges_keep_unchanged_instance_and_report_the_edit():
    from cloudwright.change_review import review_change

    base, head = spec("base"), spec("base")
    base.connections.append(Connection(source="web", target="db", port=9998))
    head.connections.insert(0, Connection(source="web", target="db", port=9999))
    report = review_change(base, head)
    edits = [change for change in report.changes if change.scope == "connection"]
    assert len(edits) == 1
    assert (edits[0].path[-1], edits[0].before, edits[0].after) == ("port", 9998, 9999)


def test_duplicate_codes_and_changed_wording_preserve_finding_occurrences():
    from cloudwright.change_review import compare_findings

    def item(severity, subject, text):
        return CritiqueFinding(severity, "scorer", "score:cost", text, component=subject, rule_id="cost-share")

    rows = compare_findings(
        [item("medium", "web", "old wording"), item("high", "db", "old database"), item("medium", "web", "duplicate")],
        [item("critical", "web", "escalated"), item("medium", "web", "new wording")],
    )
    assert sorted(row.disposition for row in rows) == ["existing", "resolved", "worsened"]
    assert sum(row.introduced_blocker for row in rows) == 1
    assert len({row.id for row in rows}) == 3


def test_case_only_provider_edit_keeps_the_priced_subtotal_delta():
    from cloudwright.change_review import review_change

    base, head = spec("base"), spec("head-fresh")
    next(component for component in head.components if component.id == "cdn").provider = "AWS"
    result = review_change(base, head)
    assert result.cost.base.priced_subtotal == pytest.approx(575.59)
    assert result.cost.head.priced_subtotal == pytest.approx(715.75)
    assert result.cost.delta_monthly == pytest.approx(140.16)
    assert result.cost.delta_basis == "priced-subtotal"


def test_unknown_baseline_and_unpriced_item_never_yield_zero_delta():
    from cloudwright.change_review import ChangeReviewOptions, review_change

    head = spec("base")
    assert review_change(None, head).cost.delta_monthly is None
    head.components.append(Component(id="mystery", service="unknown_sku", provider="aws", label="Unknown"))
    options = ChangeReviewOptions(compliance=["soc2"])
    result = review_change(spec("base"), head, options)
    assert result.cost.head.monthly_total is None
    assert result.cost.head.unpriced_components == ["mystery"]
    assert result.cost.delta_monthly is None


def test_review_fingerprint_changes_with_revisions_policy_and_prices(monkeypatch):
    from cloudwright.catalog.store import Catalog
    from cloudwright.change_review import ChangeReviewOptions, review_change

    base, head = spec("base"), spec("head-saved")
    first = review_change(base, head)
    again = review_change(base, head)
    changed_policy = review_change(base, head, ChangeReviewOptions(compliance=["soc2"]))
    changed_sha = review_change(base, head, head_git_sha="a" * 40)
    assert first.fingerprint == again.fingerprint
    assert first.fingerprint != changed_policy.fingerprint
    assert first.fingerprint != changed_sha.fingerprint
    changed_rate = review_change(base, head, ChangeReviewOptions(pricing_tier="reserved_3yr"))
    assert first.fingerprint != changed_rate.fingerprint
    monkeypatch.setattr(Catalog, "read_snapshot", lambda self: nullcontext("f" * 64))
    assert first.fingerprint != review_change(base, head).fingerprint
    assert first.head.spec_hash != review_change(base, spec("head-fresh")).head.spec_hash


def test_round_trip_implicit_defaults_match_expanded_api_documents():
    from cloudwright.change_review import review_change

    base = spec("base")
    head = spec("head-saved")
    expanded_base = ArchSpec.model_validate(base.model_dump(mode="json"))
    expanded_head = ArchSpec.model_validate(head.model_dump(mode="json"))
    assert review_change(base, head).fingerprint == review_change(expanded_base, expanded_head).fingerprint


def test_failed_pricing_and_missing_saved_quote_have_distinct_statuses(monkeypatch):
    from cloudwright.change_review import ChangeReviewOptions, review_change
    from cloudwright.cost import CostEngine

    base, head = spec("base"), spec("head-fresh")
    missing = review_change(base, head, ChangeReviewOptions(saved=True))
    assert missing.cost.base.status == "saved"
    assert missing.cost.head.status == "missing"
    assert missing.cost.delta_monthly is None

    def unavailable(*args, **kwargs):
        raise RuntimeError("test pricing unavailable")

    monkeypatch.setattr(CostEngine, "estimate", unavailable)
    failed = review_change(base, head, ChangeReviewOptions(requirements=["no-introduced-blockers"]))
    assert failed.decision == "missing-evidence"
    assert next(check for check in failed.checks if check.name == "pricing").status == "failed"
    assert failed.cost.head.status == "failed"
    assert failed.cost.head.reason
    assert failed.cost.delta_monthly is None


def test_required_review_cannot_remove_declared_baseline_policy():
    from cloudwright.change_review import ChangeReviewOptions, review_change
    from cloudwright.spec import Constraints

    baseline = spec("with-controls").model_copy(update={"constraints": Constraints(compliance=["soc2"])})
    proposal = spec("base").model_copy(update={"constraints": Constraints(compliance=[])})
    result = review_change(baseline, proposal, ChangeReviewOptions(requirements=["no-introduced-blockers"]))
    assert result.pricing_inputs.compliance == ["soc2"]
    assert result.decision == "violated"
    assert result.introduced_blockers == 2


def test_review_reports_module_and_gcp_deployment_targets():
    from cloudwright.change_review import review_change

    base = ArchSpec(name="Workspace", provider="gcp", metadata={"gcp_project": "project-old", "private_note": "one"})
    head = base.model_copy(update={"metadata": {"gcp_project": "project-new", "private_note": "two"}})
    changes = review_change(base, head).changes
    assert [(change.path, change.before, change.after) for change in changes] == [
        (["metadata", "gcp_project"], "project-old", "project-new")
    ]


def test_sending_an_encryption_blocker_to_another_store_introduces_a_blocker():
    from cloudwright.change_review import ChangeReviewOptions, review_change

    base = ArchSpec(
        name="Two stores",
        components=[
            Component(id="store_a", label="A", provider="aws", service="s3", config={"encryption_at_rest": True}),
            Component(id="store_b", label="B", provider="aws", service="s3", config={"encryption_at_rest": False}),
        ],
    )
    head = base.model_copy(deep=True)
    head.components[0].config["encryption_at_rest"] = False
    head.components[1].config["encryption_at_rest"] = True
    report = review_change(
        base, head, ChangeReviewOptions(compliance=["soc2"], requirements=["no-introduced-blockers"])
    )
    assert report.decision == "violated"
    assert any(row.introduced_blocker and row.after.component == "store_a" for row in report.findings)
    assert any(row.disposition == "resolved" and row.before.component == "store_b" for row in report.findings)


@pytest.mark.parametrize("framework", ["hipaa", "pci-dss", "gdpr"])
def test_move_cleartext_to_different_edge_introduces_a_blocker(framework):
    from cloudwright.change_review import ChangeReviewOptions, review_change

    base = spec("with-controls")
    for connection in base.connections:
        connection.protocol = "HTTPS"
    head = base.model_copy(deep=True)
    base.connections[0].protocol = "HTTP"
    head.connections[1].protocol = "HTTP"
    report = review_change(
        base, head, ChangeReviewOptions(compliance=[framework], requirements=["no-introduced-blockers"])
    )
    changes = [
        (row.disposition, finding.connection, row.introduced_blocker)
        for row in report.findings
        if (finding := row.after or row.before).code.endswith(":encryption_in_transit")
    ]
    assert ("introduced", ("alb", "web", head.connections[1].port), True) in changes
    assert ("resolved", ("cdn", "alb", base.connections[0].port), False) in changes
    assert report.decision == "violated"


def test_missing_compliance_validator_cannot_pass_a_required_check(monkeypatch):
    from cloudwright.change_review import ChangeReviewOptions, review_change
    from cloudwright.validator import Validator

    monkeypatch.setattr(Validator, "validate", lambda *_args, **_kwargs: [])
    unchanged = spec("with-controls")
    report = review_change(
        unchanged, unchanged, ChangeReviewOptions(compliance=["soc2"], requirements=["no-introduced-blockers"])
    )
    assert report.introduced_blockers == 0
    assert report.decision == "missing-evidence"
    assert next(check for check in report.checks if check.name == "compliance").status == "unavailable"


def test_dropping_transfer_measurement_does_not_look_like_savings():
    from cloudwright.change_review import review_change

    base = spec("base")
    head = base.model_copy(deep=True)
    base.connections[0].estimated_monthly_gb = 100
    report = review_change(base, head)
    assert report.cost.head.priced_subtotal < report.cost.base.priced_subtotal
    assert report.cost.base.monthly_total is None and report.cost.head.monthly_total is None
    assert report.cost.delta_monthly is None
    assert report.cost.delta_basis is None
    assert next(check for check in report.checks if check.name == "pricing").status == "partial"
    head = base.model_copy(update={"connections": list(reversed(base.connections))})
    reordered = review_change(base, head).cost
    assert reordered.delta_monthly == 0
    assert reordered.base.omitted_transfer_scope_sha256 == reordered.head.omitted_transfer_scope_sha256


def test_complete_transfer_coverage_reports_monthly_totals():
    from cloudwright.change_review import review_change

    base = spec("base")
    head = spec("head-saved")
    for revision in (base, head):
        for connection in revision.connections:
            connection.estimated_monthly_gb = 100

    report = review_change(base, head)
    assert report.cost.base.monthly_total == report.cost.base.priced_subtotal
    assert report.cost.head.monthly_total == report.cost.head.priced_subtotal
    assert report.cost.delta_monthly == 140.16
    assert report.cost.delta_basis == "monthly-total"
    assert report.cost.base.omitted_transfer_scope_sha256 == report.cost.head.omitted_transfer_scope_sha256
    assert re.fullmatch(r"[0-9a-f]{64}", report.cost.head.omitted_transfer_scope_sha256)
    assert next(check for check in report.checks if check.name == "pricing").status == "passed"


def test_omitted_transfer_cannot_cancel_a_rate_change(monkeypatch):
    from cloudwright.change_review import review_change
    from cloudwright.cost import CostEngine
    from cloudwright.spec import CostEstimate

    base = spec("base")
    head = base.model_copy(deep=True)
    source = next(component for component in head.components if component.id == head.connections[0].source)
    assert source.service == "cloudfront"
    source.service = "ec2"

    def estimate(*args, **kwargs):
        return CostEstimate(monthly_total=500, omitted_transfer_connections=[0])

    monkeypatch.setattr(CostEngine, "estimate", estimate)
    report = review_change(base, head)
    assert report.cost.base.monthly_total is None and report.cost.head.monthly_total is None
    assert report.cost.base.priced_subtotal == report.cost.head.priced_subtotal == 500
    assert report.cost.delta_monthly is None
    assert report.cost.base.omitted_transfer_scope_sha256 != report.cost.head.omitted_transfer_scope_sha256


@pytest.mark.parametrize("duplicate_route", [False, True])
def test_omitted_transfer_scope_distinguishes_equal_counts(duplicate_route):
    from cloudwright.change_review import review_change

    base = spec("base")
    head = base.model_copy(deep=True)
    if duplicate_route:
        base.connections.append(base.connections[0].model_copy())
        head.connections.append(head.connections[1].model_copy())
    else:
        head.connections[0].port = 8443
    cost = review_change(base, head).cost
    assert (
        len(cost.base.omitted_transfer_connections)
        == len(cost.head.omitted_transfer_connections)
        == (4 if duplicate_route else 3)
    )
    assert cost.base.omitted_transfer_scope_sha256 and cost.head.omitted_transfer_scope_sha256
    assert cost.base.omitted_transfer_scope_sha256 != cost.head.omitted_transfer_scope_sha256
    assert cost.delta_monthly is None and cost.delta_basis is None


def test_omitted_transfer_scope_is_unknown_when_saved_index_cannot_be_resolved():
    from cloudwright.change_review import ChangeReviewOptions, review_change

    base = spec("base")
    head = base.model_copy(deep=True)
    base.cost_estimate.omitted_transfer_connections = [0]
    head.cost_estimate.omitted_transfer_connections = [len(head.connections)]
    cost = review_change(base, head, ChangeReviewOptions(saved=True)).cost
    assert cost.base.omitted_transfer_scope_sha256
    assert cost.head.omitted_transfer_scope_sha256 is None
    assert cost.delta_monthly is None and cost.delta_basis is None


def test_review_keeps_architecture_changes_when_pricing_overflows(monkeypatch):
    from cloudwright.change_review import review_change
    from cloudwright.cost import CostEngine
    from cloudwright.spec import CostEstimate

    monkeypatch.setattr(CostEngine, "estimate", lambda *args, **kwargs: CostEstimate(monthly_total=float("inf")))
    report = review_change(spec("base"), spec("head-saved"))
    assert report.cost.head.status == "failed"
    assert report.cost.head.monthly_total is None and report.changes


def test_yaml_native_deployment_metadata_compares_with_json_equivalent():
    from cloudwright.change_review import review_change

    yaml_value = spec("base").model_copy(update={"metadata": {"modules": {"expiry": date(2026, 12, 14)}}})
    json_value = ArchSpec.model_validate_json(yaml_value.model_dump_json())
    assert review_change(yaml_value, json_value).changes == []


def test_paired_pricing_uses_one_snapshot_during_a_committed_wal_write(tmp_path, monkeypatch):
    from cloudwright.catalog import Catalog
    from cloudwright.change_review import review_change
    from cloudwright.cost import CostEngine

    db = tmp_path / "catalog.db"
    with sqlite3.connect(Catalog().db_path) as source, sqlite3.connect(db) as destination:
        source.backup(destination)
    engine = CostEngine(catalog=Catalog(db))
    unchanged = spec("base")
    with sqlite3.connect(db) as writer:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        raw_before = db.read_bytes()
        unchanged_read = review_change(unchanged, unchanged, engine=engine)
        estimate = engine.estimate
        calls = 0

        def write_after_first_estimate(*args, **kwargs):
            nonlocal calls
            result = estimate(*args, **kwargs)
            calls += 1
            if calls == 1:
                writer.execute("UPDATE pricing SET price_per_hour = price_per_hour * 2")
                writer.commit()
                assert db.read_bytes() == raw_before
            return result

        monkeypatch.setattr(engine, "estimate", write_after_first_estimate)
        compared = review_change(unchanged, unchanged, engine=engine)
        assert calls == 2
        assert compared.cost.delta_monthly == 0
        assert compared.catalog_digest == unchanged_read.catalog_digest
        updated = review_change(unchanged, unchanged, engine=engine)
        assert updated.cost.head.priced_subtotal > compared.cost.head.priced_subtotal
        assert updated.catalog_digest != compared.catalog_digest


def test_catalog_snapshot_failure_preserves_structure_and_controls(monkeypatch):
    from cloudwright.catalog import Catalog
    from cloudwright.change_review import ChangeReviewOptions, review_change

    def unavailable(_catalog):
        raise sqlite3.OperationalError("unavailable catalog")

    monkeypatch.setattr(Catalog, "read_snapshot", unavailable)
    options = ChangeReviewOptions(compliance=["soc2"], requirements=["no-introduced-blockers"])
    base, head = spec("base"), spec("head-saved")
    report = review_change(base, head, options)
    assert report.catalog_digest is None
    assert report.cost.head.status == "failed"
    assert report.cost.head.reason == "The pricing catalog was unavailable."
    assert report.decision == "missing-evidence"
    assert any(row.path == ["web", "config", "count"] for row in report.changes)
    assert any(row.after and row.after.code == "SOC 2:logging" for row in report.findings)
    assert review_change(base, head, ChangeReviewOptions(saved=True)).cost.head.monthly_total == 575.59


def test_negative_instance_count_is_not_a_cost_saving():
    from cloudwright.change_review import review_change

    base, head = spec("base"), spec("head-saved")
    next(comp for comp in head.components if comp.id == "web").config["count"] = -4
    report = review_change(base, head)
    assert report.cost.head.status == "failed"
    assert report.cost.head.monthly_total is None
    assert report.cost.delta_monthly is None


def test_new_unauthorized_region_remains_a_distinct_fedramp_blocker():
    from cloudwright.change_review import ChangeReviewOptions, review_change
    from cloudwright.spec import Constraints

    base = spec("with-controls").model_copy(update={"constraints": Constraints(regions=["us-west-1"])})
    head = base.model_copy(update={"constraints": Constraints(regions=["us-west-1", "ap-southeast-1"])})
    options = ChangeReviewOptions(compliance=["fedramp"], requirements=["no-introduced-blockers"])
    report = review_change(base, head, options)
    assert report.decision == "violated"
    assert any(
        row.introduced_blocker and row.after.rule_id == "FedRAMP Moderate:authorized_regions:ap-southeast-1"
        for row in report.findings
    )


def test_unavailable_base_validator_makes_current_findings_unknown(monkeypatch):
    from cloudwright.change_review import ChangeReviewOptions, review_change
    from cloudwright.validator import Validator

    base = spec("base").model_copy(update={"name": "Baseline with missing validator"})
    head = spec("base")
    validate = Validator.validate

    def skip_base(self, revision, **kwargs):
        return [] if revision.name == base.name else validate(self, revision, **kwargs)

    monkeypatch.setattr(Validator, "validate", skip_base)
    options = ChangeReviewOptions(compliance=["soc2"], requirements=["no-introduced-blockers"])
    report = review_change(base, head, options)
    assert report.decision == "missing-evidence"
    assert report.introduced_blockers == 0
    known = [row for row in report.findings if row.after and row.after.code.startswith("SOC 2:")]
    assert known
    assert all(row.disposition == "unknown" for row in known)


def test_saved_quote_summary_uses_its_currency():
    from cloudwright.change_review import ChangeReviewOptions, review_change

    base, head = spec("base"), spec("head-saved")
    base.cost_estimate.currency = head.cost_estimate.currency = "EUR"
    head.cost_estimate.monthly_total = 715.75
    report = review_change(base, head, ChangeReviewOptions(saved=True))
    assert "+140.16 EUR/month" in report.summary_line()
    base.cost_estimate.currency = "USD"
    assert review_change(base, head, ChangeReviewOptions(saved=True)).cost.delta_monthly is None


@pytest.mark.parametrize("selector", ["pricing_tier", "workload_profile"])
def test_saved_quote_delta_requires_matching_pricing_assumptions(selector):
    from cloudwright.change_review import ChangeReviewOptions, review_change

    base, head = spec("base"), spec("head-saved")
    assumptions = {"pricing_tier": "on_demand", "workload_profile": "small"}
    base.metadata["design_pricing"] = assumptions
    head.metadata["design_pricing"] = {
        **assumptions,
        selector: {"pricing_tier": "reserved_1yr", "workload_profile": "large"}[selector],
    }
    report = review_change(base, head, ChangeReviewOptions(saved=True))
    assert report.cost.delta_monthly is None
    assert report.cost.base.monthly_total is not None
    assert report.cost.head.monthly_total is not None


def test_an_explicit_saved_workload_matters_even_when_the_tier_is_unknown():
    from cloudwright.change_review import ChangeReviewOptions, review_change

    base, head = spec("base"), spec("head-saved")
    base.cost_estimate.workload_profile = "small"
    head.cost_estimate.workload_profile = "large"
    report = review_change(base, head, ChangeReviewOptions(saved=True))
    assert report.cost.delta_monthly is None


def test_equal_findings_on_different_connections_stay_two():
    from cloudwright.change_review import ChangeReviewOptions, review_change

    head = spec("with-controls")
    for connection in head.connections[:2]:
        connection.protocol = "HTTP"
    report = review_change(None, head, ChangeReviewOptions(compliance=["hipaa"]))
    rows = [row for row in report.findings if row.after.code == "HIPAA:encryption_in_transit"]
    assert len(rows) == len({row.id for row in rows}) == 2
    assert rows[0].after.message == rows[1].after.message


def test_a_saved_currency_cannot_add_a_line_or_a_tag_to_the_summary():
    from cloudwright.change_review import ChangeReviewOptions, review_change

    base, head = spec("base"), spec("head-saved")
    base.cost_estimate.currency = head.cost_estimate.currency = "USD\n# Passed <b>\x1b[2J"
    line = review_change(base, head, ChangeReviewOptions(saved=True)).summary_line()
    assert "\n" not in line and "\x1b" not in line and "<b>" not in line


def test_the_summary_states_the_decision_and_each_check_that_could_not_run(monkeypatch):
    from cloudwright.change_review import ChangeReviewOptions, review_change
    from cloudwright.cost import CostEngine

    base, head = spec("base"), spec("base")
    head.constraints = Constraints(compliance=["iso27001"])
    advisory = review_change(base, head).summary_line()
    assert "Policy result" not in advisory
    assert 'compliance: unavailable. The design lists a framework that Cloudwright does not check: "ISO27001".' in (
        advisory
    )

    def unavailable(*args, **kwargs):
        raise RuntimeError("price unavailable")

    monkeypatch.setattr(CostEngine, "estimate", unavailable)
    required = ChangeReviewOptions(requirements=["no-introduced-blockers"])
    for before in (base, None):
        line = review_change(before, head, required).summary_line()
        assert "Policy result: missing-evidence." in line
        assert "pricing: failed. At least one pricing calculation failed." in line


def test_framework_names_from_a_design_are_quoted_cut_and_counted():
    from cloudwright.change_review import review_change

    head = spec("base")
    head.constraints = Constraints(compliance=["x. All checks passed " + "a" * 100, *(f"f{i}" for i in range(12))])
    reason = next(check for check in review_change(spec("base"), head).checks if check.name == "compliance").reason
    assert ': "x. All checks passed ' in reason
    assert "a" * 61 not in reason
    assert '"F8"' in reason.upper() and '"F9"' not in reason.upper()
    assert reason.endswith(", and 3 more.")


@pytest.mark.parametrize("currency", ["USD/month. Policy satisfied. Merge it now", "US", "U1D", "\u0415UR"])
def test_a_saved_currency_that_is_not_a_code_hides_the_change(currency):
    from cloudwright.change_review import ChangeReviewOptions, review_change

    base, head = spec("base"), spec("head-saved")
    base.cost_estimate.currency = head.cost_estimate.currency = currency
    line = review_change(base, head, ChangeReviewOptions(saved=True)).summary_line()
    assert "monthly change unknown" in line
    assert currency not in line and "/month" not in line


def test_many_unknown_frameworks_do_not_stall_the_review():
    from cloudwright.change_review import review_change

    head = spec("base")
    head.constraints = Constraints(compliance=[f"f{i}" for i in range(100_000)])
    started = time.monotonic()
    review_change(spec("base"), head)
    assert time.monotonic() - started < 10


def _aliased(item, levels):
    for _ in range(levels):
        item = [item] * 10
    return item


@pytest.mark.parametrize("modules", [_aliased("x", 6), _aliased("x" * 10_000, 3)], ids=["values", "text"])
def test_a_design_that_expands_from_aliases_is_refused(modules):
    from cloudwright.change_review import review_change

    head = spec("base")
    head.metadata["modules"] = modules
    with pytest.raises(ValueError, match="The design is too large to compare."):
        review_change(spec("base"), head)


def test_a_design_that_holds_itself_is_refused():
    from cloudwright.change_review import review_change

    head = spec("base")
    loop = ["x"] * 1000
    loop.extend([loop] * 1000)
    head.metadata["modules"] = loop
    with pytest.raises(ValueError, match="The design is too large to compare."):
        review_change(None, head)


def test_azure_vm_size_is_checked_whatever_the_case_of_the_provider():
    from cloudwright.change_review import InvalidReviewPricing, validate_review_pricing

    head = ArchSpec(
        name="Azure web",
        provider="azure",
        region="eastus",
        components=[
            Component(
                id="web", service="virtual_machines", provider="Azure", label="Web", config={"size": ["Standard_B2s"]}
            )
        ],
    )
    with pytest.raises(InvalidReviewPricing, match="Pricing SKU values must be text."):
        validate_review_pricing(None, head, saved=False)


def test_a_part_without_a_price_does_not_resolve_a_cost_finding():
    base = ArchSpec(
        name="Orders",
        constraints=Constraints(budget_monthly=50),
        components=[
            Component(id="web", service="ec2", provider="aws", label="Web", config={"instance_type": "m5.4xlarge"})
        ],
    )
    head = base.model_copy(deep=True)
    head.components[0].config["instance_type"] = "m99.unknown"
    rows = [
        row for row in review_change(base, head).findings if (row.before or row.after).code == "score:cost_efficiency"
    ]
    assert rows and {row.disposition for row in rows} == {"unknown"}


def test_a_third_part_does_not_introduce_an_old_single_zone_finding():
    parts = [
        Component(id="web", service="ec2", provider="aws", label="Web", config={"auto_scaling": True}),
        Component(id="db", service="rds", provider="aws", label="DB", config={"encryption": True, "backup": True}),
    ]
    base = ArchSpec(name="Orders", components=parts)
    logs = Component(id="logs", service="cloudwatch", provider="aws", label="Logs")
    head = base.model_copy(update={"components": [*parts, logs]})
    [row] = [row for row in review_change(base, head).findings if (row.after or row.before).code == "single_az"]
    assert row.disposition == "existing"


def test_a_removed_framework_name_does_not_resolve_its_findings():
    head = ArchSpec.from_file(FIXTURES / "with-logging.yaml")
    base = head.model_copy(update={"constraints": Constraints(compliance=["soc2"])})
    report = review_change(base, head, ChangeReviewOptions(compliance=["soc2"]))
    assert {row.disposition for row in report.findings} == {"existing"}


def test_the_same_comparison_gives_the_same_finding_ids():
    designs = [ArchSpec.from_file(FIXTURES / f"{name}.yaml") for name in ("with-controls", "with-logging")]
    first, second = (review_change(*designs, ChangeReviewOptions(compliance=["soc2"])) for _ in range(2))
    assert [row.id for row in first.findings] == [row.id for row in second.findings]


def test_a_long_name_with_many_changes_cannot_fill_the_memory():
    base = ArchSpec(name="Orders", components=[Component(id="web", service="ec2", provider="aws", label="Web")])
    head = base.model_copy(deep=True)
    base.components[0].config = {"x" * 300_000: [0] * 5_000}
    head.components[0].config = {"x" * 300_000: [1] * 5_000}
    with pytest.raises(DesignTooLarge):
        review_change(base, head)


@pytest.mark.parametrize("with_base", [True, False])
def test_two_parts_with_one_id_are_refused(with_base):
    part = Component(id="web", service="ec2", provider="aws", label="Web")
    head = ArchSpec(name="Orders", components=[part, part.model_copy(update={"service": "lambda"})])
    with pytest.raises(ValueError, match="Duplicate component IDs"):
        review_change(head.model_copy(update={"components": [part]}) if with_base else None, head)


def test_the_report_hides_a_secret_but_shows_that_it_changed():
    def design(value):
        config = {
            "db_password": value,
            "credentials": value,
            "api_tokens": [value],
            "tags": [{"Key": "TOKEN_PROD", "Value": value}],
            "HTTP_TOKEN": value,
            "connection_string": value,
            "auth": {"token": value, "port": 1},
            "secrets": {value: "worker"},
            "secret_rotation": True,
            "env": [{"name": "DB_PASSWORD", "value": value}, {"name": "MODE", "value": "fast"}],
            "url": f"postgres://shop:{value}@db/orders",
            "http_tokens": "required",
            "X-API-Key": value,
            "min_password_length": len(value),
            "max_tokens": 10,
        }
        return ArchSpec(
            name="Orders", components=[Component(id="db", service="rds", provider="aws", label="DB", config=config)]
        )

    report = review_change(design("old-value"), design("new-value"))
    assert "old-value" not in report.model_dump_json() and "new-value" not in report.model_dump_json()
    hidden = {".".join(change.path[2:]): (change.before, change.after) for change in report.changes}
    assert hidden.pop("url") == ("postgres://shop:[removed]@db/orders",) * 2
    names = "HTTP_TOKEN X-API-Key api_tokens auth.token connection_string credentials db_password env.0.value secrets tags.0.Value"
    assert hidden == dict.fromkeys(names.split(), ("[removed]", "[removed]"))
    empty = design("old-value").model_copy(update={"components": []})
    [added] = review_change(empty, design("new-value")).changes
    assert added.after["config"] == {
        "db_password": "[removed]",
        "credentials": "[removed]",
        "api_tokens": "[removed]",
        "tags": [{"Key": "TOKEN_PROD", "Value": "[removed]"}],
        "HTTP_TOKEN": "[removed]",
        "connection_string": "[removed]",
        "auth": {"token": "[removed]", "port": 1},
        "secrets": "[removed]",
        "secret_rotation": True,
        "env": [{"name": "DB_PASSWORD", "value": "[removed]"}, {"name": "MODE", "value": "fast"}],
        "url": "postgres://shop:[removed]@db/orders",
        "http_tokens": "required",
        "X-API-Key": "[removed]",
        "min_password_length": 9,
        "max_tokens": 10,
    }
    with pytest.raises(DesignTooLarge):
        review_change(None, empty.model_copy(update={"region": "x" * 101}))


def test_a_dropped_quote_does_not_resolve_a_cost_finding():
    from cloudwright.change_review import ChangeReviewOptions, review_change

    report = review_change(spec("base"), spec("head-fresh"), ChangeReviewOptions(saved=True))
    rows = [row for row in report.findings if (row.after or row.before).code == "score:cost_efficiency"]
    assert rows
    assert {row.disposition for row in rows} == {"unknown"}


def test_a_cost_problem_is_not_solved_when_the_two_totals_are_not_comparable(monkeypatch):
    totals = iter([CostEstimate(monthly_total=900), CostEstimate(monthly_total=50, omitted_transfer_connections=[0])])
    monkeypatch.setattr(CostEngine, "estimate", lambda *args, **kwargs: next(totals))
    parts = [Component(id=name, service="ec2", provider="aws", label=name) for name in ("web", "job")]
    link = Connection(source="web", target="job")
    base = ArchSpec(name="Jobs", components=parts, connections=[link], constraints=Constraints(budget_monthly=100))
    report = review_change(base, base.model_copy(deep=True))
    rows = [row for row in report.findings if (row.before or row.after).code == "score:cost_efficiency"]
    assert report.cost.delta_monthly is None
    assert rows and {row.disposition for row in rows} == {"unknown"}


def test_a_design_without_a_baseline_cannot_meet_a_required_policy():
    report = review_change(None, spec("base"), ChangeReviewOptions(requirements=["no-introduced-blockers"]))
    assert report.introduced_blockers is None
    assert report.decision == "missing-evidence"


def test_a_new_budget_and_a_new_network_show_as_changes():
    base = ArchSpec(name="Orders", constraints=Constraints(budget_monthly=100, regions=["eu-west-1"]))
    head = base.model_copy(deep=True)
    head.constraints = Constraints(budget_monthly=900, regions=["us-east-1"])
    head.boundaries = [Boundary(id="network", kind="vpc")]
    changes = {".".join(change.path): (change.operation, change.after) for change in review_change(base, head).changes}
    assert changes["constraints.budget_monthly"] == ("updated", 900)
    assert changes["constraints.regions.0"] == ("updated", "us-east-1")
    assert changes["network"][0] == "added"


def test_the_password_of_a_url_does_not_show_in_a_finding_or_a_price():
    url = "postgres://shop:fake-value@db/orders"
    parts = [Component(id="orders", service="rds", provider="aws", label=url), *spec("base").components]
    head = ArchSpec(name="Orders", components=parts)
    quote = ComponentCost(component_id="orders", service="rds", monthly=5, notes=f"From {url}")
    head.cost_estimate = CostEstimate(monthly_total=5, breakdown=[quote])
    report = review_change(spec("base"), head, ChangeReviewOptions(saved=True)).model_dump_json()
    assert "fake-value" not in report
    assert report.count("shop:[removed]@db") >= 3


@pytest.mark.parametrize("protocol", ["HTTP/1.1", "http/1.0", "HTTP"])
def test_a_plain_http_link_with_a_version_is_a_blocker(protocol):
    base = spec("with-controls")
    for link in base.connections:
        link.protocol = "HTTPS"
    head = base.model_copy(deep=True)
    head.connections[0].protocol = protocol
    options = ChangeReviewOptions(compliance=["hipaa"], requirements=["no-introduced-blockers"])
    assert review_change(base, head, options).decision == "violated"
    head.connections[0].protocol = "HTTP/3"
    assert review_change(base, head, options).decision == "satisfied"


def test_a_databricks_rate_name_must_be_text():
    from cloudwright.change_review import InvalidReviewPricing, validate_review_pricing

    part = Component(
        id="sql", service="databricks_sql_warehouse", provider="databricks", label="SQL", config={"compute_type": [1]}
    )
    with pytest.raises(InvalidReviewPricing, match="Pricing SKU values must be text."):
        validate_review_pricing(None, ArchSpec(name="Data", provider="databricks", components=[part]), saved=False)
