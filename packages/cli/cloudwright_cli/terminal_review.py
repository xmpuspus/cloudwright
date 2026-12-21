"""Interactive views over the offline architecture review."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import tempfile
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import yaml
from cloudwright import ArchSpec
from cloudwright.alternatives import CorrectionOptions, CorrectionReport, compare_corrections
from cloudwright.calm_review import CalmReviewInputs
from cloudwright.change_review import ChangedField, ChangeReview, ChangeReviewOptions, ReviewPrice, review_change
from cloudwright.history import ProjectHistory
from cloudwright.importer.calm import CalmImportResult
from cloudwright.inference_cost import InferenceCosts, Latency
from cloudwright.reconciliation import ReconciliationReport
from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, ContentSwitcher, Input, OptionList, Static, TextArea
from textual.widgets.option_list import Option
from textual.worker import get_current_worker

from cloudwright_cli.commands.compare import parse_demand_floors
from cloudwright_cli.output import validate_output_path
from cloudwright_cli.terminal_history import HistoryScreen

_VIEWS = ("Changes", "Findings", "Cost", "Spec", "Plan", "Chat", "CALM", "Corrections", "CALM import")
_LIST_VIEWS = {"Changes", "Findings", "Cost", "CALM", "Corrections", "CALM import"}


@dataclass(frozen=True)
class ReviewRow:
    key: str
    label: str
    detail: str


def _billing_amount(amount: Decimal | None) -> str:
    if amount is None:
        return "Unavailable"
    raw = format(amount, "f")
    return raw.rstrip("0").rstrip(".") if "." in raw else raw


def _billing_rows(report: ReconciliationReport) -> list[ReviewRow]:
    rows = []
    for label, entry in (("total", report.total), ("matched", report.matched), ("unmatched", report.unmatched)):
        billed = _billing_amount(entry.billed)
        rows.append(
            ReviewRow(
                f"billing:{label}",
                f"FOCUS {label} charges: {billed} {report.currency}",
                f"Billing coverage: {report.coverage} · {report.period_start} to {report.period_end} (exclusive)\n"
                f"Actual rows: {entry.actual_rows}\nBilled actual: {billed} {report.currency}\n"
                f"Effective actual: {_billing_amount(entry.effective)} {report.currency}\n"
                f"Forecast: {_billing_amount(entry.forecast)} {report.currency}\n"
                f"Forecast components: {entry.forecast_components}",
            )
        )
    variance = report.variance
    amounts = [
        ("Signed billed actual minus forecast", variance.actual_minus_forecast),
        ("Matched billed actual minus forecast", variance.matched_actual_minus_forecast),
        ("Usage", variance.usage),
        ("Rate", variance.rate),
        ("Discount", variance.discount),
        ("Unmapped billed spend", variance.unmapped_spend),
        ("Unmatched forecast", variance.unmatched_forecast),
        ("Unexplained matched balance", variance.unexplained),
    ]
    rows.append(
        ReviewRow(
            "billing:variance",
            "FOCUS variance drivers",
            "\n".join(f"{label}: {_billing_amount(value)}" for label, value in amounts),
        )
    )
    return rows


def _inference_amount(value: Decimal | None, digits: int = 4) -> str:
    if value is None:
        return "Unavailable"
    rendered = f"{value:,.{digits}f}"
    return rendered.rstrip("0").rstrip(".") if digits else rendered


def _inference_latencies(latency: Latency | None) -> str:
    if latency is None:
        return "Unavailable"
    observed = [
        f"{metric.removesuffix('_ms').upper().replace('_', ' ')} {_inference_amount(value, 2)} ms"
        for metric, value in latency.model_dump().items()
        if value is not None
    ]
    return ", ".join(observed) or "Unavailable"


def _inference_rows(report: InferenceCosts) -> list[ReviewRow]:
    inputs = report.inputs
    workload, hosted, gpu = inputs.workload, inputs.hosted, inputs.gpu
    currency = hosted.currency
    hosted_status = report.hosted_feasibility.status.replace("_", " ")
    gpu_status = report.gpu_feasibility.status.replace("_", " ")
    crossing_status = report.crossing_feasibility.status.replace("_", " ")
    crossing_unit = _inference_amount(report.theoretical_crossing_successes_per_second, 2)
    amount = _inference_amount(report.feasible_crossing_successes, 0)
    peak_in_flight = workload.peak_in_flight if workload.peak_in_flight is not None else "unspecified"
    crossing_limit = ", ".join(report.crossing_feasibility.exceeded).replace("_", " ")
    if report.feasible_crossing_successes is not None:
        crossing_status = f"{amount} feasible successes"
    if "gpu_successes" in report.crossing_feasibility.exceeded:
        crossing_status = f"{crossing_unit}/s above GPU capacity"
        crossing_limit = "Crossing above GPU capacity."
    rows = [
        ReviewRow(
            "inference:hosted",
            f"Inference hosted: {_inference_amount(report.hosted_total)} {currency}",
            f"{hosted.source} · {hosted.as_of}\n"
            f"Cost per 1,000 successes: {_inference_amount(report.hosted_cost_per_1000_successes)} {currency}\n"
            f"Input / output rate per million: {hosted.input_per_million} / {hosted.output_per_million} {currency}\n"
            f"Cached input rate: {_inference_amount(hosted.cached_input_per_million)}\n"
            f"Hosted feasibility: {hosted_status}.\n"
            f"Hosted latency: {_inference_latencies(hosted.latency)}",
        ),
        ReviewRow(
            "inference:gpu",
            f"Inference GPU: {_inference_amount(report.gpu_total)} {currency}",
            f"{gpu.source} · {gpu.as_of}\n"
            f"Cost per 1,000 successes: {_inference_amount(report.gpu_cost_per_1000_successes)} {currency}\n"
            f"Rate: {gpu.hourly_rate_per_replica} {currency}/GPU-hour. "
            f"Billing: {gpu.replicas} × {gpu.billed_hours} hours.\n"
            f"Busy fraction: {gpu.busy_fraction}. GPU feasibility: {gpu_status}.\n"
            f"Capacity: {_inference_amount(report.gpu_capacity_successes, 0)} successful requests",
        ),
        ReviewRow(
            "inference:crossing",
            f"Inference price crossing: {crossing_status}",
            f"Theoretical crossing: {crossing_unit} successes/s\n"
            f"Feasible crossing: {amount}{' successes' if report.feasible_crossing_successes is not None else ''}\n"
            f"{crossing_limit}\n"
            f"Workload: {workload.successes:,} successes in {workload.period_hours} hours.\n"
            f"Tokens/attempt: {workload.input_tokens_per_attempt} input, {workload.output_tokens_per_attempt} output.\n"
            f"Cache fraction: {workload.cached_input_fraction}. Attempts/success: {workload.attempts_per_success}.\n"
            f"Peak multiplier: {workload.peak_multiplier}. In flight: {peak_in_flight}.",
        ),
    ]
    point = gpu.operating_point
    if point is not None:
        rows.append(
            ReviewRow(
                "inference:operating-point",
                "Inference GPU operating point",
                f"{point.source} · {point.percentile_method.replace('_', ' ')}\n"
                f"Measured requests/s: {_inference_amount(point.qps_per_replica, 2)}\n"
                f"Operating-point latency: {_inference_latencies(point.latency)}\n"
                f"Raw latency: {_inference_latencies(point.raw_latency)}",
            )
        )
    return rows


def _money(value: float | None) -> str:
    return "Unknown" if value is None else f"${value:,.2f}"


def _price_is_partial(price: ReviewPrice | None) -> bool:
    return price is not None and bool(
        price.status == "partial" or price.unpriced_components or price.omitted_transfer_connections
    )


def _change_row(change: ChangedField, spec: ArchSpec) -> ReviewRow:
    field = ".".join(change.path)
    key = json.dumps([change.scope, change.subject, change.path, change.operation])
    before = "Absent" if change.operation == "added" else json.dumps(change.before, indent=2, ensure_ascii=False)
    after = "Absent" if change.operation == "removed" else json.dumps(change.after, indent=2, ensure_ascii=False)
    context = f"{change.scope.title()} {change.subject}"
    if change.scope == "component":
        resource = next((component for component in spec.components if component.id == change.subject), None)
        if resource:
            context = f"Resource {resource.id} · {resource.label}\n{resource.provider.upper()} / {resource.service}"
    return ReviewRow(key, f"{field} · {change.operation}", f"{context}\n\n{field}\nBefore: {before}\nAfter: {after}")


def _finding_rows(report: ChangeReview) -> list[ReviewRow]:
    rows = []
    for change in report.findings:
        finding = change.after or change.before
        if not finding:
            continue
        scope = f"Resource {finding.component}" if finding.component else "Architecture-wide finding"
        previous = ""
        if change.before and change.after and change.before.severity != change.after.severity:
            previous = f"\nPrevious severity: {change.before.severity}"
        rows.append(
            ReviewRow(
                change.id,
                f"{finding.severity.upper()} · {finding.message}",
                f"{scope}\n{finding.code} · {change.disposition}{previous}\n\n"
                f"{finding.message}\n\n{finding.recommendation}",
            )
        )
    return rows


def _calm_rows(report: ChangeReview, spec: ArchSpec) -> list[ReviewRow]:
    validation = report.calm
    if validation is None:
        return [
            ReviewRow("calm-disabled", "CALM checks were not requested", "Start the TUI with --calm to review CALM.")
        ]
    schema_label = f"CALM schema · {validation.schema.state}"
    pattern_label = f"Approved pattern · {validation.pattern.state}"
    rows = [
        ReviewRow(
            "calm-schema",
            schema_label,
            f"{schema_label}\n{validation.schema.reason}\n\n"
            f"Schema SHA-256: {validation.schema_digest}\nValidator: {validation.validator_version or 'Unavailable'}",
        ),
        ReviewRow(
            "calm-pattern",
            pattern_label,
            f"{pattern_label}\n{validation.pattern.reason}\n\n"
            f"Pattern SHA-256: {validation.pattern_digest or 'Unavailable'}\nPolicy: {report.decision}",
        ),
    ]
    for diagnostic in validation.pattern.diagnostics:
        label = f"Relationship {diagnostic.subject}"
        detail = f"{label}\n\nExpected: {' → '.join(diagnostic.expected)}\nObserved: {' → '.join(diagnostic.actual)}"
        index = diagnostic.connection_index
        if index is not None and 0 <= index < len(spec.connections):
            edge = spec.connections[index]
            detail += f"\n\nEdge: {edge.label or 'Unnamed connection'}\nProtocol: {edge.protocol or 'Unknown'}"
            detail += f"\nPort: {edge.port if edge.port is not None else 'Unknown'}"
        rows.append(ReviewRow(f"calm-edge:{diagnostic.subject}", label, detail))
    return rows


def _save_copy(path: Path, spec: ArchSpec) -> Path:
    target = validate_output_path(path.expanduser())
    if target.suffix.lower() not in {".yaml", ".yml", ".json"}:
        raise ValueError("Choose a new .yaml, .yml or .json filename.")
    serialized = spec.to_json() if target.suffix.lower() == ".json" else spec.to_yaml()
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent) as temporary:
        temporary.write(serialized)
        temporary.flush()
        os.fsync(temporary.fileno())
        os.link(temporary.name, target)
    return target


def _correction_rows(report: CorrectionReport) -> list[ReviewRow]:
    pricing = report.inputs
    floors = ", ".join(f"{floor.component_id}.{floor.field} ≥ {floor.minimum}" for floor in pricing.demand_floors)
    rows = []
    for choice in (report.current, *report.candidates):
        if choice.id == "current":
            verdict = "Current"
        elif choice.id == report.preferred_id:
            verdict = "Preferred"
        else:
            verdict = choice.status.capitalize()
        label = f"{verdict} {choice.id} · {_money(choice.monthly_total)}/month"
        transfer = (
            f"Zero for {len(choice.assumed_zero_connections)} unmeasured connections"
            if pricing.assume_zero_transfer
            else "Authored volumes and workload defaults"
        )
        detail = [
            label,
            f"Monthly change: {_money(choice.delta_monthly)}",
            f"Field changes: {choice.edit_count}",
            f"Budget: {_money(report.constraints.budget_monthly)}",
            f"Demand floors: {floors or 'Unspecified'}",
            f"Pricing tier: {pricing.pricing_tier.replace('_', ' ')}",
            f"Workload profile: {pricing.workload_profile or 'No profile'}",
            f"Transfer: {transfer}",
        ]
        detail.extend(finding.reason for finding in choice.rejected_because)
        rows.append(ReviewRow(choice.id, label, "\n".join(detail)))
    return rows


def _configured_chat() -> bool:
    providers = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY"}
    preferred = os.environ.get("CLOUDWRIGHT_LLM_PROVIDER", "").lower()
    if preferred in providers:
        return bool(os.environ.get(providers[preferred]))
    return any(os.environ.get(key) for key in providers.values())


class SaveAs(ModalScreen[Path | None]):
    BINDINGS = [Binding("escape", "cancel")]

    def compose(self) -> ComposeResult:
        with Container(classes="review-modal"):
            yield Static("Save architecture as")
            yield Input(placeholder="new-architecture.yaml", id="save-path")
            yield Button("Cancel", id="cancel-save")

    def on_mount(self) -> None:
        self.query_one(Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.value.strip():
            self.dismiss(Path(event.value.strip()))

    def on_button_pressed(self) -> None:
        self.action_cancel()

    def action_cancel(self) -> None:
        self.dismiss(None)


class ConfirmDiscard(ModalScreen[bool]):
    BINDINGS = [Binding("escape", "cancel")]

    def compose(self) -> ComposeResult:
        with Container(classes="review-modal"):
            yield Static("Discard unsaved architecture changes?")
            with Horizontal(classes="review-modal-buttons"):
                yield Button("Keep editing", id="keep-editing")
                yield Button("Discard and quit", id="discard-changes", variant="error")

    def on_mount(self) -> None:
        self.query_one("#keep-editing", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "discard-changes")

    def action_cancel(self) -> None:
        self.dismiss(False)


class CorrectionInputs(ModalScreen[CorrectionOptions | None]):
    BINDINGS = [Binding("escape", "cancel")]

    def __init__(self, options: CorrectionOptions) -> None:
        super().__init__()
        self.options = options

    def compose(self) -> ComposeResult:
        with Container(classes="review-modal"):
            yield Static("Correction assumptions")
            yield Static("Monthly budget (USD)")
            budget = self.options.budget_monthly
            yield Input("" if budget is None else str(budget), id="correction-budget")
            yield Static("Demand floors, for example web=2")
            floors = ", ".join(
                f"{value.component_id}{'.' + value.field if value.field != 'count' else ''}={value.minimum}"
                for value in self.options.demand_floors
            )
            yield Input(floors, id="correction-floors")
            yield Checkbox("Treat unmeasured transfer as zero", self.options.assume_zero_transfer, id="correction-zero")
            yield Static(id="correction-input-error", markup=False)
            with Horizontal(classes="review-modal-buttons"):
                yield Button("Compare corrections", id="compare-corrections", variant="primary")
                yield Button("Cancel", id="cancel-corrections")

    def on_mount(self) -> None:
        self.query_one("#correction-budget", Input).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel-corrections":
            self.action_cancel()
            return
        budget = self.query_one("#correction-budget", Input).value.strip()
        floors = self.query_one("#correction-floors", Input).value
        try:
            values = self.options.model_dump()
            values.update(
                budget_monthly=float(budget) if budget else None,
                demand_floors=parse_demand_floors([floor.strip() for floor in floors.split(",") if floor.strip()]),
                assume_zero_transfer=self.query_one("#correction-zero", Checkbox).value,
            )
            options = CorrectionOptions.model_validate(values)
        except ValueError:
            self.query_one("#correction-input-error", Static).update(
                "Use a non-negative budget and component=count floors."
            )
            return
        self.dismiss(options)

    def action_cancel(self) -> None:
        self.dismiss(None)


class TerminalReview(App[None]):
    """Keep the editable architecture and the latest review revision separate."""

    HORIZONTAL_BREAKPOINTS = [(0, "-single"), (100, "-dual")]
    BINDINGS = [
        *[Binding(str(i), f"view('{title}')", show=False) for i, title in enumerate(_VIEWS, 1)],
        Binding("slash", "search", show=False),
        Binding("escape", "back", show=False),
        Binding("r", "recheck", show=False),
        Binding("f7", "project_history", show=False, priority=True),
        Binding("o", "correction_options", show=False),
        Binding("a", "draft_correction", show=False),
        Binding("f2,ctrl+enter", "apply_spec", show=False),
        Binding("s,ctrl+s", "save_as", show=False),
        Binding("q,ctrl+q", "quit_review", show=False),
    ]
    CSS = """
    #review-title, #review-tabs, #review-status, #review-shortcuts { height: auto; padding: 0 1; }
    #review-title { text-style: bold; }
    #review-tabs { border-bottom: solid $border; }
    #review-status { min-height: 1; }
    #review-shortcuts { border-top: solid $border; }
    #review-content { height: 1fr; }
    #review-body { height: 1fr; }
    #review-search { display: none; }
    #review-rows { width: 1fr; height: 1fr; }
    #review-detail-scroll { display: none; width: 1fr; height: 1fr; padding: 0 1; }
    .inspection #review-detail-scroll { display: block; }
    Screen.-single .inspection #review-rows { display: none; }
    Screen.-dual .inspection #review-rows { width: 45%; }
    #spec-editor { height: 1fr; }
    #review-plan, #review-chat { padding: 0 1; }
    SaveAs, ConfirmDiscard, CorrectionInputs { align: center middle; }
    .review-modal { width: 58; max-width: 96%; height: auto; padding: 1; border: solid $border; background: $surface; }
    .review-modal-buttons { height: auto; }
    """

    def __init__(
        self,
        current: ArchSpec,
        baseline: ArchSpec | None,
        options: ChangeReviewOptions,
        *,
        current_path: Path,
        baseline_path: Path | None,
        no_color: bool = False,
        chat_enabled: bool = True,
        calm_inputs: CalmReviewInputs | None = None,
        calm_import: CalmImportResult | None = None,
        billing: ReconciliationReport | None = None,
        inference: InferenceCosts | None = None,
    ) -> None:
        enable_mono = no_color and "NO_COLOR" not in os.environ
        if enable_mono:
            os.environ["NO_COLOR"] = "1"
        try:
            super().__init__(ansi_color=no_color or "NO_COLOR" in os.environ)
        finally:
            if enable_mono:
                del os.environ["NO_COLOR"]
        self.current = current
        self.baseline = baseline
        self.options = options
        self.calm_inputs = calm_inputs
        self.calm_import = calm_import
        self.billing = billing
        self.inference = inference
        self.current_path = current_path
        self.baseline_path = baseline_path
        self.report: ChangeReview | None = None
        self.review_spec: ArchSpec | None = None
        self.report_revision: int | None = None
        self.revision = 0
        self.saved_revision = 0
        self.requested_review = 0
        self.requested_corrections = 0
        self.correction_revision: int | None = None
        self.correction_report: CorrectionReport | None = None
        self.correction_settings = CorrectionOptions(
            compliance=options.compliance or [],
            pricing_tier=options.pricing_tier,
            workload_profile=options.workload_profile,
        )
        self.view = "Changes"
        self.selected: dict[str, str] = {}
        self.visible_rows: dict[str, ReviewRow] = {}
        self.inspected: str | None = None
        self.last_status = ""
        self.can_chat = chat_enabled and _configured_chat()

    def compose(self) -> ComposeResult:
        yield Static(id="review-title", markup=False)
        yield Static(id="review-tabs", markup=False)
        yield Static(id="review-status", markup=False)
        with ContentSwitcher(initial="review-list", id="review-content"):
            with Container(id="review-list"):
                yield Input(placeholder="Search rows", id="review-search")
                with Horizontal(id="review-body"):
                    yield OptionList(id="review-rows")
                    with VerticalScroll(id="review-detail-scroll"):
                        yield Static(id="review-detail", markup=False)
            yield TextArea(self.current.to_yaml(), id="spec-editor", soft_wrap=True, tab_behavior="focus")
            with VerticalScroll(id="review-plan"):
                yield Static(id="plan-summary", markup=False)
            with Container(id="review-chat"):
                yield Static(
                    "Ask for an architecture edit. Review resulting changes before saving."
                    if self.can_chat
                    else "Chat unavailable. Configure ANTHROPIC_API_KEY or OPENAI_API_KEY to enable model requests.",
                    id="chat-summary",
                    markup=False,
                )
                yield Input(placeholder="Describe a change", id="chat-prompt", disabled=not self.can_chat)
        yield Static(id="review-shortcuts", markup=False)

    def on_mount(self) -> None:
        self.action_view("Changes")
        self.action_recheck()

    @property
    def draft_changed(self) -> bool:
        return self.query_one("#spec-editor", TextArea).text != self.current.to_yaml()

    def _chrome(self) -> None:
        self.query_one("#review-title", Static).update(
            f"{self.current.name} · {self.current_path.name} · "
            + (f"Base {self.baseline_path.name}" if self.baseline_path else "No comparison baseline")
        )
        self.query_one("#review-tabs", Static).update(
            "  ".join(
                f"{index} {title}" if self.view != title else f"[{index} {title}]"
                for index, title in enumerate(_VIEWS, 1)
                if title != "CALM import" or self.calm_import is not None
            )
        )
        stale = self.report is not None and (self.revision != self.report_revision or self.draft_changed)
        status = ["Unsaved" if self.revision != self.saved_revision or self.draft_changed else "Saved"]
        if stale:
            status.append("Review stale")
        if self.last_status:
            status.append(self.last_status)
        self.query_one("#review-status", Static).update(" · ".join(status))
        shortcuts = {
            "Spec": "F2 Apply draft  Ctrl+S Save as  Esc Back  Ctrl+Q Quit",
            "Chat": "Enter Send  Esc Back  Ctrl+S Save as  Ctrl+Q Quit",
            "Corrections": "O Options  R Recheck  / Search  Enter Inspect  A Draft  Esc Back  Q Quit",
        }
        primary = shortcuts.get(self.view, "/ Search  Enter Inspect  Esc Back  R Recheck  S Save as  Q Quit")
        self.query_one("#review-shortcuts", Static).update(f"{primary}  F7 History")

    def _set_status(self, message: str) -> None:
        self.last_status = message
        self._chrome()

    def _rows(self) -> list[ReviewRow]:
        if self.view == "CALM import" and self.calm_import is not None:
            report = self.calm_import.report
            source = ReviewRow(
                "source",
                f"{len(report['nodes'])} source nodes · {len(report['relationships'])} source relationships",
                f"Source SHA-256: {report['source_sha256']}\nControl evidence: {report['control_evidence']}",
            )
            nodes = [
                ReviewRow(f"node:{row['id']}", f"{row['id']} · {row['status']}", "\n".join(row["notes"]))
                for row in report["nodes"]
            ]
            edges = [
                ReviewRow(
                    f"edge:{row['id']}",
                    f"{row['id']} · {row['type']}",
                    row["status"] + "\n" + "\n".join(note["code"] for note in row["notes"]),
                )
                for row in report["relationships"]
            ]
            return [source, *nodes, *edges]
        if self.view == "Corrections":
            if (
                self.correction_report is not None
                and self.correction_revision == self.revision
                and not self.draft_changed
            ):
                return _correction_rows(self.correction_report)
            return [
                ReviewRow("correction-options", "Choose correction assumptions with O.", "Press O or R to compare.")
            ]
        report = self.report
        cost_evidence = []
        if self.view == "Cost":
            if self.billing is not None:
                cost_evidence.extend(_billing_rows(self.billing))
            if self.inference is not None:
                cost_evidence.extend(_inference_rows(self.inference))
        if report is None:
            return cost_evidence
        if self.view == "Changes":
            return [_change_row(change, self.review_spec or self.current) for change in report.changes]
        if self.view == "Findings":
            return _finding_rows(report)
        if self.view == "CALM":
            return _calm_rows(report, self.review_spec or self.current)
        cost = report.cost
        base = cost.base
        head = cost.head
        base_partial = _price_is_partial(base)
        head_partial = _price_is_partial(head)
        base_total = _money(None if base is None or base_partial else base.monthly_total)
        head_total = _money(None if head_partial else head.monthly_total)
        label = f"Monthly total: {head_total}"
        details = [f"Base monthly total: {base_total}", f"Current monthly total: {head_total}"]
        if base_partial and base is not None and base.priced_subtotal is not None:
            details.append(f"Base priced subtotal: {_money(base.priced_subtotal)}")
        if head_partial and head.priced_subtotal is not None:
            subtotal = _money(head.priced_subtotal)
            label += f" · Priced subtotal: {subtotal}"
            details.append(f"Current priced subtotal: {subtotal}")
        # Legacy reports can compare matching transfer coverage without a basis field.
        basis = getattr(cost, "delta_basis", None)
        if basis is None and cost.delta_monthly is not None and (base_partial or head_partial):
            basis = "priced-subtotal"
        change_label = "Priced subtotal change" if basis == "priced-subtotal" else "Monthly total change"
        details.extend(
            (
                f"{change_label}: {_money(cost.delta_monthly)}",
                f"Pricing confidence: {head.pricing_confidence or 'Unknown'}",
                f"Catalog dated: {report.catalog_date or 'Unknown'}",
                f"Unpriced components: {', '.join(head.unpriced_components) or 'None'}",
                f"Transfer omitted for {len(head.omitted_transfer_connections)} connections.",
            )
        )
        rows = [ReviewRow("total", label, "\n".join(details))]
        old_prices = {item.component_id: item.monthly for item in base.breakdown} if base else {}
        for item in head.breakdown:
            rows.append(
                ReviewRow(
                    item.component_id,
                    f"{item.component_id}: {_money(item.monthly)}",
                    f"{item.service} · {item.confidence} confidence\n"
                    f"Base: {_money(old_prices.get(item.component_id))}\nCurrent: {_money(item.monthly)}\n"
                    f"{item.notes}",
                )
            )
        return [*rows, *cost_evidence]

    def _render_rows(self) -> None:
        if self.view not in _LIST_VIEWS:
            return
        rows = self.query_one("#review-rows", OptionList)
        query = self.query_one("#review-search", Input).value.casefold().strip()
        displayed = [row for row in self._rows() if query in (row.label + "\n" + row.detail).casefold()]
        self.visible_rows = {row.key: row for row in displayed}
        rows.clear_options()
        if displayed:
            rows.add_options(Option(Text(row.label), id=row.key) for row in displayed)
            key = self.selected.get(self.view)
            rows.highlighted = rows.get_option_index(key) if key in self.visible_rows else 0
        elif self.view == "Changes" and self.baseline is None:
            rows.add_option(Option("No comparison baseline was supplied.", disabled=True))
        else:
            rows.add_option(Option("No rows match." if query else "No rows to show.", disabled=True))

    def _render_plan(self) -> None:
        if self.report:
            checks = [check for check in self.report.checks if check.name == "preview"]
            self.query_one("#plan-summary", Static).update(
                "Plan evidence\n\n"
                + "\n".join(f"{check.name.capitalize()} · {check.status}\n{check.reason}" for check in checks)
            )
        else:
            self.query_one("#plan-summary", Static).update("No preview evidence is available.")

    def action_view(self, title: str) -> None:
        if title == "CALM import" and self.calm_import is None:
            return
        self.view = title
        self.inspected = None
        self.query_one("#review-body", Horizontal).remove_class("inspection")
        search = self.query_one("#review-search", Input)
        search.value = ""
        search.display = False
        switcher = self.query_one("#review-content", ContentSwitcher)
        if title == "Spec":
            switcher.current = "spec-editor"
            self.query_one("#spec-editor", TextArea).focus()
        elif title == "Plan":
            switcher.current = "review-plan"
            self.query_one("#review-plan", VerticalScroll).focus()
            self._render_plan()
        elif title == "Chat":
            switcher.current = "review-chat"
            self.query_one("#chat-prompt", Input).focus()
        else:
            switcher.current = "review-list"
            self._render_rows()
            self.query_one("#review-rows", OptionList).focus()
        self._chrome()

    def action_search(self) -> None:
        if self.view in _LIST_VIEWS:
            if self.inspected is not None:
                self.action_back()
            search = self.query_one("#review-search", Input)
            search.display = True
            search.focus()

    async def action_project_history(self) -> None:
        if isinstance(self.screen, HistoryScreen):
            return
        try:
            history = await asyncio.to_thread(ProjectHistory.configured, read_only=True)
        except (OSError, ValueError, sqlite3.Error):
            self._set_status("Project history is unavailable.")
            return
        if history is None:
            self._set_status("Set CLOUDWRIGHT_HISTORY_DATABASE and CLOUDWRIGHT_HISTORY_PROJECT to open history.")
            return
        if not isinstance(self.screen, HistoryScreen):
            self.push_screen(HistoryScreen(history))

    @on(Input.Changed, "#review-search")
    def change_search(self) -> None:
        self._render_rows()

    @on(Input.Submitted, "#review-search")
    def submit_search(self) -> None:
        rows = self.query_one("#review-rows", OptionList)
        rows.focus()
        if rows.highlighted is not None:
            self._inspect(rows.get_option_at_index(rows.highlighted).id)

    @on(OptionList.OptionHighlighted, "#review-rows")
    def highlight_row(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_id in self.visible_rows:
            self.selected[self.view] = event.option_id

    @on(OptionList.OptionSelected, "#review-rows")
    def inspect_row(self, event: OptionList.OptionSelected) -> None:
        self._inspect(event.option_id)

    def _inspect(self, option_id: str | None) -> None:
        row = self.visible_rows.get(option_id or "")
        if row:
            self.inspected = row.key
            self.query_one("#review-detail", Static).update(row.detail)
            self.query_one("#review-body", Horizontal).add_class("inspection")
            self.query_one("#review-detail-scroll", VerticalScroll).focus()

    def action_back(self) -> None:
        search = self.query_one("#review-search", Input)
        if self.inspected is not None:
            key, self.inspected = self.inspected, None
            self.query_one("#review-body", Horizontal).remove_class("inspection")
            rows = self.query_one("#review-rows", OptionList)
            if key in self.visible_rows:
                rows.highlighted = rows.get_option_index(key)
                self._set_status(f"Selected {self.visible_rows[key].label}")
            rows.focus()
        elif search.display:
            search.display = False
            search.value = ""
            self.query_one("#review-rows", OptionList).focus()
        elif self.view != "Changes":
            self.action_view("Changes")

    @on(TextArea.Changed, "#spec-editor")
    def reflect_draft(self) -> None:
        self._chrome()

    def action_apply_spec(self) -> bool:
        if not self.draft_changed:
            return True
        editor = self.query_one("#spec-editor", TextArea)
        try:
            current = ArchSpec.from_yaml(editor.text)
        except (ValueError, yaml.YAMLError):
            self._set_status("Draft is invalid. Correct the architecture YAML before applying.")
            return False
        self.current = current
        self.revision += 1
        editor.load_text(current.to_yaml())
        self._set_status("Applied draft. Recheck to update review evidence.")
        return True

    def action_recheck(self) -> None:
        if self.draft_changed:
            self._set_status("Apply the YAML draft before rechecking.")
            return
        if self.view == "Corrections":
            self._run_corrections(self.correction_settings)
            return
        self.requested_review += 1
        self._set_status("Rechecking locally")
        self._check(self.current, self.revision, self.requested_review)

    @work(thread=True, exclusive=True, group="review")
    def _check(self, current: ArchSpec, revision: int, request: int) -> None:
        try:
            report = review_change(self.baseline, current, self.options, calm_inputs=self.calm_inputs)
        except Exception:
            report = None
        if not get_current_worker().is_cancelled:
            self.call_from_thread(self._accept_review, revision, request, report)

    def _accept_review(self, revision: int, request: int, report: ChangeReview | None) -> None:
        if self.revision != revision or self.requested_review != request:
            return
        if report is None:
            self._set_status("Review failed. Press R to retry.")
            return
        external_cost_row = (
            self.view == "Cost" and self.inspected is not None and self.inspected.startswith(("billing:", "inference:"))
        )
        if self.inspected is not None and self.view != "Corrections" and not external_cost_row:
            self.action_back()
        self.report = report
        self.review_spec = self.current
        self.report_revision = revision
        self._set_status(report.summary_line(include_calm_diagnostics=False))
        self._render_rows()
        self._render_plan()

    def action_correction_options(self) -> None:
        if self.view == "Corrections":
            self.push_screen(CorrectionInputs(self.correction_settings), self._run_corrections)

    def _run_corrections(self, options: CorrectionOptions | None) -> None:
        if options is None:
            return
        if self.draft_changed:
            self._set_status("Apply the YAML draft before comparing corrections.")
            return
        if self.inspected is not None:
            self.action_back()
        self.correction_settings = options
        self.correction_report = None
        self.requested_corrections += 1
        self._set_status("Comparing corrections locally")
        self._render_rows()
        self._check_corrections(self.current, self.revision, self.requested_corrections, options)

    @work(thread=True, exclusive=True, group="corrections")
    def _check_corrections(self, spec: ArchSpec, revision: int, request: int, options: CorrectionOptions) -> None:
        try:
            report = compare_corrections(spec, options, baseline=self.baseline)
        except Exception:
            report = None
        if not get_current_worker().is_cancelled:
            self.call_from_thread(self._accept_corrections, revision, request, report)

    def _accept_corrections(self, revision: int, request: int, report: CorrectionReport | None) -> None:
        if self.revision != revision or self.requested_corrections != request or self.draft_changed:
            return
        self.correction_revision = revision
        self.correction_report = report
        if report is None:
            message = "Correction comparison failed. Press R to retry."
        elif report.preferred_id is not None:
            message = f"Preferred correction {report.preferred_id}"
        else:
            message = "No eligible corrections."
        self._set_status(message)
        self._render_rows()

    def action_draft_correction(self) -> None:
        if self.view != "Corrections" or self.correction_report is None:
            return
        if self.correction_revision != self.revision or self.draft_changed:
            self._set_status("Recheck corrections for the current architecture before opening a draft.")
            return
        key = self.inspected or self.selected.get(self.view)
        choice = next((value for value in self.correction_report.candidates if value.id == key), None)
        if choice is None or choice.status != "eligible":
            self._set_status("Select an eligible correction before opening a draft.")
            return
        self.query_one("#spec-editor", TextArea).load_text(choice.spec.to_yaml())
        self.action_view("Spec")
        self._set_status("Correction is open as an unsaved YAML draft.")

    @on(Input.Submitted, "#chat-prompt")
    def send_chat(self, event: Input.Submitted) -> None:
        if not self.can_chat or not event.value.strip() or self.draft_changed:
            return
        event.input.value = ""
        self.query_one("#chat-summary", Static).update("Requesting an edit from the configured model.")
        self._chat(self.current, self.revision, event.value.strip())

    @work(thread=True, exclusive=True, group="chat")
    def _chat(self, spec: ArchSpec, revision: int, instruction: str) -> None:
        from cloudwright import Architect

        try:
            result = Architect().modify(spec, instruction)
        except Exception:
            result = None
        if not get_current_worker().is_cancelled:
            self.call_from_thread(self._receive_chat, revision, result)

    def _receive_chat(self, revision: int, spec: ArchSpec | None) -> None:
        summary = self.query_one("#chat-summary", Static)
        if spec is None:
            summary.update("The configured model request failed.")
        elif revision != self.revision or self.draft_changed:
            summary.update("The model response was superseded by a local edit.")
        else:
            self.query_one("#spec-editor", TextArea).load_text(spec.to_yaml())
            summary.update("Model edit is open as a draft in Spec.")
            self.action_view("Spec")

    def action_save_as(self) -> None:
        if self.action_apply_spec():
            self.push_screen(SaveAs(), self._save)

    def _save(self, path: Path | None) -> None:
        if path is None:
            return
        try:
            saved = _save_copy(path, self.current)
        except FileExistsError:
            self._set_status("That filename already exists. Choose a new filename.")
        except OSError:
            self._set_status("Could not write the file. Check the destination directory and permissions.")
        except ValueError as exc:
            self._set_status(str(exc))
        else:
            self.current_path = saved
            self.saved_revision = self.revision
            self._set_status(f"Saved {saved.name}")

    def action_quit_review(self) -> None:
        if self.revision != self.saved_revision or self.draft_changed:
            self.push_screen(ConfirmDiscard(), lambda confirmed: self.exit() if confirmed else None)
        else:
            self.exit()
