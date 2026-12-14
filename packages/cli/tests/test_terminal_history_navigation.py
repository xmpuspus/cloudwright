from __future__ import annotations

from datetime import UTC, datetime
from threading import Event

import pytest
from cloudwright.history import HistoryEvent, HistoryInputs, ProjectHistory, architecture_digest
from cloudwright.spec import ArchSpec, Component

pytest.importorskip("textual")

from cloudwright.change_review import ChangeReviewOptions, review_change
from cloudwright_cli import terminal_review
from cloudwright_cli.terminal_history import HistoryScreen
from cloudwright_cli.terminal_review import TerminalReview
from textual.widgets import Static, TextArea


@pytest.mark.asyncio
async def test_f7_opens_configured_history_and_restores_the_edited_view(tmp_path, monkeypatch):
    current = ArchSpec(
        name="Approved application",
        provider="aws",
        components=[
            Component(id="web", service="ec2", provider="aws", label="Web", tier=2),
        ],
    )
    store = ProjectHistory(tmp_path / "history.db", "retail")
    store.append(
        HistoryEvent(
            project="retail",
            scope="checkout",
            actor="reviewer",
            source="approval fixture",
            kind="approval",
            observed_at=datetime(2026, 8, 1, tzinfo=UTC),
            inputs=HistoryInputs(architecture=architecture_digest(current)),
            design=current,
        )
    )
    original = store.database.read_bytes()
    monkeypatch.setenv("CLOUDWRIGHT_HISTORY_DATABASE", str(store.database))
    monkeypatch.setenv("CLOUDWRIGHT_HISTORY_PROJECT", "retail")
    release_report = Event()

    def run_review(*args, **kwargs):
        release_report.wait(timeout=8)
        return review_change(*args, **kwargs)

    monkeypatch.setattr(terminal_review, "review_change", run_review)
    terminal = TerminalReview(
        current,
        current,
        ChangeReviewOptions(),
        current_path=tmp_path / "head.yaml",
        baseline_path=None,
        chat_enabled=False,
    )
    try:
        async with terminal.run_test(size=(100, 30)) as pilot:
            await pilot.press("4")
            editor = terminal.query_one("#spec-editor", TextArea)
            editor.load_text(current.to_yaml().replace("Approved application", "Unsaved draft"))
            await pilot.press("f7")
            for _ in range(40):
                if isinstance(terminal.screen, HistoryScreen):
                    break
                await pilot.pause(0.05)
            assert isinstance(terminal.screen, HistoryScreen), terminal.last_status
            release_report.set()
            for _ in range(60):
                detail = str(terminal.screen.query_one("#history-detail", Static).render())
                if "Recorded design: Approved application" in detail and terminal.report is not None:
                    break
                await pilot.pause(0.05)
            assert "Recorded design: Approved application" in detail
            assert terminal.report is not None
            await pilot.press("escape")
            assert terminal.view == "Spec" and terminal.focused is editor
            assert terminal.draft_changed and "Unsaved draft" in editor.text
    finally:
        release_report.set()
    assert store.database.read_bytes() == original
