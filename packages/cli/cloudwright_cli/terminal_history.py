"""Read-only project history timeline for the terminal."""

from __future__ import annotations

import asyncio
import re
import sqlite3

from cloudwright.history import HistoryRecord, ProjectHistory
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.screen import Screen
from textual.widgets import Footer, OptionList, Static
from textual.widgets.option_list import Option

_UNSAFE_TERMINAL = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
_REVIEW_STATUS = {
    "matching-inputs": "Recorded review matches the current scope inputs",
    "historical": "Historical review · scope inputs have changed",
    "incomplete": "Incomplete evidence · one or more inputs are unavailable or withheld",
}
_INPUTS = {
    "architecture": "Architecture SHA-256",
    "git_revision": "Git revision",
    "policy": "Policy SHA-256",
    "pricing": "Pricing SHA-256",
    "pattern": "CALM pattern SHA-256",
    "workload": "Workload SHA-256",
    "inventory": "Inventory observation SHA-256",
}


def _text(value: str) -> str:
    return _UNSAFE_TERMINAL.sub(" ", value)


def _entry_title(record: HistoryRecord) -> Text:
    event = record.event
    name = f" · {_text(event.milestone)}" if event.milestone else ""
    return Text(f"{event.observed_at:%Y-%m-%d %H:%M UTC} · {event.kind.title()} · {_text(event.scope)}{name}")


def _read_detail(history: ProjectHistory, record: HistoryRecord) -> str:
    event = record.event
    lines = []
    if event.kind == "review":
        lines.extend((_REVIEW_STATUS[history.review_status(record.digest)], ""))
    lines.extend(
        (
            f"{event.kind.title()} · {event.observed_at:%Y-%m-%d %H:%M:%S UTC}",
            f"Scope: {_text(event.scope)}",
            f"Actor: {_text(event.actor)}",
            f"Source: {_text(event.source)}",
            f"Record SHA-256: {record.digest}",
        )
    )
    if event.milestone:
        lines.append(f"Milestone: {_text(event.milestone)}")
    if event.restores:
        lines.append(f"Restores record: {event.restores}")
    if event.review:
        lines.append(f"Review SHA-256: {event.review}")
    lines.extend(f"Evidence SHA-256: {digest}" for digest in event.evidence)
    lines.append("")
    for field, label in _INPUTS.items():
        value = getattr(event.inputs, field)
        if field in event.inputs.withheld:
            value = "Withheld"
        lines.append(f"{label}: {value or 'Unrecorded'}")
    try:
        design = history.design(record.digest)
    except ValueError:
        lines.extend(("", "Design bytes are unavailable in this project scope."))
    else:
        lines.extend(
            (
                "",
                f"Recorded design: {_text(design.name)}",
                f"{_text(design.provider)} · {_text(design.region or 'Region unrecorded')}",
                f"{len(design.components)} components · {len(design.connections)} connections",
            )
        )
    return "\n".join(lines)


class HistoryScreen(Screen[None]):
    """Inspect recorded inputs and evidence without updating project history."""

    BINDINGS = [
        Binding("escape", "leave_history", "Back", priority=True),
        Binding("r", "refresh_history", "Refresh"),
    ]
    CSS = """
    HistoryScreen { padding: 0 1; }
    #history-title { height: auto; padding: 1 0; text-style: bold; }
    #history-records { height: 2fr; min-height: 4; border: round $accent; }
    #history-detail-container { height: 3fr; min-height: 5; border: round $accent; padding: 0 1; }
    #history-detail { height: auto; }
    """

    def __init__(self, history: ProjectHistory, *, scope: str | None = None, close_app: bool = False):
        super().__init__()
        self.history = history
        self.scope = scope
        self.close_app = close_app
        self.records: dict[str, HistoryRecord] = {}
        self.selected: str | None = None

    def compose(self) -> ComposeResult:
        scope = f" · {_text(self.scope)}" if self.scope else ""
        yield Static(f"Project history · {_text(self.history.project)}{scope}", id="history-title", markup=False)
        yield OptionList(id="history-records")
        with VerticalScroll(id="history-detail-container"):
            yield Static("Reading project history…", id="history-detail", markup=False)
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#history-records", OptionList).focus()
        self.action_refresh_history()

    def action_leave_history(self) -> None:
        if self.close_app:
            self.app.exit()
        else:
            self.app.pop_screen()

    def action_refresh_history(self) -> None:
        self._load()

    @work(exclusive=True, group="project-history-records")
    async def _load(self) -> None:
        entries = self.query_one("#history-records", OptionList)
        detail = self.query_one("#history-detail", Static)
        wanted = self.selected
        try:
            archive = await asyncio.to_thread(self.history.export, scope=self.scope)
        except (OSError, ValueError, sqlite3.Error):
            detail.update("Project history is unavailable. Refresh to try again.")
            return
        self.records = {record.digest: record for record in reversed(archive.records)}
        entries.clear_options()
        entries.add_options(Option(_entry_title(record), id=record.digest) for record in self.records.values())
        if not self.records:
            self.selected = None
            detail.update("No history is recorded in this project scope.")
            return
        keys = list(self.records)
        self.selected = wanted if wanted in self.records else keys[0]
        entries.highlighted = keys.index(self.selected)
        self._show_detail(self.records[self.selected])

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        digest = event.option.id
        if digest in self.records and digest != self.selected:
            self.selected = digest
            self._show_detail(self.records[digest])

    @work(exclusive=True, group="project-history-detail")
    async def _show_detail(self, record: HistoryRecord) -> None:
        try:
            text = await asyncio.to_thread(_read_detail, self.history, record)
        except (OSError, ValueError, sqlite3.Error):
            text = "The selected history record is unavailable. Refresh to try again."
        if self.selected == record.digest:
            self.query_one("#history-detail", Static).update(text)
            self.query_one("#history-detail-container", VerticalScroll).scroll_home(animate=False)


class HistoryApp(App[None]):
    """Start the read-only timeline directly from the history CLI."""

    def __init__(self, history: ProjectHistory, *, scope: str | None = None) -> None:
        super().__init__()
        self.timeline = HistoryScreen(history, scope=scope, close_app=True)

    def on_mount(self) -> None:
        self.push_screen(self.timeline)
