from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path

import pytest
from cloudwright import ArchSpec
from cloudwright.calm_review import CalmReviewInputs
from cloudwright.change_review import ChangeReviewOptions
from cloudwright_cli.commands.inference_cmd import load_inference_files
from cloudwright_cli.commands.reconcile_cost import reconcile_files
from cloudwright_cli.main import app
from cloudwright_cli.terminal_review import ConfirmDiscard, CorrectionInputs, SaveAs, TerminalReview
from textual.widgets import Checkbox, Input, OptionList, Static, TextArea
from typer.testing import CliRunner

EXAMPLES = Path(__file__).resolve().parents[3] / "examples" / "change-review"
CALM = EXAMPLES.parent / "calm"
PATTERN_DIGEST = "3cc53ea59b01efa48d93471c3e6d19dcc416259fb0b390bd911daffe3c2c5113"


@pytest.fixture
def designs():
    base = ArchSpec.from_file(EXAMPLES / "base.yaml")
    current = ArchSpec.from_file(EXAMPLES / "head-saved.yaml")
    return base, current


def _app(current, baseline, *, no_color=False):
    return TerminalReview(
        current,
        baseline,
        ChangeReviewOptions(compliance=["soc2"]),
        current_path=EXAMPLES / "head-saved.yaml",
        baseline_path=EXAMPLES / "base.yaml" if baseline is not None else None,
        no_color=no_color,
    )


async def _wait_for_report(pilot, terminal, revision=0):
    async with asyncio.timeout(12):
        while terminal.report is None or terminal.report_revision != revision:
            await pilot.pause(0.05)


def _record(terminal, name):
    output = os.environ.get("CLOUDWRIGHT_TUI_EVIDENCE")
    if output:
        path = Path(output)
        path.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(terminal.export_screenshot(title=name), encoding="utf-8")


def test_tui_requires_a_terminal_and_preserves_json_stdout():
    runner = CliRunner()
    file = str(EXAMPLES / "head-saved.yaml")
    result = runner.invoke(app, ["tui", file])
    assert result.exit_code == 2
    assert not result.stdout
    assert "interactive terminal" in result.stderr
    structured = runner.invoke(app, ["--json", "tui", file])
    assert structured.exit_code == 2
    assert '"code": "terminal_required"' in structured.stdout
    assert "\x1b[" not in structured.stdout


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [80, 120])
async def test_calm_edge_inspection_returns_to_the_exact_relationship(designs, width):
    if not shutil.which(os.environ.get("CLOUDWRIGHT_CALM_BIN", "calm")):
        pytest.skip("The pinned FINOS CALM validator is required for the edge inspection")
    base, proposal = designs
    proposal.connections[-1].source = "alb"
    terminal = TerminalReview(
        proposal,
        base,
        ChangeReviewOptions(requirements=["calm-pattern"]),
        current_path=EXAMPLES / "head-saved.yaml",
        baseline_path=EXAMPLES / "base.yaml",
        calm_inputs=CalmReviewInputs.from_files(
            CALM / "by-id.pattern.json", PATTERN_DIGEST, CALM / "by-id.relationships.json"
        ),
    )
    async with terminal.run_test(size=(width, 28)) as pilot:
        await _wait_for_report(pilot, terminal)
        assert terminal.report.calm.schema.state == "passed"
        assert terminal.report.calm.pattern.state == "failed"
        assert terminal.report.decision == "violated"
        await pilot.press("7", "slash")
        search = terminal.query_one("#review-search", Input)
        search.value = "database-access"
        await pilot.press("enter")
        detail = str(terminal.query_one("#review-detail", Static).render())
        assert detail.count("Expected: web → db") == 1
        assert detail.count("Observed: alb → db") == 1
        assert "Port: 5432" in detail
        assert terminal.inspected == "calm-edge:database-access"
        assert "Observed" not in str(terminal.query_one("#review-status", Static).render())
        _record(terminal, f"{width}-columns-calm-edge.svg")
        await pilot.press("escape")
        rows = terminal.query_one("#review-rows", OptionList)
        assert terminal.focused is rows
        assert rows.get_option_at_index(rows.highlighted).id == "calm-edge:database-access"


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [80, 120])
async def test_correction_assumptions_return_to_the_selection_and_keep_the_original(designs, width):
    base, current = designs
    terminal = _app(current, base)
    async with terminal.run_test(size=(width, 28)) as pilot:
        await _wait_for_report(pilot, terminal)
        await pilot.press("8", "o")
        assert isinstance(terminal.screen, CorrectionInputs)
        terminal.screen.query_one("#correction-budget", Input).value = "600"
        terminal.screen.query_one("#correction-floors", Input).value = "web=2"
        terminal.screen.query_one("#correction-zero", Checkbox).value = True
        await pilot.click("#compare-corrections")
        async with asyncio.timeout(10):
            while terminal.correction_report is None:
                await pilot.pause(0.05)
        assert terminal.correction_report.preferred_id == "resize:web:count:2"
        assert terminal.correction_report.candidates[0].monthly_total == 575.59
        await pilot.press("slash")
        terminal.query_one("#review-search", Input).value = "resize:web"
        await pilot.press("enter")
        detail = str(terminal.query_one("#review-detail", Static).render())
        assert "web.count ≥ 2" in detail
        assert "Zero for 3 unmeasured connections" in detail
        assert "Monthly change: $-140.16" in detail
        _record(terminal, f"{width}-columns-preferred-correction.svg")
        await pilot.press("escape")
        rows = terminal.query_one("#review-rows", OptionList)
        assert rows.get_option_at_index(rows.highlighted).id == "resize:web:count:2"
        await pilot.press("a")
        assert terminal.view == "Spec" and terminal.draft_changed
        draft = ArchSpec.from_yaml(terminal.query_one("#spec-editor", TextArea).text)
        assert next(row for row in draft.components if row.id == "web").config["count"] == 2
        assert next(row for row in terminal.current.components if row.id == "web").config["count"] == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [80, 120])
