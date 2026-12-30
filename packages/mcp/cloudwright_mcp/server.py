"""FastMCP server for Cloudwright architecture intelligence."""

from __future__ import annotations

import logging

from mcp.server.fastmcp import FastMCP

from cloudwright_mcp.tools import (
    analyze,
    compliance,
    cost,
    design,
    export,
    history,
    migration,
    patterns,
    plan,
    review,
    session,
    validate,
)
from cloudwright_mcp.ttl import sweep_expired_sessions

log = logging.getLogger(__name__)

_GROUPS = {
    "design": design,
    "cost": cost,
    "validate": validate,
    "analyze": analyze,
    "export": export,
    "session": session,
    "review": review,
    "compliance": compliance,
    "plan": plan,
    "migration": migration,
    "history": history,
    "patterns": patterns,
}


def create_server(tools: set[str] | None = None) -> FastMCP:
    """Create a FastMCP server with selected tool groups.

    Args:
        tools: Set of group names to register. None = all groups.
               Valid groups: design, cost, validate, analyze, export, session,
               review, compliance, plan, migration, history, patterns.
    """
    mcp = FastMCP("cloudwright", instructions="Architecture and migration intelligence for cloud engineers")

    try:
        sweep_expired_sessions()
    except Exception:
        log.warning("Session TTL sweep failed at server start", exc_info=True)

    for name, module in _GROUPS.items():
        if tools is None or name in tools:
            module.register(mcp)

    return mcp


def main() -> None:
    """Start the server as the `cloudwright-ai-mcp` command, with the options of `cloudwright mcp`."""
    import typer
    from cloudwright.logging import configure_logging
    from cloudwright_cli.commands.mcp_cmd import mcp_serve

    # `cloudwright` does this for each of its commands. It hides keys in the log.
    configure_logging()
    typer.run(mcp_serve)
