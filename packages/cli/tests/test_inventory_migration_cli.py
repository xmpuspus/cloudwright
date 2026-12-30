from __future__ import annotations

import json
from pathlib import Path

import yaml
from cloudwright.importer.inventory import InventoryMigrationInput
from cloudwright.migration import MigrationPlanner
from cloudwright_cli.main import app
from typer.testing import CliRunner

ROOT = Path(__file__).resolve().parents[3]
DATA = ROOT / "packages/core/tests/fixtures/inventory"
PROJECT = ROOT / "examples/migrations/manufacturing-erp-project.yaml"
SNAPSHOT = "2026-11-01T00:00:00Z"


def test_migrate_inventory_exposes_inference_and_round_trips_review_to_plan(tmp_path):
    runner = CliRunner()
    args = ["migrate", "inventory", str(DATA / "timed-estate.json"), str(PROJECT), "--observed-at", SNAPSHOT]
    draft = runner.invoke(app, ["--json", *args])
    assert draft.exit_code == 0, draft.output
    original = json.loads(draft.stdout)["data"]
    (edge,) = original["intake"]["dependencies"]
    assert (edge["source"], edge["target"], edge["origin"], edge["decision"]) == (
        "frontend-01",
        "db-01",
        "inferred",
        None,
    )
    assert original["intake"]["unmapped_assets"] == ["db-01", "frontend-01", "frontend-02"]
    output = tmp_path / "reviewed-project.yaml"
    reviewed = runner.invoke(app, ["--json", *args, "--review", str(DATA / "reviewed.yaml"), "-o", str(output)])
    assert reviewed.exit_code == 0, reviewed.output
    intake = json.loads(reviewed.stdout)["data"]["intake"]
    assert intake["pending_dependencies"] == [] and intake["unmapped_assets"] == []
    result = runner.invoke(app, ["--json", "migrate", "plan", str(output)])
    assert result.exit_code == 0, result.output
    assessment = json.loads(result.stdout)["data"]["assessment"]
    reference = MigrationPlanner().plan(
        InventoryMigrationInput(
            inventory=json.loads((DATA / "timed-estate.json").read_text()),
            project=yaml.safe_load(PROJECT.read_text()),
            observed_at=SNAPSHOT,
            review=yaml.safe_load((DATA / "reviewed.yaml").read_text()),
        )
        .build()
        .project
    )
    assert assessment == reference.as_dict()
    assert [[entry["source_asset_id"] for entry in wave["actions"]] for wave in assessment["transition"]["waves"]] == [
        ["db-01"],
        ["frontend-01"],
    ]


def test_migrate_inventory_rejects_review_for_other_snapshot():
    result = CliRunner().invoke(
        app,
        [
            "--json",
            "migrate",
            "inventory",
            str(DATA / "timed-estate.json"),
            str(PROJECT),
            "--observed-at",
            "2026-11-02T00:00:00Z",
            "--review",
            str(DATA / "reviewed.yaml"),
        ],
    )
    assert result.exit_code != 0
    assert "Inventory review refers to a different snapshot" in result.output