async def test_review_navigation_and_exact_row_return(designs, width):
    base, current = designs
    current.connections[-1].port = 5433
    terminal = _app(current, base, no_color=width == 80)
    async with terminal.run_test(size=(width, 28)) as pilot:
        await _wait_for_report(pilot, terminal)
        assert terminal.report.cost.base.priced_subtotal == pytest.approx(575.59)
        assert terminal.report.cost.head.priced_subtotal == pytest.approx(715.75)
        assert terminal.report.cost.delta_monthly is None
        assert terminal.report.introduced_blockers == 0
        assert terminal.screen.has_class("-single" if width == 80 else "-dual")

        await pilot.press("slash")
        search = terminal.query_one("#review-search", Input)
        assert terminal.focused is search
        search.value = "web.config.count"
        await pilot.press("enter", "enter")
        assert terminal.inspected is not None
        assert "Before: 2" in str(terminal.query_one("#review-detail", Static).render())
        assert "After: 4" in str(terminal.query_one("#review-detail", Static).render())
        item = terminal.inspected
        assert (terminal.query_one("#review-rows").region.width > 0) is (width == 120)
        _record(terminal, f"{width}-columns-resource.svg")
        resized = 120 if width == 80 else 80
        await pilot.resize_terminal(resized, 28)
        await pilot.pause()
        assert terminal.screen.has_class("-single" if resized == 80 else "-dual")
        assert terminal.inspected == item
        assert (terminal.query_one("#review-rows").region.width > 0) is (resized == 120)

        await pilot.press("escape")
        rows = terminal.query_one("#review-rows", OptionList)
        assert terminal.focused is rows
        assert rows.get_option_at_index(rows.highlighted).id == item

        await pilot.press("slash")
        search.value = "web→db.port"
        await pilot.press("enter", "enter")
        assert "Before: 5432" in str(terminal.query_one("#review-detail", Static).render())
        edge = terminal.inspected
        await pilot.press("escape")
        assert rows.get_option_at_index(rows.highlighted).id == edge

        await pilot.press("2", "slash")
        search.value = "no logging service"
        await pilot.press("enter", "enter")
        assert "Architecture-wide finding" in str(terminal.query_one("#review-detail", Static).render())
        global_finding = terminal.inspected
        _record(terminal, f"{resized}-columns-global-finding.svg")
        await pilot.press("escape")
        assert rows.get_option_at_index(rows.highlighted).id == global_finding


