"""Process liveness, catalog readiness, version and static icons."""

from __future__ import annotations

import os
import time
from logging import getLogger
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, JSONResponse

import cloudwright_web.singletons as _singletons

router = APIRouter()
log = getLogger(__name__)

# Captured at module import for uptime reporting.
_START_MONOTONIC = time.monotonic()


def _llm_provider_and_model() -> tuple[str | None, str | None]:
    """Return (provider, model_name) based on env, without instantiating clients."""
    preferred = os.environ.get("CLOUDWRIGHT_LLM_PROVIDER", "").lower()
    if preferred not in ("anthropic", "openai"):
        preferred = "anthropic" if os.environ.get("ANTHROPIC_API_KEY") else "openai"
    if preferred == "anthropic" and os.environ.get("ANTHROPIC_API_KEY"):
        from cloudwright.llm.anthropic import GENERATE_MODEL as ANTHROPIC_MODEL

        return "anthropic", ANTHROPIC_MODEL
    if preferred == "openai" and os.environ.get("OPENAI_API_KEY"):
        from cloudwright.llm.openai import GENERATE_MODEL as OPENAI_MODEL

        return "openai", OPENAI_MODEL
    return None, None


def _version_payload() -> dict:
    from cloudwright import __version__

    provider, model = _llm_provider_and_model()
    return {
        "version": __version__,
        "build_sha": os.environ.get("CLOUDWRIGHT_BUILD_SHA"),
        "llm_provider": provider,
        "llm_model": model,
    }


def _catalog_status() -> tuple[bool, int]:
    try:
        stats = _singletons.get_catalog().get_stats()
        size = stats["instance_count"] + stats["managed_count"]
        return size > 0 and stats["pricing_count"] > 0, size
    except Exception:
        log.exception("Catalog readiness check failed")
        return False, 0


def _readiness(*, require_generation: bool):
    catalog_loaded, catalog_size = _catalog_status()
    versions = _version_payload()
    generation_configured = versions["llm_provider"] is not None
    ready = catalog_loaded and (generation_configured or not require_generation)

    body = {
        "status": "ok" if ready else "degraded",
        **versions,
        "catalog_loaded": catalog_loaded,
        "catalog_size": catalog_size,
        "uptime_s": round(time.monotonic() - _START_MONOTONIC, 3),
        "capabilities": {"generation_configured": generation_configured, "catalog_ready": catalog_loaded},
    }
    if not ready:
        body["reason"] = (
            "No LLM API key configured (ANTHROPIC_API_KEY or OPENAI_API_KEY)"
            if require_generation and not generation_configured
            else "Catalog pricing data is unavailable"
        )
        return JSONResponse(status_code=503, content=body)
    return body


@router.get("/health")
def health():
    """Preserve readiness for deployments that depend on generation."""
    return _readiness(require_generation=True)


@router.get("/health/live")
def live():
    return {"status": "ok", "uptime_s": round(time.monotonic() - _START_MONOTONIC, 3)}


@router.get("/health/catalog")
def catalog_readiness():
    return _readiness(require_generation=False)


@router.get("/version")
def version():
    return _version_payload()


@router.get("/icons/{provider}/{service}.svg")
def get_icon(provider: str, service: str):
    import cloudwright

    icons_dir = Path(cloudwright.__file__).parent / "data" / "icons"
    icon_path = icons_dir / provider / f"{service}.svg"
    if not icon_path.exists():
        raise HTTPException(status_code=404, detail=f"Icon not found: {provider}/{service}")
    if not icon_path.resolve().is_relative_to(icons_dir.resolve()):
        raise HTTPException(status_code=404, detail="Invalid path")
    return FileResponse(str(icon_path), media_type="image/svg+xml")
