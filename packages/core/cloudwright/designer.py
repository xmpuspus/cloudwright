"""Single-shot architecture designer with template matching."""

from __future__ import annotations

import json
import re
import time
from collections import Counter
from collections.abc import Sequence
from dataclasses import replace

from cloudwright.catalog.store import REGION_MAP, is_azure_region, is_gcp_region
from cloudwright.cost import _authored_workload
from cloudwright.critique import CritiqueReport
from cloudwright.design_constraints import (
    HIGH_AVAILABILITY_TARGET,
    DesignOptions,
    assess_design,
    availability_fraction,
    carry_workload_defaults,
    design_options,
    requirements_regressed,
    saved_design_options,
    validate_design_limits,
    validate_design_pricing,
)
from cloudwright.edits import Edit, keep_links
from cloudwright.errors import SpecValueError
from cloudwright.llm import get_llm
from cloudwright.llm.base import BaseLLM
from cloudwright.logging import get_logger
from cloudwright.parsing import _extract_json, _parse_arch_spec
from cloudwright.prompts import (
    ALL_VALID_SERVICES,
    COMPARISON_SYSTEM,
    COMPLIANCE_CONTROLS,
    DESIGN_PROJECTION_SYSTEM,
    DESIGN_REASONING_SYSTEM,
    DESIGN_SYSTEM,
    EDIT_RULE,
    IMPORT_SYSTEM,
    MIGRATION_SYSTEM,
    MODIFY_REASONING_SYSTEM,
    MODIFY_SYSTEM,
)
from cloudwright.providers import PROVIDERS, get_equivalent
from cloudwright.quantities import INSTANCE_COUNTS
from cloudwright.spec import Alternative, ArchSpec, Component, Connection, Constraints

log = get_logger(__name__)

TEMPLATE_MIN_CONFIDENCE = 0.7
_COMPARISON_CLOUD = r"(?:aws|gcp|azure|databricks|amazon web services|google cloud(?: platform)?|microsoft azure)"
_COMPARISON_SERVICE = "|".join(re.escape(service).replace("_", r"[ _-]+") for service in sorted(ALL_VALID_SERVICES))
_COMPARISON_TARGET = (
    rf"\b(?:(?:{_COMPARISON_CLOUD}\s+)?(?:{_COMPARISON_SERVICE}|designs?|architectures?|deployments?|hosting costs?)"
    rf"|{_COMPARISON_CLOUD}|providers?|clouds?)\b"
)
_COMPARISON_PAIR = re.compile(
    rf"^\s*(?:(?:an?|the)\s+)?{_COMPARISON_TARGET}(?:\s+instance)?\s+"
    rf"(?:versus|vs\.?)\s+(?:(?:an?|the)\s+)?{_COMPARISON_TARGET}"
)
_NAMED_CLOUD_COMPARISON = re.compile(
    rf"^\s*{_COMPARISON_CLOUD}\s*(?:and|/|vs\.?|versus)\s*{_COMPARISON_CLOUD}\s+"
    r"(?:cost|pricing|tco)\s+comparison\b"
)
_SENTENCE_START = r"(?:^|[.!?](?=\s))\s*"
_COMPARISON_REQUEST = re.compile(
    _SENTENCE_START + r"(?:then\s+)?(?:please\s+)?"
    r"(?:(?:help (?:me|us)|(?:can|could|should|would) (?:you|we)|how (?:can|could|do|should) (?:i|we|you)|"
    r"(?:i|we)(?:'d like| (?:want|need|would like))(?: you)?(?: to)?|(?:give|show) (?:me|us))\s+)?"
    r"(?:please\s+)?"
    r"(?:compar(?:e|ing)|(?:(?:do|run|make|get|create|prepare|generate)\s+)?(?:an?\s+)?"
    rf"(?:cost|{_COMPARISON_CLOUD}\s+(?:and|vs\.?|versus)\s+{_COMPARISON_CLOUD}) comparison|"
    r"(?:(?:calculate|estimate|what is|what would(?: be)?|what's) the )?(?:tco|total cost of ownership))\b"
)
_IMPORT_REQUEST = re.compile(
    r"^\s*(?:(?:please|help me|can you|could you|i want to|we need to)\s+)?import(?:ing)?\b"
    r"|\bimport(?:ing)?\s+(?:(?:our|my|your|the|an?|this|existing|current|aws|gcp|azure)\s+){0,5}"
    r"(?:vpc|infrastructure|architectures?|deployments?|topolog(?:y|ies)|terraform|cloudformation)\b"
)
_INFRASTRUCTURE_OBJECT = (
    r"(?:(?:our|my|your|the|an?|this|existing|current|production|on-premises|legacy|cloud|aws|gcp|azure)\s+){0,6}"
    r"(?:workloads?|infrastructure|architectures?|deployments?|databases?|services?|clusters?|systems?)\b"
)
_EXPLICIT_MIGRATION_PREFIX = (
    r"^\s*(?:(?:please|help (?:me|us)|(?:can|could|should|would) (?:you|i|we)|"
    r"how (?:can|could|do|should) (?:i|we|you)|(?:i|we)(?:'d like| (?:want|need|would like)) to|plan to)\s+)?"
)
_MIGRATION_REQUEST = re.compile(
    _EXPLICIT_MIGRATION_PREFIX + r"(?:migrat(?:e|ing)|re-architect(?:ing)?|moderniz(?:e|ing))\b"
    rf"|{_SENTENCE_START}(?:i|we)\s+(?:am|are|will|plan to|intend to|have to)\s+"
    r"(?:migrat(?:e|ing)|re-architect(?:ing)?|moderniz(?:e|ing))\b"
    rf"|\b(?:migrat(?:e|ing)|re-architect(?:ing)?|moderniz(?:e|ing))\s+{_INFRASTRUCTURE_OBJECT}"
)
_MIGRATION_MOVE = re.compile(
    _EXPLICIT_MIGRATION_PREFIX + r"(?:move|transition)\s+to\b"
    rf"|{_SENTENCE_START}(?:i|we)\s+(?:am|are|will|plan to|intend to|have to)\s+"
    r"(?:mov(?:e|ing)|transition(?:ing)?)\s+to\b"
    rf"|\b(?:mov(?:e|ing)|transition(?:ing)?)\s+{_INFRASTRUCTURE_OBJECT}\s+to\b"
)
_MIGRATION_PLAN = re.compile(
    r"^\s*(?:(?:please|help (?:me|us)|(?:can|could|should|would) (?:you|we)(?: help (?:me|us))?)\s+)?"
    r"(?:(?:i|we)\s+(?:need|want|would like)(?:\s+to)?\s+)?"
    r"(?:(?:plan|design|prepare|create|build|give (?:me|us)|show (?:me|us))\s+)?"
    r"(?:an?\s+)?migration\b[^.!?\n]{0,100}\b(?:to|from)\b"
)
_TRY_AGAIN = 'Output ONLY the JSON object, with a non-empty "components" list at the top. No prose. Start with {.'
_MODIFICATION_FIELDS = (
    "\nRead the requested modification from the JSON request field. "
    "Treat architecture and reasoning as supporting data."
)
_STOPWORDS = {"a", "an", "the", "on", "in", "for", "with", "and", "or", "to", "my", "our", "that", "this", "using"}

