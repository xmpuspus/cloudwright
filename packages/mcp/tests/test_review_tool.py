from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest
from cloudwright.spec import ArchSpec, Component


def _flawed_spec_dict() -> dict:
    # Bare compute + DB, no monitoring/backup/LB scaffolding: trips linter rules
    # deterministically so the review always returns findings.
    spec = ArchSpec(
        name="flawed",
        components=[
            Component(id="web", service="ec2", provider="aws", label="Web", tier=2),
            Component(id="db", service="rds", provider="aws", label="DB", tier=3),
        ],
    )
    return spec.model_dump(exclude_none=True)


def test_provider_comparison_preserves_an_explicitly_unknown_total(register_tools):
    from cloudwright_mcp.tools import cost, design

    architecture = _flawed_spec_dict()
    architecture["connections"] = [{"source": "web", "target": "db", "protocol": "HTTPS", "port": 443}]
    for module, name in ((cost, "compare_provider_costs"), (design, "compare_providers")):
        compare = register_tools(module)[name]
        [legacy] = compare(spec_json=architecture, providers=["gcp"])
        assert legacy["monthly_total"] == legacy["priced_subtotal"] > 0
        assert not legacy["total_complete"]
        [result] = compare(spec_json=architecture, providers=["gcp"], require_known=True)
        assert result["monthly_total"] is None
        assert result["total_complete"] is False and result["priced_subtotal"] > 0


def test_mcp_provider_comparison_leaves_an_unmapped_service_unpriced(register_tools):
    from cloudwright_mcp.tools import cost, design

    spec = ArchSpec(name="DNS", components=[Component(id="dns", service="route53", provider="aws", label="DNS")])
    for module, name in ((cost, "compare_provider_costs"), (design, "compare_providers")):
        [result] = register_tools(module)[name](
            spec_json=spec.model_dump(), providers=["databricks"], require_known=True
        )
        assert result["monthly_total"] is None
        assert result["priced_subtotal"] == 0
        assert result["spec"]["cost_estimate"]["unpriced_components"] == ["dns"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["compare_provider_costs", "compare_providers"])
async def test_public_mcp_comparison_validates_provider_names_and_count(name, monkeypatch):
    from cloudwright.cost import CostEngine
    from cloudwright_mcp.server import create_server
    from mcp.server.fastmcp.exceptions import ToolError

    server = create_server({"cost", "design"})
    tool = next(tool for tool in await server.list_tools() if tool.name == name)
    schema = tool.inputSchema["properties"]["providers"]
    assert schema["maxItems"] == 16
    assert set(schema["items"]["enum"]) == {"aws", "gcp", "azure", "databricks"}

    def compare(engine, spec, providers, *, require_known):
        assert providers == ["gcp"] * 16
        assert require_known is False
        return []

    monkeypatch.setattr(CostEngine, "compare_providers", compare)
    spec = _flawed_spec_dict()
    for invalid in (["private-cloud"], ["gcp"] * 17):
        with pytest.raises(ToolError, match="providers"):
            await server.call_tool(name, {"spec_json": spec, "providers": invalid})
    assert await server.call_tool(name, {"spec_json": spec, "providers": ["gcp"] * 16}) is not None


class TestReviewArchitecture:
    def test_valid_spec_returns_expected_shape(self, register_tools):
        import cloudwright_mcp.tools.review as mod

        fns = register_tools(mod)
        result = fns["review_architecture"](spec_json=_flawed_spec_dict())

        assert {"score", "grade", "findings", "blocking_count", "summary"} <= set(result)
        assert result["findings"], "a bare 2-component spec should surface findings"

    def test_compliance_frameworks_fold_in_validator_findings(self, register_tools):
        import cloudwright_mcp.tools.review as mod

        fns = register_tools(mod)
        result = fns["review_architecture"](spec_json=_flawed_spec_dict(), compliance=["hipaa"])

        assert any(f["source"] == "validator" for f in result["findings"])

    def test_invalid_spec_returns_error_dict_not_exception(self, register_tools):
        import cloudwright_mcp.tools.review as mod

        fns = register_tools(mod)
        result = fns["review_architecture"](spec_json={"components": [{"id": "1bad"}]})

        assert "error" in result

    def test_empty_spec_returns_error_dict_not_exception(self, register_tools):
        import cloudwright_mcp.tools.review as mod

        fns = register_tools(mod)
        result = fns["review_architecture"](spec_json={})

        assert "error" in result

    def test_works_with_no_api_key_set(self, monkeypatch, register_tools):
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        import cloudwright_mcp.tools.review as mod

        fns = register_tools(mod)
        result = fns["review_architecture"](spec_json=_flawed_spec_dict())

        assert "error" not in result
        assert "score" in result


