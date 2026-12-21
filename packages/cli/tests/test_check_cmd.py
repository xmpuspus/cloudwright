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
        (base,),
        (base, broken),
        (base, tmp_path / "missing.yaml"),
        (base, base, "--require", "inexistent"),
        (base, base, "--base-sha", "short"),
    ]:
        result = run_check(*args)
        assert result.returncode == 2, (args, result.stderr)
        assert json.loads(result.stdout)["error"]["code"]


@pytest.mark.parametrize(("old", "new"), [("count: 4", "count: null"), ("port: 5432", "estimated_monthly_gb: -100")])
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
    config: {count: null}
cost_estimate: {monthly_total: 25, region: us-east-1, breakdown: []}
"""
    )
    result = run_check(revision, revision, "--saved")
    assert result.returncode == 0, result.stderr
    cost = json.loads(result.stdout)["data"]["review"]["cost"]
    assert cost["head"]["status"] == "saved"
    assert cost["delta_monthly"] == 0
