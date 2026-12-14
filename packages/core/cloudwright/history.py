"""Append-only, project-scoped history for approved design and review evidence."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from cloudwright.spec import ArchSpec

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
GitRevision = Annotated[str, Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]
ProjectId = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")]
Label = Annotated[str, Field(min_length=1, max_length=256)]
InputField = Literal["git_revision", "policy", "pricing", "pattern", "workload", "inventory"]
HistoryKind = Literal["approval", "inputs", "inventory", "review", "calm", "migration", "restore"]


class HistoryModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _canonical(payload: dict) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _digest(payload: dict) -> str:
    return hashlib.sha256(_canonical(payload).encode()).hexdigest()


def architecture_digest(spec: ArchSpec) -> str:
    return _digest(spec.model_dump(mode="json"))


class HistoryInputs(HistoryModel):
    architecture: Digest
    git_revision: GitRevision | None = None
    policy: Digest | None = None
    pricing: Digest | None = None
    pattern: Digest | None = None
    workload: Digest | None = None
    inventory: Digest | None = None
    withheld: tuple[InputField, ...] = ()

    @field_validator("withheld", mode="after")
    @classmethod
    def order_withheld(cls, fields: tuple[InputField, ...]) -> tuple[InputField, ...]:
        return tuple(sorted(set(fields)))

    @model_validator(mode="after")
    def validate_withholding(self) -> HistoryInputs:
        if any(getattr(self, field) is not None for field in self.withheld):
            raise ValueError("Withheld inputs cannot carry values")
        return self


class HistoryEvent(HistoryModel):
    project: ProjectId
    scope: Label
    actor: Label
    source: Label
    kind: HistoryKind
    observed_at: datetime
    inputs: HistoryInputs
    design: ArchSpec | None = None
    review: Digest | None = None
    evidence: tuple[Digest, ...] = ()
    milestone: Label | None = None
    restores: Digest | None = None

    @field_validator("observed_at", mode="after")
    @classmethod
    def to_utc(cls, value: datetime) -> datetime:
        if value.utcoffset() is None:
            raise ValueError("History timestamps require a timezone")
        return value.astimezone(UTC)

    @field_validator("evidence", mode="after")
    @classmethod
    def order_evidence(cls, digests: tuple[Digest, ...]) -> tuple[Digest, ...]:
        return tuple(sorted(set(digests)))

    @model_validator(mode="after")
    def validate_refs(self) -> HistoryEvent:
        if self.design is not None and architecture_digest(self.design) != self.inputs.architecture:
            raise ValueError("Design data differ from the recorded architecture digest")
        if self.kind == "approval" and self.design is None:
            raise ValueError("Approval requires a reproducible ArchSpec")
        if self.kind == "review" and self.review is None:
            raise ValueError("A review event requires a review digest")
        if self.kind == "inventory" and self.inputs.inventory is None:
            raise ValueError("An inventory event requires an observation digest")
        if self.kind == "migration" and self.milestone is None:
            raise ValueError("A migration event requires a milestone name")
        if (self.kind == "restore") != (self.restores is not None):
            raise ValueError("Restore events require an earlier event digest")
        return self


class HistoryRecord(HistoryModel):
    digest: Digest
    event: HistoryEvent

    @model_validator(mode="after")
    def verify_digest(self) -> HistoryRecord:
        if _digest(self.event.model_dump(mode="json")) != self.digest:
            raise ValueError("History event content does not match its digest")
        return self


class HistoryArchive(HistoryModel):
    schema_version: Literal["1.0"] = "1.0"
    project: ProjectId
    records: list[HistoryRecord]


_SCHEMA = """
CREATE TABLE IF NOT EXISTS project_history (
    project TEXT NOT NULL,
    digest TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    scope TEXT NOT NULL,
    document TEXT NOT NULL,
    PRIMARY KEY(project, digest)
);
CREATE INDEX IF NOT EXISTS project_history_time ON project_history(project, scope, observed_at, digest);
CREATE TRIGGER IF NOT EXISTS project_history_immutable_update BEFORE UPDATE ON project_history
    BEGIN SELECT RAISE(ABORT, 'project history is append-only'); END;
CREATE TRIGGER IF NOT EXISTS project_history_immutable_delete BEFORE DELETE ON project_history
    BEGIN SELECT RAISE(ABORT, 'project history is append-only'); END;
