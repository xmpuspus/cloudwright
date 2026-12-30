"""Project-scoped approvals and audit history for versioned CALM patterns."""

from __future__ import annotations

import hmac
import os
import re
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from cloudwright.calm import ApprovedPattern
from cloudwright.pattern_hub import (
    FinosPatternHub,
    PatternDocument,
    PatternIntegrityError,
    PatternNotFound,
    PatternRef,
    PatternUnavailable,
    exact_version,
    identifier,
)

Role = Literal["maintainer", "reviewer"]
_DIGEST = re.compile(r"[0-9a-f]{64}")
_SCHEMA = """
    CREATE TABLE IF NOT EXISTS members (
        project TEXT NOT NULL, actor TEXT NOT NULL,
        role TEXT NOT NULL CHECK (role IN ('maintainer', 'reviewer')),
        PRIMARY KEY (project, actor)
    );
    CREATE TABLE IF NOT EXISTS versions (
        project TEXT NOT NULL, name TEXT NOT NULL, version TEXT NOT NULL,
        upstream_namespace TEXT NOT NULL, lookup_id TEXT NOT NULL, authored_id TEXT NOT NULL,
        source TEXT NOT NULL CHECK (source IN ('local', 'hub')),
        digest TEXT NOT NULL, content BLOB NOT NULL,
        PRIMARY KEY (project, name, version)
    );
    CREATE TABLE IF NOT EXISTS events (
        sequence INTEGER PRIMARY KEY, project TEXT NOT NULL, name TEXT NOT NULL,
        action TEXT NOT NULL CHECK (action IN ('approve', 'rollback', 'archive')),
        version TEXT NOT NULL, actor TEXT NOT NULL, observed_at TEXT NOT NULL,
        FOREIGN KEY (project, name, version) REFERENCES versions (project, name, version)
    );
    CREATE INDEX IF NOT EXISTS events_by_project ON events (project, name, sequence DESC);
"""


class PatternAccessDenied(PermissionError):
    """The caller lacks the required role in the selected project."""


def _matches(expected: str, actual: str) -> bool:
    return (
        isinstance(expected, str) and _DIGEST.fullmatch(expected) is not None and hmac.compare_digest(expected, actual)
    )


@dataclass(frozen=True)
class PinnedPattern:
    project: str
    name: str
    ref: PatternRef
    authored_id: str
    source: Literal["local", "hub"]
    sequence: int
    approved_pattern: ApprovedPattern

    def receipt(self) -> dict:
        return {
            "project": self.project,
            "name": self.name,
            "version": self.ref.version,
            "digest": self.approved_pattern.digest,
            "source": self.source,
            "sequence": self.sequence,
        }


@dataclass(frozen=True)
class PatternRefresh:
    status: Literal["hub_verified", "offline_pinned", "refresh_failed"]
    pin: PinnedPattern
    reason: str | None = None

    def receipt(self) -> dict:
        return {**self.pin.receipt(), "refresh_status": self.status, "refresh_reason": self.reason}


@dataclass(frozen=True)
class ProjectPatternConfig:
    path: Path
    project: str
    actor: str
    name: str

    @classmethod
    def from_environment(cls) -> ProjectPatternConfig | None:
        db, namespace, actor, name = (
            os.environ.get(f"CLOUDWRIGHT_PATTERN_{key}") for key in ("DB", "PROJECT", "ACTOR", "NAME")
        )
        if not any((db, namespace, actor, name)):
            return None
        if not db or not namespace or not actor or not name:
            raise ValueError("Use one complete trusted CALM pattern configuration")
        return cls(Path(db), identifier(namespace), identifier(actor), identifier(name))


