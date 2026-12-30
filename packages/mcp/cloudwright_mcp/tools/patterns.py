"""Read-only access to a host-selected project pattern approval."""

from __future__ import annotations

import os
import sqlite3

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent, ToolAnnotations


def _error(message: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=message)], isError=True)


def register(mcp: FastMCP) -> None:
    @mcp.tool(
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)
    )
    def get_approved_pattern(version: str | None = None, refresh: bool = False) -> CallToolResult:
        """Read the approved CALM pattern for the host-configured project.

        An explicit version must match the current pin. With refresh enabled,
        verify the same version using the configured public or local Hub. The
        result distinguishes a verified remote match, an offline pin and a
        failed refresh. This tool cannot change the project's approval.
        """
        from cloudwright.pattern_hub import PUBLIC_HUB, FinosPatternHub, PatternNotFound, exact_version
        from cloudwright.pattern_store import PatternStore, ProjectPatternConfig

        try:
            config = ProjectPatternConfig.from_environment()
            if config is None:
                return _error("No project pattern approval is configured for this MCP server.")
            store = PatternStore(config.path, read_only=True)
            pin = store.resolve(config.project, config.actor, config.name)
            if version is not None and exact_version(version) != pin.ref.version:
                return _error("The requested pattern version is not the active approval for this project.")
            receipt = pin.receipt()
            if refresh:
                hub = FinosPatternHub(os.environ.get("CLOUDWRIGHT_PATTERN_HUB_ORIGIN", PUBLIC_HUB))
                result = store.refresh(config.project, config.actor, config.name, hub)
                receipt = result.receipt()
                if result.pin.sequence != pin.sequence:
                    return _error("The project approval changed during lookup. Read the current approval again.")
            else:
                receipt["refresh_status"] = "local_pinned"
        except (OSError, TypeError, ValueError, PatternNotFound, sqlite3.Error):
            return _error("The project pattern approval is unavailable or access was denied.")
        status = receipt["refresh_status"].replace("_", " ")
        text = f"Approved CALM pattern {pin.name} {pin.ref.version}, SHA-256 {pin.approved_pattern.digest}. {status.capitalize()}."
        return CallToolResult(
            content=[TextContent(type="text", text=text)],
            structuredContent={"pattern": receipt},
            isError=receipt["refresh_status"] == "refresh_failed",
        )
