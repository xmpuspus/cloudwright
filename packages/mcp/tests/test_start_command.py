"""`cloudwright-ai-mcp` and `cloudwright mcp` start the same server with the same options."""

from __future__ import annotations

import sys
import tomllib
from pathlib import Path
from unittest.mock import patch

import pytest
from cloudwright_cli.main import app
from cloudwright_mcp import server
from typer.testing import CliRunner


def _package_command(arguments: list[str]) -> int:
    with patch.object(sys, "argv", ["cloudwright-ai-mcp", *arguments]), pytest.raises(SystemExit) as stopped:
        server.main()
    return stopped.value.code


def _cli_command(arguments: list[str]) -> int:
    return CliRunner().invoke(app, ["mcp", *arguments]).exit_code


def test_package_declares_the_command_that_the_registry_starts():
    metadata = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())

    assert metadata["project"]["scripts"] == {metadata["project"]["name"]: "cloudwright_mcp.server:main"}


@pytest.mark.parametrize("start", [_package_command, _cli_command])
@pytest.mark.parametrize(
    ("arguments", "tools", "transport"),
    [
        ([], None, "stdio"),
        (["--tools", "design, cost", "--transport", "sse"], {"design", "cost"}, "sse"),
        (["-t", "plan", "--transport", "streamable-http"], {"plan"}, "streamable-http"),
    ],
)
def test_both_commands_set_up_the_log_and_pass_the_options_to_the_server(start, arguments, tools, transport):
    with (
        patch.object(server, "create_server") as create,
        patch("cloudwright.logging.configure_logging") as configure_logging,
    ):
        assert start(arguments) == 0

    configure_logging.assert_called_once_with()
    create.assert_called_once_with(tools=tools)
    create.return_value.run.assert_called_once_with(transport=transport)


@pytest.mark.parametrize("start", [_package_command, _cli_command])
def test_an_unknown_transport_fails_with_a_clear_error(start, capsys):
    with patch.object(server, "create_server") as create:
        if start is _cli_command:
            result = CliRunner().invoke(app, ["mcp", "--transport", "carrier-pigeon"])
            code, output = result.exit_code, result.output
        else:
            code = start(["--transport", "carrier-pigeon"])
            output = capsys.readouterr().err

    assert code == 1
    assert "unknown transport 'carrier-pigeon'. Use stdio, sse or streamable-http." in output
    create.assert_not_called()
