"""Read-only migration planning and evidence HTTP endpoints."""

from __future__ import annotations

import json
import logging
from typing import Literal, TypeVar

import yaml
from cloudwright.importer.inventory import InventoryMigrationInput
from cloudwright.migration import (
    EvidenceEvaluator,
    EvidenceInput,
    MigrationPlanner,
    MigrationProject,
)
from cloudwright.migration.demo import DemoScenario, run_demo
from cloudwright.migration.limits import MAX_MIGRATION_NESTED_ITEMS
from cloudwright.migration.packs import list_packs
from fastapi import APIRouter, HTTPException
from pydantic import AwareDatetime, BaseModel, ValidationError

from cloudwright_web.middleware import MAX_BODY_BYTES, check_migration_limit

log = logging.getLogger(__name__)
router = APIRouter()
MAX_DOCUMENT_BYTES = MAX_BODY_BYTES // 2
_Input = TypeVar("_Input", MigrationProject, EvidenceInput)


class MigrationPlanRequest(BaseModel):
    """Portable project and optional pack override."""

    project: MigrationProject
    pack: str | None = None


class MigrationVerifyRequest(BaseModel):
    """Portable project and evidence used to recompute the acceptance contract."""

    project: MigrationProject
    evidence: EvidenceInput
    pack: str | None = None


class MigrationDocument(BaseModel):
    format: Literal["yaml", "json"]
    content: str


class DocumentPlanRequest(BaseModel):
    project: MigrationDocument
    pack: str | None = None


class DocumentVerifyRequest(DocumentPlanRequest):
    evidence: MigrationDocument


class DocumentInventoryRequest(BaseModel):
    project: MigrationDocument
    inventory: MigrationDocument
    review: MigrationDocument | None = None
    observed_at: AwareDatetime | None = None


def _document_error(field: str, message: str, *, status: int = 422) -> HTTPException:
    return HTTPException(status_code=status, detail=[{"loc": field.split("."), "msg": message}])


def _parse_document(document: MigrationDocument, field: str) -> dict:
    if len(document.content.encode("utf-8")) > MAX_DOCUMENT_BYTES:
        raise _document_error(field, f"Document exceeds {MAX_DOCUMENT_BYTES:,} bytes.", status=413)
    try:
        if document.format == "json":
            data = json.loads(document.content)
        else:
            data = yaml.safe_load(document.content)
    except (ValueError, yaml.YAMLError, RecursionError) as exc:
        raise _document_error(field, f"Invalid {document.format.upper()} document.") from exc
    if not isinstance(data, dict):
        raise _document_error(field, "Document must contain an object.")
    if document.format == "yaml":
        # Count the expanded tree before validation. YAML alias references may
        # share objects in memory or form cycles.
        nodes = [(data, 0)]
        remaining = MAX_MIGRATION_NESTED_ITEMS + 1
        while nodes:
            value, depth = nodes.pop()
            if remaining == 0 or depth > 64:
                raise _document_error(field, "Document is too deeply nested or complex.")
            remaining -= 1
            if isinstance(value, dict):
                nodes.extend((child, depth + 1) for child in value.values())
            elif isinstance(value, list):
                nodes.extend((child, depth + 1) for child in value)
    return data


def _validate_document(model: type[_Input], data: dict, field: str) -> _Input:
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        errors = exc.errors(include_input=False, include_context=False, include_url=False)
        detail = [{"loc": [field, *error["loc"]], "msg": error["msg"]} for error in errors[:10]]
        raise HTTPException(status_code=422, detail=detail) from exc


