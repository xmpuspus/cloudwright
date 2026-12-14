"""Read a saved Terraform JSON plan without running Terraform or keeping raw values."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

MAX_PLAN_BYTES = 16 * 1024 * 1024
MAX_METADATA_BYTES = 16 * 1024
_REVISION = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
_FORMAT = re.compile(r"[0-9]{1,3}\.[0-9]{1,3}")
_VERSION = re.compile(r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}(?:[-+][A-Za-z0-9.+-]{1,40})?")
_ATTRIBUTE = re.compile(r"[A-Za-z_][A-Za-z_0-9-]{0,127}")
_ADDRESS_TOKEN = re.compile(r'[^\[\]]+|\[[0-9]+\]|\["(?:[^"\\]|\\.)*"\]')
_ACTIONS = {
    ("create",): "create",
    ("update",): "update",
    ("delete",): "delete",
    ("create", "delete"): "replace",
    ("delete", "create"): "replace",
    ("read",): "read",
    ("no-op",): "unchanged",
}

PlanAction = Literal["create", "update", "delete", "replace", "read", "move"]
PlanStatus = Literal["complete", "partial", "missing", "stale", "invalid", "unsupported"]


class PlannedResource(BaseModel):
    address: str
    previous_address: str | None = None
    action: PlanAction
    unknown_paths: list[str] = Field(default_factory=list)


class PlanCounts(BaseModel):
    create: int = 0
    update: int = 0
    delete: int = 0
    replace: int = 0
    read: int = 0
    move: int = 0


class TerraformPlanReview(BaseModel):
    status: PlanStatus
    reason: str | None = None
    producer: Literal["terraform"] = "terraform"
    producer_version: str | None = None
    format_version: str | None = None
    digest: str | None = None
    source_revision: str | None = None
    revision_status: Literal["unverified", "matched", "mismatch"] = "unverified"
    examined_resources: int = 0
    unsupported_actions: int = 0
    counts: PlanCounts | None = None
    changes: list[PlannedResource] = Field(default_factory=list)


class TerraformPlanMetadata(BaseModel):
    """Attestation accompanying a plan from a trusted producer."""

    model_config = ConfigDict(extra="forbid")
    producer: Literal["terraform"]
    producer_version: str = Field(pattern=f"^{_VERSION.pattern}$")
    source_revision: str = Field(pattern=f"^{_REVISION.pattern}$")
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class InvalidPlan(ValueError):
    pass


def _unique_keys(pairs: Iterable[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise InvalidPlan("Duplicate JSON object key.")
        result[key] = value
    return result


def _invalid_constant(_: str) -> None:
    raise InvalidPlan("Nonfinite JSON value.")


def _display_address(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > 4096:
        raise InvalidPlan("Missing or invalid resource address.")
    tokens = _ADDRESS_TOKEN.findall(value)
    if "".join(tokens) != value:
        raise InvalidPlan("Invalid resource address.")
    rendered = []
    for token in tokens:
        if token.startswith('["'):
            # for_each keys may contain operator data even if Terraform exposes them.
            rendered.append("[*]")
        elif token.startswith("[") or all(_ATTRIBUTE.fullmatch(item) for item in token.strip(".").split(".")):
            rendered.append(token)
        else:
            raise InvalidPlan("Invalid resource address.")
    return "".join(rendered)


def _unknown_paths(unknown: object, sensitive: object, path: str = "", depth: int = 0) -> list[str]:
    if depth > 64:
        raise InvalidPlan("Resource metadata exceeds the maximum nesting depth.")
    if sensitive is True:
        return []
    if unknown is True:
        return [path or "/"]
    if unknown is False or unknown is None:
        return []
    if isinstance(unknown, dict):
        mask = sensitive if isinstance(sensitive, dict) else {}
        return [
            entry
            for name, child in sorted(unknown.items())
            for entry in _unknown_paths(
                child, mask.get(name), f"{path}/{name if _ATTRIBUTE.fullmatch(name) else '[key]'}", depth + 1
            )
        ]
    if isinstance(unknown, list):
        mask = sensitive if isinstance(sensitive, list) else []
        return [
            entry
            for index, child in enumerate(unknown)
            for entry in _unknown_paths(child, mask[index] if index < len(mask) else None, f"{path}/{index}", depth + 1)
        ]
    raise InvalidPlan("Invalid unknown attribute mask.")


def _summarize(report: TerraformPlanReview, document: dict, rows: list) -> None:
    seen = set()
    counts = PlanCounts()
    changes = []
    unsupported = 0
    for row in rows:
        if not isinstance(row, dict) or not isinstance(change := row.get("change"), dict):
            raise InvalidPlan("Malformed resource change.")
        current = _display_address(row.get("address"))
        previous = _display_address(row["previous_address"]) if "previous_address" in row else None
        deposed = row.get("deposed")
        if deposed is not None and not isinstance(deposed, str):
            raise InvalidPlan("Invalid deposed object identifier.")
        identity = (row["address"], deposed)
        if identity in seen:
            raise InvalidPlan("Duplicate resource change.")
        seen.add(identity)
        actions = change.get("actions")
        if not isinstance(actions, list) or not actions or any(not isinstance(value, str) for value in actions):
            raise InvalidPlan("Invalid resource action list.")
        action = _ACTIONS.get(tuple(actions))
        if action is None:
            unsupported += 1
            continue
        if action == "unchanged":
            if previous is None or row["previous_address"] == row["address"]:
                continue
            action = "move"
        unknown = _unknown_paths(change.get("after_unknown"), change.get("after_sensitive"))
        setattr(counts, action, getattr(counts, action) + 1)
        changes.append(
            PlannedResource(
                address=current, previous_address=previous, action=action, unknown_paths=sorted(set(unknown))
            )
        )

    report.examined_resources = len(rows)
    report.unsupported_actions = unsupported
    report.counts = counts
    report.changes = changes
    if document.get("errored") is True or document.get("complete") is False or document.get("deferred_changes"):
        report.status = "partial"
        report.reason = "Terraform reported an incomplete or errored plan."
    elif unsupported:
        report.status = "partial"
        report.reason = "The plan contains unsupported resource actions."
    else:
        report.status = "complete"


def review_terraform_plan(
    content: bytes | str | None,
    *,
    source_revision: str | None = None,
    expected_revision: str | None = None,
) -> TerraformPlanReview:
    """Return bounded resource evidence, without settings, inputs, or attribute values.

    Source revision is asserted by the caller's trusted plan producer and
    compared with the requested revision. The plan JSON alone does not prove it.
    """
    report = TerraformPlanReview(status="invalid")
    for revision in (source_revision, expected_revision):
        if revision is not None and not _REVISION.fullmatch(revision):
            report.reason = "Plan revision must be a full lowercase Git object ID."
            return report
    report.source_revision = source_revision
    if content is None:
        report.status = "missing"
        report.reason = "No Terraform plan was supplied."
        return report
    if len(content) > MAX_PLAN_BYTES:
        report.reason = "Terraform plan exceeds the size limit."
        return report

    try:
        raw = content.encode("utf-8") if isinstance(content, str) else content
        if len(raw) > MAX_PLAN_BYTES:
            report.reason = "Terraform plan exceeds the size limit."
            return report
        report.digest = hashlib.sha256(raw).hexdigest()
        if expected_revision is not None:
            if source_revision != expected_revision:
                report.status = "stale"
                report.revision_status = "mismatch"
                report.reason = "The plan was produced for a different or unspecified revision."
                return report
            report.revision_status = "matched"
        document = json.loads(raw, object_pairs_hook=_unique_keys, parse_constant=_invalid_constant)
        if not isinstance(document, dict):
            raise InvalidPlan("The Terraform plan must be a JSON object.")
        fmt = document.get("format_version")
        if not isinstance(fmt, str) or not _FORMAT.fullmatch(fmt):
            raise InvalidPlan("Missing or invalid Terraform JSON format version.")
        report.format_version = fmt
        if fmt.split(".")[0] != "1":
            report.status = "unsupported"
            report.reason = "Unsupported Terraform JSON format major version."
            return report
        producer = document.get("terraform_version")
        if not isinstance(producer, str) or not _VERSION.fullmatch(producer):
            raise InvalidPlan("Missing or invalid Terraform producer version.")
        report.producer_version = producer

        rows = document.get("resource_changes")
        if rows is None and "resource_changes" not in document:
            # Terraform omits resource_changes when the plan has no resource rows.
            if isinstance(document.get("planned_values"), dict) and isinstance(document.get("configuration"), dict):
                rows = []
        if not isinstance(rows, list):
            raise InvalidPlan("The document does not contain Terraform plan resource changes.")
        _summarize(report, document, rows)
    except InvalidPlan as exc:
        report.reason = str(exc)
    except (UnicodeError, ValueError, RecursionError):
        report.reason = "Malformed Terraform plan JSON."

    return report


def review_saved_plan(
    content: bytes | str | None,
    metadata: bytes | dict | None,
    *,
    expected_revision: str | None = None,
) -> TerraformPlanReview:
    """Check the producer metadata and raw-plan digest before accepting plan evidence."""
    if content is None:
        if metadata is None:
            return review_terraform_plan(None)
        return TerraformPlanReview(status="invalid", reason="Plan producer metadata was supplied without a plan.")
    if metadata is None:
        return TerraformPlanReview(status="missing", reason="Trusted plan producer metadata is required.")
    try:
        if isinstance(metadata, bytes):
            if len(metadata) > MAX_METADATA_BYTES:
                raise InvalidPlan("Plan metadata exceeds the size limit.")
            metadata = json.loads(metadata, object_pairs_hook=_unique_keys, parse_constant=_invalid_constant)
        proof = TerraformPlanMetadata.model_validate(metadata)
    except (UnicodeError, ValueError, RecursionError):
        return TerraformPlanReview(status="invalid", reason="Invalid plan producer metadata.")
    report = review_terraform_plan(content, source_revision=proof.source_revision, expected_revision=expected_revision)
    if report.digest is not None and report.digest != proof.digest:
        return TerraformPlanReview(status="invalid", reason="The plan digest differs from the producer metadata.")
    if report.producer_version is not None and report.producer_version != proof.producer_version:
        return TerraformPlanReview(status="invalid", reason="The Terraform version differs from the producer metadata.")
    return report