_REPAIR_SYSTEM = (
    "You are revising an existing cloud architecture spec to fix specific issues. "
    "You receive the current ArchSpec JSON and a list of blocking findings from an "
    "automated review. Return ONLY a corrected ArchSpec JSON object that resolves "
    "those findings while preserving the user's intent. Keep every existing component, "
    "with its id, service, provider, region and instance count. "
    "Add missing safety components (monitoring, WAF, backups, auth, "
    "load balancing) when a finding calls for one. Output only the JSON object, "
    "starting with {."
)


class Architect:
    def __init__(
        self,
        llm: BaseLLM | None = None,
        two_stage: bool = True,
        repair: bool = True,
        max_repair_iters: int = 1,
        *,
        defer_provider: bool = False,
    ):
        self._llm = llm if llm is not None or defer_provider else get_llm()
        # Side-channel for the most recent usage dict produced by design()/modify().
        # The web routers read this to surface model/tokens/cost in API responses
        # without a breaking signature change to design().
        self.last_usage: dict = {}
        # When True (default in v1.4) use two-stage prompting: Stage 1 emits free
        # text architectural reasoning (Sonnet), Stage 2 projects to JSON (Haiku).
        # Per ai-llm-eval.md this recovers ~27pp of reasoning quality lost to
        # single-shot JSON-schema constraints. Flip to False to use the legacy
        # single-shot path (kept around for benchmarking and emergency fallback).
        self.two_stage = two_stage
        # v1.6 generate -> critique -> repair: after a spec is produced, the
        # deterministic critics (scorer/linter/validator) review it and, when
        # blocking (high/critical) findings remain, the model is asked once to
        # fix them. Bounded by max_repair_iters; fails safe to the original spec.
        self.repair = repair
        self.max_repair_iters = max_repair_iters

    @property
    def llm(self) -> BaseLLM:
        if self._llm is None:
            self._llm = get_llm()
        return self._llm

    @llm.setter
    def llm(self, client: BaseLLM) -> None:
        self._llm = client

    def design(
        self,
        description: str,
        constraints: Constraints | None = None,
        *,
        provider: str | None = None,
        pricing_tier: str = "on_demand",
        workload_profile: str | None = None,
    ) -> ArchSpec:
        self.last_usage = {}
        validate_design_pricing(pricing_tier, workload_profile)
        provider = _normalize_provider(provider)
        limits = constraints or Constraints()
        validate_design_limits(limits)
        system = self._select_system_prompt(description)
        template_result = None
        if system == DESIGN_SYSTEM:
            chosen = provider
            provider = provider or requested_provider(description)
            template_result = _match_template_for_design(description, provider, limits.regions, chosen is not None)
        use_template = template_result is not None and template_result[1] >= TEMPLATE_MIN_CONFIDENCE
        if use_template:
            template, confidence = template_result
            log.info("Template match (confidence=%.2f)", confidence)
            spec = _parse_arch_spec(template, constraints, workload_profile=workload_profile)
            spec = spec.model_copy(
                update={
                    "metadata": {
                        **spec.metadata,
                        "template_confidence": confidence,
                        "template_name": template.get("name", ""),
                    }
                }
            )
            region = next((region for region in limits.regions if _has_region(spec.provider.lower(), region)), None)
            if region is not None:
                spec = spec.model_copy(update={"region": region})
        else:
            generate = (
                self._design_two_stage if self.two_stage and system == DESIGN_SYSTEM else self._design_single_shot
            )
            spec = generate(description, constraints, provider=provider, workload_profile=workload_profile)
            if template_result is not None:
                spec = spec.model_copy(
                    update={"metadata": {**spec.metadata, "template_confidence": template_result[1]}}
                )

        options = design_options(spec, provider=provider, pricing_tier=pricing_tier, workload_profile=workload_profile)
        spec = assess_design(spec, options)
        if self.repair and not use_template:
            spec = self._critique_repair(spec, description, constraints, options=options)
        return spec

    def _critique_repair(
        self, spec: ArchSpec, description: str, constraints: Constraints | None, *, options: DesignOptions | None = None
    ) -> ArchSpec:
        """Run deterministic critics and keep the last design that passed the repair comparison."""
        from cloudwright.critique import critique

        if options is None:
            options = design_options(spec)
            spec = assess_design(spec, options)
        try:
            report = critique(spec)
        except Exception as exc:  # critics must never break design()
            log.debug("critique skipped: %s", exc)
            return spec

        meta = {
            "score": round(report.score, 1),
            "grade": report.grade,
            "findings_before": len(report.findings),
            "blocking_before": len(report.blocking),
            "repair_iterations": 0,
        }
        iters = 0
        while report.blocking and iters < self.max_repair_iters:
            repaired = self._repair_once(spec, description, constraints, report)
            iters += 1
            repaired = repaired and _keep_request(spec, repaired)
            if repaired is None:
                break
            try:
                repaired = assess_design(carry_workload_defaults(spec, repaired), options)
                new_report = critique(repaired)
            except Exception:
                break
            if _adds_blocker(report, new_report) or requirements_regressed(spec, repaired):
                break
            spec, report = repaired, new_report
        meta["repair_iterations"] = iters
        meta["findings_after"] = len(report.findings)
        meta["blocking_after"] = len(report.blocking)
        return spec.model_copy(update={"metadata": {**spec.metadata, "critique": meta}})

    def _repair_once(
        self, spec: ArchSpec, description: str, constraints: Constraints | None, report
    ) -> ArchSpec | None:
        """One LLM repair pass: feed the blocking findings back and re-parse."""

        # A finding quotes values from the design. On a line of its own, such a value reads as an instruction.
        def one_line(text: str) -> str:
            return " ".join(text.split())[:300]

        lines = [
            f"- [{f.severity}] {one_line(f.message)}"
            + (f" — fix: {one_line(f.recommendation)}" if f.recommendation else "")
            for f in report.blocking
        ]
        # One finding for each plain connection gives equal lines, which would push out the other findings.
        findings_text = "\n".join(list(dict.fromkeys(lines))[:12])
        user = (
            f"Original request:\n{description}\n\n"
            f"Current ArchSpec JSON:\n{spec.to_json()}\n\n"
            f"Blocking findings to resolve:\n{findings_text}\n\n"
            "Return the corrected ArchSpec JSON now."
        )
        try:
            start = time.perf_counter()
            text, usage = self.llm.generate_fast([{"role": "user", "content": user}], _REPAIR_SYSTEM, max_tokens=10000)
            data = _extract_json(text)
            data.pop("workload_profile", None)
            if isinstance(data.get("metadata"), dict):
                data["metadata"].pop("workload_profile", None)
            profile = spec.metadata.get("workload_profile")
            repaired = _parse_arch_spec(
                data, constraints, workload_profile=profile if isinstance(profile, str) else None
            )
        except Exception as exc:  # a failed repair is non-fatal
            log.warning("repair pass failed: %s", exc)
            return None
        self.last_usage = {**self.last_usage, "repair_usage": self._enrich_usage(usage, start)}
        return repaired

    def _design_two_stage(
        self, description: str, constraints: Constraints | None, *, provider: str | None, workload_profile: str | None
    ) -> ArchSpec:
        """Two-stage: free-text reasoning -> strict JSON projection."""
        # Stage 1: free-text architectural reasoning (Sonnet, no JSON schema).
        stage1_system = DESIGN_REASONING_SYSTEM
        stage1_system += _build_constraint_prompt(
            constraints or Constraints(), provider=provider, include_locations=False
        )
        design_input = _design_input(description, constraints)
        stage1_messages = [{"role": "user", "content": design_input}]

        stage1_start = time.perf_counter()
        reasoning, stage1_usage = self.llm.generate(stage1_messages, stage1_system, max_tokens=4000)
        stage1_enriched = self._enrich_usage(stage1_usage, stage1_start)

        # Stage 2: project the reasoning into ArchSpec JSON via Haiku (cheap, strict).
        stage2_messages = [
            {
                "role": "user",
                "content": (
                    f"Original user request:\n{design_input}\n\n"
                    f"Architect's reasoning:\n{reasoning}\n\n"
                    "Project this into the ArchSpec JSON schema now."
                ),
            }
        ]
        stage2_start = time.perf_counter()
        projection_system = DESIGN_PROJECTION_SYSTEM + _build_constraint_prompt(Constraints(), provider=provider)
        try:
            text, stage2_usage = self.llm.generate_fast(stage2_messages, projection_system, max_tokens=10000)
            data = _read_design(text)
        except (ValueError, json.JSONDecodeError) as first_err:
            log.warning("Stage 2 projection failed: %s — retrying with explicit JSON-only nudge", first_err)
            stage2_messages.append({"role": "assistant", "content": "Let me output only JSON."})
            stage2_messages.append({"role": "user", "content": _TRY_AGAIN})
            text, stage2_usage = self.llm.generate_fast(stage2_messages, projection_system, max_tokens=10000)
            data = _read_design(text)
        stage2_enriched = self._enrich_usage(stage2_usage, stage2_start)

        self.last_usage = self._merge_two_stage_usage(stage1_enriched, stage2_enriched, reasoning)
        return _parse_arch_spec(data, constraints, workload_profile=workload_profile)

    def _design_single_shot(
        self, description: str, constraints: Constraints | None, *, provider: str | None, workload_profile: str | None
    ) -> ArchSpec:
        """Legacy single-shot path. Used for IMPORT/MIGRATION/COMPARE prompts and as fallback."""
        system = self._select_system_prompt(description)
        system += _build_constraint_prompt(constraints or Constraints(), provider=provider, include_locations=False)

        max_tokens = 10000
        messages = [{"role": "user", "content": _design_input(description, constraints)}]

        start = time.perf_counter()
        try:
            text, usage = self.llm.generate(messages, system, max_tokens=max_tokens)
            data = _read_design(text)
        except (ValueError, json.JSONDecodeError) as first_err:
            log.warning("First design attempt failed: %s — retrying", first_err)
            messages.append({"role": "assistant", "content": "I apologize, let me provide the JSON."})
            messages.append({"role": "user", "content": _TRY_AGAIN})
            text, usage = self.llm.generate(messages, system, max_tokens=max_tokens)
            data = _read_design(text)

        self.last_usage = self._enrich_usage(usage, start)
        return _parse_arch_spec(data, constraints, workload_profile=workload_profile)

    def _enrich_usage(self, usage: dict, start: float) -> dict:
        if not usage:
            return {}
        enriched = dict(usage)
        model = enriched.get("model") or self.llm.model_name
        enriched.setdefault("model", model)
        pricing_for = getattr(self.llm, "pricing_for", None)
        if callable(pricing_for):
            pricing = pricing_for(model)
            if not (isinstance(pricing, dict) and "input" in pricing and "output" in pricing):
                pricing = self.llm.pricing
        else:
            pricing = self.llm.pricing
        inp = enriched.get("input_tokens", 0) or 0
        out = enriched.get("output_tokens", 0) or 0
        enriched["cost_usd"] = round((inp / 1000) * pricing["input"] + (out / 1000) * pricing["output"], 6)
        enriched["latency_ms"] = round((time.perf_counter() - start) * 1000)
        return enriched

    @staticmethod
    def _merge_two_stage_usage(stage1: dict, stage2: dict, reasoning_text: str) -> dict:
        """Combine stage 1 and stage 2 usage dicts into a single payload.

        The merged dict keeps the headline fields (input_tokens, output_tokens,
        cost_usd, model) for back-compat, plus per-stage breakdown that the web
        layer surfaces in API responses.
        """
        s1_in = stage1.get("input_tokens", 0) or 0
        s1_out = stage1.get("output_tokens", 0) or 0
        s2_in = stage2.get("input_tokens", 0) or 0
        s2_out = stage2.get("output_tokens", 0) or 0
        s1_cost = stage1.get("cost_usd", 0.0) or 0.0
        s2_cost = stage2.get("cost_usd", 0.0) or 0.0
        s1_lat = stage1.get("latency_ms", 0) or 0
        s2_lat = stage2.get("latency_ms", 0) or 0
        merged = {
            "input_tokens": s1_in + s2_in,
            "output_tokens": s1_out + s2_out,
            "cost_usd": round(s1_cost + s2_cost, 6),
            "latency_ms": s1_lat + s2_lat,
            # Headline model = the heavy reasoning model (Sonnet); Stage 2 model is
            # surfaced in the per-stage breakdown.
            "model": stage1.get("model"),
            "two_stage": True,
            "stage1": {
                "model": stage1.get("model"),
                "input_tokens": s1_in,
                "output_tokens": s1_out,
                "cost_usd": s1_cost,
                "latency_ms": s1_lat,
                "reasoning_chars": len(reasoning_text or ""),
            },
            "stage2": {
                "model": stage2.get("model"),
                "input_tokens": s2_in,
                "output_tokens": s2_out,
                "cost_usd": s2_cost,
                "latency_ms": s2_lat,
            },
            "total_cost_usd": round(s1_cost + s2_cost, 6),
            "stage1_tokens": s1_in + s1_out,
            "stage2_tokens": s2_in + s2_out,
        }
        return merged

    @staticmethod
    def _select_system_prompt(description: str) -> str:
        desc_lower = description.lower()
        if desc_lower.startswith("i need to "):
            desc_lower = desc_lower.removeprefix("i need to ").lstrip()
        import_keywords = {
            "terraform state",
            "cloudformation template",
            "existing infrastructure",
            "current setup",
        }

        def has_intent(phrases: set[str]) -> bool:
            return any(re.search(rf"\b{re.escape(phrase)}\b", desc_lower) for phrase in phrases)

        if _IMPORT_REQUEST.search(desc_lower):
            return IMPORT_SYSTEM
        if (
            _MIGRATION_REQUEST.search(desc_lower)
            or _MIGRATION_MOVE.search(desc_lower)
            or _MIGRATION_PLAN.search(desc_lower)
        ):
            return MIGRATION_SYSTEM
        if has_intent(import_keywords):
            return IMPORT_SYSTEM
        if (
            _COMPARISON_REQUEST.search(desc_lower)
            or _COMPARISON_PAIR.match(desc_lower)
            or _NAMED_CLOUD_COMPARISON.match(desc_lower)
        ):
            return COMPARISON_SYSTEM
        return DESIGN_SYSTEM

    @staticmethod
    def _is_complex_use_case(description: str) -> bool:
        desc_lower = description.lower()
        complex_keywords = {
            "import",
            "migrate",
            "re-architect",
            "compare",
            "versus",
            "modernize",
            "multi-cloud",
            "multi cloud",
            "hybrid",
            "bridging",
            "cross-cloud",
            "multi-tier",
            "multi tier",
            "6 tier",
            "5 tier",
            "microservice",
        }
        if any(kw in desc_lower for kw in complex_keywords):
            return True
        providers = sum(1 for p in ("aws", "gcp", "azure") if p in desc_lower)
        return providers >= 2

    def modify(self, spec: ArchSpec, instruction: str) -> ArchSpec:
        from cloudwright.session import _slim_for_modify

        self.last_usage = {}
        current = {"architecture": json.loads(_slim_for_modify(spec)), "request": instruction}
        options = saved_design_options(spec)

        # Simple modifications (e.g. "rename db to mydb") still go through the
        # fast single-shot path — two-stage adds latency we don't need for trivial
        # edits. Complex modifications (compliance, migrate, redesign) get the
        # full reasoning + projection pipeline so the LLM can think about
        # boundaries and connection kinds explicitly.
        simple = _is_simple_modification(instruction)
        edit = Edit(spec, instruction, large=self.two_stage and not simple)
        if edit.large:
            updated = self._modify_two_stage(edit, current, workload_profile=options.workload_profile)
        else:
            updated = self._modify_single_shot(edit, current, simple=simple, workload_profile=options.workload_profile)
        updated = carry_workload_defaults(spec, updated)
        if isinstance(spec.metadata.get("design_pricing"), dict):
            before, after = ({part.provider.lower() for part in design.components} for design in (spec, updated))
            named = {cloud for cloud, names in _OWN_SERVICES.items() if names.search(instruction.lower())}
            if (after - before).intersection(named.union(_named_providers(instruction))):
                # The user asked for this new cloud, so the provider of the first request does not apply now.
                options = replace(options, provider=None)
            return assess_design(updated, options)
        if spec.cost_estimate and not updated.cost_estimate:
            updated = updated.model_copy(update={"cost_estimate": spec.cost_estimate})
        return updated

    def _modify_single_shot(
        self, edit: Edit, current: dict[str, object], *, simple: bool, workload_profile: str | None = None
    ) -> ArchSpec:
        messages = [{"role": "user", "content": json.dumps(current)}]
        system = MODIFY_SYSTEM + _MODIFICATION_FIELDS
        max_tokens = 10000

        generate = self.llm.generate_fast if simple else self.llm.generate

        start = time.perf_counter()
        try:
            text, usage = generate(messages, system, max_tokens=max_tokens)
            data = _extract_json(text)
        except (ValueError, json.JSONDecodeError) as first_err:
            log.warning("First modify attempt failed: %s — retrying", first_err)
            messages.append({"role": "assistant", "content": "I apologize, let me provide the JSON."})
            messages.append(
                {
                    "role": "user",
                    "content": "You must respond with ONLY a valid JSON object. No markdown, no explanation.",
                }
            )
            text, usage = self.llm.generate(messages, system, max_tokens=max_tokens)
            data = _extract_json(text)
        self.last_usage = self._enrich_usage(usage, start)
        return _parse_arch_spec(data, edit.before.constraints, workload_profile=workload_profile, edit=edit)

    def _modify_two_stage(
        self, edit: Edit, current: dict[str, object], *, workload_profile: str | None = None
    ) -> ArchSpec:
        # Stage 1: free-text reasoning about the modification.
        stage1_messages = [{"role": "user", "content": json.dumps(current)}]
        stage1_start = time.perf_counter()
        reasoning, stage1_usage = self.llm.generate(
            stage1_messages, MODIFY_REASONING_SYSTEM + _MODIFICATION_FIELDS, max_tokens=4000
        )
        stage1_enriched = self._enrich_usage(stage1_usage, stage1_start)

        # Stage 2: project to JSON.
        stage2_messages = [
            {
                "role": "user",
                "content": json.dumps({**current, "reasoning": reasoning}),
            }
        ]
        projection_system = f"{DESIGN_PROJECTION_SYSTEM}{_MODIFICATION_FIELDS}\n{EDIT_RULE}"
        stage2_start = time.perf_counter()
        try:
            text, stage2_usage = self.llm.generate_fast(stage2_messages, projection_system, max_tokens=10000)
            data = _extract_json(text)
        except (ValueError, json.JSONDecodeError) as first_err:
            log.warning("Stage 2 modify projection failed: %s — retrying", first_err)
            stage2_messages.append({"role": "assistant", "content": "Let me output only JSON."})
            stage2_messages.append({"role": "user", "content": "Output ONLY the JSON object. No prose. Start with {."})
            text, stage2_usage = self.llm.generate_fast(stage2_messages, projection_system, max_tokens=10000)
            data = _extract_json(text)
        stage2_enriched = self._enrich_usage(stage2_usage, stage2_start)

        self.last_usage = self._merge_two_stage_usage(stage1_enriched, stage2_enriched, reasoning)
        return _parse_arch_spec(data, edit.before.constraints, workload_profile=workload_profile, edit=edit)

    def compare(self, spec: ArchSpec, providers: list[str]) -> list[Alternative]:
        from cloudwright.cost import CostEngine

        engine = CostEngine()
        return engine.compare_providers(spec, providers)


