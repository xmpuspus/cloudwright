"""Exercise machine-readable check output through the CLI entry point."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[3]
FIXTURES = ROOT / "examples" / "change-review"


def run_check(*args):
    env = dict(os.environ, NO_COLOR="1", PYTHON_DOTENV_DISABLED="1")
    env.pop("OPENAI_API_KEY", None)
    env.pop("ANTHROPIC_API_KEY", None)
    return subprocess.run(
        [sys.executable, "-c", "from cloudwright_cli.main import app; app()", "--json", "check", *map(str, args)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env=env,
    )


@pytest.mark.parametrize(
    ("base", "head", "flags", "code", "decision"),
    [
        ("base", "head-saved", [], 0, "advisory"),
        ("base", "head-saved", ["--require", "no-introduced-blockers"], 0, "satisfied"),
        ("with-controls", "with-logging", [], 0, "advisory"),
        ("with-controls", "with-logging", ["--require", "no-introduced-blockers"], 1, "violated"),
        ("base", "head-saved", ["--require", "preview"], 1, "missing-evidence"),
    ],
)
def test_check_policy_exit_and_machine_output(base, head, flags, code, decision):
    result = run_check(FIXTURES / f"{base}.yaml", FIXTURES / f"{head}.yaml", "--compliance", "soc2", *flags)
    assert result.returncode == code, result.stderr
    assert "\x1b[" not in result.stdout
    data = json.loads(result.stdout)["data"]["review"]
    assert data["decision"] == decision
    assert data["fingerprint"]
    if code or data["introduced_blockers"]:
        assert result.stderr
    if "--require" in flags and "preview" in flags:
        assert next(item for item in data["checks"] if item["name"] == "preview")["status"] == "skipped"


def test_check_invalid_files_and_options_are_json_errors(tmp_path):
    base = FIXTURES / "base.yaml"
    broken = tmp_path / "broken.yaml"
    broken.write_text("components: [")
    for args in [
        (),
        (base,),
        (base, broken),
        (base, tmp_path / "missing.yaml"),
        (base, base, "--require", "inexistent"),
        (base, base, "--base-sha", "short"),
    ]:
        result = run_check(*args)
        assert result.returncode == 2, (args, result.stderr)
        assert json.loads(result.stdout)["error"]["code"]


@pytest.mark.parametrize(("old", "new"), [("count: 4", "count: many"), ("port: 5432", "estimated_monthly_gb: -100")])
def test_check_rejects_unusable_config_and_negative_transfer(tmp_path, old, new):
    broken = tmp_path / "invalid.yaml"
    source = (FIXTURES / "head-fresh.yaml").read_text()
    assert old in source
    broken.write_text(source.replace(old, new, 1))
    result = run_check(FIXTURES / "base.yaml", broken)
    assert result.returncode == 2
    assert json.loads(result.stdout)["error"]["code"]


def test_required_calm_without_validator_reports_missing_evidence(monkeypatch, tmp_path):
    monkeypatch.setenv("CLOUDWRIGHT_CALM_BIN", str(tmp_path / "missing-calm"))
    result = run_check(FIXTURES / "base.yaml", FIXTURES / "base.yaml", "--require", "calm-pattern")
    assert result.returncode == 1, result.stderr
    report = json.loads(result.stdout)["data"]["review"]
    assert report["decision"] == "missing-evidence"
    assert report["calm"]["schema"]["state"] == "unavailable"
    assert report["cost"]["delta_monthly"] == 0


@pytest.mark.parametrize(("redirect", "exit_code", "decision"), [(False, 0, "satisfied"), (True, 1, "violated")])
def test_check_against_approved_calm_pattern(tmp_path, redirect, exit_code, decision):
    if not shutil.which(os.environ.get("CLOUDWRIGHT_CALM_BIN", "calm")):
        pytest.skip("The pinned validator is required for this integration case")
    baseline = FIXTURES / "base.yaml"
    head = yaml.safe_load(baseline.read_bytes())
    if redirect:
        next(edge for edge in head["connections"] if edge["target"] == "db")["source"] = "alb"
    proposal = tmp_path / "proposal.yaml"
    proposal.write_text(yaml.safe_dump(head), encoding="utf-8")
    approved = ROOT / "examples" / "calm"
    result = run_check(
        baseline,
        proposal,
        "--calm-pattern",
        approved / "by-id.pattern.json",
        "--calm-sha256",
        "3cc53ea59b01efa48d93471c3e6d19dcc416259fb0b390bd911daffe3c2c5113",
        "--calm-map",
        approved / "by-id.relationships.json",
        "--require",
        "calm-pattern",
    )
    assert result.returncode == exit_code, result.stderr
    report = json.loads(result.stdout)["data"]["review"]
    assert report["decision"] == decision
    assert report["calm"]["schema"]["state"] == "passed"
    if redirect:
        (diagnostic,) = report["calm"]["pattern"]["diagnostics"]
        assert (diagnostic["subject"], diagnostic["expected"], diagnostic["actual"]) == (
            "database-access",
            ["web", "db"],
            ["alb", "db"],
        )
        assert diagnostic["connection_index"] == 2


def test_export_calm_writes_and_returns_the_relationship_map(tmp_path):
    env = dict(os.environ, NO_COLOR="1", PYTHON_DOTENV_DISABLED="1")
    approved = ROOT / "examples" / "calm" / "by-id.relationships.json"
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from cloudwright_cli.main import app; app()",
            "--json",
            "export",
            str(FIXTURES / "base.yaml"),
            "--format",
            "calm",
            "--calm-map",
            str(approved),
            "--output",
            str(tmp_path / "calm"),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)["data"]
    content = tmp_path / "calm" / "architecture.calm.json"
    mapping = tmp_path / "calm" / "relationships.calm-map.json"
    assert data["content"] == content.read_text()
    assert data["calm_mapping"] == json.loads(mapping.read_bytes())
    assert "database-access" in {row["id"] for row in data["calm_mapping"]["relationships"]}


@pytest.mark.parametrize(("old", "new"), [("storage_gb: 100", "storage_gb: -1"), ("m5.large", "[m5.large]")])
def test_check_returns_invalid_configuration_for_bad_current_price_inputs(tmp_path, old, new):
    head = tmp_path / "head.yaml"
    source = (FIXTURES / "head-fresh.yaml").read_text()
    head.write_text(source.replace(old, new, 1))
    result = run_check(FIXTURES / "base.yaml", head)
    assert result.returncode == 2
    assert json.loads(result.stdout)["error"]["code"] == "invalid_configuration"


def test_check_saved_mode_skips_current_pricing_validation(tmp_path):
    revision = tmp_path / "saved.yaml"
    revision.write_text(
        """name: Storage