class PatternStore:
    """A local database. The caller supplies an authenticated or local operator actor."""

    def __init__(self, path: Path, *, read_only: bool = False):
        self.path = Path(path).expanduser()
        self.read_only = read_only
        if read_only:
            if not stat.S_ISREG(self.path.lstat().st_mode):
                raise ValueError("Pattern store must be a regular local database")
            return
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            if not stat.S_ISREG(self.path.lstat().st_mode):
                raise ValueError("Pattern store must be a regular local database") from None
        else:
            os.close(fd)
        with self._connection() as db:
            db.executescript(_SCHEMA)

    @contextmanager
    def _connection(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        if self.read_only and write:
            raise PatternAccessDenied("This pattern store was opened read-only")
        target = f"{self.path.resolve().as_uri()}?mode=ro" if self.read_only else self.path
        db = sqlite3.connect(target, uri=self.read_only, timeout=5)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _authorize(db: sqlite3.Connection, project: str, actor: str, *, write: bool = False) -> None:
        role = db.execute(
            "SELECT role FROM members WHERE project=? AND actor=?", (identifier(project), identifier(actor))
        ).fetchone()
        if role is None or (write and role["role"] != "maintainer"):
            raise PatternAccessDenied("This actor has insufficient access to the pattern project")

    def initialize_project(self, project: str, maintainer: str) -> None:
        """Bootstrap a new namespace. This is a local operator entry point."""
        with self._connection(write=True) as db:
            if db.execute("SELECT 1 FROM members WHERE project=? LIMIT 1", (identifier(project),)).fetchone():
                raise PatternAccessDenied("The pattern project has already been initialized")
            db.execute("INSERT INTO members VALUES (?, ?, 'maintainer')", (project, identifier(maintainer)))

    def require_maintainer(self, project: str, actor: str) -> None:
        with self._connection() as db:
            self._authorize(db, project, actor, write=True)

    def grant(self, project: str, actor: str, subject: str, role: Role) -> None:
        if role not in ("maintainer", "reviewer"):
            raise ValueError("Unknown project role")
        with self._connection(write=True) as db:
            self._authorize(db, project, actor, write=True)
            db.execute(
                "INSERT INTO members VALUES (?, ?, ?) ON CONFLICT(project, actor) DO UPDATE SET role=excluded.role",
                (project, identifier(subject), role),
            )
            self._require_maintainer(db, project)

    def revoke(self, project: str, actor: str, subject: str) -> None:
        with self._connection(write=True) as db:
            self._authorize(db, project, actor, write=True)
            db.execute("DELETE FROM members WHERE project=? AND actor=?", (project, identifier(subject)))
            self._require_maintainer(db, project)

    @staticmethod
    def _require_maintainer(db: sqlite3.Connection, project: str) -> None:
        if not db.execute("SELECT 1 FROM members WHERE project=? AND role='maintainer' LIMIT 1", (project,)).fetchone():
            raise PatternAccessDenied("A project must retain a maintainer")

    @staticmethod
    def _current(db: sqlite3.Connection, project: str, name: str) -> sqlite3.Row | None:
        return db.execute(
            """SELECT e.sequence, e.action, v.* FROM events e JOIN versions v USING (project, name, version)
               WHERE e.project=? AND e.name=? ORDER BY e.sequence DESC LIMIT 1""",
            (project, identifier(name)),
        ).fetchone()

    @staticmethod
    def _pin(row: sqlite3.Row) -> PinnedPattern:
        approved_pattern = ApprovedPattern(row["content"], row["digest"])
        approved_pattern.document()
        return PinnedPattern(
            project=row["project"],
            name=row["name"],
            ref=PatternRef(row["upstream_namespace"], row["lookup_id"], row["version"]),
            authored_id=row["authored_id"],
            source=row["source"],
            sequence=row["sequence"],
            approved_pattern=approved_pattern,
        )

    @staticmethod
    def _record(db: sqlite3.Connection, project: str, actor: str, name: str, action: str, version: str) -> None:
        db.execute(
            "INSERT INTO events (project, name, action, version, actor, observed_at) VALUES (?, ?, ?, ?, ?, ?)",
            (project, name, action, version, actor, datetime.now(UTC).isoformat()),
        )

    def approve(
        self, project: str, actor: str, name: str, document: PatternDocument, expected_digest: str
    ) -> PinnedPattern:
        with self._connection(write=True) as db:
            self._authorize(db, project, actor, write=True)
            pattern = PatternDocument.from_bytes(
                document.ref, document.approved_pattern.content, source=document.source
            )
            digest = pattern.approved_pattern.digest
            if document != pattern or not _matches(expected_digest, digest):
                raise PatternIntegrityError("The selected pattern does not match the expected canonical SHA-256")
            name = identifier(name)
            ref = document.ref
            existing = db.execute(
                "SELECT * FROM versions WHERE project=? AND name=? AND version=?", (project, name, ref.version)
            ).fetchone()
            if existing:
                if (digest, ref.namespace, ref.lookup_id) != (
                    existing["digest"],
                    existing["upstream_namespace"],
                    existing["lookup_id"],
                ):
                    raise PatternIntegrityError("A stored pattern version cannot change identity or contents")
                current = self._current(db, project, name)
                if current["version"] == ref.version and current["action"] != "archive":
                    return self._pin(current)
                raise ValueError("Use an explicit rollback to reactivate a previously approved version")
            db.execute(
                "INSERT INTO versions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    project,
                    name,
                    ref.version,
                    ref.namespace,
                    ref.lookup_id,
                    pattern.authored_id,
                    pattern.source,
                    digest,
                    pattern.approved_pattern.content,
                ),
            )
            self._record(db, project, actor, name, "approve", ref.version)
            return self._pin(self._current(db, project, name))

    def resolve(self, project: str, actor: str, name: str) -> PinnedPattern:
        with self._connection() as db:
            self._authorize(db, project, actor)
            row = self._current(db, project, name)
            if row is None or row["action"] == "archive":
                raise PatternNotFound("No approved pattern is active for this project and name")
            return self._pin(row)

    def refresh(self, project: str, actor: str, name: str, hub: FinosPatternHub) -> PatternRefresh:
        """Verify the stored revision against the Hub. This never changes approvals."""
        pin = self.resolve(project, actor, name)
        try:
            remote = hub.fetch(pin.ref)
        except PatternUnavailable:
            outcome = PatternRefresh("offline_pinned", pin, "hub_unavailable")
        except PatternNotFound:
            outcome = PatternRefresh("refresh_failed", pin, "version_missing")
        except PatternIntegrityError:
            outcome = PatternRefresh("refresh_failed", pin, "invalid_remote_document")
        else:
            if remote.ref != pin.ref or not hmac.compare_digest(
                remote.approved_pattern.digest, pin.approved_pattern.digest
            ):
                outcome = PatternRefresh("refresh_failed", pin, "digest_mismatch")
            else:
                outcome = PatternRefresh("hub_verified", pin)
        current = self.resolve(project, actor, name)
        if current.sequence != pin.sequence:
            return PatternRefresh("refresh_failed", current, "approval_changed")
        return outcome

    def rollback(self, project: str, actor: str, name: str, version: str, expected_digest: str) -> PinnedPattern:
        with self._connection(write=True) as db:
            self._authorize(db, project, actor, write=True)
            prior = db.execute(
                "SELECT digest FROM versions WHERE project=? AND name=? AND version=?",
                (project, identifier(name), exact_version(version)),
            ).fetchone()
            if prior is None:
                raise PatternNotFound("The requested version has never been approved in this project")
            if not _matches(expected_digest, prior["digest"]):
                raise PatternIntegrityError("The rollback digest does not match the previous approval")
            current = self._current(db, project, name)
            if current["version"] != version or current["action"] == "archive":
                self._record(db, project, actor, name, "rollback", version)
            return self._pin(self._current(db, project, name))

    def archive(self, project: str, actor: str, name: str) -> None:
        with self._connection(write=True) as db:
            self._authorize(db, project, actor, write=True)
            row = self._current(db, project, name)
            if row is None:
                raise PatternNotFound("The requested project pattern has never been approved")
            if row["action"] != "archive":
                self._record(db, project, actor, name, "archive", row["version"])

    def history(self, project: str, actor: str) -> dict:
        """Export redacted events. Actor identities and pattern documents remain local."""
        with self._connection() as db:
            self._authorize(db, project, actor)
            rows = db.execute(
                """SELECT e.sequence, e.name, e.action, e.version, e.observed_at, v.digest, v.source
                   FROM events e JOIN versions v USING (project, name, version)
                   WHERE e.project=? ORDER BY e.sequence""",
                (project,),
            )
            return {"schema_version": "1.0", "project": project, "events": [dict(row) for row in rows]}