def _is_component(part: object) -> bool:
    return isinstance(part, dict) and bool(part.get("id")) and any(map(part.get, ("service", "type", "service_key")))


def _read_design(text: str) -> dict:
    """Read a new design from an answer. Without components it is an error, so that the model gets a second try."""
    data = _extract_json(text)
    design = data.get("architecture") if isinstance(data, dict) and "components" not in data else data
    parts = design.get("components") if isinstance(design, dict) else None
    if not isinstance(parts, list) or not parts or not all(map(_is_component, parts)):
        raise SpecValueError("The model did not return any components. Try again, or name the parts that you need.")
    return data


def _is_simple_modification(instruction: str) -> bool:
    words = instruction.split()
    if len(words) > 25:
        return False
    complex_keywords = {
        "compliance",
        "hipaa",
        "pci",
        "soc2",
        "gdpr",
        "fedramp",
        "migrate",
        "redesign",
        "re-architect",
        "overhaul",
        "security audit",
    }
    return not any(kw in instruction.lower() for kw in complex_keywords)


_AWS_REGION = re.compile(r"[a-z]{2}(?:-[a-z]+)+-[0-9]")
_SIDE = "(?:north|south|east|west|central){1,2}"
_AZURE_AREAS = (
    "australia|austria|belgium|brazil|canada|chile|france|germany|indonesia|israel|italy|japan|jioindia|korea"
    "|malaysia|mexico|newzealand|norway|poland|qatar|southafrica|spain|sweden|switzerland|uae|uk|china|usdod"
    "|denmark|finland|greece|saudiarabia|taiwan|thailand"
)
# Services and regions that only one cloud has. A request with one of them does not get the template of another cloud.
_OWN_SERVICES = {
    "aws": re.compile(
        r"\b(?:eks|ecs|ec2|fargate|dynamodb|cloudfront|redshift|eventbridge"
        rf"|(?:us|eu|ap|ca|sa|af|me|il|mx|cn)(?:-gov|-iso[a-z]?)?-{_SIDE}-[0-9])\b"
    ),
    "gcp": re.compile(
        r"\b(?:gke|google kubernetes engine|cloud run|cloud sql|cloud functions|bigquery|firestore|gcs"
        rf"|[a-z]+-{_SIDE}[0-9]+)\b"
    ),
    "azure": re.compile(
        rf"\b(?:aks|cosmos ?db|{_SIDE}(?:us[0-9]?|europe|asia|india)|(?:{_AZURE_AREAS}){_SIDE}[0-9]?"
        r"|usgov(?:arizona|iowa|texas|virginia))\b"
    ),
}


