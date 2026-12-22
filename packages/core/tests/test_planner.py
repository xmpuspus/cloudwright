from __future__ import annotations

import re
import shutil
import subprocess
from unittest import mock

import pytest
from cloudwright.exporter.terraform import render
from cloudwright.planner import PlanResult, plan, plan_pulumi, plan_terraform, plan_untrusted
from cloudwright.spec import ArchSpec, Component


def _spec() -> ArchSpec:
    return ArchSpec(
        name="PlanTest",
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
            Component(
                id="store",
                service="s3",
                provider="aws",
                label="Store",
                tier=4,
                config={"encryption": True, "backup": True},
            ),
        ],
    )


def _module_instance(**changes) -> dict:
    return {
        "approved": True,
        "terraform": {"source": "./local-module"},
        "component_ids": ["db"],
        "expected_component_count": 1,
        **changes,
    }


def _spec_with_modules(modules) -> ArchSpec:
    spec = _spec()
    spec.metadata["modules"] = modules
    return spec


@pytest.mark.parametrize(
    "modules",
    [
        *(
            {"instances": {"fixture": _module_instance(**changes)}}
            for changes in ({"approved": False}, {"partial": True}, {"component_ids": ["removed"]}, {"terraform": {}})
        ),
        {"instances": None},
        [],
        None,
    ],
)
def test_module_metadata_that_adds_no_block_does_not_stop_an_untrusted_plan(modules):
    spec = _spec_with_modules(modules)
    assert not re.search("^module ", render(spec), flags=re.MULTILINE)
    with mock.patch("cloudwright.planner.plan_terraform") as run:
        plan_untrusted(spec, "terraform", run_plan=False, timeout=30)
    run.assert_called_once_with(spec, run_plan=False, timeout=30)


@pytest.mark.parametrize("target", ["terraform", "tf", " TF "])
@pytest.mark.parametrize("label", ["fixture", 2])
def test_a_module_block_stops_an_untrusted_plan_and_not_a_local_plan(label, target):
    spec = _spec_with_modules({"instances": {label: _module_instance()}})
    assert re.search("^module ", render(spec), flags=re.MULTILINE)
    with mock.patch("cloudwright.planner.plan_terraform") as run:
        with pytest.raises(ValueError, match="trusted local file"):
            plan_untrusted(spec, target, run_plan=False, timeout=30)
        run.assert_not_called()
        plan(spec, target)
        run.assert_called_once_with(spec, run_plan=True, timeout=180)


