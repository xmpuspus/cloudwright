from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from cloudwright.history import HistoryEvent, HistoryInputs, ProjectHistory, architecture_digest
from cloudwright.spec import ArchSpec

pytest.importorskip("textual")

from cloudwright_cli.terminal_history import HistoryApp, HistoryScreen
from textual.app import App, ComposeResult
from textual.widgets import Button, OptionList, Static


@pytest.fixture
def history(tmp_path):
    store = ProjectHistory(tmp_path / "history.db", "retail")
    recorded = datetime(2026, 5, 10, tzinfo=UTC)
    architecture = ArchSpec(name="Approved workshop", provider="aws", region="us-east-1")
    inputs = HistoryInputs(architecture=architecture_digest(architecture), policy="a" * 64, pricing="b" * 64)
    base = HistoryEvent(
        project="retail",
        scope="checkout",
        actor="[bold]maintainer",
        source="audit\x1b[2J",
        kind="approval",
        observed_at=recorded,
        inputs=inputs,
        design=architecture,
    )
    approval = store.append(base)
    review = store.append(
        base.model_copy(
            update={
                "kind": "review",
                "observed_at": recorded + timedelta(minutes=1),
                "review": "c" * 64,
                "design": None,
                "evidence": ("d" * 64,),
            }
        )
    )
    store.append(
        base.model_copy(
            update={
                "kind": "inputs",
                "observed_at": recorded + timedelta(minutes=2),
                "design": None,
                "inputs": inputs.model_copy(update={"policy": "e" * 64, "pricing": None, "withheld": ("pricing",)}),
            }
        )
    )
    milestone = store.append(
        base.model_copy(
            update={
                "kind": "migration",
                "observed_at": recorded + timedelta(minutes=3),
                "milestone": "Database rehearsal",
                "design": None,
            }
        )
    )
    ProjectHistory(store.database, "platform").append(
        base.model_copy(update={"project": "platform", "scope": "foreign"})
    )
    store.append(base.model_copy(update={"scope": "other"}))
    return store, approval, review, milestone


async def _await_detail(pilot, app, text):
    for _ in range(40):
        detail = str(app.screen.query_one("#history-detail", Static).render())
        if text in detail:
            return detail
        await pilot.pause(0.05)
    assert text in detail


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [80, 120])
async def test_history_timeline_shows_records_and_status_without_writes(history, width):
    store, _, review, milestone = history
    app = HistoryApp(store, scope="checkout")
    before = store.database.read_bytes()
    async with app.run_test(size=(width, 28)) as pilot:
        current = await _await_detail(pilot, app, "Database rehearsal")
        assert milestone.digest in current
        assert "[bold]maintainer" in current and "\x1b" not in current
        assert "Recorded design: Approved workshop" in current
        assert app.focused is app.screen.query_one("#history-records", OptionList)
        assert app.screen.query_one("#history-records", OptionList).option_count == 4
        assert all(record.event.project == "retail" for record in app.timeline.records.values())
        await pilot.press("down")
        await _await_detail(pilot, app, "Pricing SHA-256: Withheld")
        await pilot.press("down")
        detail = await _await_detail(pilot, app, "Incomplete evidence")
        assert review.digest in detail and "Review SHA-256:" in detail
        await pilot.press("r")
        await _await_detail(pilot, app, "Incomplete evidence")
        assert app.timeline.selected == review.digest
        await pilot.press("escape")
    assert store.database.read_bytes() == before


@pytest.mark.asyncio
async def test_refresh_recomputes_status_for_a_selected_older_review(history):
    store, approval, review, milestone = history
    app = HistoryApp(store, scope="checkout")
    async with app.run_test() as pilot:
        await _await_detail(pilot, app, "Database rehearsal")
        await pilot.press("down", "down")
        await _await_detail(pilot, app, "Incomplete evidence")
        changed = approval.event.inputs.model_copy(update={"policy": "e" * 64})
        store.append(
            approval.event.model_copy(
                update={
                    "kind": "inputs",
                    "observed_at": milestone.event.observed_at + timedelta(minutes=1),
                    "inputs": changed,
                    "design": None,
                }
            )
        )
        await pilot.press("r")
        await _await_detail(pilot, app, "Historical review")
        assert app.timeline.selected == review.digest


@pytest.mark.asyncio
async def test_empty_scope_and_back_restore_parent_focus(history):
    store, *_ = history

    class Parent(App[None]):
        def compose(self) -> ComposeResult:
            yield Button("Review workspace", id="review")

    app = Parent()
    async with app.run_test() as pilot:
        original = app.query_one("#review", Button)
        original.focus()
        await app.push_screen(HistoryScreen(store, scope="unrecorded"))
        await _await_detail(pilot, app, "No history is recorded")
        await pilot.press("escape")
        assert app.focused is original


@pytest.mark.asyncio
async def test_database_error_keeps_the_screen_navigable(history, monkeypatch):
    store, *_ = history

    def unavailable(**_):
        raise sqlite3.OperationalError("private database path")

    monkeypatch.setattr(store, "export", unavailable)
    app = HistoryApp(store)
    async with app.run_test() as pilot:
        detail = await _await_detail(pilot, app, "Project history is unavailable")
        assert "private database path" not in detail
        await pilot.press("escape")
