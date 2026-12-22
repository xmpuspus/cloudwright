from __future__ import annotations

import subprocess
from unittest import mock

import pytest
from cloudwright.spec import ArchSpec, Component


@pytest.fixture(autouse=True)
def _local_planner_settings(monkeypatch):
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    for setting in ("CLOUDWRIGHT_TF_BINARY", "CLOUDWRIGHT_TF_MIRROR", "CLOUDWRIGHT_TF_LOCK_FILE"):
        monkeypatch.delenv(setting, raising=False)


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
    def test_module_declarations_stop_before_export(self, register_tools, run_plan):
        import cloudwright_mcp.tools.plan as mod

        spec = _spec_dict()
        spec["metadata"] = {
            "modules": {
                "instances": {
                    "fixture": {
                        "approved": True,
                        "component_ids": ["db"],
                        "expected_component_count": 1,
                        "terraform": {"source": "./local-module"},
                    }
                }
            }
        }
        with mock.patch("cloudwright.planner._terraform_binary") as executable:
            result = register_tools(mod)["plan_infrastructure"](spec_json=spec, run_plan=run_plan)

        executable.assert_not_called()
        assert result == {"error": "Terraform module declarations require planning from a trusted local file."}

    @pytest.mark.parametrize("seconds", [0, -1, 181, 86_400])
    def test_timeout_is_bounded_before_calling_the_planner(self, register_tools, seconds):
        import cloudwright_mcp.tools.plan as mod

        tool = register_tools(mod)["plan_infrastructure"]
        with mock.patch("cloudwright.planner.plan") as plan:
            reply = tool(spec_json=_spec_dict(), timeout=seconds)
        assert reply == {"error": "Timeout must be between 1 and 180 seconds."}
        plan.assert_not_called()

    @pytest.mark.asyncio
    async def test_registered_timeout_schema_matches_handler_limits(self):
        from cloudwright_mcp.tools import plan
        from mcp.server.fastmcp import FastMCP

        server = FastMCP("plan-test")
        plan.register(server)
        tool = next(tool for tool in await server.list_tools() if tool.name == "plan_infrastructure")
        timeout = tool.inputSchema["properties"]["timeout"]
        assert timeout["minimum"] == 1
        assert timeout["maximum"] == 180

    @pytest.mark.asyncio
    async def test_discovery_explains_plan_limits_and_outcome_fields(self):
        from cloudwright_mcp.tools import plan
        from mcp.server.fastmcp import FastMCP

        server = FastMCP("plan-discovery")
        plan.register(server)
        tool = next(tool for tool in await server.list_tools() if tool.name == "plan_infrastructure")
        properties = tool.inputSchema["properties"]
        assert "validation or preview" in properties["spec_json"]["description"]
        assert properties["run_plan"]["default"] is False
        assert "Pulumi targets return unsupported" in properties["run_plan"]["description"]
        assert "can require provider credentials" in properties["run_plan"]["description"]

        description = " ".join(tool.description.split())
        assert "Validate or preview an export. Read-only." in description
        assert "Initialization can download providers" in description
        assert "module declarations require planning from a trusted local file" in description
        assert "`ok` reports success of the requested operation" in description
        assert "can read provider APIs and require credentials" in description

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

        def runner(cmd, cwd, timeout, env):
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with (
            mock.patch("cloudwright.planner._terraform_binary", return_value=("/fake/terraform", "terraform")),
            mock.patch("cloudwright.planner._run", side_effect=runner) as run,
        ):
            result = fns["plan_infrastructure"](spec_json=_spec_dict())

        assert result["ok"] and result["validated"] and not result["plan_ran"]
        assert result["preview"]["reason"] == "validate_only"
        assert [call.args[0][1] for call in run.call_args_list] == ["init", "validate"]

    def test_failed_requested_preview_returns_both_states(self, register_tools):
        import cloudwright_mcp.tools.plan as mod

        def runner(cmd, cwd, timeout, env):
            if cmd[1] == "plan":
                return subprocess.CompletedProcess(cmd, 1, "", "Error: No value for required variable")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        fns = register_tools(mod)
        with (
            mock.patch("cloudwright.planner._terraform_binary", return_value=("/fake/terraform", "terraform")),
            mock.patch("cloudwright.planner._run", side_effect=runner),
        ):
            result = fns["plan_infrastructure"](spec_json=_spec_dict(), run_plan=True)

        assert not result["ok"] and result["validated"] and not result["plan_ran"]
        assert result["validation"]["status"] == "passed"
        assert result["preview"]["status"] == "blocked"
        assert result["preview"]["reason"] == "missing_variables"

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