@pytest.mark.asyncio
@pytest.mark.parametrize("coverage", ["partial", "complete", "different"])
async def test_cost_review_labels_priced_subtotals_and_their_change(designs, coverage):
    base, current = designs
    if coverage == "complete":
        for connection in (*base.connections, *current.connections):
            connection.estimated_monthly_gb = 0
    elif coverage == "different":
        base.connections[0].estimated_monthly_gb = 0

    terminal = _app(current, base)
    async with terminal.run_test(size=(80, 28)) as pilot:
        await _wait_for_report(pilot, terminal)
        await pilot.press("3")
        rows = terminal.query_one("#review-rows", OptionList)
        label = str(rows.get_option_at_index(0).prompt)
        await pilot.press("enter")
        detail = str(terminal.query_one("#review-detail", Static).render())
        if coverage == "complete":
            assert label == "Monthly total: $715.75"
            assert "Base monthly total: $575.59" in detail
            assert "Monthly total change: $140.16" in detail
            assert "Priced subtotal" not in detail
        else:
            assert label == "Monthly total: Unknown · Priced subtotal: $715.75"
            assert "Base monthly total: Unknown" in detail
            assert "Current monthly total: Unknown" in detail
            assert "Base priced subtotal: $575.59" in detail
            assert "Current priced subtotal: $715.75" in detail
            if coverage == "partial":
                assert "Priced subtotal change: $140.16" in detail
            else:
                assert "Monthly total change: Unknown" in detail
                assert "Priced subtotal change" not in detail


@pytest.mark.asyncio
async def test_single_file_and_unchanged_baseline_are_distinct(designs, monkeypatch):
    base, _ = designs
    for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    for candidate in [None, base]:
        terminal = _app(base, candidate)
        async with terminal.run_test(size=(80, 26)) as pilot:
            await _wait_for_report(pilot, terminal)
            rows = terminal.query_one("#review-rows", OptionList)
            label = rows.get_option_at_index(0).prompt
            assert label == ("No comparison baseline was supplied." if candidate is None else "No rows to show.")
            assert terminal.report.cost.delta_monthly == (None if candidate is None else 0)
            await pilot.press("5")
            assert "No preview evidence was supplied" in str(terminal.query_one("#plan-summary", Static).render())
            await pilot.press("6")
            assert terminal.query_one("#chat-prompt", Input).disabled
            assert "Chat unavailable" in str(terminal.query_one("#chat-summary", Static).render())


@pytest.mark.asyncio
async def test_edit_recheck_save_copy_and_protect_unsaved(designs, tmp_path):
    base, current = designs
    path = tmp_path / "revised.json"
    terminal = _app(current, base)
    async with terminal.run_test(size=(120, 28)) as pilot:
        await _wait_for_report(pilot, terminal)
        await pilot.press("4")
        editor = terminal.query_one("#spec-editor", TextArea)
        editor.load_text(editor.text.replace("count: 4", "count: 3"))
        await pilot.press("f2", "escape")
        assert terminal.revision == 1
        assert "Review stale" in str(terminal.query_one("#review-status", Static).render())
        assert terminal.report.cost.delta_monthly == 140.16
        await pilot.press("q")
        assert isinstance(terminal.screen, ConfirmDiscard)
        await pilot.press("escape", "r")
        assert not isinstance(terminal.screen, ConfirmDiscard)
        await _wait_for_report(pilot, terminal, 1)
        assert terminal.report.cost.delta_monthly == 70.08

        await pilot.press("s")
        assert isinstance(terminal.screen, SaveAs)
        terminal.screen.query_one(Input).value = str(path)
        await pilot.press("enter")
        assert ArchSpec.from_file(path).components[2].config["count"] == 3
        assert ArchSpec.from_file(EXAMPLES / "head-saved.yaml").components[2].config["count"] == 4
        assert "Saved revised.json" in str(terminal.query_one("#review-status", Static).render())

        await pilot.press("4")
        editor.load_text(editor.text.replace("count: 3", "count: 1"))
        await pilot.press("f2", "escape", "s")
        terminal.screen.query_one(Input).value = str(path)
        await pilot.press("enter")
        assert ArchSpec.from_file(path).components[2].config["count"] == 3
        assert "already exists" in str(terminal.query_one("#review-status", Static).render())
        await pilot.press("q")
        assert isinstance(terminal.screen, ConfirmDiscard)
        await pilot.press("tab", "enter")
        assert ArchSpec.from_file(path).components[2].config["count"] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [80, 120])