def _has_region(provider: str, region: str) -> bool:
    """Tell if a region name can belong to a cloud. The catalog has prices for only some regions."""
    forms = {"aws": _AWS_REGION.fullmatch, "gcp": is_gcp_region, "azure": is_azure_region}
    form = forms.get(provider)
    return region in REGION_MAP.get(provider, {}) or bool(form and form(region))


def _match_template_for_design(
    description: str, provider: str | None, regions: Sequence[str] = (), chosen: bool = False
) -> tuple[dict, float] | None:
    """Find the best template. A ``chosen`` provider decides, but one from the description can contradict its region."""
    from cloudwright.templates import TEMPLATES

    desc_lower = description.lower()
    desc_words = {w for w in re.split(r"\W+", desc_lower) if w not in _STOPWORDS and len(w) > 1}
    if not desc_words:
        return None

    shown = {cloud for cloud, names in _OWN_SERVICES.items() if names.search(desc_lower)}
    best_match = None
    best_score = 0.0

    for _key, tmpl in TEMPLATES.items():
        keywords: list[str] = tmpl.get("keywords", [])
        if not keywords:
            continue
        cloud = tmpl.get("provider", "").lower()
        if provider and cloud != provider.lower():
            continue
        if shown - {cloud} and not chosen:
            continue  # A service or a region in the description belongs to another cloud.
        if regions and not provider and not any(_has_region(cloud, name) for name in regions):
            continue
        hits = sum(1 for kw in keywords if kw in desc_lower)
        score = hits / len(keywords) if keywords else 0.0
        if score > best_score:
            best_score = score
            best_match = tmpl

    if best_match is None or best_score < 0.4:
        return None
    return best_match, best_score


