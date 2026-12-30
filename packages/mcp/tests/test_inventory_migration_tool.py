from __future__ import annotations

import json
from pathlib import Path

import yaml
from cloudwright.importer.inventory import InventoryMigrationInput
from cloudwright.migration import MigrationPlanner

ROOT = Path(__file__).resolve().parents[3]
DATA = ROOT / "packages/core/tests/fixtures/inventory"
PROJECT = ROOT / "examples/migrations/manufacturing-erp-project.yaml"


def test_inventory_mcp_returns_same_draft_and_ordered_plan(register_tools):
    from cloudwright_mcp.tools import migration

    tools = register_tools(migration)
    inventory = json.loads((DATA / "timed-estate.json").read_text())
    project = yaml.safe_load(PROJECT.read_text())
    observed_at = inventory["snapshots"][0]["at"]
    review = yaml.safe_load((DATA / "reviewed.yaml").read_text())
    draft = tools["import_migration_inventory"](inventory, project, observed_at)
    assert draft["intake"]["pending_dependencies"]

    reviewed = tools["import_migration_inventory"](inventory, project, observed_at, review)
    expected = InventoryMigrationInput(
        inventory=inventory, project=project, observed_at=observed_at, review=review
    ).build()
    assert reviewed == expected.as_dict()
    assert tools["plan_migration"](reviewed["project"]) == MigrationPlanner().plan(expected.project).as_dict()
    inventory["snapshots"][0]["resources"].reverse()
    assert tools["import_migration_inventory"](inventory, project, observed_at, review) == reviewed


def test_inventory_mcp_keeps_reasons_for_stale_review_and_dependency_cycle(register_tools):
    from cloudwright_mcp.tools import migration

    tools = register_tools(migration)
    load = tools["import_migration_inventory"]
    inventory = json.loads((DATA / "timed-estate.json").read_text())
    project = yaml.safe_load(PROJECT.read_text())
    review = yaml.safe_load((DATA / "reviewed.yaml").read_text())
    assert load(inventory, project, inventory["snapshots"][1]["at"], review)["error"] == (
        "Inventory review refers to a different snapshot."
    )
    inventory["dependencies"].append({"source": "db-01", "target": "frontend-01", "origin": "measured"})
    observed_at = inventory["snapshots"][0]["at"]
    unreviewed = load(inventory, project, observed_at)
    review["inventory_digest"] = unreviewed["intake"]["snapshot_digest"]
    cyclic = load(inventory, project, observed_at, review)
    result = tools["plan_migration"](cyclic["project"])
    assert "dependency cycle" in result["error"]
