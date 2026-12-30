"""GET /api/spec/example, POST /api/spec/open. Neither one needs a model."""

from __future__ import annotations

import asyncio
import json
import re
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
# A short file can expand through YAML aliases, so the limits count the expanded document.
_MAX_DEPTH = 64
_MAX_VALUES = 100_000
_MAX_TEXT = 2_000_000
# A browser rounds an integer outside this range.
_MAX_SAFE_INT = 2**53 - 1
_FIELD_NAME = re.compile(r"[\w\-\[\]]{1,64}", re.ASCII)


class OpenSpecRequest(BaseModel):
    document: str
    format: Literal["json", "yaml"]


class OpenCalmRequest(BaseModel):
    original_base64: str = Field(max_length=4 * ((MAX_SPEC_FILE_BYTES + 2) // 3))
    filename: str = "architecture.json"
    mapping: dict | None = None
    node_ids: list[str] | None = None
    relationship_ids: list[str] | None = None


def _too_complex() -> HTTPException:
    return HTTPException(status_code=422, detail="Architecture document is too deeply nested or complex")


class _BoundedLoader(yaml.SafeLoader):
    merged = 0

    def flatten_mapping(self, node):
        # Merge keys (<<) copy mappings while the file loads, before any later check can run.
        super().flatten_mapping(node)
        self.merged += 1 + len(node.value)  # A merge of an empty mapping also takes time.
        if self.merged > _MAX_VALUES:
            raise _too_complex()

    def construct_bounded_int(self, node):
        # A long base 60 number (1:1:1:...) takes quadratic time to build.
        if len(node.value) > 100:
            raise ValueError("integer is too long")
        return self.construct_yaml_int(node)


_BoundedLoader.add_constructor("tag:yaml.org,2002:int", _BoundedLoader.construct_bounded_int)


def _field(path) -> str:
    # Keys come from the file, so only a plain name goes into an answer.
    parts = [part if _FIELD_NAME.fullmatch(part) else "?" for part in map(str, path)]
    return ".".join(parts) or "document"


def _check_values(document: object) -> None:
    """Reject what a JSON answer cannot hold, and a document that expands too far."""
    queue = [(document, ())]
    values = 1
    text = 0
    while queue:
        value, path = queue.pop()
        problem = None
        children = []
        if isinstance(value, str):
            text += len(value)
            value.encode("utf-8")
        elif isinstance(value, bytes):
            problem = "Binary data"
        elif isinstance(value, float) and not isfinite(value):
            problem = "Nonfinite number"
        elif isinstance(value, int) and not -_MAX_SAFE_INT <= value <= _MAX_SAFE_INT:
            problem = "Number too large"
        elif isinstance(value, dict):
            for key in value:
                if isinstance(key, bytes):
                    problem = "Binary key"
                elif isinstance(key, str):
                    text += len(key)
                    key.encode("utf-8")
            values += len(value)
            children = value.items()
        elif isinstance(value, (list, tuple, set)):
            values += len(value)
            children = enumerate(value)
        if problem:
            raise HTTPException(status_code=422, detail=f"{problem} in ArchSpec field: {_field(path)}")
        # Checked before the children are queued, so one wide alias cannot fill memory.
        if values > _MAX_VALUES or text > _MAX_TEXT or len(path) > _MAX_DEPTH:
            raise _too_complex()
        queue.extend((child, (*path, key)) for key, child in children)


def _invalid_fields(exc: ValidationError) -> str:
    errors = exc.errors(include_input=False, include_context=False, include_url=False)
    return ", ".join(dict.fromkeys(_field(error["loc"]) for error in errors[:8]))


def _read_spec(body: bytes) -> ArchSpec:
    try:
        req = OpenSpecRequest.model_validate_json(body)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=f"Invalid request fields: {_invalid_fields(exc)}") from exc
    try:
        if len(req.document.encode("utf-8")) > MAX_SPEC_FILE_BYTES:
            raise HTTPException(status_code=413, detail="Architecture files must be at most 256 KiB")
        if req.format == "json":
            # Checked as written: the model turns an integer in a float field into a rounded float.
            _check_values(json.loads(req.document))
            spec = ArchSpec.model_validate_json(req.document)
        else:
            parsed = yaml.load(req.document, Loader=_BoundedLoader)
            _check_values(parsed)
            spec = ArchSpec.model_validate(parsed)
        # The model turns text such as "NaN" into a number, so check the result too.
        _check_values(spec.model_dump())
    except HTTPException:
        raise
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=f"Invalid ArchSpec fields: {_invalid_fields(exc)}") from exc
    except Exception as exc:
        # The YAML loader raises many types for a bad file, and their messages quote the file.
        raise HTTPException(status_code=422, detail="Invalid architecture file") from exc
    return spec


@router.get("/spec/example")
def example_spec(request: Request):
    check_api_key(request)
    if err := check_rate_limit(request):
        return err
    example = files("cloudwright").joinpath("data", "templates", "three_tier_web.yaml")
    return {"spec": ArchSpec.from_yaml(example.read_text(encoding="utf-8")).model_dump(mode="json")}


@router.post("/spec/open")
async def open_spec(request: Request):
    check_api_key(request)
    if err := check_rate_limit(request):
        return err
    # Not a typed body parameter: the default 422 of FastAPI repeats the input.
    spec = await asyncio.to_thread(_read_spec, await request.body())
    if err := check_component_limit(spec):
        return err
    if len({component.id for component in spec.components}) != len(spec.components):
        raise HTTPException(status_code=422, detail="Component IDs must be unique")
    return {"spec": spec.model_dump(mode="json")}


@router.post("/spec/import-calm")
async def open_calm(request: Request):
    """Return a selected import and its recoverable CALM artifacts."""
    check_api_key(request)
    if error := check_rate_limit(request):
        return error
    try:
        req = OpenCalmRequest.model_validate_json(await request.body())
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=f"Invalid request fields: {_invalid_fields(exc)}") from exc
    try:
        result = await asyncio.to_thread(import_calm_artifacts, **req.model_dump())
        if error := check_component_limit(ArchSpec.model_validate(result["spec"])):
            return error
        return result
    except OSError as exc:
        raise HTTPException(status_code=422, detail="The local CALM schema map could not be read.") from exc
    except (ValueError, TypeError, RecursionError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
