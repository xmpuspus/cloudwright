from __future__ import annotations

from typing import Annotated

from cloudwright.inference_cost import InferenceRequest
from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent
from pydantic import Field, ValidationError