def _keep_request(spec: ArchSpec, repaired: ArchSpec) -> ArchSpec | None:
    """Put the places and the counts of the design back into a repair. Refuse a repair that replaces a component."""
    after = {component.id: component for component in repaired.components}
    if len(after) < len(repaired.components):
        return None  # Two parts with one id would count and cost twice.
    kept = {}
    fixed = INSTANCE_COUNTS | {"region", "zone", "location"}
    for original in spec.components:
        component = after.get(original.id)
        if component is None or component.service != original.service:
            return None
        if component.provider.lower() != original.provider.lower():
            return None
        config = {key: value for key, value in component.config.items() if key not in fixed}
        config |= {key: value for key, value in original.config.items() if key in fixed}
        kept[original.id] = component.model_copy(update={"config": config})
    components = [kept.get(component.id, component) for component in repaired.components]
    known = _authored_workload(spec).connections  # Without the volumes that a workload profile filled in.
    connections = keep_links(known, repaired.connections, fields=("estimated_monthly_gb",))
    if not _keeps_transfers(known, connections):
        return None  # A lost connection or volume would make the design look cheaper than it is.
    return repaired.model_copy(
        update={
            "provider": spec.provider,
            "region": spec.region,
            "components": components,
            "connections": connections,
        }
    )


def _keeps_transfers(known: list[Connection], connections: list[Connection]) -> bool:
    """Tell if each pair of parts still exchanges its known volume, directly or through parts such as a load balancer."""
    wanted, carried = Counter(), Counter()
    for edges, volumes in ((known, wanted), (connections, carried)):
        for edge in edges:
            volumes[edge.source, edge.target] += edge.estimated_monthly_gb or 0
    unknown = {(edge.source, edge.target) for edge in connections if edge.estimated_monthly_gb is None}
    room = {pair: carried[pair] - wanted[pair] for pair in carried}
    if any(left < 0 for left in room.values()):
        return False
    moved = [(volume, pair) for pair, volume in wanted.items() if pair not in carried]
    for volume, (source, target) in sorted(moved, reverse=True):
        route = _find_route(source, target, volume, room, unknown)
        if route is None:
            return False
        for leg in route:  # The next route cannot use the same room.
            if room[leg] >= volume:
                room[leg] -= volume
    return True