async def test_billing_frames_show_exact_focus_and_cost_context(designs, width):
    base, current = designs
    sample = EXAMPLES.parent / "finops-reconciliation"
    report = reconcile_files(sample / "aws-mapping.json", [sample / "aws-four.csv"])
    terminal = TerminalReview(
        current,
        base,
        ChangeReviewOptions(compliance=["soc2"]),
        current_path=EXAMPLES / "head-saved.yaml",
        baseline_path=EXAMPLES / "base.yaml",
        billing=report,
    )
    async with terminal.run_test(size=(width, 28)) as pilot:
        await _wait_for_report(pilot, terminal)
        await pilot.press("3", "slash")
        search = terminal.query_one("#review-search", Input)
        search.value = "focus unmatched charges"
        await pilot.press("enter")
        assert terminal.inspected == "billing:unmatched"
        terminal._accept_review(terminal.revision, terminal.requested_review, terminal.report)
        assert terminal.inspected == "billing:unmatched"
        detail = str(terminal.query_one("#review-detail", Static).render())
        assert "Billed actual: -0.9897 USD" in detail
        assert "Effective actual: -1 USD" in detail
        assert "Forecast: 1.25 USD" in detail
        assert "1234567890123" not in detail
        _record(terminal, f"{width}-columns-billing-reconciliation.svg")
        await pilot.press("escape")
        rows = terminal.query_one("#review-rows", OptionList)
        assert terminal.focused is rows
        assert rows.get_option_at_index(rows.highlighted).id == "billing:unmatched"


@pytest.mark.asyncio
@pytest.mark.parametrize(("width", "reference"), [(80, False), (120, True)])
async def test_inference_terminal_artifacts_preserve_report_values(designs, width, reference):
    base, current = designs
    root = EXAMPLES.parents[1]
    benchmark = root / "packages/core/tests/fixtures/inference/h200-server.json"
    quote = root / "examples/inference" / ("h200-reference.json" if reference else "synthetic.json")
    report = load_inference_files(quote, benchmark if reference else None, "MLPerf H200" if reference else None, None)
    terminal = TerminalReview(
        current,
        base,
        ChangeReviewOptions(compliance=["soc2"]),
        current_path=EXAMPLES / "head-saved.yaml",
        baseline_path=EXAMPLES / "base.yaml",
        inference=report,
    )
    async with terminal.run_test(size=(width, 28)) as pilot:
        await _wait_for_report(pilot, terminal)
        await pilot.press("3", "slash")
        search = terminal.query_one("#review-search", Input)
        search.value = "inference price crossing"
        await pilot.press("enter")
        assert terminal.inspected == "inference:crossing"
        terminal._accept_review(terminal.revision, terminal.requested_review, terminal.report)
        assert terminal.inspected == "inference:crossing"
        rendered = str(terminal.query_one("#review-detail", Static).render())
        if reference:
            assert "95.67 successes/s" in rendered
            assert "Crossing above GPU capacity." in rendered
        else:
            assert "Feasible crossing: 100,000 successes" in rendered
        _record(terminal, f"{width}-columns-inference-crossing.svg")
        await pilot.press("escape")
        rows = terminal.query_one("#review-rows", OptionList)
        assert terminal.focused is rows
        assert rows.get_option_at_index(rows.highlighted).id == "inference:crossing"
        if reference:
            await pilot.press("slash")
            search.value = "inference gpu operating point"
            await pilot.press("enter")
            detail = str(terminal.query_one("#review-detail", Static).render())
            assert terminal.inspected == "inference:operating-point"
            assert "Measured requests/s: 57.63" in detail
            assert "TTFT P99 1,495.94 ms" in detail
            assert "Raw latency: TTFT P99 1,463.2 ms" in detail
            _record(terminal, "120-columns-inference-operating-point.svg")
