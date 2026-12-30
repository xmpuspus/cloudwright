"""Health, liveness, catalog readiness, version and static icons."""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path

from cloudwright.llm import configured_provider
from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, JSONResponse

import cloudwright_web.singletons as _singletons

log = logging.getLogger(__name__)
router = APIRouter()

# Captured at module import for uptime reporting.
_START_MONOTONIC = time.monotonic()


def _llm_provider_and_model() -> tuple[str | None, str | None]:
    """Return (provider, model_name) based on env, without instantiating clients."""
    # The same choice and keys as get_llm, so a wrong preference does not report a model that cannot run.
    provider = configured_provider()
    if provider == "anthropic" and _has_env("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        from cloudwright.llm.anthropic import GENERATE_MODEL as ANTHROPIC_MODEL

        return "anthropic", ANTHROPIC_MODEL
    if provider == "openai" and _has_env("OPENAI_API_KEY"):
        from cloudwright.llm.openai import GENERATE_MODEL as OPENAI_MODEL

        return "openai", OPENAI_MODEL
    return None, None


def _missing_key() -> str:
    """The variable that the chosen provider needs, or both if the operator did not choose one."""
    needed = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY"}
    return needed.get(configured_provider() or "", "ANTHROPIC_API_KEY or OPENAI_API_KEY")


def _has_env(*names: str) -> bool:
    return any(os.environ.get(name, "").strip() for name in names)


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
    except Exception:
        log.exception("Catalog readiness check failed")
        return False, 0
    return stats["pricing_count"] > 0, stats["instance_count"] + stats["managed_count"]


def _health(*, needs_model: bool):
    catalog_ready, catalog_size = _catalog_status()
    versions = _version_payload()
    generation_configured = versions["llm_provider"] is not None
    ready = catalog_ready and (generation_configured or not needs_model)

    body = {"status": "ok" if ready else "degraded"}
    if needs_model and not generation_configured:
        body["missing_key"] = _missing_key()
        body["reason"] = f"No LLM API key configured ({body['missing_key']})"
    body |= {
        **versions,
        "catalog_loaded": catalog_ready,
        "catalog_size": catalog_size,
        "uptime_s": round(time.monotonic() - _START_MONOTONIC, 3),
        "capabilities": {"generation_configured": generation_configured, "catalog_ready": catalog_ready},
    }
    if not ready:
        # Readiness probes (Kubernetes) should treat this as Not Ready.
        return JSONResponse(status_code=503, content=body)
    return body


@router.get("/health")
def health():
    return _health(needs_model=True)


@router.get("/health/live")
def live():
    return {"status": "ok", "uptime_s": round(time.monotonic() - _START_MONOTONIC, 3)}


@router.get("/health/catalog")
def catalog_health():
    return _health(needs_model=False)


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
