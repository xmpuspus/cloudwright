"""Open saved architecture files and the example used by the editor."""

from __future__ import annotations

from importlib.resources import files
from math import isfinite
from typing import Literal

import yaml
from cloudwright import ArchSpec
from cloudwright.importer.calm import import_calm_artifacts
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError

from cloudwright_web.middleware import check_api_key, check_component_limit, check_rate_limit

router = APIRouter()
MAX_SPEC_FILE_BYTES = 256 * 1024


class OpenSpecRequest(BaseModel):
    document: str
    format: Literal["json", "yaml"]


class OpenCalmRequest(BaseModel):
    original_base64: str = Field(max_length=4 * ((MAX_SPEC_FILE_BYTES + 2) // 3))
    filename: str = "architecture.json"
    mapping: dict | None = None
    node_ids: list[str] | None = None
    relationship_ids: list[str] | None = None


def _validate_document_values(parsed: object) -> None:
    # Bound alias expansion and reject values JSON cannot represent.
    queue = [(parsed, ())]
    remaining = 20_000
    while queue:
        value, path = queue.pop()
        if len(path) > 64 or remaining == 0:
            raise HTTPException(status_code=422, detail="Architecture document is too deeply nested or complex")
        remaining -= 1
        if isinstance(value, bytes):
            location = ".".join(path) or "document"
            raise HTTPException(status_code=422, detail=f"Binary data in ArchSpec field: {location}")
        elif isinstance(value, float) and not isfinite(value):
            location = ".".join(path) or "document"
            raise HTTPException(status_code=422, detail=f"Nonfinite number in ArchSpec field: {location}")
        elif isinstance(value, str):
            value.encode("utf-8")
        elif isinstance(value, dict):
            if any(isinstance(key, bytes) for key in value):
                location = ".".join(path) or "document"
                raise HTTPException(status_code=422, detail=f"Binary key in ArchSpec field: {location}")
            for key in value:
                if isinstance(key, str):
                    key.encode("utf-8")
            queue.extend((child, (*path, str(key))) for key, child in value.items())
        elif isinstance(value, (list, set, tuple, frozenset)):
            queue.extend((child, (*path, str(index))) for index, child in enumerate(value))


@router.get("/spec/example")
def example_spec(request: Request):
    if err := check_rate_limit(request):
        return err
    example = files("cloudwright").joinpath("data", "templates", "three_tier_web.yaml")
    return {"spec": ArchSpec.from_yaml(example.read_text(encoding="utf-8"))}


@router.post("/spec/open")
def open_spec(req: OpenSpecRequest, request: Request):
    check_api_key(request)
    if err := check_rate_limit(request):
        return err
    try:
        if len(req.document.encode("utf-8")) > MAX_SPEC_FILE_BYTES:
            raise HTTPException(status_code=413, detail="Architecture files must be at most 256 KiB")
        if req.format == "json":
            spec = ArchSpec.model_validate_json(req.document)
        else:
            parsed = yaml.safe_load(req.document)
            _validate_document_values(parsed)
            spec = ArchSpec.model_validate(parsed)
        _validate_document_values(spec.model_dump())
    except UnicodeEncodeError as exc:
        raise HTTPException(status_code=422, detail="Architecture files must contain valid UTF-8 text") from exc
    except ValidationError as exc:
        errors = exc.errors(include_input=False, include_context=False, include_url=False)
        # Field paths identify errors without echoing user-supplied values.
        fields = [".".join(str(part) for part in error["loc"]) or "document" for error in errors[:8]]
        raise HTTPException(
            status_code=422, detail=f"Invalid ArchSpec fields: {', '.join(dict.fromkeys(fields))}"
        ) from exc
    except (yaml.YAMLError, RecursionError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="Invalid architecture file") from exc
    if err := check_component_limit(spec):
        return err
    if len({c.id for c in spec.components}) != len(spec.components):
        raise HTTPException(status_code=422, detail="Component IDs must be unique")
    return {"spec": spec}


@router.post("/spec/import-calm")
def open_calm(req: OpenCalmRequest, request: Request):
    """Return a selected import and its recoverable CALM artifacts."""
    check_api_key(request)
    if error := check_rate_limit(request):
        return error
    try:
        result = import_calm_artifacts(**req.model_dump())
        if error := check_component_limit(ArchSpec.model_validate(result["spec"])):
            return error
        return result
    except OSError as exc:
        raise HTTPException(status_code=422, detail="The local CALM schema map could not be read.") from exc
    except (ValueError, TypeError, RecursionError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
