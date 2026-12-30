"""Import existing infrastructure (Terraform state, CloudFormation) into an ArchSpec."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console

from cloudwright_cli.output import emit_success, is_json_mode, validate_output_path
from cloudwright_cli.utils import handle_error

console = Console()


def import_infra(
    ctx: typer.Context,
    source: Annotated[str, typer.Argument(help="Path to Terraform state, CloudFormation, or CALM architecture")],
    fmt: Annotated[
        str | None,
        typer.Option("--format", "-f", help="Import format: terraform, cloudformation, calm (default: auto-detect)"),
    ] = None,
    output: Annotated[
        str | None,
        typer.Option("--output", "-o", help="Write ArchSpec YAML to this file instead of stdout"),
    ] = None,
    name: Annotated[
        str | None,
        typer.Option("--name", help="Override the architecture name"),
    ] = None,
    mapping: Annotated[Path | None, typer.Option(help="CALM deployment and SKU mapping JSON")] = None,
    schema_map: Annotated[Path | None, typer.Option(help="CALM schema URI to local pattern mapping JSON")] = None,
    nodes: Annotated[list[str] | None, typer.Option("--node", help="Select a CALM node. Repeat as needed")] = None,
    relationships: Annotated[
        list[str] | None, typer.Option("--relationship", help="Select a CALM relationship. Repeat as needed")
    ] = None,
    original_output: Annotated[str | None, typer.Option(help="Recover the exact CALM input bytes")] = None,
    report_output: Annotated[str | None, typer.Option(help="Write the CALM mapping and loss report JSON")] = None,
    supported_output: Annotated[str | None, typer.Option(help="Write the mapped-only ArchSpec YAML")] = None,
) -> None:
    """Import infrastructure state or templates into an ArchSpec YAML file."""
    try:
        from cloudwright.importer import detect_import_format, import_spec

        chosen_format = detect_import_format(Path(source)) if fmt in (None, "auto") else fmt
        if chosen_format == "calm":
            from cloudwright.importer.calm import import_calm

            result = import_calm(
                source,
                mapping=mapping,
                schema_map=schema_map,
                node_ids=nodes or None,
                relationship_ids=relationships or None,
            )
            spec = result.spec
            supported = result.supported_projection()
            if name:
                spec = spec.model_copy(update={"name": name})
                supported = supported.model_copy(update={"name": name})
            _write_calm_outputs(
                [
                    (output, spec.to_yaml().encode("utf-8")),
                    (original_output, result.original),
                    (report_output, (json.dumps(result.report, indent=2, ensure_ascii=False) + "\n").encode("utf-8")),
                    (supported_output, supported.to_yaml().encode("utf-8")),
                ]
            )
            if is_json_mode(ctx):
                emit_success(
                    ctx,
                    {
                        "spec": spec.model_dump(mode="json"),
                        "report": result.report,
                        "supported_projection": supported.model_dump(mode="json"),
                    },
                )
            else:
                typer.echo(
                    f"Imported {len(spec.components)} CALM nodes, {len(result.report['relationships'])} source "
                    f"relationships and {len(supported.components)} mapped deployment components.",
                    err=True,
                )
                if not output:
                    sys.stdout.write(spec.to_yaml())
            return
        if any((mapping, schema_map, nodes, relationships, original_output, report_output, supported_output)):
            raise ValueError("Selection, mapping and artifact options require CALM import")

        with console.status(f"Importing {Path(source).name}..."):
            spec = import_spec(source, fmt=chosen_format)

        if name:
            spec = spec.model_copy(update={"name": name})

        if is_json_mode(ctx):
            emit_success(ctx, {"spec": json.loads(spec.to_json())})
            return

        content = spec.to_yaml()

        if output:
            validate_output_path(output)
            Path(output).write_text(content)
            n_comps = len(spec.components)
            n_conns = len(spec.connections)
            console.print(
                f"[green]Imported[/green] {n_comps} component(s), {n_conns} connection(s) → [bold]{output}[/bold]"
            )
        else:
            sys.stdout.write(content)

    except typer.Exit:
        raise
    except Exception as e:
        handle_error(ctx, e)


def _write_calm_outputs(artifacts: list[tuple[str | None, bytes]]) -> None:
    files = [(validate_output_path(path), data) for path, data in artifacts if path is not None]
    if len({path for path, _ in files}) != len(files):
        raise ValueError("CALM output paths must be distinct")
    for path, _ in files:
        if path.exists():
            raise ValueError(f"CALM output already exists: {path}")
        if not path.parent.is_dir():
            raise ValueError(f"CALM output directory does not exist: {path.parent}")
    created: list[Path] = []
    try:
        for path, data in files:
            with path.open("xb") as stream:
                created.append(path)
                stream.write(data)
    except OSError:
        for path in created:
            path.unlink(missing_ok=True)
        raise
