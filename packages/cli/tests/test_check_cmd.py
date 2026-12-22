"""Exercise machine-readable check output through the CLI entry point."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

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
    assert "Unauthorized region: eu # Passed" in result.stdout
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
