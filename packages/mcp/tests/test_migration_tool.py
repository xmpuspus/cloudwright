from __future__ import annotations

from pathlib import Path

import pytest
from cloudwright.migration import EvidenceInput, MigrationProject
from cloudwright.migration.demo import load_demo


class TestMigrationTools:
    def test_plan_migration_returns_the_core_assessment(self, register_tools):
        import cloudwright_mcp.tools.migration as mod

        project, _ = load_demo()
        tools = register_tools(mod)

        result = tools["plan_migration"](project_json=project.as_dict())

        assert result["transition"]["complete"] is True
        assert len(result["transition"]["waves"]) == 5
        assert len(result["assurance"]["criteria"]) == 22

    def test_verify_migration_rebuilds_gates_and_closes_with_complete_evidence(self, register_tools):
        import cloudwright_mcp.tools.migration as mod

        project, evidence = load_demo()
        tools = register_tools(mod)

        result = tools["verify_migration"](
            project_json=project.as_dict(),
            evidence_json=evidence.as_dict(),
        )

        assert result["closed"] is True
        assert result["passed"] == 22

    def test_verify_migration_keeps_missing_blocking_evidence_visible(self, register_tools):
        import cloudwright_mcp.tools.migration as mod

        project, evidence = load_demo()
        evidence.observations = [
            item for item in evidence.observations if item.criterion_id != "subscriber-record-parity"
        ]
        tools = register_tools(mod)

        result = tools["verify_migration"](
            project_json=project.as_dict(),
            evidence_json=evidence.as_dict(),
        )

        assert result["closed"] is False
        assert result["passed"] == 21
        assert result["blocking_failures"] == 1

    def test_manufacturing_pair_matches_plan_and_evidence(self, register_tools):
        import cloudwright_mcp.tools.migration as mod

        examples = Path(__file__).resolve().parents[3] / "examples" / "migrations"
        project = MigrationProject.from_file(examples / "manufacturing-erp-project.yaml")
        evidence = EvidenceInput.from_file(examples / "manufacturing-erp-evidence.yaml")
        tools = register_tools(mod)
        plan = tools["plan_migration"](project_json=project.as_dict())
        verified = tools["verify_migration"](project_json=project.as_dict(), evidence_json=evidence.as_dict())
        assert [wave["order"] for wave in plan["transition"]["waves"]] == [1, 2, 3]
        assert verified["assessment_id"] == plan["assessment_id"] == evidence.assessment_id
        assert verified["closed"] and verified["passed"] == 3

    def test_invalid_project_returns_error_instead_of_raising(self, register_tools):
        import cloudwright_mcp.tools.migration as mod

        tools = register_tools(mod)

        result = tools["plan_migration"](project_json={})

        assert "error" in result

    def test_plan_migration_rejects_more_than_200_source_assets(self, register_tools):
        import cloudwright_mcp.tools.migration as mod

        project = {
            "name": "Oversized move",
            "estate": {
                "name": "Current",
                "assets": [
                    {"id": f"asset-{index}", "name": f"Asset {index}", "kind": "application"} for index in range(201)
                ],
            },
            "target": {
                "name": "Target",
                "mappings": [{"source_asset_id": f"asset-{index}", "disposition": "retain"} for index in range(201)],
            },
        }
        tools = register_tools(mod)

        result = tools["plan_migration"](project_json=project)

        assert result["error"] == "Migration has 201 source assets; max allowed is 200"

    def test_plan_migration_rejects_unbounded_scalar_text(self, register_tools):
        import cloudwright_mcp.tools.migration as mod
        from cloudwright.migration.limits import MAX_MIGRATION_TEXT_CHARACTERS

        project, _ = load_demo()
        project_json = project.as_dict()
        project_json["metadata"]["note"] = "x" * (MAX_MIGRATION_TEXT_CHARACTERS + 1)
        tools = register_tools(mod)

        result = tools["plan_migration"](project_json=project_json)

        assert "error" in result
        assert "text characters" in result["error"]

    def test_plan_migration_rejects_unbounded_pack_override(self, register_tools):
        import cloudwright_mcp.tools.migration as mod
        from cloudwright.migration.limits import MAX_MIGRATION_TEXT_CHARACTERS

        project, _ = load_demo()
        tools = register_tools(mod)

        result = tools["plan_migration"](
            project_json=project.as_dict(),
            pack="x" * (MAX_MIGRATION_TEXT_CHARACTERS + 1),
        )

        assert "error" in result
        assert "text characters" in result["error"]

    def test_plan_migration_propagates_unexpected_runtime_failures(self, register_tools, monkeypatch):
        import cloudwright_mcp.tools.migration as mod
        from cloudwright.migration import MigrationPlanner

        project, _ = load_demo()
        tools = register_tools(mod)

        def fail_plan(*args, **kwargs):
            raise OSError("pack resource is unreadable")

        monkeypatch.setattr(MigrationPlanner, "plan", fail_plan)

        with pytest.raises(OSError, match="pack resource is unreadable"):
            tools["plan_migration"](project_json=project.as_dict())

    def test_verify_migration_propagates_unexpected_runtime_failures(self, register_tools, monkeypatch):
        import cloudwright_mcp.tools.migration as mod
        from cloudwright.migration import MigrationPlanner

        project, evidence = load_demo()
        tools = register_tools(mod)

        def fail_plan(*args, **kwargs):
            raise OSError("pack resource is unreadable")

        monkeypatch.setattr(MigrationPlanner, "plan", fail_plan)

        with pytest.raises(OSError, match="pack resource is unreadable"):
            tools["verify_migration"](
                project_json=project.as_dict(),
                evidence_json=evidence.as_dict(),
            )


def test_migration_group_is_registered_by_the_server():
    from cloudwright_mcp.server import _GROUPS

    assert "migration" in _GROUPS
