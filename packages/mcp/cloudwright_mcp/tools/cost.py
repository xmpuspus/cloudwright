from __future__ import annotations

from typing import Annotated

from cloudwright.cost import MAX_COMPARISON_PROVIDERS, ProviderComparisonTarget
from cloudwright.inference_cost import InferenceRequest
from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent
from pydantic import Field, ValidationError


def register(mcp: FastMCP) -> None:
    @mcp.tool()
    def compare_inference_costs(request: InferenceRequest) -> CallToolResult:
        """Compare hosted and GPU inference from supplied rates and an optional MLPerf result offline."""
        try:
            report = request.evaluate()
        except ValueError as exc:
            return CallToolResult(content=[TextContent(type="text", text=str(exc))], isError=True)
        status = report.crossing_feasibility.status.replace("_", " ")
        return CallToolResult(
            content=[TextContent(type="text", text=f"Inference comparison complete. Crossing feasibility: {status}.")],
            structuredContent={"inference": report.model_dump(mode="json")},
        )

    @mcp.tool()
    def estimate_cost(
        spec_json: Annotated[
            dict,
            Field(
                description=(
                    "ArchSpec to price. Pricing is resolved per-component against a "
                    "bundled SQLite catalog (no network calls), with formula dispatch "
                    "for serverless/managed services and a static fallback for rare ones."
                ),
            ),
        ],
        pricing_tier: Annotated[
            str,
            Field(
                description=(
                    "Pricing tier multiplier applied to compute and data-store components. "
                    "Values: 'on_demand' (1.0x), 'reserved_1yr' (0.6x), "
                    "'reserved_3yr' (0.4x), 'spot' (0.3x)."
                ),
                examples=["on_demand", "reserved_1yr", "reserved_3yr", "spot"],
            ),
        ] = "on_demand",
        require_known: Annotated[
            bool,
            Field(
                description=(
                    "Leave a part with an unknown service or size out of the total, and list it in "
                    "'unpriced_components'. Without this, such a part gets a placeholder price. "
                    "In both cases, a typical price with low confidence stays in the total. "
                    "A VM or a database on the wrong provider, or with an unreadable size, never has a price."
                )
            ),
        ] = False,
    ) -> dict:
        """Forecast monthly cloud costs for an architecture spec.

        Returns a structured estimate with per-component breakdown, total
        monthly cost, data-transfer costs, and currency. Deterministic: same
        spec + tier yields same result.

        The total covers only the parts in `breakdown`. Tell the user about each
        part in `unpriced_components`, and about each line with low `confidence`.

        When to use: You need a modeled cost for one architecture on one
        provider+tier combination. For multi-provider comparison of just the
        costs, use `compare_provider_costs`. For side-by-side architecture +
        cost comparison across providers, use `compare_providers` + this tool.

        Behavior: Pure computation — no LLM, no network, no API costs. Works
        offline. Does not deploy or touch cloud resources.
        """
        from cloudwright.cost import CostEngine, check_pricing_quantities
        from cloudwright.spec import ArchSpec

        spec = ArchSpec.model_validate(spec_json)
        check_pricing_quantities(spec)
        estimate = CostEngine().estimate(spec, pricing_tier=pricing_tier, require_known=require_known)
        return estimate.model_dump(exclude_none=True)

    @mcp.tool()
    def compare_provider_costs(
        spec_json: Annotated[
            dict,
            Field(
                description=(
                    "ArchSpec to cost across providers. Services are mapped to cross-cloud "
                    "equivalents (ec2 <-> compute_engine <-> virtual_machines, etc.) before pricing."
                ),
            ),
        ],
        providers: Annotated[
            list[ProviderComparisonTarget],
            Field(
                max_length=MAX_COMPARISON_PROVIDERS,
                description=(
                    "List of cloud providers to compare pricing across. Values: 'aws', 'gcp', 'azure', 'databricks'."
                ),
                examples=[["aws", "gcp", "azure"], ["aws", "gcp"]],
            ),
        ],
        require_known: Annotated[
            bool, Field(description="Return an unknown total when pricing is incomplete.")
        ] = False,
    ) -> list[dict]:
        """Compare the monthly **cost totals** of an architecture across cloud providers.

        Returns one cost summary per provider. Incomplete prices retain a
        priced subtotal. Require known prices to return an unknown monthly total
        instead of the permissive numeric estimate, which can hold placeholder
        prices. Tell the user about a low `pricing_confidence`, and about each
        size or region change in `key_differences`.

        When to use vs `compare_providers`: This tool returns only **cost numbers**.
        `compare_providers` returns full alternative **architectures** (components,
        connections, tiers). If you want both the re-drawn architecture and its
        forecast, call `compare_providers` first, then `estimate_cost` on each returned
        spec — or call both in parallel.

        Behavior: Pure computation — no LLM, no network, no API costs. Uses the
        same offline catalog as `estimate_cost`. Does not deploy.
        """
        from cloudwright.cost import CostEngine, check_pricing_quantities
        from cloudwright.spec import ArchSpec

        spec = ArchSpec.model_validate(spec_json)
        check_pricing_quantities(spec)
        comparisons = CostEngine().compare_providers(spec, providers, require_known=require_known)
        return [c.model_dump(exclude_none=True) | {"monthly_total": c.monthly_total} for c in comparisons]

    @mcp.tool()
    def reconcile_aws_focus(
        mapping: Annotated[dict, Field(description="Billing scope, resource mappings and scoped forecast.")],
        csv_sources: Annotated[list[str], Field(description="Explicit AWS FOCUS CSV contents from local inputs.")],
    ) -> CallToolResult:
        """Reconcile scoped AWS FOCUS charges with a forecast and return a redacted report."""
        from cloudwright.reconciliation import ReconciliationInputError, ReconciliationSubmission
        from cloudwright.reconciliation import reconcile_aws_focus as reconcile

        try:
            submission = ReconciliationSubmission(mapping=mapping, csv_sources=csv_sources)
            report = reconcile(submission.csv_sources, submission.mapping)
        except ValidationError:
            message = "Supply valid reconciliation scope, mappings, forecasts and CSV inputs."
        except ReconciliationInputError as exc:
            message = str(exc)
        else:
            summary = (
                f"Reconciled {report.total.actual_rows} AWS FOCUS rows with {report.coverage} coverage. "
                f"Billed total {report.total.billed:f} {report.currency}."
            )
            return CallToolResult(
                content=[TextContent(type="text", text=summary)],
                structuredContent=report.model_dump(mode="json"),
            )
        return CallToolResult(content=[TextContent(type="text", text=message)], isError=True)