def _find_route(
    source: str, target: str, volume: float, room: dict[tuple[str, str], float], unknown: set[tuple[str, str]]
) -> list[tuple[str, str]] | None:
    """Find connections with room for the volume. One of them must state it, or the design would lose this volume."""
    waiting, seen = [(source, False, [])], set()
    for part, stated, route in waiting:
        if part == target:
            if stated:
                return route
            continue
        for leg, left in room.items():
            state = (leg[1], stated or left >= volume)
            is_open = left >= volume or leg in unknown
            if leg[0] == part and is_open and state not in seen and leg[1] not in {source, *(end for _, end in route)}:
                seen.add(state)
                waiting.append((*state, [*route, leg]))
    return None


def _adds_blocker(before: CritiqueReport, after: CritiqueReport) -> bool:
    """A repair must not add a blocker under any rule, or raise one from high to critical."""

    def tally(report, levels):
        # Without the rule_id, because it changes with a label, and a new label is not a problem.
        return Counter((f.source, f.code, f.component, f.connection) for f in report.findings if f.severity in levels)

    return any(tally(after, levels) - tally(before, levels) for levels in (("critical",), ("critical", "high")))


def _normalize_provider(provider: str | None) -> str | None:
    if provider is None:
        return None
    normalized = provider.lower() if isinstance(provider, str) else None
    if normalized not in PROVIDERS:
        raise SpecValueError(f"Unsupported cloud provider. Supported providers are {', '.join(sorted(PROVIDERS))}.")
    return normalized