@pytest.mark.parametrize(
    ("target", "tool"),
    [
        ("pulumi", "pulumi-python"),
        (" Pulumi-Py ", "pulumi-python"),
        ("pulumi-python", "pulumi-python"),
        ("pulumi-ts", "pulumi-ts"),
        ("pulumi-typescript", "pulumi-ts"),
    ],
)
def test_an_untrusted_pulumi_program_runs_only_when_the_request_asks_for_a_preview(target, tool):
    with mock.patch("cloudwright.planner.shutil.which", return_value=None):
        assert not plan_untrusted(_spec(), target, run_plan=False, timeout=30).available
    with (
        mock.patch("cloudwright.planner.shutil.which", return_value="/fake/pulumi"),
        mock.patch("cloudwright.planner._run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run,
    ):
        result = plan_untrusted(_spec(), target, run_plan=False, timeout=30)
        run.assert_not_called()
        assert (result.tool, result.available, result.validated, result.plan_ran, result.ok) == (
            tool,
            True,
            False,
            False,
            False,
        )
        assert "Set run_plan to true" in result.messages[0]
        preview = plan_untrusted(_spec(), target, run_plan=True, timeout=30)
        assert (preview.tool, preview.plan_ran) == (tool, True)


def test_terraform_modules_accept_mixed_labels_and_ignore_entries_that_are_not_ids():
    output = render(
        _spec_with_modules(
            {
                "instances": {
                    "storage": _module_instance(component_ids=[{"id": "removed"}, "store"]),
                    2: _module_instance(),
                }
            }
        )
    )
    assert output.index('module "module_2"') < output.index('module "storage"')
    assert 'resource "aws_db_instance"' not in output
    assert 'resource "aws_s3_bucket"' not in output


class TestDispatch:
    def test_unknown_target_raises(self):
        with pytest.raises(ValueError, match="Unknown plan target"):
            plan(_spec(), target="bogus")

    def test_pulumi_missing_binary_graceful(self):
        with mock.patch("cloudwright.planner.shutil.which", return_value=None):
            r = plan_pulumi(_spec(), language="python")
        assert r.available is False
        assert r.ok is False
        assert "pulumi" in r.messages[0].lower()

    def test_terraform_missing_binary_graceful(self):
        with mock.patch("cloudwright.planner.shutil.which", return_value=None):
            r = plan_terraform(_spec())
        assert r.available is False
        assert r.validated is False
        assert "terraform" in r.messages[0].lower()


class TestTerraformPlanParsing:
    def _fake_run(self, *, init_rc=0, val_rc=0, plan_rc=0, plan_out=""):
        def _runner(cmd, cwd, timeout, env=None):
            sub = cmd[1]
            if sub == "init":
                return subprocess.CompletedProcess(cmd, init_rc, "", "")
            if sub == "validate":
                return subprocess.CompletedProcess(cmd, val_rc, "Success! valid.", "")
            if sub == "plan":
                return subprocess.CompletedProcess(cmd, plan_rc, plan_out, "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        return _runner

    def test_plan_summary_parsed(self):
        out = "Terraform will perform the following actions...\nPlan: 5 to add, 2 to change, 1 to destroy"
        with (
            mock.patch("cloudwright.planner.shutil.which", return_value="/usr/bin/terraform"),
            mock.patch("cloudwright.planner._run", side_effect=self._fake_run(plan_out=out)),
        ):
            r = plan_terraform(_spec())
        assert r.ok and r.validated and r.plan_ran
        assert r.summary == {"add": 5, "change": 2, "destroy": 1}

    def test_no_changes_parsed(self):
        with (
            mock.patch("cloudwright.planner.shutil.which", return_value="/usr/bin/terraform"),
            mock.patch(
                "cloudwright.planner._run",
                side_effect=self._fake_run(plan_out="No changes. Your infrastructure matches the configuration."),
            ),
        ):
            r = plan_terraform(_spec())
        assert r.summary == {"add": 0, "change": 0, "destroy": 0}

    def test_missing_credentials_still_deployable(self):
        err_out = "Error: No valid credential sources found for AWS Provider"
        with (
            mock.patch("cloudwright.planner.shutil.which", return_value="/usr/bin/terraform"),
            mock.patch("cloudwright.planner._run", side_effect=self._fake_run(plan_rc=1, plan_out=err_out)),
        ):
            r = plan_terraform(_spec())
        assert r.validated is True
        assert r.plan_ran is False
        assert r.ok is True  # validate proved deployability
        assert any("credential" in m.lower() for m in r.messages)

    def test_invalid_config_fails(self):
        with (
            mock.patch("cloudwright.planner.shutil.which", return_value="/usr/bin/terraform"),
            mock.patch("cloudwright.planner._run", side_effect=self._fake_run(val_rc=1)),
        ):
            r = plan_terraform(_spec())
        assert r.validated is False
        assert r.ok is False

    def test_init_invalid_config_is_classified(self):
        def _runner(cmd, cwd, timeout, env=None):
            if cmd[1] == "init":
                return subprocess.CompletedProcess(
                    cmd, 1, "", "Error: Argument definition required\n  on main.tf line 114"
                )
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with (
            mock.patch("cloudwright.planner.shutil.which", return_value="/usr/bin/terraform"),
            mock.patch("cloudwright.planner._run", side_effect=_runner),
        ):
            r = plan_terraform(_spec())
        assert r.validated is False and r.ok is False
        assert "generated configuration is invalid" in r.messages[0]
        assert "network" not in r.messages[0].lower()

    def test_init_network_failure_is_classified(self):
        def _runner(cmd, cwd, timeout, env=None):
            if cmd[1] == "init":
                return subprocess.CompletedProcess(cmd, 1, "", "Failed to install provider: dial tcp: timeout")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with (
            mock.patch("cloudwright.planner.shutil.which", return_value="/usr/bin/terraform"),
            mock.patch("cloudwright.planner._run", side_effect=_runner),
        ):
            r = plan_terraform(_spec())
        assert "network" in r.messages[0].lower()

    def test_no_plan_flag_skips_plan(self):
        with (
            mock.patch("cloudwright.planner.shutil.which", return_value="/usr/bin/terraform"),
            mock.patch("cloudwright.planner._run", side_effect=self._fake_run()),
        ):
            r = plan_terraform(_spec(), run_plan=False)
        assert r.validated is True
        assert r.plan_ran is False
        assert r.ok is True

    def test_result_serializes(self):
        r = PlanResult(tool="terraform", available=True, validated=True, plan_ran=False, ok=True)
        d = r.as_dict()
        assert d["tool"] == "terraform" and d["ok"] is True


@pytest.mark.skipif(shutil.which("terraform") is None, reason="terraform not installed")
class TestTerraformIntegration:
    def test_real_validate_passes_on_exported_spec(self):
        # Real terraform init+validate against the actual exported artifact.
        r = plan_terraform(_spec(), run_plan=False, timeout=180)
        assert r.available is True
        assert r.validated is True, r.output_tail
        assert r.ok is True
