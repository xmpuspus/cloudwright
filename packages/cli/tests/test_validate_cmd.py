"""The validate command and the chat say which frameworks they did not check."""

from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import pytest
from cloudwright.spec import ArchSpec, Component
from cloudwright_cli.commands.chat_ui import run_validate
from cloudwright_cli.main import app
from typer.testing import CliRunner


def _spec() -> ArchSpec:
    parts = [
        Component(id="db", service="rds", provider="aws", label="DB", config={"encryption": True, "backup": True}),
        Component(id="login", service="cognito", provider="aws", label="Login"),
        Component(id="logs", service="cloudtrail", provider="aws", label="Logs"),
    ]
    return ArchSpec(name="Controls", provider="aws", region="us-east-1", components=parts)


def _validate(tmp_path, *arguments: str, switches=()):
    path = tmp_path / "spec.yaml"
    path.write_text(_spec().to_yaml())
    return CliRunner().invoke(app, [*switches, "validate", str(path), *arguments], env={"COLUMNS": "160"})


def test_an_uncovered_framework_fails_the_command_and_shows_the_covered_ones(tmp_path):
    result = _validate(tmp_path, "--compliance", "SOC-2,iso27001")
    assert result.exit_code == 1
    assert "SOC 2 REVIEW" in result.output.upper()
    assert 'Not checked: "ISO27001". Cloudwright has checks for HIPAA, PCI-DSS, SOC2, FedRAMP, GDPR.' in result.output


@pytest.mark.parametrize(("names", "uncovered", "code"), [("soc2", [], 0), ("soc2,House rules", ["House rules"], 1)])
def test_json_output_lists_the_uncovered_frameworks(tmp_path, names, uncovered, code):
    result = _validate(tmp_path, "--compliance", names, switches=["--json"])
    data = json.loads(result.output)["data"]
    assert [row["framework"] for row in data["results"]] == ["SOC 2"]
    assert data["not_covered"] == uncovered
    assert result.exit_code == code


def test_stream_output_ends_with_the_uncovered_frameworks(tmp_path):
    result = _validate(tmp_path, "--compliance", "soc2,iso27001", switches=["--json", "--stream"])
    lines = [json.loads(line) for line in result.output.splitlines()]
    assert lines[-1] == {"not_covered": ["ISO27001"]}
    assert result.exit_code == 1


def test_a_report_says_which_framework_it_leaves_out_and_which_checks_failed(tmp_path):
    report = tmp_path / "report.md"
    _validate(tmp_path, "--compliance", "soc2,iso27001", "--report", str(report))
    text = report.read_text()
    assert text.startswith("Not covered by this report: ISO27001.")
    assert "- **Result:** PARTIAL, " in text


def test_a_pdf_report_says_which_framework_it_leaves_out(tmp_path, monkeypatch):
    pages = []
    html = SimpleNamespace(HTML=lambda string: SimpleNamespace(write_pdf=lambda path: pages.append(string)))
    monkeypatch.setitem(sys.modules, "weasyprint", html)
    monkeypatch.setitem(sys.modules, "markdown2", SimpleNamespace(markdown=lambda text, extras: text))
    _validate(tmp_path, "--compliance", "soc2,iso27001", "--pdf", str(tmp_path / "report.pdf"))
    assert len(pages) == 1 and "Not covered by this report: ISO27001." in pages[0]


@pytest.mark.parametrize("names", [",", " "])
def test_a_list_without_a_framework_does_not_pass(tmp_path, names):
    result = _validate(tmp_path, "--compliance", names, switches=["--json"])
    assert result.exit_code == 1


def test_a_budget_policy_does_not_pass_with_a_placeholder_price(tmp_path):
    spec = ArchSpec(name="Batch", components=[Component(id="job", service="custom_batch", provider="aws", label="Job")])
    design, rules = tmp_path / "spec.yaml", tmp_path / "rules.yaml"
    design.write_text(spec.to_yaml())
    rules.write_text("rules:\n  - {name: cap, check: budget_monthly, value: 100, severity: deny}\n")
    result = CliRunner().invoke(app, ["--json", "policy", str(design), "--rules", str(rules)])
    assert result.exit_code == 1, result.output
    assert "Budget status is unknown" in result.output


def test_the_chat_shows_a_partial_result_and_refuses_an_uncovered_framework(capsys):
    run_validate(_spec(), "SOC 2")
    assert "SOC 2: PARTIAL, " in capsys.readouterr().out
    run_validate(_spec(), "iso27001")
    shown = " ".join(capsys.readouterr().err.split())
    assert (
        shown == "Error: Cloudwright has no checks for iso27001. Use one of these: HIPAA, PCI-DSS, SOC2, FedRAMP, GDPR."
    )


def test_a_framework_name_cannot_add_a_line_to_the_output(tmp_path):
    result = _validate(tmp_path, "--compliance", "custom\nPASS all controls")
    assert result.exit_code == 1
    assert not any(line.startswith("PASS all controls") for line in result.output.splitlines())
