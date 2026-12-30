"""Unified CLI output — structured JSON envelopes, NDJSON streaming,
stderr diagnostics, dry-run previews, and path validation."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.markup import escape

# stdout for data, stderr for diagnostics/errors
out_console = Console()
err_console = Console(stderr=True)

_BLOCKED_PREFIXES = ("/etc", "/usr", "/var", "/System", "/Library")


def print_error(error: object) -> None:
    """Print an error on stderr. Text in square brackets, such as "cloudwright-ai[web]", shows as written."""
    text = _friendly_message(error) if isinstance(error, Exception) else str(error)
    err_console.print(f"[red]Error:[/red] {escape(text)}")


def emit_success(ctx: typer.Context, data: Any) -> None:
    """Emit structured JSON: {"data": ...} to stdout."""
    envelope = {"data": data}
    print(json.dumps(envelope, indent=2, default=str))


def emit_error(
    ctx: typer.Context,
    e: Exception,
    *,
    code: str | None = None,
    action: str = "",
    exit_code: int = 1,
) -> None:
    """Emit a structured error and exit.

    JSON mode: {"error": {"code": ..., "message": ..., "action": ...}} to stdout.
    Human mode: colored error to stderr.
    """
    verbose = _get_flag(ctx, "verbose")

    if code is None:
        code = _classify_error(e)
    msg = _friendly_message(e)

    if is_json_mode(ctx):
        envelope: dict[str, Any] = {
            "error": {
                "code": code,
                "message": msg,
            }
        }
        if action:
            envelope["error"]["action"] = action
        print(json.dumps(envelope, indent=2, default=str))
    else:
        print_error(msg)
        if action:
            err_console.print(f"[dim]Fix: {action}[/dim]")

    if verbose and sys.exc_info()[0]:
        err_console.print_exception()

    raise typer.Exit(exit_code)


def emit_stream(item: dict) -> None:
    """Emit a single NDJSON line to stdout (compact, flushed)."""
    print(json.dumps(item, default=str, separators=(",", ":")), flush=True)


def emit_dry_run(ctx: typer.Context, info: dict) -> None:
    """Show what an LLM operation would do without calling the API."""
    if is_json_mode(ctx):
        emit_success(ctx, {"dry_run": info})
    else:
        err_console.print("[yellow]DRY RUN[/yellow] -- no LLM API call will be made\n")
        if info.get("template"):
            err_console.print(f"  Template: {info['template']}")
        if info.get("model"):
            err_console.print(f"  Model: {info['model']}")
        elif info.get("stages"):
            err_console.print("  Model provider: unavailable")
        for stage in info.get("stages", [])[1:]:
            if stage["model"]:
                err_console.print(
                    f"  {stage['name'].capitalize()}: {stage['model']} ({stage['max_tokens']:,} output tokens)"
                )
        if info.get("estimated_tokens"):
            err_console.print(f"  Estimated input tokens: ~{info['estimated_tokens']:,}")
        if info.get("max_tokens"):
            err_console.print(f"  Max output tokens: {info['max_tokens']:,}")
        if info.get("constraints"):
            err_console.print(f"  Constraints: {json.dumps(info['constraints'], default=str)}")
        if info.get("system_prompt_preview"):
            preview = info["system_prompt_preview"][:200]
            err_console.print(f"  System prompt: {preview}...")
        if info.get("user_prompt_preview"):
            preview = info["user_prompt_preview"][:300]
            err_console.print(f"  User prompt: {preview}...")
    raise typer.Exit(0)


def is_json_mode(ctx: typer.Context) -> bool:
    return bool(ctx.obj and ctx.obj.get("json"))


def should_stream(ctx: typer.Context) -> bool:
    """True if --stream flag is explicitly set."""
    return bool(ctx.obj and ctx.obj.get("stream"))


def validate_output_path(path: str | Path) -> Path:
    """Validate output path is safe. Raises ValueError on traversal."""
    p = Path(path).resolve()

    if ".." in str(path):
        raise ValueError(f"Path traversal detected in output path: {path}")

    for prefix in _BLOCKED_PREFIXES:
        if str(p).startswith(prefix):
            raise ValueError(f"Cannot write to system directory: {prefix}")

    return p


def confirm_overwrite(path: Path, *, ctx: typer.Context | None = None) -> bool:
    """Prompt for confirmation if file exists.

    In JSON mode, returns False (machine consumers should not get prompts).
    """
    if not path.exists():
        return True
    if ctx and is_json_mode(ctx):
        return False
    return typer.confirm(f"File {path} already exists. Overwrite?", default=False)


def _get_flag(ctx: typer.Context, key: str) -> bool:
    return bool(ctx.obj and ctx.obj.get(key))


def _friendly_message(e: Exception) -> str:
    """Render a readable message for an exception.

    Pydantic ValidationError (raised by ArchSpec.from_file on a malformed
    spec) dumps a multi-line repr with a docs URL — turn its first error
    into a one-line "Invalid spec file: field 'x' is required" instead.
    A YAML error gives only its line and column.
    Anything else falls back to str(e).
    """
    if mark := getattr(e, "problem_mark", None):
        # The full message of the YAML parser quotes the line, which can hold a password.
        return f"The file is not valid YAML. See line {mark.line + 1}, column {mark.column + 1}."
    errors_fn = getattr(e, "errors", None)
    if not callable(errors_fn):
        return str(e)
    try:
        errs = errors_fn()
    except Exception:
        return str(e)
    if not errs:
        return str(e)

    first = errs[0]
    loc = ".".join(str(p) for p in first.get("loc", ())) or "spec"
    detail = "is required" if first.get("type") == "missing" else first.get("msg", "is invalid")
    kind = "rules" if getattr(e, "title", "") == "PolicyRule" else "spec"
    return f"Invalid {kind} file: field {loc!r} {detail}"


def _classify_error(e: Exception) -> str:
    import yaml

    if isinstance(e, FileNotFoundError):
        return "file_not_found"
    if isinstance(e, yaml.YAMLError):
        return "invalid_yaml"
    if "validation" in type(e).__name__.lower():
        return "validation_error"
    if isinstance(e, (ValueError, typer.BadParameter)):
        return "value_error"
    if isinstance(e, PermissionError):
        return "permission_denied"
    if isinstance(e, RuntimeError):
        return "runtime_error"
    return "internal_error"
