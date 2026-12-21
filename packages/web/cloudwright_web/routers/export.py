"""POST /api/export, /api/download."""

from __future__ import annotations

import logging
import re
from urllib.parse import quote

from cloudwright import ArchSpec
from cloudwright.exporter import FORMATS, export_spec
from cloudwright.exporter.calm import CalmRelationshipMap
from cloudwright.exporter.calm import project as project_calm
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel

from cloudwright_web.middleware import check_api_key, check_component_limit, check_rate_limit
from cloudwright_web.routers.spec import MAX_SPEC_FILE_BYTES

log = logging.getLogger(__name__)
router = APIRouter()


def _attachment(filename: str) -> str:
    if filename.isascii():
        return f"attachment; filename={filename}"
    stem, extension = filename.rsplit(".", 1)
    fallback = re.sub(r"[^\w.-]", "-", stem, flags=re.ASCII).strip("-.") or "architecture"
    return f"attachment; filename={fallback}.{extension}; filename*=UTF-8''{quote(filename, safe='')}"


class ExportRequest(BaseModel):
    spec: dict
    format: str
    calm_mapping: CalmRelationshipMap | None = None


@router.post("/export")
def export(req: ExportRequest, request: Request):
    check_api_key(request)
    if err := check_rate_limit(request):
        return err
    try:
        spec = ArchSpec.model_validate(req.spec)
        if err := check_component_limit(spec):
            return err
        if req.format not in FORMATS:
            raise HTTPException(
                status_code=400, detail=f"Unknown format: {req.format}. Supported: {', '.join(FORMATS)}"
            )
        if req.format == "calm":
            try:
                projection = project_calm(spec, req.calm_mapping)
            except ValueError as exc:
                raise HTTPException(
                    status_code=400, detail="CALM relationships or ports could not be represented"
                ) from exc
            return {
                "content": projection.to_json(),
                "format": "calm",
                "calm_mapping": projection.relationships.model_dump(mode="json"),
            }
        content = export_spec(spec, req.format)
        return {"content": content, "format": req.format}
    except HTTPException:
        raise
    except Exception as e:
        log.exception("Export endpoint failed")
        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/download")
async def download(request: Request):
    check_api_key(request)
    if err := check_rate_limit(request):
        return err
    try:
        data = await request.json()
        spec = ArchSpec.model_validate(data["spec"])
        if err := check_component_limit(spec):
            return err
        fmt = data.get("format", "terraform")
        safe_name = re.sub(r"[^\w\-.]", "-", spec.name.lower())
        media_type = "text/plain"
        if fmt == "yaml":
            content = spec.to_yaml()
            if len(content.encode("utf-8")) > MAX_SPEC_FILE_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail="YAML downloads must be at most 256 KiB. Reduce the architecture size and try again.",
                )
            filename = f"{safe_name}.yaml"
        elif fmt in {"calm", "calm-map"}:
            try:
                supplied_map = data.get("calm_mapping")
                mapping = CalmRelationshipMap.model_validate(supplied_map) if supplied_map is not None else None
                projection = project_calm(spec, mapping)
            except ValueError as exc:
                raise HTTPException(
                    status_code=400, detail="CALM relationships or ports could not be represented"
                ) from exc
            if fmt == "calm":
                content = projection.to_json()
                filename = f"{safe_name}.calm.json"
            else:
                content = projection.relationships.model_dump_json(indent=2) + "\n"
                filename = f"{safe_name}.calm-map.json"
            media_type = "application/json"
        elif fmt not in FORMATS:
            raise HTTPException(status_code=400, detail=f"Unknown format: {fmt}. Supported: yaml, {', '.join(FORMATS)}")
        else:
            content = export_spec(spec, fmt)
            ext_map = {"terraform": "tf", "cloudformation": "yaml", "mermaid": "mmd", "d2": "d2", "c4": "d2"}
            ext = ext_map.get(fmt, "txt")
            filename = f"{safe_name}.{ext}"
        return Response(
            content=content,
            media_type=media_type,
            headers={"Content-Disposition": _attachment(filename)},
        )
    except HTTPException:
        raise
    except Exception as e:
        log.exception("Download endpoint failed")
        raise HTTPException(status_code=500, detail="Internal server error") from e
