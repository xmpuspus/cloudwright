"""An error on the terminal keeps text in square brackets, such as the extra in an install command."""

from __future__ import annotations

import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import typer
from cloudwright.importer.live_aws import LiveImportError
from cloudwright.spec import ArchSpec, Component
from cloudwright_cli.commands.chat_streaming import format_error
from cloudwright_cli.decorators import cloudwright_command
from cloudwright_cli.main import app
from rich.text import Text
from typer.testing import CliRunner

HINT = "Install it with: pip install 'cloudwright-ai[extra]'"


@pytest.fixture
def design(tmp_path):
    part = Component(id="job", service="databricks_job", provider="databricks", label="Job", config={"note": ["a;b"]})
    path = tmp_path / "design.yaml"
    path.write_text(ArchSpec(name="x", provider="databricks", components=[part]).to_yaml())
    return str(path)


def _shown(*arguments: str) -> str:
    result = CliRunner().invoke(app, list(arguments))
    assert result.exit_code == 1, result.output
    return " ".join(result.output.split())


def test_a_missing_package_shows_the_whole_install_command(design):
    with patch.dict(sys.modules, {"cloudwright_web": None}):
        assert "pip install 'cloudwright-ai[web]'" in _shown("chat", "--web")
    with patch.dict(sys.modules, {"cloudwright.adapters.databricks": None}):
        assert "pip install 'cloudwright-ai[databricks]'" in _shown("databricks-validate", design)
    with patch.dict(sys.modules, {"cloudwright.importer.live_aws": None}):
        assert "pip install 'cloudwright-ai[live-import]'" in _shown("import-live")


def test_a_command_shows_the_whole_text_of_an_error(design, tmp_path):
    rules = tmp_path / "rules.yaml"
    rules.write_text("rules: []\n")

    assert "component[job].config.note[0]" in _shown("export", design, "--format", "terraform")
    with patch("cloudwright.importer.live_aws.import_live_aws", side_effect=LiveImportError(HINT)):
        assert HINT in _shown("import-live")
    with patch("cloudwright.architect.Architect", side_effect=RuntimeError(HINT)):
        assert HINT in _shown("modify", design, "add a queue")
    for error in (ValueError(HINT), FileNotFoundError(HINT)):
        with patch("cloudwright_cli.commands.policy.PolicyEngine", side_effect=error):
            assert HINT in _shown("policy", design, "--rules", str(rules))


def test_refresh_shows_the_whole_text_of_a_provider_error():
    result = SimpleNamespace(
        provider="aws", category="", instances_fetched=0, managed_services_fetched=0, errors=[HINT], dry_run=False
    )
    summary = SimpleNamespace(results=[result], total_fetched=0, total_errors=1)
    with patch("cloudwright.catalog.refresh.refresh_catalog", return_value=summary):
        shown = CliRunner().invoke(app, ["refresh"]).output
    assert HINT in " ".join(shown.split())


def test_a_command_without_a_context_and_the_chat_show_the_whole_text(capsys):
    @cloudwright_command()
    def fails():
        raise ValueError(HINT)

    with pytest.raises(typer.Exit):
        fails()
    assert HINT in " ".join(capsys.readouterr().err.split())
    assert Text.from_markup(format_error(KeyError(HINT))).plain == f"Error: {KeyError(HINT)}"


@pytest.mark.parametrize("switches", [[], ["--json"], ["--verbose"]])
def test_a_yaml_error_gives_the_line_and_not_its_text(tmp_path, switches):
    design = tmp_path / "design.yaml"
    design.write_text("name: Shop\ncomponents:\n  - id: db\n    password: fake-value: more\n")
    for command in (["validate", "--compliance", "hipaa"], ["policy", "--rules", str(design)], ["modify", "Rename it"]):
        result = CliRunner().invoke(app, [*switches, command[0], str(design), *command[1:]])
        assert result.exit_code != 0
        assert "line 4" in result.output and "fake-value" not in result.output


@pytest.mark.parametrize(
    ("rules", "shown"),
    [
        ("rules:\n  - name: fake-value: more\n", "line 2"),
        ("rules:\n  - name: budget\n", "Invalid rules file: field 'check'"),
    ],
)
def test_an_error_in_a_rules_file_says_where_it_is(design, tmp_path, rules, shown):
    path = tmp_path / "rules.yaml"
    path.write_text(rules)
    result = CliRunner().invoke(app, ["--verbose", "policy", design, "--rules", str(path)], env={"COLUMNS": "200"})
    assert result.exit_code == 1
    assert shown in result.output and "fake-value" not in result.output


def test_a_trace_of_a_design_that_is_not_valid_does_not_print_a_password(tmp_path):
    path = tmp_path / "design.yaml"
    part = "{id: db, service: rds, provider: aws, config: {master_password: fake-value}}"
    path.write_text(f"name: Shop\ncomponents:\n  - {part}\n")
    result = CliRunner().invoke(app, ["--verbose", "check", str(path), str(path)], env={"COLUMNS": "200"})
    assert result.exit_code == 2
    assert "label" in result.output and "fake-value" not in result.output
