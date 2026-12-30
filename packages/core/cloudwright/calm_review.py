"""Trusted inputs and bounded CALM evidence for a paired architecture review."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from dataclasses import dataclass, replace
from pathlib import Path

from cloudwright.calm import ApprovedPattern, CalmCheck, CalmValidation, validate
from cloudwright.exporter.calm import CalmRelationshipKey, CalmRelationshipMap, project
from cloudwright.pattern_hub import PatternNotFound
from cloudwright.pattern_store import PatternStore, PinnedPattern, ProjectPatternConfig
from cloudwright.spec import ArchSpec


@dataclass(frozen=True)
class CalmReviewInputs:
    pattern: ApprovedPattern | None = None
    mapping: CalmRelationshipMap | None = None
    pin: PinnedPattern | None = None

    @classmethod
    def from_files(
        cls, pattern: Path | None = None, digest: str | None = None, mapping: Path | None = None
    ) -> CalmReviewInputs:
        if (pattern is None) != (digest is None) or (digest is not None and not re.fullmatch(r"[a-f0-9]{64}", digest)):
            raise ValueError("Supply the approved CALM pattern file and its SHA-256 together")
        return cls(
            ApprovedPattern.from_file(pattern, digest) if pattern is not None and digest is not None else None,
            CalmRelationshipMap.from_file(mapping) if mapping is not None else None,
        )

    @classmethod
    def from_environment(cls) -> CalmReviewInputs:
        """Read project/operator-owned inputs without taking file paths from a review request."""
        pattern = os.environ.get("CLOUDWRIGHT_CALM_PATTERN_FILE")
        digest = os.environ.get("CLOUDWRIGHT_CALM_PATTERN_SHA256")
        mapping = os.environ.get("CLOUDWRIGHT_CALM_RELATIONSHIPS_FILE")
        config = ProjectPatternConfig.from_environment()
        if config is not None:
            if pattern or digest:
                raise ValueError("Use one complete trusted CALM pattern configuration")
            try:
                pin = PatternStore(config.path, read_only=True).resolve(config.project, config.actor, config.name)
            except PatternNotFound as exc:
                raise ValueError("The configured project has no approved CALM pattern") from exc
            except sqlite3.Error as exc:
                raise ValueError("The configured CALM pattern database could not be read") from exc
            relationship_map = CalmRelationshipMap.from_file(Path(mapping)) if mapping else None
            return cls(pin.approved_pattern, relationship_map, pin)
        return cls.from_files(
            Path(pattern) if pattern else None,
            digest,
            Path(mapping) if mapping else None,
        )

    @classmethod
    def from_local_options(cls, pattern: Path | None, digest: str | None, mapping: Path | None) -> CalmReviewInputs:
        """Allow local relationship mapping while preserving any host-configured project pin."""
        if ProjectPatternConfig.from_environment() is None:
            return cls.from_files(pattern, digest, mapping)
        if pattern is not None or digest is not None:
            raise ValueError("Change the project approval before selecting a different CALM pattern")
        current = cls.from_environment()
        return replace(current, mapping=CalmRelationshipMap.from_file(mapping)) if mapping else current

    def fingerprint_inputs(self) -> dict:
        mapping_digest = None
        if self.mapping:
            rows = tuple(sorted(self.mapping.relationships, key=lambda row: row.id))
            canonical = self.mapping.model_copy(update={"relationships": rows}).model_dump(mode="json")
            mapping_digest = hashlib.sha256(json.dumps(canonical, sort_keys=True).encode()).hexdigest()
        identity = {
            "approved_pattern": self.pattern.digest if self.pattern else None,
            "pattern_bytes": hashlib.sha256(self.pattern.content).hexdigest() if self.pattern else None,
            "relationship_mapping": mapping_digest,
        }
        if self.pin is not None:
            identity["approval"] = self.pin.receipt()
        return identity


def assess(head: ArchSpec, inputs: CalmReviewInputs | None) -> tuple[CalmValidation, dict]:
    try:
        trusted = inputs if inputs is not None else CalmReviewInputs.from_environment()
    except (OSError, ValueError):
        unavailable = CalmCheck("unavailable", "Trusted CALM project settings could not be read")
        return CalmValidation(unavailable, unavailable), {}
    identity = trusted.fingerprint_inputs()
    try:
        projection = project(head, trusted.mapping)
    except ValueError:
        failed = CalmCheck("error", "CALM projection needs valid, distinguishable relationships and ports")
        skipped = CalmCheck("skipped", "CALM projection could not be checked")
        return CalmValidation(failed, skipped, pattern_digest=identity["approved_pattern"]), identity
    report = validate(projection.architecture, trusted.pattern)
    if report.pattern.diagnostics:
        coordinates = {CalmRelationshipKey.from_connection(conn): index for index, conn in enumerate(head.connections)}
        edge_indices = {row.id: coordinates[row.key()] for row in projection.relationships.relationships}
        diagnostics = tuple(
            replace(item, connection_index=edge_indices.get(item.subject)) for item in report.pattern.diagnostics
        )
        report = replace(report, pattern=replace(report.pattern, diagnostics=diagnostics))
    return report, identity
