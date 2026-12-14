"""Read and record local project history from a configured workspace."""

from __future__ import annotations

import os
import sqlite3

from cloudwright.history import HistoryEvent, ProjectHistory
from fastapi import APIRouter, HTTPException, Request

from cloudwright_web.middleware import check_api_key

router = APIRouter()


def _store(request: Request, project: str, *, read_only: bool = True) -> ProjectHistory:
    check_api_key(request)
    configured_project = os.environ.get("CLOUDWRIGHT_HISTORY_PROJECT")
    if configured_project and project != configured_project:
        raise HTTPException(404, "Project history is unavailable for this project")
    try:
        store = ProjectHistory.configured(read_only=read_only)
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise HTTPException(503, "Project history storage is unavailable") from exc
    if store is None:
        raise HTTPException(503, "Project history storage is unavailable")
    return store


@router.get("/history/{project}")
def list_history(project: str, request: Request, scope: str | None = None):
    store = _store(request, project)
    archive = store.export(scope=scope)
    return {
        "project": archive.project,
        "records": [
            {
                "digest": record.digest,
                **record.event.model_dump(mode="json", exclude={"design"}),
            }
            for record in archive.records
        ],
    }


@router.get("/history/{project}/{digest}")
def read_history(project: str, digest: str, request: Request):
    store = _store(request, project)
    try:
        record = store.get(digest)
    except ValueError as exc:
        raise HTTPException(404, "History record is unavailable") from exc
    result = record.model_dump(mode="json", exclude={"event": {"design"}})
    if record.event.kind == "review":
        result["status"] = store.review_status(digest)
    return result


@router.post("/history/{project}")
def append_history(project: str, event: HistoryEvent, request: Request):
    store = _store(request, project, read_only=False)
    try:
        record = store.append(event)
    except ValueError as exc:
        raise HTTPException(422, "History event is invalid for this project") from exc
    return {"digest": record.digest}