def _assess_documents(req: DocumentPlanRequest, evidence_document: MigrationDocument | None = None):
    project_data = _parse_document(req.project, "project")
    evidence_data = _parse_document(evidence_document, "evidence") if evidence_document is not None else None
    if error := check_migration_limit(project_data, evidence_data, req.pack):
        return error
    project = _validate_document(MigrationProject, project_data, "project")
    evidence = _validate_document(EvidenceInput, evidence_data, "evidence") if evidence_data is not None else None
    if "pack" in req.model_fields_set and req.pack is None:
        project = project.model_copy(update={"domain_pack": None})
    try:
        assessment = MigrationPlanner().plan(project, pack_name=req.pack)
    except ValueError as exc:
        raise _document_error("pack" if str(exc).startswith("unknown migration pack") else "project", str(exc)) from exc
    result = {"project": project.as_dict(), "assessment": assessment.as_dict()}
    if evidence is not None:
        try:
            evidence_pack = EvidenceEvaluator().evaluate(assessment, evidence)
        except ValueError as exc:
            field = "evidence.observations"
            if evidence.assessment_id != assessment.assessment_id:
                field = "evidence.assessment_id"
            elif evidence.project_name != assessment.project_name:
                field = "evidence.project_name"
            raise _document_error(field, str(exc)) from exc
        result.update(evidence=evidence.as_dict(), evidence_pack=evidence_pack.as_dict())
    return result


@router.get("/migration/packs")
def migration_packs():
    """List installed migration domain packs."""
    return {"packs": [summary.as_dict() for summary in list_packs()]}


@router.post("/migration/inventory")
def migration_inventory(req: InventoryMigrationInput):
    """Import a dated inventory with a separately reviewed mapping and dependencies."""
    if error := check_migration_limit(req.project):
        return error
    try:
        return req.build().as_dict()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        log.exception("Migration inventory import failed")
        raise HTTPException(status_code=500, detail="Internal server error") from exc


@router.post("/migration/inventory/document")
def migration_inventory_document(req: DocumentInventoryRequest):
    """Import bounded inventory and review documents without changing the project template."""
    return migration_inventory(
        InventoryMigrationInput(
            project=_parse_document(req.project, "project"),
            inventory=_parse_document(req.inventory, "inventory"),
            review=_parse_document(req.review, "review") if req.review is not None else None,
            observed_at=req.observed_at,
        )
    )


@router.post("/migration/plan")
def migration_plan(req: MigrationPlanRequest):
    """Build dependency-ordered waves, economics, and acceptance gates."""
    if error := check_migration_limit(req.project, pack=req.pack):
        return error
    try:
        assessment = MigrationPlanner().plan(req.project, pack_name=req.pack)
        return {"assessment": assessment.as_dict()}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        log.exception("Migration planning endpoint failed")
        raise HTTPException(status_code=500, detail="Internal server error") from exc


@router.post("/migration/verify")
def migration_verify(req: MigrationVerifyRequest):
    """Evaluate evidence and return a visible closure decision."""
    if error := check_migration_limit(req.project, req.evidence, req.pack):
        return error
    try:
        assessment = MigrationPlanner().plan(req.project, pack_name=req.pack)
        evidence_pack = EvidenceEvaluator().evaluate(assessment, req.evidence)
        return {"evidence_pack": evidence_pack.as_dict()}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        log.exception("Migration evidence endpoint failed")
        raise HTTPException(status_code=500, detail="Internal server error") from exc


@router.get("/migration/demo")
def migration_demo(scenario: DemoScenario = "complete"):
    """Run the installed PH telco proof project without external calls."""
    try:
        return run_demo("ph_telco", scenario=scenario).as_dict()
    except Exception as exc:
        log.exception("Migration demo endpoint failed")
        raise HTTPException(status_code=500, detail="Internal server error") from exc


@router.post("/migration/plan/document")
def migration_plan_document(req: DocumentPlanRequest):
    """Plan a project read from a bounded YAML or JSON document."""
    return _assess_documents(req)


@router.post("/migration/verify/document")
def migration_verify_document(req: DocumentVerifyRequest):
    """Recompute the assessment before verifying uploaded evidence."""
    return _assess_documents(req, req.evidence)