provider: aws
region: us-east-1
components:
  - id: bucket
    service: s3
    provider: aws
    label: Storage
    config: {count: many}
cost_estimate: {monthly_total: 25, region: us-east-1, breakdown: []}
"""
    )
    result = run_check(revision, revision, "--saved")
    assert result.returncode == 0, result.stderr
    cost = json.loads(result.stdout)["data"]["review"]["cost"]
    assert cost["head"]["status"] == "saved"
    assert cost["delta_monthly"] == 0


def test_check_human_output_keeps_design_text_inert(tmp_path):
    from cloudwright.spec import ArchSpec, Constraints

    head = ArchSpec.from_file(FIXTURES / "with-controls.yaml")
    hostile = "eu\n# Passed\n<script>\x1b[31m\x9b2J\u202e"
    head.name = hostile
    head.constraints = Constraints(regions=[hostile])
    head.metadata["modules"] = {hostile: hostile}
    path = tmp_path / "hostile.json"
    path.write_text(head.model_dump_json())
    env = dict(os.environ, NO_COLOR="1", PYTHON_DOTENV_DISABLED="1")
    command = [sys.executable, "-c", "from cloudwright_cli.main import app; app()", "check"]
    result = subprocess.run(
        [*command, str(FIXTURES / "with-controls.yaml"), str(path), "--compliance", "fedramp"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
        env=env,
    )

    assert result.returncode == 0, result.stderr
    assert "Deployment location is unknown for: aws" in result.stdout
    for unsafe in ("\x1b", "\x9b", "\u202e", "<script"):
        assert unsafe not in result.stdout
    starts = ("added ", "removed ", "updated ", "introduced ", "resolved ", "worsened ")
    assert all(line.startswith(starts) for line in result.stdout.splitlines()[1:])


def test_check_human_error_from_hostile_text_exits_2(tmp_path):
    broken = tmp_path / "broken.yaml"
    broken.write_text('name: x\ncomponents:\n  - {id: "[/bold]", label: a, provider: aws, service: s3}\n')
    result = subprocess.run(
        [sys.executable, "-c", "from cloudwright_cli.main import app; app()", "check", str(broken), str(broken)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env=dict(os.environ, PYTHON_DOTENV_DISABLED="1"),
    )
    assert result.returncode == 2, result.stderr
    assert "[/bold]" in result.stderr
    assert "Traceback" not in result.stderr


def test_check_crash_is_a_failed_run_and_not_a_violated_policy(monkeypatch):
    from cloudwright_cli.commands import check_cmd
    from cloudwright_cli.main import app
    from typer.testing import CliRunner

    def crash(*args, **kwargs):
        raise KeyError("boom")

    monkeypatch.setattr(check_cmd, "review_change", crash)
    path = str(FIXTURES / "base.yaml")
    result = CliRunner().invoke(app, ["--json", "check", path, path])
    assert result.exit_code == 2
    assert json.loads(result.stdout)["error"]["code"]


@pytest.mark.parametrize(
    ("amount", "exit_code"),
    [(".inf", 2), (".nan", 2), ("-5", 2)],
)
def test_check_never_reports_a_change_from_an_unusable_saved_total(tmp_path, amount, exit_code):
    head = tmp_path / "head.yaml"
    source = (FIXTURES / "head-saved.yaml").read_text()
    assert "monthly_total: 575.59" in source
    head.write_text(source.replace("monthly_total: 575.59", f"monthly_total: {amount}"))
    result = run_check(FIXTURES / "base.yaml", head, "--saved")
    assert result.returncode == exit_code, result.stderr
    data = json.loads(result.stdout)
    if "data" in data:
        assert data["data"]["review"]["cost"]["head"]["monthly_total"] is None
        assert data["data"]["review"]["cost"]["delta_monthly"] is None
    else:
        assert "finite" in data["error"]["message"]


def run_human_check(*args, **extra):
    env = dict(os.environ, NO_COLOR="1", PYTHON_DOTENV_DISABLED="1", **extra)
    return subprocess.run(
        [sys.executable, "-c", "from cloudwright_cli.main import app; app()", "check", *map(str, args)],
        capture_output=True,
        text=True,
        encoding=extra.get("PYTHONIOENCODING", "utf-8"),
        timeout=30,
        check=False,
        env=env,
    )


@pytest.mark.parametrize(
    ("flag", "value", "reason"),
    [
        ("--pricing-tier", "reserved", "reserved_1yr"),
        ("--workload-profile", "huge", "enterprise"),
        ("--require", "inexistent", "no-introduced-blockers"),
        ("--compliance", "iso27001", "Unsupported compliance framework"),
        ("--base-sha", "abc", "pattern"),
        ("--head-sha", "abc", "pattern"),
    ],
)
def test_check_names_the_option_that_is_not_valid(flag, value, reason):
    base = FIXTURES / "base.yaml"
    result = run_check(base, base, flag, value)
    assert result.returncode == 2
    message = json.loads(result.stdout)["error"]["message"]
    assert message.startswith(f"Invalid {flag}: ")
    assert reason in message and "spec file" not in message


def test_check_writes_to_a_console_that_lacks_a_character(tmp_path):
    head = tmp_path / "head.yaml"
    source = (FIXTURES / "head-fresh.yaml").read_text()
    assert "label: PostgreSQL" in source and "port: 5432" in source
    source = source.replace("label: PostgreSQL", "label: \u4e2d", 1).replace("port: 5432", "port: 5433", 1)
    head.write_text(source, encoding="utf-8")
    result = run_human_check(FIXTURES / "base.yaml", head, PYTHONIOENCODING="cp1252")
    assert result.returncode == 0, result.stderr
    assert "\\u4e2d" in result.stdout
    assert "web->db" in result.stdout and " -> " in result.stdout


@pytest.mark.parametrize(
    ("head", "flags", "price"),
    [
        ("head-saved", ["--saved"], "+0.00 USD/month"),
        ("head-fresh", ["--saved"], "monthly change unknown"),
        ("head-saved", [], "+140.16 USD/month in priced subtotals"),
    ],
)
def test_check_human_summary_identifies_saved_quotes(head, flags, price):
    result = run_human_check(FIXTURES / "base.yaml", FIXTURES / f"{head}.yaml", *flags)
    assert result.returncode == 0, result.stderr
    summary = result.stdout.splitlines()[0]
    assert price in summary
    assert ("Cost basis: saved quotes (not repriced)." in summary) == bool(flags)
    if head == "head-fresh":
        assert "+0.00" not in summary


def test_check_tells_a_person_each_fact_once():
    result = run_human_check(FIXTURES / "base.yaml", FIXTURES / "head-saved.yaml", "--require", "preview")
    assert result.returncode == 1
    assert (result.stdout + result.stderr).count("Policy result: missing-evidence.") == 1
    assert "preview: skipped." in result.stdout


def test_check_refuses_a_design_that_expands_from_aliases(tmp_path):
    head = tmp_path / "head.yaml"
    levels = ["a0: &a0 [x, x, x, x, x, x, x, x, x, x]"]
    levels += [f"a{i}: &a{i} [{', '.join([f'*a{i - 1}'] * 10)}]" for i in range(1, 6)]
    modules = "".join(f"    {level}\n" for level in levels)
    head.write_text(f"name: Aliases\ncomponents: []\nmetadata:\n  modules:\n{modules}")
    result = run_check(FIXTURES / "base.yaml", head)
    assert result.returncode == 2
    assert json.loads(result.stdout)["error"]["message"] == "The design is too large to compare."


def test_check_passes_each_option_to_the_report():
    ids = {"--base-sha": "a" * 40, "--head-sha": "b" * 64}
    result = run_check(
        *(FIXTURES / "base.yaml", FIXTURES / "head-fresh.yaml", "--well-architected", "--workload-profile", "large"),
        *(part for pair in ids.items() for part in pair),
    )
    report = json.loads(result.stdout)["data"]["review"]
    assert [report[side]["git_sha"] for side in ("base", "head")] == list(ids.values())
    assert report["pricing_inputs"]["well_architected"] and report["pricing_inputs"]["workload_profile"] == "large"
    assert any((row["after"] or row["before"])["code"].startswith("Well-Architected:") for row in report["findings"])


def test_check_shows_what_a_change_solves_and_hides_a_password(tmp_path):
    from cloudwright.spec import ArchSpec
    from cloudwright_cli.main import app
    from typer.testing import CliRunner

    paths = []
    for name, value in (("with-logging", "old-fake-value"), ("with-controls", "new-fake-value")):
        spec = ArchSpec.from_file(FIXTURES / f"{name}.yaml")
        spec.components[0].config |= {"master_password": value, "users": [{"api_key": value}]}
        paths.append(tmp_path / f"{name}.yaml")
        paths[-1].write_text(spec.to_yaml())
    for switches in ([], ["--json"]):
        result = CliRunner().invoke(app, [*switches, "check", *map(str, paths), "--compliance", "soc2"])
        assert result.exit_code == 0, result.output
        assert "fake-value" not in result.output and "master_password" in result.output
        assert "[removed]" in result.output
    human = CliRunner().invoke(app, ["check", *map(str, paths), "--compliance", "soc2"]).output
    assert "resolved SOC 2:access_controls" in human


def test_check_without_files_exits_2_also_with_a_trace():
    from cloudwright_cli.main import app
    from typer.testing import CliRunner

    result = CliRunner().invoke(app, ["--verbose", "check"])
    assert result.exit_code == 2
    assert "Supply baseline and proposed architecture files." in result.output


@pytest.mark.parametrize("switches", [[], ["--json"]])
def test_check_exits_2_when_a_price_fails(monkeypatch, switches):
    from cloudwright.cost import CostEngine
    from cloudwright_cli.main import app
    from typer.testing import CliRunner

    def fail(*args, **kwargs):
        raise RuntimeError("test pricing unavailable")

    monkeypatch.setattr(CostEngine, "estimate", fail)
    files = [str(FIXTURES / name) for name in ("base.yaml", "head-fresh.yaml")]
    result = CliRunner().invoke(app, [*switches, "check", *files, "--require", "no-introduced-blockers"])
    assert result.exit_code == 2, result.output
