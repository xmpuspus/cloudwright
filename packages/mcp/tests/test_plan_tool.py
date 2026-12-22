from __future__ import annotations

import subprocess
from unittest import mock

import pytest
from cloudwright.spec import ArchSpec, Component


def _spec_dict() -> dict:
    spec = ArchSpec(
        name="PlanMcpTest",
        provider="aws",
        region="us-east-1",
        components=[
            Component(
                id="db",
                service="rds",
                provider="aws",
                label="DB",
                tier=3,
                config={"encryption": True, "backup": True, "multi_az": True},
            ),
        ],
    )
    return spec.model_dump(exclude_none=True)


class TestPlanInfrastructure:
    @pytest.mark.parametrize("run_plan", [True, False])
    def test_module_declarations_stop_before_terraform_starts(self, register_tools, run_plan):
        import cloudwright_mcp.tools.plan as mod

        spec = _spec_dict()
        module = {
            "approved": True,
            "component_ids": ["db"],
            "expected_component_count": 1,
            "terraform": {"source": "./local-module"},
        }
        spec["metadata"] = {"modules": {"instances": {"fixture": module}}}
        with mock.patch("cloudwright.planner._terraform_binary") as executable:
            result = register_tools(mod)["plan_infrastructure"](spec_json=spec, run_plan=run_plan)

        executable.assert_not_called()
        assert result == {"error": "Terraform module declarations require planning from a trusted local file."}

    @pytest.mark.parametrize("target", ["pulumi-python", "pulumi-ts"])
    def test_a_default_request_never_runs_a_pulumi_program(self, register_tools, target):
        import cloudwright_mcp.tools.plan as mod

        with (
            mock.patch("cloudwright.planner.shutil.which", return_value="/fake/pulumi"),
            mock.patch("cloudwright.planner._run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run,
        ):
            tool = register_tools(mod)["plan_infrastructure"]
            result = tool(spec_json=_spec_dict(), target=target)
            run.assert_not_called()
            assert result["available"] and not result["ok"] and not result["plan_ran"]
            assert tool(spec_json=_spec_dict(), target=target, run_plan=True)["plan_ran"]

    def test_an_incompatible_core_returns_an_error(self, monkeypatch, register_tools):
        import cloudwright_mcp.tools.plan as mod

        monkeypatch.delattr("cloudwright.planner.plan_untrusted")
        result = register_tools(mod)["plan_infrastructure"](spec_json=_spec_dict())
        assert result == {"error": "Upgrade Cloudwright core to use infrastructure preview."}

    def test_missing_binary_returns_structured_not_available(self, register_tools):
        import cloudwright_mcp.tools.plan as mod

        fns = register_tools(mod)
        with mock.patch("cloudwright.planner.shutil.which", return_value=None):
            result = fns["plan_infrastructure"](spec_json=_spec_dict())

        assert result["available"] is False
        assert result["ok"] is False
        assert "error" not in result  # structured skip, not an exception

    def test_default_is_validate_only_never_plan(self, register_tools):
        """MCP boundary: run_plan defaults to False, unlike the CLI."""
        import cloudwright_mcp.tools.plan as mod

        fns = register_tools(mod)
        with mock.patch("cloudwright.planner.shutil.which", return_value=None):
            result = fns["plan_infrastructure"](spec_json=_spec_dict())

        assert result["plan_ran"] is False

    def test_invalid_spec_returns_error_dict_not_exception(self, register_tools):
        import cloudwright_mcp.tools.plan as mod

        fns = register_tools(mod)
        result = fns["plan_infrastructure"](spec_json={"components": [{"id": "1bad"}]})

        assert "error" in result

    def test_empty_spec_returns_error_dict_not_exception(self, register_tools):
        import cloudwright_mcp.tools.plan as mod

        fns = register_tools(mod)
        result = fns["plan_infrastructure"](spec_json={})

        assert "error" in result

    def test_unknown_target_returns_error_dict_not_exception(self, register_tools):
        import cloudwright_mcp.tools.plan as mod

        fns = register_tools(mod)
        result = fns["plan_infrastructure"](spec_json=_spec_dict(), target="bogus-target")

        assert "error" in result

    def test_works_with_no_api_key_set(self, monkeypatch, register_tools):
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        import cloudwright_mcp.tools.plan as mod

        fns = register_tools(mod)
        with mock.patch("cloudwright.planner.shutil.which", return_value=None):
            result = fns["plan_infrastructure"](spec_json=_spec_dict())

        assert "error" not in result