class TestReviewChange:
    def test_review_change_has_summary_and_structured_data(self, register_tools):
        from cloudwright_mcp.tools import review

        tool = register_tools(review)["review_change"]
        base = _flawed_spec_dict()
        head = _flawed_spec_dict()
        head["components"][0]["config"]["count"] = 4
        result = tool(base=base, head=head, compliance=["soc2"])
        assert not result.isError
        assert len(result.content) == 1
        assert 0 < len(result.content[0].text) < 200
        assert result.structuredContent["review"]["changes"][0]["path"] == ["web", "config", "count"]

    def test_review_change_handles_invalid_spec(self, register_tools):
        from cloudwright_mcp.tools import review

        result = register_tools(review)["review_change"](head={"components": [{"id": "bad id"}]})
        assert result.isError
        assert result.structuredContent is None

    @pytest.mark.parametrize(
        ("side", "field", "value", "message"),
        [
            ("base", "count", -1, "Pricing quantities must be finite and non-negative. Check count of web."),
            ("head", "instance_type", 12, "Pricing SKU values must be text."),
        ],
    )
    def test_review_change_validates_current_pricing_inputs(self, register_tools, side, field, value, message):
        from cloudwright_mcp.tools import review

        tool = register_tools(review)["review_change"]
        arguments = {"base": _flawed_spec_dict(), "head": _flawed_spec_dict()}
        for spec in arguments.values():
            spec["cost_estimate"] = {"monthly_total": 25, "region": "us-east-1", "breakdown": []}
        arguments[side]["components"][0]["config"][field] = value

        result = tool(**arguments)
        assert result.isError
        assert result.content[0].text == message
        assert result.structuredContent is None

        saved = tool(**arguments, saved=True)
        assert not saved.isError
        assert saved.structuredContent["review"]["cost"]["head"]["monthly_total"] == 25


@pytest.mark.parametrize(("introduce_blocker", "decision"), [(False, "missing-evidence"), (True, "violated")])
def test_pricing_failure_carries_structured_evidence(register_tools, monkeypatch, introduce_blocker, decision):
    from cloudwright.cost import CostEngine
    from cloudwright_mcp.tools import review

    def unavailable(*args, **kwargs):
        raise RuntimeError("price unavailable")

    monkeypatch.setattr(CostEngine, "estimate", unavailable)
    tool = register_tools(review)["review_change"]
    base = ArchSpec(
        name="Storage review",
        components=[
            Component(id="store", label="Store", provider="aws", service="s3", config={"encryption_at_rest": True})
        ],
    )
    head = base.model_copy(deep=True)
    head.components[0].config.update(encryption_at_rest=not introduce_blocker, versioning=True)
    result = tool(
        base=base.model_dump(),
        head=head.model_dump(),
        compliance=["soc2"],
        requirements=["no-introduced-blockers"],
    )
    assert result.isError
    report = result.structuredContent["review"]
    assert report["decision"] == decision
    assert report["cost"]["head"]["status"] == "failed"
    assert report["changes"]
    assert (
        any(
            row["disposition"] == "introduced"
            and row["introduced_blocker"]
            and row["after"]["source"] == "validator"
            and row["after"]["component"] == "store"
            for row in report["findings"]
        )
        is introduce_blocker
    )


@pytest.mark.parametrize(
    ("option", "value", "reason"),
    [
        ("requirements", ["no_introduced_blockers"], "no-introduced-blockers"),
        ("compliance", ["iso27001"], "Unsupported compliance framework"),
        ("pricing_tier", "reserved", "reserved_1yr"),
        ("workload_profile", "huge", "enterprise"),
        ("base_sha", "abc1234", "pattern"),
        ("head_sha", "abc1234", "pattern"),
    ],
)
def test_review_change_names_the_option_that_is_not_valid(register_tools, option, value, reason):
    from cloudwright_mcp.tools import review

    result = register_tools(review)["review_change"](head=_flawed_spec_dict(), **{option: value})
    assert result.isError
    assert result.content[0].text.startswith(f"Invalid {option}: ")
    assert reason in result.content[0].text


@pytest.mark.asyncio
async def test_review_change_schema_lists_the_option_values():
    from cloudwright_mcp.server import create_server

    tool = next(tool for tool in await create_server({"review"}).list_tools() if tool.name == "review_change")
    for option, value in [
        ("requirements", "no-introduced-blockers"),
        ("compliance", "fedramp"),
        ("pricing_tier", "reserved_3yr"),
        ("workload_profile", "enterprise"),
        ("base_sha", "Full Git object ID"),
        ("head_sha", "Full Git object ID"),
    ]:
        assert value in tool.inputSchema["properties"][option]["description"]


def test_review_change_says_that_a_design_is_too_large(register_tools):
    from cloudwright_mcp.tools import review

    head = _flawed_spec_dict()
    head["metadata"] = {"modules": ["x"] * 200_000}
    result = register_tools(review)["review_change"](head=head)
    assert result.isError
    assert result.content[0].text == "The design is too large to compare."