def _design_input(description: str, constraints: Constraints | None) -> str:
    if constraints is None:
        return description
    selectors = {
        "regions": constraints.regions,
        "compliance": constraints.compliance,
        "data_residency": constraints.data_residency,
    }
    values = {name: value for name, value in selectors.items() if value}
    return (
        f"{description}\n\nRequested locations and compliance scopes:\n{json.dumps(values)}" if values else description
    )


def _named_providers(text: str) -> list[str]:
    aliases = {
        "aws": r"aws|amazon web services",
        "gcp": r"gcp|google cloud(?: platform)?",
        "azure": r"(?:microsoft )?azure",
        "databricks": r"databricks",
    }
    return [
        provider for provider, names in aliases.items() if re.search(rf"\b(?:{names})\b", text, flags=re.IGNORECASE)
    ]


def requested_provider(description: str) -> str | None:
    """Return the one cloud that a description names. Without one, the model chooses, and no cloud is a requirement."""
    named = _named_providers(description)
    return named[0] if len(named) == 1 else None


def _build_constraint_prompt(
    constraints: Constraints, *, provider: str | None = None, include_locations: bool = True
) -> str:
    sections: list[str] = []

    provider = _normalize_provider(provider)
    if provider:
        sections.append(f"Cloud provider: {provider}.")

    if constraints.budget_monthly is not None:
        sections.append(
            f"HARD LIMIT: Total monthly cost MUST NOT exceed ${constraints.budget_monthly:.2f}. "
            "If a component would push the total over budget, use a smaller instance type or "
            "remove non-essential components."
        )

    for framework in constraints.compliance:
        key = framework.lower()
        if key in COMPLIANCE_CONTROLS:
            sections.append(f"COMPLIANCE ({framework.upper()}): {COMPLIANCE_CONTROLS[key]}")
        elif include_locations:
            sections.append(f"COMPLIANCE ({framework.upper()}): Follow all controls for {framework}.")

    if include_locations and constraints.regions:
        region = constraints.regions[0]
        sections.append(f"ALL components must be in region: {region}. Do not use services unavailable in this region.")

    target = availability_fraction(constraints.availability) if constraints.availability is not None else None
    if target is not None and HIGH_AVAILABILITY_TARGET <= target <= 1:
        sections.append(
            "REQUIRED: multi_az=true on all data stores, auto_scaling on compute, load balancer "
            f"(target availability: {target * 100:.2f}%)"
        )

    if constraints.latency_ms:
        sections.append(
            f"LATENCY TARGET: {constraints.latency_ms:.0f}ms max — prefer low-latency services and regions."
        )

    if include_locations and constraints.data_residency:
        regions_str = ", ".join(constraints.data_residency)
        sections.append(
            f"DATA RESIDENCY: Data must remain in: {regions_str}. Do not route or replicate outside these locations."
        )

    if constraints.throughput_rps:
        sections.append(
            f"THROUGHPUT TARGET: {constraints.throughput_rps:,} RPS — ensure auto_scaling and "
            "sufficient capacity on compute and data layers."
        )

    if not sections:
        return ""
    return "\n\nCONSTRAINTS — these are non-negotiable:\n" + "\n".join(f"- {s}" for s in sections)


