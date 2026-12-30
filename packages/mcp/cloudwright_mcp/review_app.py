"""Packaged viewer and graph projection for the offline architecture review."""

from __future__ import annotations

import logging
from collections import Counter
from hashlib import sha256
from importlib.resources import files
from inspect import signature
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from cloudwright.change_review import ChangeReview
    from cloudwright.spec import ArchSpec
    from mcp.server.fastmcp import FastMCP

RESOURCE_URI = "ui://cloudwright/review-change.html"
RESOURCE_MIME_TYPE = "text/html;profile=mcp-app"

log = logging.getLogger(__name__)


def register_resource(mcp: FastMCP) -> dict | None:
    if "meta" not in signature(mcp.resource).parameters:
        log.info("This MCP SDK does not support app resources. Using text and structured review output.")
        return None
    try:
        html = files("cloudwright_mcp").joinpath("static", "review-change.html").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        log.warning("Packaged review viewer unavailable. Using text and structured review output.")
        return None

    @mcp.resource(
        RESOURCE_URI,
        name="Architecture review diagram",
        mime_type=RESOURCE_MIME_TYPE,
        meta={"ui": {"csp": {"connectDomains": [], "resourceDomains": [], "frameDomains": []}}},
    )
    def review_diagram() -> str:
        """Read the packaged graph viewer. Review data arrives with the tool result."""
        return html

    return {"ui": {"resourceUri": RESOURCE_URI, "visibility": ["model", "app"]}}


def diagram(spec: ArchSpec, review: ChangeReview) -> dict:
    nodes = [
        component.model_dump(mode="json", include={"id", "label", "service", "provider", "tier"})
        for component in spec.components
    ]
    edges = []
    copies: Counter[str] = Counter()
    for connection in spec.connections:
        digest = sha256(connection.model_dump_json().encode()).hexdigest()
        copies[digest] += 1
        edges.append({"id": f"edge-{digest}-{copies[digest]}", **connection.model_dump(mode="json")})
    return {
        "revision": review.head.spec_hash,
        "git_sha": review.head.git_sha,
        "nodes": nodes,
        "edges": edges,
    }


def text_summary(review: ChangeReview, summary: str) -> str:
    changes = list(dict.fromkeys(change.subject for change in review.changes))
    change_ids = ", ".join(changes[:3])
    if len(changes) > 3:
        change_ids += f", and {len(changes) - 3} more"
    if review.base is None and review.cost.head.monthly_total is not None:
        summary += f" Current estimate: {review.cost.head.monthly_total:,.2f} {review.cost.head.currency}/month."
    text = f"{summary} Policy: {review.decision}."
    if change_ids:
        text += f" Changed IDs: {change_ids}."
    return f"{text} Head: {review.head.git_sha or review.head.spec_hash[:12]}."
