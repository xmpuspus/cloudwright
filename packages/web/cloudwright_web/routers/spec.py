"""Open saved architecture files and the example used by the editor."""

from __future__ import annotations

from importlib.resources import files
from typing import Literal

import yaml
from cloudwright import ArchSpec
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ValidationError

from cloudwright_web.middleware import check_api_key, check_component_limit, check_rate_limit

router = APIRouter()
MAX_SPEC_FILE_BYTES = 256 * 1024


class OpenSpecRequest(BaseModel):
    document: str
    format: Literal["json", "yaml"]


def _load_yaml(document: str) -> ArchSpec:
    parsed = yaml.safe_load(document)
    # SafeLoader retains alias references. Bound the expanded tree before it
    # reaches model validation and JSON serialization.
    queue = [(parsed, 0)]
    remaining = 20_000
    while queue:
        value, depth = queue.pop()
        if depth > 64 or remaining == 0:
            raise HTTPException(status_code=422, detail="Architecture YAML is too deeply nested or complex")
        remaining -= 1
        if isinstance(value, dict):
            queue.extend((child, depth + 1) for child in value.values())
        elif isinstance(value, list):
            queue.extend((child, depth + 1) for child in value)
    return ArchSpec.model_validate(parsed)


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
    if len(req.document.encode("utf-8")) > MAX_SPEC_FILE_BYTES:
        raise HTTPException(status_code=413, detail="Architecture files must be at most 256 KiB")
    try:
        spec = ArchSpec.model_validate_json(req.document) if req.format == "json" else _load_yaml(req.document)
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
