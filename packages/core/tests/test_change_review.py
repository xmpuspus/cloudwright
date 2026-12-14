"""Paired review acceptance with the pinned case and SOC 2 finding lifecycle."""

from pathlib import Path

import pytest
from cloudwright.critique import CritiqueFinding
from cloudwright.spec import ArchSpec, Component, Connection

FIXTURES = Path(__file__).parents[3] / "examples" / "change-review"


def spec(name):
    return ArchSpec.from_file(FIXTURES / f"{name}.yaml")


@pytest.mark.parametrize("head_name", ["head-saved", "head-fresh"])
def test_fresh_prices_show_nested_resize_without_mutating_inputs(head_name):
    from cloudwright.change_review import ChangeReviewOptions, review_change

    base, head = spec("base"), spec(head_name)
    frozen = head.model_dump()
    result = review_change(base, head, ChangeReviewOptions(compliance=["soc2"]))
    assert (result.cost.base.monthly_total, result.cost.head.monthly_total) == (575.59, 715.75)
    assert result.cost.delta_monthly == 140.16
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


def test_review_fingerprint_changes_with_revisions_and_policy():
    from cloudwright.change_review import ChangeReviewOptions, review_change

    base, head = spec("base"), spec("head-saved")
    first = review_change(base, head)
    again = review_change(base, head)
    changed_policy = review_change(base, head, ChangeReviewOptions(compliance=["soc2"]))
    changed_sha = review_change(base, head, head_git_sha="a" * 40)
    assert first.fingerprint == again.fingerprint
    assert first.fingerprint != changed_policy.fingerprint
    assert first.fingerprint != changed_sha.fingerprint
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
    failed = review_change(base, head)
    assert failed.cost.head.status == "failed"
    assert failed.cost.head.reason
    assert failed.cost.delta_monthly is None