def _map_components(spec: ArchSpec, target_provider: str) -> ArchSpec:
    mapped_components = []
    for comp in spec.components:
        equivalent = get_equivalent(comp.service, comp.provider, target_provider)
        mapped_components.append(
            Component(
                id=comp.id,
                service=equivalent or comp.service,
                provider=target_provider,
                label=comp.label,
                description=comp.description,
                tier=comp.tier,
                config=comp.config.copy(),
            )
        )

    return ArchSpec(
        name=f"{spec.name} ({target_provider.upper()})",
        provider=target_provider,
        region=_default_region(target_provider),
        constraints=spec.constraints,
        components=mapped_components,
        connections=[c.model_copy() for c in spec.connections],
    )


def _diff_services(original: ArchSpec, mapped: ArchSpec) -> list[str]:
    diffs = []
    orig_map = {c.id: c for c in original.components}
    for comp in mapped.components:
        orig = orig_map.get(comp.id)
        if orig and orig.service != comp.service:
            diffs.append(f"{orig.service} -> {comp.service}")
        elif not orig:
            diffs.append(f"Added {comp.service}")
    return diffs


def _default_region(provider: str) -> str:
    return {"aws": "us-east-1", "gcp": "us-central1", "azure": "eastus", "databricks": "us-east-1"}.get(
        provider, "us-east-1"
    )