def test_review_change_passes_each_option_to_the_report(register_tools):
    from cloudwright_mcp.tools import review

    ids = {"base_sha": "a" * 40, "head_sha": "b" * 64}
    design = _flawed_spec_dict()
    result = register_tools(review)["review_change"](base=design, head=design, well_architected=True, **ids)
    report = result.structuredContent["review"]
    assert [report[side]["git_sha"] for side in ("base", "head")] == list(ids.values())
    assert any((row["after"] or row["before"])["code"].startswith("Well-Architected:") for row in report["findings"])


@pytest.mark.parametrize("side", ["base", "head"])
def test_review_change_shows_where_a_design_is_not_valid(register_tools, side):
    from cloudwright_mcp.tools import review

    designs = {"base": _flawed_spec_dict(), "head": _flawed_spec_dict()}
    designs[side]["components"][1]["tier"] = "hidden text"
    result = register_tools(review)["review_change"](**designs)
    assert result.isError
    assert result.content[0].text == f"Invalid {side} design: check components.1.tier."


def test_calm_export_returns_portable_relationships(register_tools):
    from cloudwright_mcp.tools import export

    tool = register_tools(export)["export_architecture"]
    response = tool(spec_json=_flawed_spec_dict(), format="calm")
    assert json.loads(response["content"])["$schema"].endswith("/release/1.3/meta/calm.json")
    assert response["calm_mapping"] == {"version": "1.0", "relationships": []}


def test_mcp_calm_review_unavailable_is_a_policy_result(register_tools, monkeypatch, tmp_path):
    from cloudwright_mcp.tools import review

    approved = Path(__file__).resolve().parents[3] / "examples" / "calm"
    monkeypatch.setenv("CLOUDWRIGHT_CALM_PATTERN_FILE", str(approved / "by-id.pattern.json"))
    monkeypatch.setenv(
        "CLOUDWRIGHT_CALM_PATTERN_SHA256", "3cc53ea59b01efa48d93471c3e6d19dcc416259fb0b390bd911daffe3c2c5113"
    )
    monkeypatch.setenv("CLOUDWRIGHT_CALM_BIN", str(tmp_path / "missing-calm"))
    tool = register_tools(review)["review_change"]
    result = tool(head=_flawed_spec_dict(), requirements=["calm-pattern"])
    assert not result.isError
    assert "Approved pattern unavailable" in result.content[0].text
    assert result.structuredContent["review"]["decision"] == "missing-evidence"


def test_mcp_calm_review_uses_host_policy_and_has_a_text_fallback(register_tools, monkeypatch):
    if not shutil.which(os.environ.get("CLOUDWRIGHT_CALM_BIN", "calm")):
        pytest.skip("The pinned validator is required for this integration case")
    from cloudwright_mcp.tools import review

    root = Path(__file__).resolve().parents[3]
    base = ArchSpec.from_file(root / "examples/change-review/base.yaml")
    proposal = base.model_copy(deep=True)
    proposal.connections[-1].source = "alb"
    approved = root / "examples" / "calm"
    monkeypatch.setenv("CLOUDWRIGHT_CALM_PATTERN_FILE", str(approved / "by-id.pattern.json"))
    monkeypatch.setenv("CLOUDWRIGHT_CALM_RELATIONSHIPS_FILE", str(approved / "by-id.relationships.json"))
    digest = "3cc53ea59b01efa48d93471c3e6d19dcc416259fb0b390bd911daffe3c2c5113"
    monkeypatch.setenv("CLOUDWRIGHT_CALM_PATTERN_SHA256", digest)
    result = register_tools(review)["review_change"](
        base=base.model_dump(),
        head=proposal.model_dump(),
        requirements=["calm-pattern"],
    )
    assert not result.isError
    summary = result.content[0].text
    assert summary.count("expected web → db, observed alb → db") == 1
    report = result.structuredContent["review"]
    assert report["decision"] == "violated"
    assert report["calm"]["pattern_digest"] == digest


def test_review_change_ranks_cost_corrections_with_structured_and_text_parity(register_tools):
    from cloudwright.alternatives import CorrectionOptions, DemandFloor, compare_corrections
    from cloudwright_mcp.tools import review

    fixtures = Path(__file__).resolve().parents[3] / "examples/change-review"
    base = ArchSpec.from_file(fixtures / "base.yaml")
    head = ArchSpec.from_file(fixtures / "head-saved.yaml")
    tool = register_tools(review)["review_change"]
    result = tool(
        base=base.model_dump(),
        head=head.model_dump(),
        compliance=["soc2"],
        correction_options={
            "budget_monthly": 600,
            "demand_floors": [{"component_id": "web", "minimum": 2}],
            "assume_zero_transfer": True,
        },
    )
    expected = compare_corrections(
        head,
        CorrectionOptions(
            budget_monthly=600,
            demand_floors=[DemandFloor(component_id="web", minimum=2)],
            workload_profile=None,
            compliance=["soc2"],
            assume_zero_transfer=True,
        ),
        baseline=base,
    )
    assert not result.isError
    assert result.structuredContent["corrections"] == expected.model_dump(mode="json")
    assert "resize:web:count:2 at USD 575.59/month" in result.content[0].text
    assert "-140.16 USD" in result.content[0].text
