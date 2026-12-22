from __future__ import annotations

import errno
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest
from cloudwright import planner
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


@pytest.fixture(autouse=True)
def _isolate_planner_configuration(monkeypatch):
    for variable in ("CLOUDWRIGHT_TF_BINARY", "CLOUDWRIGHT_TF_LOCK_FILE", "CLOUDWRIGHT_TF_MIRROR"):
        monkeypatch.delenv(variable, raising=False)


def test_disable_dotenv_keeps_project_credentials_out_of_tool_environment(monkeypatch, tmp_path):
    (tmp_path / ".env").write_text("TF_VAR_fixture=local-test-value\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    monkeypatch.delenv("TF_VAR_fixture", raising=False)
    assert "TF_VAR_fixture" not in planner._subprocess_env()


@pytest.mark.parametrize("target", ["terraform", "pulumi-ts"])
def test_settings_that_can_narrow_a_run_never_reach_the_tool(monkeypatch, tmp_path, target):
    unsafe = (
        *("TF_CLI_ARGS", "TF_CLI_ARGS_plan", "TF_CLI_ARGS_init", "TF_CLI_ARGS_validate", "TF_WORKSPACE"),
        *("TF_DATA_DIR", "TF_EXCLUDE", "TF_FUTURE_OPTION", "PULUMI_OPTION_TARGET", "PULUMI_OPTION_REMOTE"),
        *("PULUMI_STACK", "PULUMI_FUTURE_OPTION", "ANTHROPIC_API_KEY"),
    )
    safe = (
        *("TF_VAR_region", "TF_TOKEN_app_terraform_io", "TF_CLI_CONFIG_FILE", "TF_PLUGIN_CACHE_DIR", "AWS_PROFILE"),
        "PULUMI_CONFIG_PLANTEST_DBPASSWORD",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED", raising=False)
    for variable in (*unsafe, *safe):
        monkeypatch.delenv(variable, raising=False)
    for variable in unsafe[::2]:
        monkeypatch.setenv(variable, "-target=aws_s3_bucket.store")
    for variable in safe:
        monkeypatch.setenv(variable, "kept")
    (tmp_path / ".env").write_text("".join(f"{variable}=-target=aws_s3_bucket.store\n" for variable in unsafe))
    seen = []

    def runner(cmd, cwd, timeout, env):
        seen.append(env)
        return subprocess.CompletedProcess(cmd, 0, "Plan: 2 to add, 0 to change, 0 to destroy.", "")

    with (
        mock.patch("cloudwright.planner.shutil.which", side_effect=lambda tool: tool),
        mock.patch("cloudwright.planner._run", side_effect=runner),
    ):
        assert plan(_spec(), target).ok
    assert len(seen) >= 3
    for env in seen:
        assert not set(unsafe) & set(env)
        assert {variable: env.get(variable) for variable in safe} == dict.fromkeys(safe, "kept")


_REASON_WORDS = (
    "credentials",
    "AccessDenied",
    "unauthorized",
    "dial tcp",
    "no such host",
    "Unsupported argument",
    "No value for required variable",
    "Failed to load plugin schemas",
    "Missing required configuration variable",
    "registry.terraform.io/hashicorp/aws",
    "E401",
)


def test_tool_output_keeps_a_carriage_return_inside_a_line(tmp_path):
    code = "import sys; sys.stdout.buffer.write(b'      web\\rPlan: 9 to add, 0 to change, 0 to destroy.\\r')"
    _, output = planner._run_step("fixture", [sys.executable, "-c", code], str(tmp_path), 30, {}, exported="")
    assert "\rPlan: 9 to add" in output
    assert planner._PLAN_RESULT_RE.search(output) is None
    assert planner._PLAN_RESULT_RE.search(planner._process_text(b"\r\nPlan: 1 to add, 0 to change, 0 to destroy.\r\n"))


def test_word_wrap_does_not_turn_a_label_into_a_warning():
    output = "Error: AccessDenied for web\nWarning: old\n\ndial tcp: i/o timeout\n"
    step = planner._diagnostic("terraform plan", output, 0.1, exported='label = "web Warning: old"')
    assert step.reason == "tool_failure"


@pytest.mark.parametrize("word", (*_REASON_WORDS, "web\nError: dial tcp", "web\nWarning: old", "x\nDiagnostics:\ny"))
@pytest.mark.parametrize(
    ("name", "output"),
    [
        (
            "terraform plan",
            "\nPlanning failed.\n\n\nError: Invalid index\n\n  with aws_s3_bucket.{word},\n"
            '  on main.tf line 6, in resource "x" "{word}":\n   6:   input = ["{word}"][var.offset]\n'
            '    ├────────────────\n    │ var.offset is "{word}"\n\nOnly one item exists.\n',
        ),
        (
            "terraform plan",
            "╷\n│ Error: Invalid index\n│ \n│   with aws_s3_bucket.{word},\n"
            '│   on main.tf line 6, in resource "x" "{word}":\n│    6:   input = ["{word}"][var.offset]\n'
            '│     ├────────────────\n│     │ var.offset is "{word}"\n│ \n│ Only one item exists.\n╵\n',
        ),
        ("terraform plan", 'Error: Duplicate resource\n\nA resource named "{word}_role" was already declared.\n'),
        ("terraform plan", "Error: expected billing_mode to be one of [PROVISIONED], got {word}\n"),
        ("terraform plan", "Warning: Old value {word}\n\nThe credentials of an old setting.\n\nError: Invalid index\n"),
        ("terraform plan", "Error: {word}\n\nNo valid credentials.\n"),
        ("terraform plan", "Error: No valid credentials\n\ndial tcp 169.254.169.254:80 for {word}\n"),
        ("terraform plan", "Error: Unsupported argument\n\nThe name is {word}.\n\nError: AccessDenied\n"),
        ("terraform plan", "Error: Failed to load provider\n\nThe name is {word}. Unsupported argument\n"),
        ("terraform init", "Error: no package for registry.terraform.io/hashicorp/random and {word}\n"),
        ("pulumi preview", "\nDiagnostics:\n    error: {word} failed\n    error: connection refused, unauthorized\n"),
        (
            "pulumi preview",
            " +  aws:s3:Bucket {word} create\n      tags: {{ Name: {word} }}\n\nDiagnostics:\n"
            "  aws:s3/bucket:Bucket ({word}):\n    error: Only one item exists.\n",
        ),
        ("pulumi preview", "\nDiagnostics:\n    error: aws:s3:Bucket resource '{word}_logs' has a problem: too long\n"),
        ("pulumi preview", "\nDiagnostics:\n    error: {word}\n"),
    ],
)
@pytest.mark.parametrize("setup", [False, True])
def test_text_from_the_spec_never_selects_the_reason(name, output, word, setup):
    def step(text):
        export = f"label = {json.dumps(text)}"
        text = output.format(word=text)
        return planner._diagnostic(name, text, 0.1, exported=export, provider_mirror=True, setup=setup)

    general = planner._diagnostic(name, "", 0.1, exported="")
    assert general.reason == "tool_failure"
    assert step(word) in (step("store"), general)


@pytest.mark.parametrize(
    "text",
    [
        *_REASON_WORDS,
        "ACCESS KEY",
        "acce\u017f\u017f \u212aey",
        "\\not set, and has no default",
        "not set, and has no\fdefault",
        "not set, and has no\x85default",
        "web\nError: Unsupported argument\nError: dial tcp",
        'the "forbidden" ${zone}',
    ],
)
@pytest.mark.parametrize(
    ("target", "command"),
    [
        *(("terraform", command) for command in ("init", "validate", "plan")),
        *(("pulumi-python", command) for command in ("stack", "preview")),
        *(("pulumi-ts", command) for command in ("install", "preview")),
    ],
)
def test_an_error_that_repeats_a_label_gets_the_general_reason(target, command, text):
    spec = _spec()
    spec.components[1].label = text

    def runner(cmd, cwd, timeout, env):
        if cmd[1] == command:
            message = f"Error: Invalid value\n\nThe name is {text}\n\nError: expected a name, got {text}\n"
            return subprocess.CompletedProcess(cmd, 1, "", message)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with (
        mock.patch("cloudwright.planner.shutil.which", side_effect=lambda tool: tool),
        mock.patch("cloudwright.planner._run", side_effect=runner),
    ):
        result = plan(spec, target)
    failed = {"validate": result.validation, "plan": result.preview, "preview": result.preview}
    step = failed.get(command, result.initialization)
    assert (step.status, step.reason) == ("failed", "tool_failure")


def test_letter_case_and_look_alike_letters_do_not_hide_text_from_the_spec():
    for exported, output in (
        ('id = "Credentials_Store"', "error: credentials_store is not valid"),
        (r'label = "acce\u017f\u017f \u212aey"', "error: acce\u017f\u017f \u212aey is not valid"),
    ):
        assert planner._diagnostic("pulumi preview", output, 0.1, exported=exported).reason == "tool_failure"


@pytest.mark.parametrize(
    ("name", "output", "expected"),
    [
        (
            "terraform plan",
            "Error: Provider error\n\n    Warning: this line is part of the message\n\nNo valid credentials.\n",
            ("blocked", "credentials"),
        ),
        (
            "pulumi preview",
            ' +  aws:appsync:GraphQLApi create\n      authenticationType: "API_KEY"\n\nDiagnostics:\n'
            "    error: Only one item exists.\n",
            ("failed", "tool_failure"),
        ),
        (
            "terraform plan",
            "╷\n│ Error: Provider error\n│ \n│ No valid credentials were found.\n╵\n",
            ("blocked", "credentials"),
        ),
        (
            "pulumi preview",
            "\nDiagnostics:\n  aws:s3:Bucket (store):\n    error: No valid credentials were found.\n",
            ("blocked", "credentials"),
        ),
        ("pulumi preview", "error: No valid credentials were found.\n", ("blocked", "credentials")),
        (
            "pulumi preview",
            "\nDiagnostics:\n  aws:s3:Bucket (store):\n    warning: shared credentials\n      were loaded\n"
            "    error: the name must be lowercase\n    warning: the credentials are old\n",
            ("failed", "tool_failure"),
        ),
        (
            "pulumi preview",
            "\nDiagnostics:\n  aws:s3:Bucket (a):\n    warning: old setting\n\n  aws:s3:Bucket (b):\n    error: dial tcp\n",
            ("unavailable", "network"),
        ),
        (
            "terraform validate",
            "Error: Reference to undeclared resource\n\nA managed resource is not declared.\n",
            ("failed", "invalid_configuration"),
        ),
        (
            "terraform plan",
            'Error: Missing value\n\nThe root module input variable "region" is not set, and has no\ndefault value.\n',
            ("blocked", "missing_variables"),
        ),
        (
            "terraform plan",
            "Error: failed to refresh cached credentials, no EC2 IMDS role\nfound, context deadline exceeded\n",
            ("blocked", "credentials"),
        ),
        ("terraform plan", "│ Error: checking credentials: dial\n│ tcp: lookup failed\n", ("unavailable", "network")),
        ("pulumi preview", "warning: old key.\nThe credentials expire.\nerror: bad name\n", ("failed", "tool_failure")),
        ("pulumi preview", "warning: old key\nerror: dial tcp\n", ("unavailable", "network")),
        ("pulumi preview", "warning: dial tcp\n", ("failed", "tool_failure")),
        ("pulumi preview", "warning: old key\n  error: dial tcp\n", ("failed", "tool_failure")),
        ("pulumi preview", "    warning: old key\n    error: dial tcp\n", ("unavailable", "network")),
        ("pulumi preview", "    warning: old key\n  aws:s3:Bucket (b):\n    dial tcp\n", ("unavailable", "network")),
        ("terraform plan", "Error: `subscription_id` is a required provider property\n", ("blocked", "credentials")),
        ("terraform plan", "Error: unable to build authorizer for Resource Manager\n", ("blocked", "credentials")),
    ],
)
def test_text_from_the_tool_selects_the_reason(name, output, expected):
    step = planner._diagnostic(name, output, 0.1, exported='label = "store"')
    assert (step.status, step.reason) == expected


@pytest.mark.parametrize(
    ("output", "reason"),
    [
        ("Error: Failed to load provider\n\nError: Unsupported argument\n", "invalid_configuration"),
        ("Error: Failed to load provider\n\nNo value for required variable\n", "provider_schema_unavailable"),
        ("No value for required variable, dial tcp", "missing_variables"),
        ("401 Unauthorized, connection reset", "network"),
        ("401 Unauthorized, Failed to load provider", "setup_authentication"),
        ("Failed to load provider, Unsupported argument", "provider_schema_unavailable"),
        ("Unsupported argument, registry.terraform.io/hashicorp/random", "invalid_configuration"),
        ("registry.terraform.io/hashicorp/random", "provider_unavailable"),
        ("AccessDenied for the label, 401 unauthorized", "setup_authentication"),
    ],
)
def test_the_first_cause_in_the_fixed_order_decides(output, reason):
    exported = 'label = "AccessDenied"'
    step = planner._diagnostic("terraform init", output, 0.1, exported=exported, provider_mirror=True, setup=True)
    assert step.reason == reason


def test_a_missing_package_mentions_the_mirror_only_if_there_is_one():
    output = "Error: no package for registry.terraform.io/hashicorp/random 3.0.0"
    assert planner._diagnostic("terraform init", output, 0.1, exported="", setup=True).reason == "tool_failure"


@pytest.mark.parametrize("complete", [True, False])
def test_an_offline_provider_mirror_replaces_the_registry(monkeypatch, tmp_path, complete):
    mirror, lock, seen = tmp_path / "mirror ${x} %{y}", tmp_path / "provider.lock", {}
    mirror.mkdir()
    lock.write_text("pinned hashes")
    monkeypatch.setenv("CLOUDWRIGHT_TF_MIRROR", str(mirror))
    monkeypatch.setenv("CLOUDWRIGHT_TF_LOCK_FILE", str(lock))
    monkeypatch.setenv("TF_PLUGIN_CACHE_DIR", str(tmp_path))

    def runner(cmd, cwd, timeout, env):
        if cmd[1] == "init":
            seen.update(
                args=cmd, cache="TF_PLUGIN_CACHE_DIR" in env, config=Path(env["TF_CLI_CONFIG_FILE"]).read_text()
            )
            seen["lock"] = (Path(cwd) / ".terraform.lock.hcl").read_text()
        message = "" if complete else "Error: no package for registry.terraform.io/hashicorp/aws 5.0.0"
        return subprocess.CompletedProcess(cmd, 0 if complete else 1, "", message)

    with (
        mock.patch("cloudwright.planner._terraform_binary", return_value=("terraform", "terraform")),
        mock.patch("cloudwright.planner._run", side_effect=runner),
    ):
        result = plan(_spec(), run_plan=False)
    assert "-lockfile=readonly" in seen["args"] and seen["lock"] == "pinned hashes" and not seen["cache"]
    assert f'path = "{mirror}"' in seen["config"]
    assert result.ok == complete
    if not complete:
        assert result.initialization.reason == "provider_unavailable"
        assert "registry.terraform.io/hashicorp/aws" in result.initialization.message


@pytest.mark.parametrize("missing", ["mirror", "lock file at", "Set CLOUDWRIGHT_TF_LOCK_FILE"])
def test_a_missing_mirror_or_lock_file_stops_before_terraform_starts(monkeypatch, tmp_path, missing):
    mirror, lock = tmp_path / "mirror", tmp_path / "provider.lock"
    if missing == "mirror":
        lock.touch()
    else:
        mirror.mkdir()
    monkeypatch.setenv("CLOUDWRIGHT_TF_MIRROR", str(mirror))
    if not missing.startswith("Set"):
        monkeypatch.setenv("CLOUDWRIGHT_TF_LOCK_FILE", str(lock))
    with (
        mock.patch("cloudwright.planner._terraform_binary", return_value=("terraform", "terraform")),
        mock.patch("cloudwright.planner._run") as runner,
    ):
        result = plan(_spec(), run_plan=False)
    runner.assert_not_called()
    assert result.initialization.reason == "provider_unavailable" and missing in result.initialization.message


@pytest.mark.parametrize("installed", [True, False])
def test_pulumi_reuses_installed_plugins_and_keeps_them(monkeypatch, tmp_path, installed):
    home = tmp_path / "operator-home"
    plugin = home / "plugins" / "resource-aws-v6.56.0" / "pulumi-resource-aws"
    if installed:
        plugin.parent.mkdir(parents=True)
        plugin.write_text("installed plugin")
        (home / "credentials.json").write_text("operator login")
    monkeypatch.setenv("PULUMI_HOME", str(home))
    found = []

    def runner(cmd, cwd, timeout, env):
        workspace_home = Path(env["PULUMI_HOME"])
        assert workspace_home.is_relative_to(cwd) and not (workspace_home / "credentials.json").exists()
        found.append((workspace_home / "plugins" / plugin.parent.name / plugin.name).is_file())
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with (
        mock.patch("cloudwright.planner.shutil.which", side_effect=lambda tool: tool),
        mock.patch("cloudwright.planner._run", side_effect=runner),
    ):
        assert plan(_spec(), "pulumi-ts").ok
    assert set(found) == {installed}
    assert plugin.is_file() == installed


def test_pulumi_gets_a_copy_of_the_stack_config_file(monkeypatch, tmp_path):
    config = tmp_path / "stack.yaml"
    config.write_text("plantest:dbPassword")
    config.chmod(0o400)
    monkeypatch.setenv("PULUMI_OPTION_CONFIG_FILE", str(config))
    monkeypatch.delenv("PULUMI_CONFIG_PASSPHRASE", raising=False)

    def runner(cmd, cwd, timeout, env):
        copy = Path(cwd) / "Pulumi.dev.yaml"
        assert copy.read_text().startswith("plantest:dbPassword") and "PULUMI_OPTION_CONFIG_FILE" not in env
        assert env["PULUMI_CONFIG_PASSPHRASE"] == ""
        copy.write_text("plantest:dbPassword and the salt that Pulumi adds")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with (
        mock.patch("cloudwright.planner.shutil.which", side_effect=lambda tool: tool),
        mock.patch("cloudwright.planner._run", side_effect=runner),
    ):
        assert plan(_spec(), "pulumi-ts").ok
    assert config.read_text() == "plantest:dbPassword"


def test_an_unreadable_stack_config_file_stops_before_pulumi_starts(monkeypatch, tmp_path):
    monkeypatch.setenv("PULUMI_OPTION_CONFIG_FILE", str(tmp_path))
    with (
        mock.patch("cloudwright.planner.shutil.which", side_effect=lambda tool: tool),
        mock.patch("cloudwright.planner._run") as runner,
    ):
        result = plan(_spec(), "pulumi-ts")
    runner.assert_not_called()
    assert result.preview.reason == "missing_configuration" and "PULUMI_OPTION_CONFIG_FILE" in result.messages[0]


@pytest.mark.parametrize(
    ("setting", "value", "passphrase"),
    [
        ("PULUMI_CONFIG_PASSPHRASE", "secret", "secret"),
        ("PULUMI_CONFIG_PASSPHRASE_FILE", "", ""),
        ("PULUMI_CONFIG_PASSPHRASE_FILE", "phrase.txt", None),
    ],
)
def test_pulumi_reads_the_passphrase_of_the_user(monkeypatch, tmp_path, setting, value, passphrase):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PULUMI_CONFIG_PASSPHRASE", raising=False)
    monkeypatch.setenv(setting, value)

    def runner(cmd, cwd, timeout, env):
        assert env.get("PULUMI_CONFIG_PASSPHRASE") == passphrase
        assert passphrase is not None or env[setting] == str(Path.cwd() / value)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with (
        mock.patch("cloudwright.planner.shutil.which", side_effect=lambda tool: tool),
        mock.patch("cloudwright.planner._run", side_effect=runner),
    ):
        assert plan(_spec(), "pulumi-ts").ok


def _replica_spec(second_count: int) -> ArchSpec:
    return ArchSpec(
        name="Workload capacity",
        components=[
            Component(id="web", service="ec2", provider="aws", label="Web", config={"count": 100}),
            Component(
                id="batch",
                service="compute_engine",
                provider="gcp",
                label="Batch",
                config={"count": second_count},
            ),
        ],
    )


@pytest.mark.parametrize("target", ["terraform", "pulumi-python", "pulumi-ts"])
def test_preview_blocks_cumulative_vm_count_before_export(target):
    with (
        mock.patch("cloudwright.planner.shutil.which", side_effect=lambda tool: tool),
        mock.patch("cloudwright.exporter.export_spec") as export,
        mock.patch("cloudwright.planner._run") as runner,
    ):
        result = plan(_replica_spec(101), target)

    export.assert_not_called()
    runner.assert_not_called()
    assert result.available and not result.ok and not result.validated and not result.plan_ran
    assert result.preview.status == "blocked" and result.preview.reason == "resource_limit"
    assert "200 VM instances" in result.preview.message
    assert result.initialization.status == "skipped"
    assert result.validation.status == ("blocked" if target == "terraform" else "unsupported")


@pytest.mark.parametrize("target", ["terraform", "pulumi-python", "pulumi-ts"])
def test_preview_allows_vm_count_at_cumulative_limit(target):
    def run(cmd, cwd, timeout, env):
        return subprocess.CompletedProcess(cmd, 0, "No changes." if cmd[1] == "plan" else "", "")

    with (
        mock.patch("cloudwright.planner.shutil.which", side_effect=lambda tool: tool),
        mock.patch("cloudwright.exporter.export_spec"),
        mock.patch("cloudwright.planner._run", side_effect=run) as runner,
    ):
        result = plan(_replica_spec(100), target)

    assert result.ok and result.plan_ran
    assert runner.call_args.args[0][1] == ("plan" if target == "terraform" else "preview")


@pytest.mark.parametrize("target", ["terraform", "pulumi-python", "pulumi-ts"])
def test_replica_preview_limit_preserves_validate_only(target):
    with (
        mock.patch("cloudwright.planner.shutil.which", side_effect=lambda tool: tool),
        mock.patch("cloudwright.exporter.export_spec"),
        mock.patch("cloudwright.planner._run", return_value=subprocess.CompletedProcess([], 0, "", "")) as runner,
    ):
        result = plan(_replica_spec(101), target, run_plan=False)

    assert result.preview.status == "skipped" and result.preview.reason == "validate_only"
    commands = [call.args[0][1] for call in runner.call_args_list]
    assert commands == (["init", "validate"] if target == "terraform" else [])
    assert result.validation.status == ("passed" if target == "terraform" else "unsupported")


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
    output = render(spec)
    assert re.search("^module ", output, flags=re.MULTILINE)
    assert 'variable "db_password"' not in output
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


@pytest.mark.parametrize(
    ("provider", "service", "inputs"),
    [
        ("aws", "s3", set()),
        ("aws", "rds", {"db_password"}),
        ("azure", "azure_sql", {"db_password"}),
        ("aws", "lambda", {"lambda_role_arn"}),
        ("aws", "eks", {"eks_role_arn"}),
        ("databricks", "workspace", {"databricks_host", "databricks_token"}),
    ],
)
def test_terraform_only_declares_inputs_for_emitted_resources_and_providers(provider, service, inputs):
    spec = _spec().model_copy(
        update={
            "provider": provider,
            "components": [Component(id="fixture", service=service, provider=provider, label="Resource")],
        }
    )
    output = render(spec)
    for variable in ("db_password", "lambda_role_arn", "eks_role_arn", "databricks_host", "databricks_token"):
        assert (f'variable "{variable}"' in output) == (variable in inputs)
        assert (f"var.{variable}" in output) == (variable in inputs)


class TestDispatch:
    def test_unknown_target_raises(self):
        with pytest.raises(ValueError, match="Unknown plan target"):
            plan(_spec(), target="bogus")

    def test_pulumi_missing_binary_graceful(self):
        with mock.patch("cloudwright.planner.shutil.which", return_value=None):
            r = plan_pulumi(_spec(), language="python")
        assert r.available is False
        assert r.ok is False
        assert r.messages == ["Install Pulumi to preview this target.", r.validation.message]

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

    def test_invalid_credentials_attribute_is_a_configuration_failure(self):
        output = 'Error: Incorrect attribute value type\n\nThe value for "credentials" must be a string.'
        with (
            mock.patch("cloudwright.planner.shutil.which", return_value="/usr/bin/terraform"),
            mock.patch("cloudwright.planner._run", side_effect=self._fake_run(plan_rc=1, plan_out=output)),
        ):
            result = plan_terraform(_spec())
        assert result.validated and not result.ok and not result.plan_ran
        assert result.preview.status == "failed" and result.preview.reason == "invalid_configuration"
        assert result.output_tail == output

    def test_a_warning_does_not_hide_a_credentials_failure(self):
        output = (
            "Warning: Incorrect attribute value type\n\nThe network is unreachable in an old note.\n\n"
            "Error: No valid credential sources found"
        )
        with (
            mock.patch("cloudwright.planner.shutil.which", return_value="/usr/bin/terraform"),
            mock.patch("cloudwright.planner._run", side_effect=self._fake_run(plan_rc=1, plan_out=output)),
        ):
            result = plan_terraform(_spec())
        assert result.preview.status == "blocked" and result.preview.reason == "credentials"

    @pytest.mark.parametrize(
        "output",
        [
            "Warning: Fixture warning\n\nCheck optional credentials.\n\nError: Invalid index\n\nOnly one item exists.",
            (
                "╷\n│ Error: Invalid index\n│\n│ Only one item exists.\n╵\n"
                "╷\n│ Warning: Fixture warning\n│\n│ Invalid value for an old setting.\n╵"
            ),
        ],
    )
    def test_text_warning_detail_does_not_classify_a_preview_failure(self, output):
        with (
            mock.patch("cloudwright.planner.shutil.which", return_value="/usr/bin/terraform"),
            mock.patch("cloudwright.planner._run", side_effect=self._fake_run(plan_rc=1, plan_out=output)),
        ):
            result = plan_terraform(_spec())
        assert result.validated and not result.plan_ran
        assert result.preview.status == "failed" and result.preview.reason == "tool_failure"
        assert result.output_tail == output

    @pytest.mark.parametrize(
        ("title", "reason"),
        [("Unsupported argument", "invalid_configuration"), ("Fixture initialization error", "tool_failure")],
    )
    def test_initialization_failure_stops_validation_and_preview(self, title, reason):
        output = f"Error: {title}\n\nThe fixture argument has an unexpected value."
        with (
            mock.patch("cloudwright.planner.shutil.which", return_value="/usr/bin/terraform"),
            mock.patch(
                "cloudwright.planner._run",
                return_value=subprocess.CompletedProcess([], 1, output, ""),
            ) as runner,
        ):
            result = plan_terraform(_spec())
        runner.assert_called_once()
        assert result.initialization.status == "failed" and result.initialization.reason == reason
        assert result.validation.status == result.preview.status == "blocked"
        assert result.output_tail == output

    @pytest.mark.parametrize(
        ("output", "added"),
        [
            ("No changes. Your infrastructure matches the configuration.", 0),
            (
                "\nChanges to Outputs:\n  + name = <<-EOT\n        Plan: 9 to add, 0 to change, 0 to destroy.\n    EOT",
                0,
            ),
            (
                "  + tags = <<-EOT\n            No changes.\n            Plan: 9 to add, 0 to change, 0 to destroy.\n"
                '            {"type":"change_summary","changes":{"operation":"plan","add":0,"change":0,"remove":0}}\n'
                "        EOT\n\nPlan: 2 to add, 0 to change, 0 to destroy.\n\n"
                "Warning: Old value web\nPlan: 9 to add, 0 to change, 0 to destroy.\n",
                2,
            ),
        ],
    )
    def test_counts_come_from_the_result_line_of_the_tool(self, output, added):
        with (
            mock.patch("cloudwright.planner.shutil.which", return_value="/usr/bin/terraform"),
            mock.patch("cloudwright.planner._run", side_effect=self._fake_run(plan_rc=2, plan_out=output)),
        ):
            r = plan_terraform(_spec())
        assert r.ok and r.summary == {"add": added, "change": 0, "destroy": 0}

    @pytest.mark.parametrize("retain_bucket", [False, True])
    def test_terraform_preview_blocks_when_render_omits_a_catalog_component(self, retain_bucket):
        spec = _spec()
        app = Component(id="app", service="container_apps", provider="azure", label="Container app")
        spec.components = [app, spec.components[1]] if retain_bucket else [app]
        assert "# Unsupported Azure service" in render(spec)
        with (
            mock.patch("cloudwright.planner._terraform_binary", return_value=("/usr/bin/terraform", "terraform")),
            mock.patch(
                "cloudwright.planner._run",
                side_effect=self._fake_run(plan_out="No changes. Your infrastructure matches the configuration."),
            ) as runner,
        ):
            result = plan_terraform(spec)

        assert [call.args[0][1] for call in runner.call_args_list] == ["init", "validate"]
        assert result.initialization.status == result.validation.status == "passed"
        assert result.preview.status == "blocked" and result.preview.reason == "unsupported_components"
        assert not result.ok and result.validated and not result.plan_ran
        assert result.summary is None

    @pytest.mark.parametrize(
        ("case", "expected"),
        [("empty", "passed"), ("zero", "passed"), ("approved", "passed"), ("partial", "blocked")],
    )
    def test_terraform_preview_uses_emitted_resources_and_approved_modules_for_coverage(self, case, expected):
        spec = _spec()
        spec.components = []
        if case == "zero":
            spec.components.append(
                Component(id="app", service="ecs", provider="aws", label="App", config={"desired_count": 0})
            )
            assert "desired_count   = 0" in render(spec)
        elif case in ("approved", "partial"):
            spec.components.append(Component(id="app", service="container_apps", provider="azure", label="App"))
            spec.metadata["modules"] = {
                "instances": {"app": _module_instance(component_ids=["app"], partial=case == "partial")}
            }
            assert ('module "app"' in render(spec)) == (case == "approved")
        with (
            mock.patch("cloudwright.planner._terraform_binary", return_value=("/usr/bin/terraform", "terraform")),
            mock.patch(
                "cloudwright.planner._run",
                side_effect=self._fake_run(plan_out="No changes. Your infrastructure matches the configuration."),
            ) as runner,
        ):
            result = plan_terraform(spec)

        assert result.preview.status == expected
        if expected == "passed":
            assert result.ok and result.summary == {"add": 0, "change": 0, "destroy": 0}
            assert [call.args[0][1] for call in runner.call_args_list] == ["init", "validate", "plan"]
        else:
            assert result.preview.reason == "unsupported_components"
            assert [call.args[0][1] for call in runner.call_args_list] == ["init", "validate"]

    @pytest.mark.parametrize(
        ("run_plan", "validation_rc", "validation_status", "preview_reason", "ok"),
        [(False, 0, "passed", "validate_only", True), (True, 1, "failed", "validation_failed", False)],
    )
    def test_terraform_incomplete_export_keeps_validation_outcome(
        self, run_plan, validation_rc, validation_status, preview_reason, ok
    ):
        spec = _spec()
        spec.components.append(Component(id="app", service="container_apps", provider="azure", label="App"))
        with (
            mock.patch("cloudwright.planner._terraform_binary", return_value=("/usr/bin/terraform", "terraform")),
            mock.patch("cloudwright.planner._run", side_effect=self._fake_run(val_rc=validation_rc)) as runner,
        ):
            result = plan_terraform(spec, run_plan=run_plan)

        assert [call.args[0][1] for call in runner.call_args_list] == ["init", "validate"]
        assert result.validation.status == validation_status and result.preview.reason == preview_reason
        assert result.ok == ok

    def test_detailed_exit_code_two_is_a_completed_nonempty_plan(self):
        with (
            mock.patch("cloudwright.planner.shutil.which", return_value="/usr/bin/terraform"),
            mock.patch(
                "cloudwright.planner._run",
                side_effect=self._fake_run(plan_rc=2, plan_out="Plan: 1 to add, 0 to change, 0 to destroy."),
            ) as runner,
        ):
            result = plan_terraform(_spec())
        assert "-detailed-exitcode" in runner.call_args.args[0]
        assert result.ok and result.plan_ran and result.summary == {"add": 1, "change": 0, "destroy": 0}

    def test_provider_schema_failure_does_not_claim_invalid_configuration(self):
        def runner(cmd, cwd, timeout, env):
            if cmd[1] == "validate":
                error = "Error: Failed to load plugin schemas\nPermission denied opening credential file."
                return subprocess.CompletedProcess(cmd, 1, "", error)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with (
            mock.patch("cloudwright.planner.shutil.which", return_value="/usr/bin/terraform"),
            mock.patch("cloudwright.planner._run", side_effect=runner) as run,
        ):
            result = plan_terraform(_spec())
        assert result.initialization.status == "passed"
        assert result.validation.status == "unavailable"
        assert result.validation.reason == "provider_schema_unavailable"
        assert result.preview.status == "blocked"
        assert run.call_count == 2

    @pytest.mark.parametrize(
        ("title", "detail", "reason"),
        [
            ("Unsupported argument", "Fixture detail.", "invalid_configuration"),
            ("Reference to undeclared input variable", "The variable credentials is missing.", "invalid_configuration"),
            ("Unrecognized fixture diagnostic", "Fixture detail.", "tool_failure"),
        ],
    )
    def test_the_error_title_goes_before_its_detail(self, title, detail, reason):
        def runner(cmd, cwd, timeout, env):
            failed = cmd[1] == "validate"
            return subprocess.CompletedProcess(cmd, int(failed), "", f"Error: {title}\n\n{detail}" if failed else "")

        with (
            mock.patch("cloudwright.planner.shutil.which", return_value="/usr/bin/terraform"),
            mock.patch("cloudwright.planner._run", side_effect=runner) as run,
        ):
            result = plan_terraform(_spec(), run_plan=False)
        assert run.call_count == 2
        assert result.initialization.status == "passed"
        assert result.validation.status == "failed" and result.validation.reason == reason
        assert result.preview.status == "skipped" and not result.ok

    def test_missing_credentials_blocks_requested_preview(self):
        err_out = "Error: No valid credential sources found for AWS Provider"
        with (
            mock.patch("cloudwright.planner.shutil.which", return_value="/usr/bin/terraform"),
            mock.patch("cloudwright.planner._run", side_effect=self._fake_run(plan_rc=1, plan_out=err_out)),
        ):
            r = plan_terraform(_spec())
        assert r.validated is True
        assert r.plan_ran is False
        assert r.ok is False
        assert r.as_dict()["validation"]["status"] == "passed"
        assert r.as_dict()["preview"]["status"] == "blocked"
        assert r.as_dict()["preview"]["reason"] == "credentials"
        assert any("credential" in m.lower() for m in r.messages)

    @pytest.mark.parametrize(
        ("statement", "reason"),
        [
            ("No valid credential sources found: i/o timeout", "network"),
            ("Failed to load plugin schemas: Invalid value for provider startup", "provider_schema_unavailable"),
        ],
    )
    def test_specific_outage_diagnostics_take_precedence(self, statement, reason):
        with (
            mock.patch("cloudwright.planner.shutil.which", return_value="/usr/bin/terraform"),
            mock.patch("cloudwright.planner._run", side_effect=self._fake_run(plan_rc=1, plan_out=statement)),
        ):
            result = plan_terraform(_spec())
        assert result.validation.status == "passed"
        assert result.preview.status == "unavailable" and result.preview.reason == reason

    def test_missing_variables_after_successful_validation(self):
        with (
            mock.patch("cloudwright.planner.shutil.which", return_value="/usr/bin/terraform"),
            mock.patch(
                "cloudwright.planner._run",
                side_effect=self._fake_run(plan_rc=1, plan_out="Error: No value for required variable"),
            ),
        ):
            result = plan(_spec())
        assert result.validated and not result.plan_ran and not result.ok
        assert result.as_dict()["preview"]["reason"] == "missing_variables"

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

    def test_validate_reports_provider_configuration_io_failure(self, monkeypatch, tmp_path):
        lock = tmp_path / "provider.lock"
        lock.touch()
        monkeypatch.setenv("CLOUDWRIGHT_TF_LOCK_FILE", str(lock))
        with (
            mock.patch("cloudwright.planner._terraform_binary", return_value=("/usr/bin/terraform", "terraform")),
            mock.patch("cloudwright.planner.Path.read_bytes", side_effect=OSError("File read failed")),
            mock.patch("cloudwright.planner._run") as runner,
        ):
            result = plan_terraform(_spec(), run_plan=False)

        runner.assert_not_called()
        payload = result.as_dict()
        assert payload["ok"] is False
        assert payload["initialization"]["status"] == "unavailable"
        assert payload["initialization"]["reason"] == "provider_unavailable"
        assert payload["initialization"]["message"] == (
            "Could not access the configured Terraform provider lock file or mirror."
        )
        assert payload["messages"][0] == payload["initialization"]["message"]
        assert payload["output_tail"] == ""
        assert payload["validation"]["status"] == "blocked"
        assert payload["preview"]["reason"] == "validate_only"

    @pytest.mark.parametrize(
        ("file_operation", "error", "reason"),
        [
            ("expanduser", RuntimeError("unavailable home"), "provider_unavailable"),
            ("write_bytes", OSError(errno.ENOSPC, "full workspace"), "workspace_setup_failed"),
        ],
    )
    def test_validate_distinguishes_provider_path_and_workspace_failures(
        self, monkeypatch, tmp_path, file_operation, error, reason
    ):
        lock = tmp_path / "provider.lock"
        lock.touch()
        monkeypatch.setenv("CLOUDWRIGHT_TF_LOCK_FILE", str(lock))
        with (
            mock.patch("cloudwright.planner._terraform_binary", return_value=("/usr/bin/terraform", "terraform")),
            mock.patch.object(Path, file_operation, side_effect=error),
            mock.patch("cloudwright.planner._run") as runner,
        ):
            result = plan_terraform(_spec(), run_plan=False)

        runner.assert_not_called()
        assert not result.ok
        assert result.initialization.reason == reason
        assert result.preview.reason == "validate_only"
        assert not result.output_tail

    def test_validate_explains_missing_provider_lock_file(self, monkeypatch, tmp_path):
        monkeypatch.setenv("CLOUDWRIGHT_TF_LOCK_FILE", str(tmp_path / "missing.lock"))
        with (
            mock.patch("cloudwright.planner._terraform_binary", return_value=("/usr/bin/terraform", "terraform")),
            mock.patch("cloudwright.planner._run") as runner,
        ):
            result = plan_terraform(_spec(), run_plan=False)

        runner.assert_not_called()
        assert result.initialization.reason == "provider_unavailable"
        assert result.initialization.message == "The provider lock file at CLOUDWRIGHT_TF_LOCK_FILE is unavailable."

    def test_no_plan_flag_skips_plan(self):
        with (
            mock.patch("cloudwright.planner.shutil.which", return_value="/usr/bin/terraform"),
            mock.patch("cloudwright.planner._run", side_effect=self._fake_run()) as runner,
        ):
            r = plan_terraform(_spec(), run_plan=False)
        assert r.validated is True
        assert r.plan_ran is False
        assert r.ok is True
        assert r.as_dict()["preview"]["status"] == "skipped"
        assert r.as_dict()["preview"]["reason"] == "validate_only"
        assert [call.args[0][1] for call in runner.call_args_list] == ["init", "validate"]

    @pytest.mark.parametrize("target", ["pulumi-python", "pulumi-ts"])
    def test_pulumi_validate_only_is_unsupported_with_binary_present(self, target):
        with (
            mock.patch("cloudwright.planner.shutil.which", return_value="/usr/bin/pulumi"),
            mock.patch("cloudwright.planner._run") as runner,
        ):
            result = plan(_spec(), target, run_plan=False)
        runner.assert_not_called()
        assert result.available and not result.ok and not result.validated and not result.plan_ran
        assert result.as_dict()["validation"]["status"] == "unsupported"
        assert result.as_dict()["preview"]["status"] == "skipped"
        assert result.messages[0] == result.validation.message

    def test_result_serializes(self):
        r = PlanResult(tool="terraform", available=True, validated=True, plan_ran=False, ok=True)
        d = r.as_dict()
        assert d["tool"] == "terraform" and d["ok"] is True

    @pytest.mark.parametrize(
        ("plan_rc", "plan_out", "status", "reason"),
        [
            (1, "dial tcp: connection refused", "unavailable", "network"),
            (0, "not a plan", "failed", "invalid_output"),
            (1, "unexpected failure", "failed", "tool_failure"),
        ],
    )
    def test_preview_failures_leave_validation_passed(self, plan_rc, plan_out, status, reason):
        with (
            mock.patch("cloudwright.planner.shutil.which", return_value="/usr/bin/terraform"),
            mock.patch("cloudwright.planner._run", side_effect=self._fake_run(plan_rc=plan_rc, plan_out=plan_out)),
        ):
            result = plan(_spec())
        assert result.validated and not result.ok and not result.plan_ran
        assert result.summary is None
        assert result.preview.status == status and result.preview.reason == reason

    @pytest.mark.parametrize(
        ("error", "reason"),
        [
            (subprocess.TimeoutExpired(["terraform", "plan"], 1, output=b"partial output"), "timeout"),
            (OSError("could not start runner"), "execution_error"),
            (FileNotFoundError("no interpreter"), "missing_binary"),
        ],
    )
    def test_boundary_handles_preview_execution_exceptions(self, error, reason):
        def runner(cmd, cwd, timeout, env):
            if cmd[1] == "plan":
                raise error
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with (
            mock.patch("cloudwright.planner.shutil.which", return_value="/usr/bin/terraform"),
            mock.patch("cloudwright.planner._run", side_effect=runner),
        ):
            result = plan(_spec())
        assert result.validated and not result.ok and not result.plan_ran
        assert result.preview.reason == reason and result.preview.seconds >= 0


@pytest.mark.parametrize("requested_preview", [False, True])
def test_terraform_azure_operations_disable_provider_auto_registration(monkeypatch, requested_preview):
    monkeypatch.setenv("ARM_RESOURCE_PROVIDER_REGISTRATIONS", "all")
    azure_storage = ArchSpec(
        name="Azure storage preview",
        provider="azure",
        region="eastus",
        components=[Component(id="storage", service="blob_storage", provider="azure", label="Storage", tier=1)],
    )
    invoked = []

    def runner(cmd, cwd, timeout, env):
        invoked.append(cmd[1])
        assert env["ARM_RESOURCE_PROVIDER_REGISTRATIONS"] == "none"
        assert 'resource "azurerm_storage_account" "storage"' in (Path(cwd) / "main.tf").read_text()
        output = "Plan: 1 to add, 0 to change, 0 to destroy." if cmd[1] == "plan" else ""
        return subprocess.CompletedProcess(cmd, 0, output, "")

    with (
        mock.patch("cloudwright.planner._terraform_binary", return_value=("/usr/bin/terraform", "terraform")),
        mock.patch("cloudwright.planner._run", side_effect=runner),
    ):
        result = plan_terraform(azure_storage, run_plan=requested_preview)

    assert invoked == (["init", "validate", "plan"] if requested_preview else ["init", "validate"])
    assert result.ok and result.validation.status == "passed"


@pytest.mark.parametrize("target", ["pulumi-python", "pulumi-ts"])
@pytest.mark.parametrize("preview_rc", [0, 1])
def test_pulumi_checks_preview_exit_without_claiming_validation(target, preview_rc):
    def runner(cmd, cwd, timeout, env):
        assert Path(env["PULUMI_HOME"]).parent == Path(cwd)
        assert env["PULUMI_BACKEND_URL"] == (Path(cwd) / ".pulumi-state").as_uri()
        if cmd[1] == "preview":
            return subprocess.CompletedProcess(cmd, preview_rc, "", "No valid credentials" if preview_rc else "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with (
        mock.patch("cloudwright.planner.shutil.which", side_effect=lambda tool: tool),
        mock.patch("cloudwright.planner._run", side_effect=runner) as run,
    ):
        result = plan(_spec(), target)

    commands = [call.args[0] for call in run.call_args_list]
    assert commands[0][:2] == ["pulumi", "login"]
    assert commands[-2][:3] == ["pulumi", "stack", "init"]
    assert commands[-1][:2] == ["pulumi", "preview"]
    assert all(command[1] not in {"up", "apply", "destroy"} for command in commands)
    if target == "pulumi-python":
        assert [command[1:3] for command in commands[1:3]] == [["-m", "venv"], ["-m", "pip"]]
        pip_call, preview_call = run.call_args_list[2], run.call_args_list[-1]
        assert pip_call.args[0][0] == preview_call.args[3]["PULUMI_PYTHON_CMD"]
        assert Path(pip_call.args[0][0]).is_relative_to(Path(preview_call.args[1]) / ".venv")
    else:
        assert commands[1][:2] == ["npm", "install"]
    assert result.validation.status == "unsupported" and not result.validated
    assert result.ok == result.plan_ran == (preview_rc == 0)
    assert result.preview.status == ("blocked" if preview_rc else "passed")
    assert result.preview.reason == ("credentials" if preview_rc else None)


@pytest.mark.parametrize(
    ("target", "error_prefix"),
    [("pulumi-python", "pulumi.config.ConfigMissingError:"), ("pulumi-ts", "error:")],
)
def test_pulumi_reports_missing_stack_configuration(target, error_prefix):
    def runner(cmd, cwd, timeout, env):
        if cmd[1] == "preview":
            detail = f"{error_prefix} Missing required configuration variable 'preview-example:dbPassword'"
            return subprocess.CompletedProcess(cmd, 1, "", detail)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with (
        mock.patch("cloudwright.planner.shutil.which", side_effect=lambda tool: tool),
        mock.patch("cloudwright.planner._run", side_effect=runner),
    ):
        result = plan(_spec(), target)

    assert result.initialization.status == "passed"
    assert result.validation.status == "unsupported"
    assert result.preview.status == "blocked" and result.preview.reason == "missing_configuration"
    assert "PULUMI_OPTION_CONFIG_FILE" in result.preview.message
    assert not result.ok and not result.plan_ran


def test_pulumi_dependency_failure_prevents_preview():
    def runner(cmd, cwd, timeout, env):
        return subprocess.CompletedProcess(cmd, 1 if cmd[0] == "npm" else 0, "", "package registry unreachable")

    with (
        mock.patch("cloudwright.planner.shutil.which", side_effect=lambda tool: tool),
        mock.patch("cloudwright.planner._run", side_effect=runner) as run,
    ):
        result = plan(_spec(), "pulumi-ts")
    assert run.call_count == 2
    assert not result.ok and not result.plan_ran
    assert result.initialization.status == "failed"
    assert result.preview.status == "blocked" and result.preview.reason == "initialization_failed"


@pytest.mark.parametrize("failing", ["venv", "stack"])
def test_a_failed_venv_or_stack_init_stops_before_the_preview(failing):
    def runner(cmd, cwd, timeout, env):
        return subprocess.CompletedProcess(cmd, int(failing in cmd[1:3]), "", "")

    with (
        mock.patch("cloudwright.planner.shutil.which", side_effect=lambda tool: tool),
        mock.patch("cloudwright.planner._run", side_effect=runner) as run,
    ):
        result = plan(_spec(), "pulumi-python")

    assert failing in run.call_args.args[0][1:3]
    assert result.initialization.status == "failed"
    assert (result.preview.status, result.preview.reason) == ("blocked", "initialization_failed")
    assert not result.ok and not result.plan_ran


def test_a_warning_header_in_a_label_gives_a_failed_command_the_general_reason():
    spec = _spec()
    spec.components[1].label = "web Warning: old"

    def runner(cmd, cwd, timeout, env):
        failed = cmd[1] == "plan"
        output = "Error: Provider error\n\nNo valid credentials were found.\n" if failed else ""
        return subprocess.CompletedProcess(cmd, int(failed), "", output)

    with (
        mock.patch("cloudwright.planner.shutil.which", side_effect=lambda tool: tool),
        mock.patch("cloudwright.planner._run", side_effect=runner),
    ):
        result = plan(spec, "terraform")

    assert (result.preview.status, result.preview.reason) == ("failed", "tool_failure")


@pytest.mark.parametrize("detail", ["Registry returned HTTP 401", "401 Unauthorized"])
@pytest.mark.parametrize(("target", "command"), [("terraform", ("tofu", "init")), ("pulumi-ts", ("npm", "install"))])
def test_dependency_authentication_blocks_initialization_without_cloud_credential_guidance(target, command, detail):
    def runner(cmd, cwd, timeout, env):
        if tuple(cmd[:2]) == command:
            return subprocess.CompletedProcess(cmd, 1, "", "" if "--silent" in cmd else detail)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with (
        mock.patch("cloudwright.planner.shutil.which", side_effect=lambda tool: tool),
        mock.patch("cloudwright.planner._run", side_effect=runner) as run,
    ):
        result = plan(_spec(), target)

    assert tuple(run.call_args.args[0][:2]) == command
    assert result.initialization.status == "blocked"
    assert result.initialization.reason == "setup_authentication"
    assert "provider credentials" not in result.initialization.message
    assert result.preview.status == "blocked" and result.preview.reason == "initialization_failed"


@pytest.mark.parametrize("target", ["pulumi-python", "pulumi-ts"])
def test_pulumi_blocks_preview_when_export_omits_a_component(target):
    spec = _spec()
    spec.components.append(Component(id="archive", service="legacy_storage", provider="aws", label="Archive"))
    with (
        mock.patch("cloudwright.planner.shutil.which", side_effect=lambda tool: tool),
        mock.patch("cloudwright.planner._run") as runner,
    ):
        result = plan(spec, target)

    runner.assert_not_called()
    assert result.validation.status == "unsupported"
    assert result.preview.status == "blocked"
    assert result.preview.reason == "unsupported_components"
    assert not result.ok and not result.plan_ran


def test_preview_keeps_result_when_redaction_cannot_read_environment():
    output = subprocess.CompletedProcess([], 0, "Resources ready after loading local configuration", "")
    with (
        mock.patch("cloudwright.planner.shutil.which", side_effect=lambda tool: tool),
        mock.patch("cloudwright.planner._subprocess_env", side_effect=[{}, PermissionError("unavailable")]),
        mock.patch("cloudwright.planner._run", return_value=output),
    ):
        result = plan(_spec(), "pulumi-ts")

    assert result.ok and result.preview.status == "passed"
    assert not result.output_tail


@pytest.mark.parametrize(
    ("target", "run_plan", "validation", "preview"),
    [
        ("terraform", True, "blocked", "blocked"),
        ("terraform", False, "blocked", "skipped"),
        ("pulumi-ts", True, "unsupported", "blocked"),
    ],
)
def test_workspace_creation_failure_is_structured(target, run_plan, validation, preview):
    with (
        mock.patch("cloudwright.planner.shutil.which", side_effect=lambda tool: tool),
        mock.patch("cloudwright.planner.tempfile.TemporaryDirectory", side_effect=PermissionError("/private/path")),
        mock.patch("cloudwright.planner._run") as run,
    ):
        result = plan(_spec(), target, run_plan=run_plan)

    run.assert_not_called()
    assert result.initialization.status == "failed"
    assert result.initialization.reason == "workspace_setup_failed"
    assert result.validation.status == validation
    assert result.preview.status == preview
    assert result.preview.reason == ("workspace_setup_failed" if run_plan else "validate_only")
    assert result.available and not result.ok and not result.output_tail


def test_pulumi_backend_workspace_failure_is_structured():
    with (
        mock.patch("cloudwright.planner.shutil.which", side_effect=lambda tool: tool),
        mock.patch("cloudwright.exporter.export_spec", return_value=""),
        mock.patch("cloudwright.planner.Path.mkdir", side_effect=PermissionError("/private/path")),
        mock.patch("cloudwright.planner._run") as run,
    ):
        result = plan(_spec(), "pulumi-ts")

    run.assert_not_called()
    assert result.initialization.reason == result.preview.reason == "workspace_setup_failed"
    assert result.validation.status == "unsupported" and not result.output_tail


@pytest.mark.parametrize(
    ("target", "run_plan", "validation", "preview"),
    [
        ("terraform", False, "blocked", "skipped"),
        ("terraform", True, "blocked", "blocked"),
        ("pulumi-ts", True, "unsupported", "blocked"),
    ],
)
def test_export_io_failure_reports_a_workspace_failure(target, run_plan, validation, preview):
    with (
        mock.patch("cloudwright.planner.shutil.which", side_effect=lambda tool: tool),
        mock.patch("cloudwright.exporter.export_spec", side_effect=OSError(errno.ENOSPC, "disk full")),
        mock.patch("cloudwright.planner._run") as run,
    ):
        result = plan(_spec(), target, run_plan=run_plan)
    run.assert_not_called()
    assert result.initialization.status == "failed"
    assert result.initialization.reason == "workspace_setup_failed"
    assert result.validation.status == validation
    assert result.preview.status == preview
    assert result.preview.reason == ("workspace_setup_failed" if run_plan else "validate_only")
    assert result.available and not result.ok and not result.output_tail


@pytest.mark.parametrize(("target", "run_plan"), [("terraform", False), ("pulumi-ts", True)])
def test_workspace_cleanup_error_does_not_discard_completed_result(target, run_plan, tmp_path):
    native_rmtree = shutil.rmtree
    workspace = None
    injected_paths = []
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()

    def record_workspace(spec, target, *, output_dir):
        nonlocal workspace
        workspace = Path(output_dir)
        return ""

    def finish_with_cleanup_error(path, *args, **kwargs):
        native_rmtree(path, *args, **kwargs)
        if kwargs.get("dir_fd") is not None or Path(os.fsdecode(path)) != workspace:
            return
        injected_paths.append(workspace)
        try:
            raise OSError(errno.EIO, "cleanup fixture")
        except OSError as exc:
            kwargs["onexc"](os.unlink, path, exc)

    with (
        mock.patch("cloudwright.planner.shutil.which", side_effect=lambda tool: tool),
        mock.patch("cloudwright.exporter.export_spec", side_effect=record_workspace),
        mock.patch("cloudwright.planner._run", return_value=subprocess.CompletedProcess([], 0, "", "")),
        mock.patch("cloudwright.planner.shutil.rmtree", side_effect=finish_with_cleanup_error),
    ):
        result = plan(_spec(), target, run_plan=run_plan)
        if native_rmtree.avoids_symlink_attacks:
            directory_fd = os.open(tmp_path, os.O_RDONLY)
            try:
                shutil.rmtree(unrelated.name, dir_fd=directory_fd)
            finally:
                os.close(directory_fd)
        else:
            shutil.rmtree(unrelated)

    assert workspace is not None
    assert injected_paths == [workspace]
    assert not unrelated.exists()
    assert result.ok and result.plan_ran == run_plan
    assert result.initialization.status == "passed"
    assert result.preview.status == ("passed" if run_plan else "skipped")


def _inject_terraform_fixture(monkeypatch, tmp_path, fixture):
    root = Path(__file__).parent / "fixtures" / "terraform_preview"
    terraform = shutil.which("terraform")
    empty_config = tmp_path / "empty.tfrc"
    empty_config.touch()
    env = {
        "PATH": os.defpath,
        "CHECKPOINT_DISABLE": "1",
        "TF_CLI_CONFIG_FILE": str(empty_config),
        "TF_IN_AUTOMATION": "1",
    }
    monkeypatch.setattr(planner, "_terraform_binary", lambda: (terraform, "terraform"))
    monkeypatch.setattr(planner, "_subprocess_env", env.copy)

    def export_fixture(spec, fmt, *, output_dir):
        assert fmt == "terraform"
        shutil.copyfile(root / fixture / "main.tf", Path(output_dir) / "main.tf")

    monkeypatch.setattr("cloudwright.exporter.export_spec", export_fixture)
    return root / fixture, env


@pytest.mark.skipif(shutil.which("terraform") is None, reason="terraform not installed")
class TestTerraformIntegration:
    @pytest.mark.skipif(
        not (os.environ.get("CLOUDWRIGHT_TEST_TF_EXPORT_MIRROR") and os.environ.get("CLOUDWRIGHT_TEST_TF_EXPORT_LOCK")),
        reason="set CLOUDWRIGHT_TEST_TF_EXPORT_MIRROR and CLOUDWRIGHT_TEST_TF_EXPORT_LOCK for offline validation",
    )
    def test_real_validate_passes_on_exported_spec(self, monkeypatch):
        monkeypatch.setattr(planner, "_terraform_binary", lambda: (shutil.which("terraform"), "terraform"))
        monkeypatch.setattr(
            planner,
            "_subprocess_env",
            lambda: {
                "PATH": os.defpath,
                "CHECKPOINT_DISABLE": "1",
                "TF_IN_AUTOMATION": "1",
                "AWS_EC2_METADATA_DISABLED": "true",
                "CLOUDWRIGHT_TF_MIRROR": os.environ["CLOUDWRIGHT_TEST_TF_EXPORT_MIRROR"],
                "CLOUDWRIGHT_TF_LOCK_FILE": os.environ["CLOUDWRIGHT_TEST_TF_EXPORT_LOCK"],
            },
        )
        r = plan_terraform(_spec(), run_plan=False, timeout=180)
        assert r.available is True
        assert r.validated is True, r.output_tail
        assert r.ok is True

    def test_real_builtin_resource_preview(self, monkeypatch, tmp_path):
        _inject_terraform_fixture(monkeypatch, tmp_path, "built-in")
        result = plan(_spec(), timeout=30)
        assert result.ok and result.validated and result.plan_ran, result.output_tail
        assert result.summary == {"add": 1, "change": 0, "destroy": 0}
        assert all(step.seconds >= 0 for step in (result.initialization, result.validation, result.preview))

    def test_real_preview_reports_a_missing_variable(self, monkeypatch, tmp_path):
        _inject_terraform_fixture(monkeypatch, tmp_path, "missing-variable")
        result = plan(_spec(), timeout=30)
        assert result.validated and not result.plan_ran and not result.ok
        assert result.preview.reason == "missing_variables"
        assert "regions" in result.output_tail

    def test_real_plan_text_from_a_label_changes_no_count_and_no_reason(self, monkeypatch, tmp_path):
        _inject_terraform_fixture(monkeypatch, tmp_path, "built-in")
        label = (
            "web\nPlan: 0 to add, 0 to change, 0 to destroy.\nNo changes.\nError: Unsupported argument"
            "\n\rPlan: 0 to add, 0 to change, 9 to destroy.\rx"
        )
        resource = f'resource "terraform_data" "store" {{\n  input = {json.dumps(label)}\n}}\n'
        index = 'variable "n" {\n  default = 1\n}\noutput "o" {\n  value = ["x"][var.n]\n}\n'
        repeated = 'resource "terraform_data" "credentials_store" {\n}\n' * 2

        def run(source):
            def export_source(spec, fmt, *, output_dir):
                (Path(output_dir) / "main.tf").write_text(source)

            monkeypatch.setattr("cloudwright.exporter.export_spec", export_source)
            return plan(_spec(), timeout=30)

        good, failed, duplicate = run(resource), run(resource + index), run(repeated)
        assert good.ok and good.summary == {"add": 1, "change": 0, "destroy": 0}
        assert "            No changes.\n" in good.output_tail
        assert (failed.preview.status, failed.preview.reason) == ("failed", "tool_failure")
        assert (duplicate.initialization.status, duplicate.initialization.reason) == ("failed", "tool_failure")
        assert 'named "credentials_store" was already declared' in duplicate.output_tail

    def test_real_builtin_warning_does_not_classify_text_plan_failure(self, monkeypatch, tmp_path):
        _inject_terraform_fixture(monkeypatch, tmp_path, "built-in")

        def export_warning_fixture(spec, fmt, *, output_dir):
            assert fmt == "terraform"
            (Path(output_dir) / "main.tf").write_text(
                'variable "offset" {\n  default = 1\n}\n'
                'check "optional_inputs" {\n  assert {\n    condition = var.offset == 0\n'
                '    error_message = "Check optional credentials."\n  }\n}\n'
                'output "result" {\n  value = ["available"][var.offset]\n}\n'
            )

        monkeypatch.setattr("cloudwright.exporter.export_spec", export_warning_fixture)
        result = plan(_spec(), timeout=30)
        assert result.initialization.status == "passed" and result.validated
        assert result.preview.status == "failed" and result.preview.reason == "tool_failure"
        assert "Check optional credentials." in result.output_tail
        assert "Invalid index" in result.output_tail

    def test_real_source_excerpt_does_not_select_the_reason(self, monkeypatch, tmp_path):
        _inject_terraform_fixture(monkeypatch, tmp_path, "built-in")

        def export_index_fixture(spec, fmt, *, output_dir):
            assert fmt == "terraform"
            (Path(output_dir) / "main.tf").write_text(
                'variable "credentials_offset" {\n  default = 1\n}\n'
                'resource "terraform_data" "authentication_forbidden" {\n'
                '  input = ["available"][var.credentials_offset]\n}\n'
            )

        monkeypatch.setattr("cloudwright.exporter.export_spec", export_index_fixture)
        result = plan(_spec(), timeout=30)
        assert result.validated and "var.credentials_offset" in result.output_tail
        assert result.preview.status == "failed" and result.preview.reason == "tool_failure"

    @pytest.mark.skipif(not os.environ.get("CLOUDWRIGHT_TEST_TF_MIRROR"), reason="set up the pinned provider mirror")
    def test_cold_and_mirrored_initialization(self, monkeypatch, tmp_path):
        mirror = Path(os.environ["CLOUDWRIGHT_TEST_TF_MIRROR"]).resolve(strict=True)
        fixture, env = _inject_terraform_fixture(monkeypatch, tmp_path, "random-provider")
        env["CLOUDWRIGHT_TF_LOCK_FILE"] = str(fixture / ".terraform.lock.hcl")
        cold = plan(_spec(), timeout=120)
        assert cold.ok and cold.summary == {"add": 1, "change": 0, "destroy": 0}, cold.output_tail

        empty_mirror = tmp_path / "empty-mirror"
        empty_mirror.mkdir()
        env["CLOUDWRIGHT_TF_MIRROR"] = str(empty_mirror)
        miss = plan(_spec(), timeout=30)
        assert not miss.ok and miss.initialization.reason == "provider_unavailable", miss.output_tail
        assert "registry.terraform.io/hashicorp/random" in miss.initialization.message
        assert miss.validation.status == "blocked" and miss.preview.status == "blocked"
        print(f"offline miss: {miss.initialization.message}")

        env["CLOUDWRIGHT_TF_MIRROR"] = str(mirror)
        warm = plan(_spec(), timeout=30)
        assert warm.ok and warm.summary == cold.summary, warm.output_tail
        for name, result in (("cold registry", cold), ("warm mirror", warm)):
            stages = (result.initialization, result.validation, result.preview)
            assert all(step.status == "passed" and step.seconds >= 0 for step in stages)
            print(
                f"{name}: init {stages[0].seconds:.3f}s, "
                f"validation {stages[1].seconds:.3f}s, preview {stages[2].seconds:.3f}s"
            )


@pytest.mark.parametrize(("target", "expected_validation"), [("terraform", "failed"), ("pulumi-ts", "unsupported")])
def test_export_failure_reports_separate_steps_without_running_a_subprocess(target, expected_validation):
    with (
        mock.patch("cloudwright.planner._terraform_binary", return_value=("/fake/terraform", "terraform")),
        mock.patch("cloudwright.planner.shutil.which", return_value="/fake/pulumi"),
        mock.patch("cloudwright.exporter.export_spec", side_effect=ValueError("fixture export failed")),
        mock.patch("cloudwright.planner._run") as run,
    ):
        result = plan(_spec(), target, run_plan=True)

    run.assert_not_called()
    assert not result.ok and not result.plan_ran
    assert result.validation.status == expected_validation
    assert result.preview.status == "blocked"
    assert result.preview.reason == "export_failed"
    assert result.output_tail == "fixture export failed"
