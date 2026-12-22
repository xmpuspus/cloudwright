from __future__ import annotations

from typing import Annotated

from cloudwright.cost import MAX_COMPARISON_PROVIDERS, ProviderComparisonTarget
from mcp.server.fastmcp import FastMCP
from pydantic import Field


def register(mcp: FastMCP) -> None:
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
        """Estimate the monthly cloud bill for an architecture spec.

        Returns a structured estimate with per-component breakdown, total
        monthly cost, data-transfer costs, and currency. Deterministic: same
        spec + tier yields same result.

        The total covers only the parts in `breakdown`. Tell the user about each
        part in `unpriced_components`, and about each line with low `confidence`.

        When to use: You need the numeric bill for one architecture on one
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
        bill, call `compare_providers` first, then `estimate_cost` on each returned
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
