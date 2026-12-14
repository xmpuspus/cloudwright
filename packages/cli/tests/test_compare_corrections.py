"""Exercise correction ranking through the installed CLI entry point."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from cloudwright_cli.main import app
from typer.testing import CliRunner

FIXTURES = Path(__file__).resolve().parents[3] / "examples/change-review"


def _run(*args):
    env = dict(os.environ, PYTHON_DOTENV_DISABLED="1", NO_COLOR="1")
    env.pop("ANTHROPIC_API_KEY", None)
    env.pop("OPENAI_API_KEY", None)
    return subprocess.run(
        [sys.executable, "-c", "from cloudwright_cli.main import app; app()", "--json", "compare", *map(str, args)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )


@pytest.mark.parametrize(("demand", "outcome"), [(2, "eligible"), (4, "no_eligible_candidates")])
def test_compare_corrections_applies_explicit_demand_and_transfer_scope(demand, outcome):
    result = _run(
        FIXTURES / "head-saved.yaml",
        "--corrections",
        "--baseline",
        FIXTURES / "base.yaml",
        "--budget",
        "600",
        "--minimum-count",
        f"web={demand}",
        "--assume-zero-transfer",
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)["data"]["comparison"]
    assert (report["mode"], report["status"]) == ("corrections", outcome)
    assert report["current"]["monthly_total"] == 715.75
    (row,) = report["candidates"]
    assert row["monthly_total"] == 575.59
    assert row["delta_monthly"] == -140.16
    assert row["assumed_zero_connections"] == [0, 1, 2]
    if demand == 2:
        assert report["preferred_id"] == row["id"]
    else:
        assert report["preferred_id"] is None
        assert row["rejected_because"][0]["code"] == "demand_below_floor"


def test_compare_accepts_an_edited_candidate_file_for_a_fresh_check():
    result = _run(
        FIXTURES / "head-fresh.yaml",
        "--corrections",
        "--candidate",
        FIXTURES / "base.yaml",
        "--budget",
        "600",
        "--minimum-count",
        "web=2",
        "--assume-zero-transfer",
    )
    assert result.returncode == 0, result.stderr
    candidates = json.loads(result.stdout)["data"]["comparison"]["candidates"]
    edited = next(row for row in candidates if row["id"] == "edited:base")
    assert (edited["status"], edited["monthly_total"]) == ("eligible", 575.59)


def test_compare_rejects_invalid_or_mixed_correction_options():
    for args in [
        ("--corrections", "--minimum-count", "web=two"),
        ("--corrections", "--providers", "gcp"),
        ("--providers", "gcp", "--budget", "600"),
    ]:
        result = _run(FIXTURES / "base.yaml", *args)
        assert result.returncode == 2
        assert json.loads(result.stdout)["error"]["code"]


def test_provider_comparison_keeps_its_previous_envelope(monkeypatch):
    from cloudwright_cli.commands import compare

    class OfflineArchitect:
        def compare(self, spec, targets):
            assert spec.provider == "aws"
            assert targets == ["gcp"]
            return []

    monkeypatch.setattr(compare, "Architect", OfflineArchitect)
    result = CliRunner().invoke(app, ["--json", "compare", str(FIXTURES / "base.yaml"), "--providers", "gcp"])
    assert result.exit_code == 0, result.output
    comparison = json.loads(result.stdout)["data"]["comparison"]
    assert set(comparison) == {"baseline", "providers"}
    assert comparison["baseline"] == "aws"