"""


class ProjectHistory:
    """Store independently verifiable records and restore backups atomically."""

    def __init__(self, database: Path, project: str):
        self.database = database
        self.project = HistoryArchive(project=project, records=[]).project
        database.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(database)) as conn:
            conn.executescript(_SCHEMA)

    @contextmanager
    def _connection(self):
        with closing(sqlite3.connect(self.database)) as conn, conn:
            yield conn

    def append(self, event: HistoryEvent, *, now: datetime | None = None) -> HistoryRecord:
        record = HistoryRecord(digest=_digest(event.model_dump(mode="json")), event=event)
        self.restore(HistoryArchive(project=self.project, records=[record]), now=now)
        return record

    def restore(self, archive: HistoryArchive, *, now: datetime | None = None) -> int:
        """Import a versioned archive without modifying earlier records."""
        archive = HistoryArchive.model_validate(archive.model_dump(mode="json"))
        if archive.project != self.project or any(record.event.project != self.project for record in archive.records):
            raise ValueError("History archive belongs to a different project")
        cutoff = now or datetime.now(UTC)
        if cutoff.utcoffset() is None:
            raise ValueError("History cutoff requires a timezone")
        if any(record.event.observed_at > cutoff for record in archive.records):
            raise ValueError("History cannot record future observations")

        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            previous_changes = conn.total_changes
            for record in archive.records:
                event = record.event
                conn.execute(
                    """INSERT INTO project_history(project, digest, observed_at, scope, document)
                    VALUES (?, ?, ?, ?, ?) ON CONFLICT (project, digest) DO NOTHING""",
                    (
                        self.project,
                        record.digest,
                        event.observed_at.isoformat(timespec="microseconds"),
                        event.scope,
                        _canonical(event.model_dump(mode="json")),
                    ),
                )
            for record in archive.records:
                reference = record.event.restores
                if reference:
                    earlier = self._read(conn, reference)
                    if (
                        earlier.event.scope != record.event.scope
                        or earlier.event.inputs != record.event.inputs
                        or earlier.event.observed_at >= record.event.observed_at
                    ):
                        raise ValueError("Restored inputs must match an earlier event in the same scope")
            return conn.total_changes - previous_changes

    def _read(self, conn: sqlite3.Connection, digest: str) -> HistoryRecord:
        row = conn.execute(
            "SELECT document FROM project_history WHERE project=? AND digest=?", (self.project, digest)
        ).fetchone()
        if row is None:
            raise ValueError("History record does not exist in this project")
        return HistoryRecord(digest=digest, event=HistoryEvent.model_validate_json(row[0]))

    def get(self, digest: str) -> HistoryRecord:
        with self._connection() as conn:
            return self._read(conn, digest)

    def export(self, *, scope: str | None = None) -> HistoryArchive:
        with self._connection() as conn:
            rows = conn.execute(
                """SELECT digest, document FROM project_history
                WHERE project=? AND (? IS NULL OR scope=?) ORDER BY observed_at, digest""",
                (self.project, scope, scope),
            ).fetchall()
        return HistoryArchive(
            project=self.project,
            records=[HistoryRecord(digest=digest, event=HistoryEvent.model_validate_json(doc)) for digest, doc in rows],
        )

    def design(self, digest: str) -> ArchSpec:
        """Reconstruct the design referred to by a recorded event."""
        record = self.get(digest)
        for entry in reversed(self.export(scope=record.event.scope).records):
            event = entry.event
            if event.design is not None and event.inputs.architecture == record.event.inputs.architecture:
                return event.design
        raise ValueError("Design bytes were not recorded in this project scope")

    def current_inputs(self, scope: str) -> HistoryInputs | None:
        active_kinds = {"approval", "inputs", "inventory", "restore"}
        return next(
            (
                record.event.inputs
                for record in reversed(self.export(scope=scope).records)
                if record.event.kind in active_kinds
            ),
            None,
        )

    def review_status(self, digest: str) -> Literal["matching-inputs", "historical", "incomplete"]:
        event = self.get(digest).event
        if event.kind != "review":
            raise ValueError("Only a recorded review has a review status")
        current = self.current_inputs(event.scope)
        if current is None or event.inputs.withheld or current.withheld:
            return "incomplete"
        return "matching-inputs" if event.inputs == current else "historical"
