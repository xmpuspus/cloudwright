"""Unified architecture critique — the deterministic critic layer.

Aggregates the three critics that already exist in the tree (scorer, linter,
validator) into a single severity-ranked report. This runs entirely offline (no
LLM) and is the engine behind two things:

- ``cloudwright review`` — a standalone, free, deterministic architecture review.
- The generate -> critique -> repair loop in :meth:`Architect.design`, where the
  blocking findings are fed back to the model so it self-corrects before the spec
  is ever returned. The critics were always here; v1.6 wires them into generation.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Annotated, Any

from pydantic import Field

from cloudwright.exporter.text import quoted_names
from cloudwright.linter import lint
from cloudwright.scorer import Scorer
from cloudwright.validator import (
    ConnectionReviewScope,
    Validator,
    connection_review_scope,
    provider_name,
    uncovered_frameworks,
)

if TYPE_CHECKING:
    from cloudwright.spec import ArchSpec

_SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}
_LINT_SEVERITY = {"error": "high", "warning": "medium", "info": "low"}
_BLOCKING = ("critical", "high")


def _norm_severity(value: str) -> str:
    v = (value or "").strip().lower()
    return v if v in _SEVERITY_ORDER else "medium"


@dataclass
class CritiqueFinding:
    severity: str  # critical | high | medium | low
    source: str  # scorer | linter | validator
    code: str
    message: str
    recommendation: str = ""
    component: str | None = None
    rule_id: str | None = None
    connection: tuple[str, str, int | None] | None = None
    region_provider: Annotated[str | None, Field(exclude=True)] = None

    def as_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        del payload["region_provider"]
        for key in ("rule_id", "connection"):
            if payload[key] is None:
                del payload[key]
        return payload


@dataclass
class CritiqueReport:
    score: float
    grade: str
    findings: list[CritiqueFinding] = field(default_factory=list)
    assessed_validators: set[str] = field(default_factory=set)
    not_covered: list[str] = field(default_factory=list)

    @property
    def blocking(self) -> list[CritiqueFinding]:
        return [f for f in self.findings if f.severity in _BLOCKING]

    def summary_line(self) -> str:
        b = len(self.blocking)
        line = f"score {self.score:.0f}/100 (grade {self.grade}), {len(self.findings)} findings, {b} blocking"
        if self.not_covered:
            line += f". Cloudwright does not check {quoted_names(self.not_covered)}"
        return line

    def as_dict(self) -> dict[str, Any]:
        return {
            "score": round(self.score, 1),
            "grade": self.grade,
            "findings": [f.as_dict() for f in self.findings],
            "blocking_count": len(self.blocking),
            "not_covered": self.not_covered,
            "summary": self.summary_line(),
        }


def critique(
    spec: "ArchSpec",
    *,
    compliance: list[str] | None = None,
    well_architected: bool = False,
    connection_scope: ConnectionReviewScope | None = None,
    by_subject: bool = False,
) -> CritiqueReport:
    """Run scorer + linter + validator and merge into one severity-ranked report.

    A paired review sets by_subject to get one finding for each store, region or control.
    """
    result = Scorer().score(spec, all_checks=by_subject)
    scope = connection_scope or connection_review_scope(spec)
    findings: list[CritiqueFinding] = []

    for w in lint(spec, all_sizes=by_subject):
        findings.append(
            CritiqueFinding(
                severity=_LINT_SEVERITY.get(w.severity, "medium"),
                source="linter",
                code=w.rule,
                message=w.message,
                recommendation=w.recommendation,
                component=w.component,
            )
        )

    frameworks = compliance
    if frameworks is None and spec.constraints:
        frameworks = spec.constraints.compliance
    validation = Validator().validate(spec, compliance=frameworks or [], well_architected=well_architected)
    for vr in validation:
        checks = [part for ch in vr.checks for part in (ch.parts if by_subject and ch.parts else [ch])]
        for ch in checks:
            if not ch.passed:
                subjects = []
                if by_subject:
                    subjects = (
                        [(region, None, None, provider) for provider, region in ch.region_subjects]
                        if ch.region_subjects
                        else [(subject, None, None, None) for subject in ch.subjects]
                    )
                subjects.extend(
                    (None, edge, qualifier, None)
                    for edge, qualifier in zip(ch.connection_subjects, ch.connection_qualifiers, strict=True)
                )
                for subject, connection, qualifier, region_provider in subjects or [(None, None, None, None)]:
                    region = subject if ch.subject_kind == "region" else None
                    code = f"{vr.framework}:{ch.name}"
                    rule_id = f"{code}:{region}" if region else None
                    message = ch.detail or ch.name
                    if region and not region.endswith(" (location unknown)"):
                        message = f"Unauthorized region: {region}"
                        if region_provider:
                            message += f" ({provider_name(region_provider)})"
                    if connection in scope.parallel and qualifier is not None:
                        kind, label = qualifier
                        if scope.stable_labels is not None and (connection, kind, label) not in scope.stable_labels:
                            label = ""
                        digest = hashlib.sha256(json.dumps((kind, label)).encode()).hexdigest()
                        rule_id = f"{code}:parallel:{digest}"
                    findings.append(
                        CritiqueFinding(
                            severity=_norm_severity(ch.severity),
                            source="validator",
                            code=code,
                            message=message,
                            recommendation=ch.recommendation,
                            component=ch.region_component if region else subject,
                            rule_id=rule_id,
                            connection=connection,
                            region_provider=region_provider,
                        )
                    )

    for d in result.dimensions:
        # A comparison needs each gap at each score, or an old gap looks new when another one goes away.
        if by_subject or d.score < 60:
            sev = "medium" if d.score < 40 else "low"
            shown = None if by_subject else 2
            for (rule, subject), rec in zip(d.recommendation_rules[:shown], d.recommendations[:shown], strict=True):
                findings.append(
                    CritiqueFinding(
                        severity=sev,
                        source="scorer",
                        code=f"score:{d.name.lower().replace(' ', '_')}",
                        message=f"{d.name} score {d.score:.0f}/100",
                        recommendation=rec,
                        rule_id=f"{d.name}:{rule}",
                        component=subject,
                    )
                )

    findings.sort(key=lambda f: _SEVERITY_ORDER.get(f.severity, 5))
    return CritiqueReport(
        score=result.overall,
        grade=result.grade,
        findings=findings,
        assessed_validators={result.framework for result in validation if result.checks},
        not_covered=uncovered_frameworks(frameworks or []),
    )
