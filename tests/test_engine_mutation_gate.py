"""Run the relevant offline engine checks against the current worktree."""

import os
import site
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ("core", "cli", "web", "mcp")
TESTS = {
    "core-price": (
        "test_catalog",
        "test_formula",
        "test_cost",
        "test_cost_honesty",
        "test_cost_v160",
        "test_gcp_deployment_pricing",
    ),
    "core-design": (
        "test_design_requirements",
        "test_two_stage_prompting",
        "test_post_validate_conditional",
        "test_llm_provider",
        "test_constraint_propagation",
        "test_conversation_context",
        "test_architect_chat",
    ),
    "core-schema": ("test_spec", "test_parsing_robust", "test_boundary_in_spec", "test_connection_kind"),
    "core-plan": (
        "test_planner",
        "test_exporter",
        "test_exporter_pulumi_dispatch",
        "test_hcl_escape",
        "test_gcp_deployment_pricing",
        "test_cost_honesty::test_vm_comparison_prices_the_sku_exported_by_the_target",
        "test_cost_honesty::test_azure_vm_pricing_and_export_share_the_legacy_size_selectors",
        "test_cost_honesty::test_existing_ec2_vm_uses_the_exported_sku_in_strict_comparison",
        "test_cost_honesty::test_vm_quote_and_exports_agree_on_replicas",
        "test_cost_honesty::test_invalid_vm_counts_are_rejected_in_both_price_policies_and_exports",
    ),
    "core-policy": (
        "test_change_review",
        "test_critique",
        "test_policy",
        "test_scorer",
        "test_validator",
        "test_review_validator_identity",
        "test_validator_fedramp",
        "test_validator_fedramp_gdpr",
    ),
    "core-session": ("test_session_store_atomic", "test_conversation_persistence", "test_conversation_context"),
    "core-release": ("test_release_metadata",),
    "cli-price": (
        "test_design_requirements_cli",
        "test_cli::TestCostCommand",
        "test_cli::TestCatalogSubcommands",
        "test_cli::TestJsonOutput::test_json_flag_cost",
    ),
    "cli-design": ("test_design_requirements_cli", "test_modify_cmd"),
    "cli-review": ("test_check_cmd",),
    "cli-plan": ("test_plan_cmd", "test_cli::TestExportCommand"),
    "cli-entry": (
        "test_integrate",
        "test_cli::TestAppHelp",
        "test_cli::TestVersionFlag",
        "test_cli::TestErrorHandling",
        "test_cli::TestJsonOutput",
    ),
    "web-price": ("test_api::TestCostAPI", "test_api::TestCatalogAPI"),
    "web-design": ("test_design_returns_usage", "test_design_stream_async", "test_chat_stream_cancellation"),
    "web-plan": ("test_plan_api", "test_api::TestExportAPI"),
    "web-review": ("test_review_and_oscal", "test_api::TestValidateAPI"),
    "web-spec": ("test_spec_editor", "test_spec_size_limits"),
    "web-health": ("test_health_endpoint", "test_api::TestHealth"),
    "mcp-design": ("test_design_tool",),
    "mcp-plan": ("test_plan_tool",),
    "mcp-review": ("test_review_tool", "test_compliance_tool"),
    "mcp-session": ("test_session_lifecycle", "test_session_ttl"),
    "action-writer": ("test_trusted_publisher", "test_render_comment"),
    "action-producer": ("test_action_adapter", "test_runtime_bounds"),
}
PRICING = ("core-price", "cli-price", "web-price", "web-health", "core-policy", "mcp-review")
DESIGN = ("core-design", "core-schema", "cli-design", "web-design", "mcp-design")
PLAN = ("core-plan", "cli-plan", "web-plan", "mcp-plan")
REVIEW = ("core-policy", "cli-review", "web-review", "mcp-review")
ROUTES = {
    "packages/core/cloudwright/catalog/formula.py": PRICING,
    "packages/core/cloudwright/catalog/store.py": (*PRICING, "core-design"),
    "packages/core/cloudwright/change_review.py": (*REVIEW, "action-writer"),
    "packages/core/cloudwright/cost.py": (*PRICING, *REVIEW, "core-design"),
    "packages/core/cloudwright/critique.py": REVIEW,
    "packages/core/cloudwright/deployment_regions.py": (*PRICING, *DESIGN, *PLAN, *REVIEW),
    "packages/core/cloudwright/design_constraints.py": (*DESIGN, "core-price"),
    "packages/core/cloudwright/designer.py": (*DESIGN, "core-policy", "core-price"),
    "packages/core/cloudwright/exporter/terraform/__init__.py": (*PLAN, "core-price"),
    "packages/core/cloudwright/exporter/terraform/common.py": (*PLAN, "core-price"),
    "packages/core/cloudwright/exporter/terraform/gcp.py": (*PLAN, "core-price", "core-design"),
    "packages/core/cloudwright/llm/__init__.py": (*DESIGN, "web-health"),
    "packages/core/cloudwright/parsing.py": (*DESIGN, "core-price"),
    "packages/core/cloudwright/planner.py": PLAN,
    "packages/core/cloudwright/policy.py": (*REVIEW, "core-plan"),
    "packages/core/cloudwright/providers/__init__.py": (*PLAN, *PRICING, "core-design"),
    "packages/core/cloudwright/providers/aws.py": (*PLAN, *PRICING, "core-design"),
    "packages/core/cloudwright/providers/gcp.py": (*PLAN, *PRICING, "core-design"),
    "packages/core/cloudwright/scorer.py": REVIEW,
    "packages/core/cloudwright/session.py": (*DESIGN, "core-session", "mcp-session"),
    "packages/core/cloudwright/spec.py": (*DESIGN, *PRICING, *REVIEW, "web-spec"),
    "packages/core/cloudwright/validator.py": (*REVIEW, "core-design"),
    "packages/cli/cloudwright_cli/commands/check_cmd.py": ("cli-review",),
    "packages/cli/cloudwright_cli/commands/compare.py": ("cli-price",),
    "packages/cli/cloudwright_cli/commands/cost.py": ("cli-price", "cli-entry"),
    "packages/cli/cloudwright_cli/commands/design.py": ("cli-design", "cli-entry"),
    "packages/cli/cloudwright_cli/commands/integrate_cmd.py": ("cli-entry",),
    "packages/cli/cloudwright_cli/commands/plan_cmd.py": ("cli-plan", "cli-entry"),
    "packages/cli/cloudwright_cli/main.py": ("cli-entry", "cli-price", "cli-design", "cli-plan", "cli-review"),
    "packages/cli/cloudwright_cli/output.py": ("cli-entry", "cli-price", "cli-design", "cli-plan", "cli-review"),
    "packages/web/cloudwright_web/app.py": tuple(name for name in TESTS if name.startswith("web-")),
    "packages/web/cloudwright_web/routers/__init__.py": tuple(name for name in TESTS if name.startswith("web-")),
    "packages/web/cloudwright_web/routers/cost.py": ("web-price", "web-design", "web-review", "web-spec"),
    "packages/web/cloudwright_web/routers/design.py": ("web-design", "web-review", "web-health"),
    "packages/web/cloudwright_web/routers/export.py": ("web-plan", "web-spec"),
    "packages/web/cloudwright_web/routers/health.py": ("web-health",),
    "packages/web/cloudwright_web/routers/plan.py": ("web-plan",),
    "packages/web/cloudwright_web/routers/review.py": ("web-review",),
    "packages/web/cloudwright_web/routers/spec.py": ("web-spec",),
    "packages/web/cloudwright_web/singletons.py": ("web-design", "web-health", "web-price", "web-review"),
    "packages/mcp/cloudwright_mcp/tools/cost.py": ("mcp-review",),
    "packages/mcp/cloudwright_mcp/tools/design.py": ("mcp-design", "mcp-review"),
    "packages/mcp/cloudwright_mcp/tools/plan.py": ("mcp-plan",),
    "packages/mcp/cloudwright_mcp/tools/review.py": ("mcp-review",),
    ".github/actions/cloudwright-pr-comment/action_runtime.py": ("action-producer",),
    ".github/actions/cloudwright-pr-comment/public_report.py": ("action-producer",),
    ".github/actions/cloudwright-pr-comment/publish_trusted.py": ("action-writer",),
    ".github/actions/cloudwright-pr-comment/render_comment.py": ("action-writer",),
    ".github/actions/cloudwright/format-comment.py": ("action-writer",),
}
EXCLUSIONS = "not test_terraform_validate"


def selected_suites():
    diff = subprocess.check_output(["git", "diff", "--name-only", "-z", "HEAD"], cwd=ROOT, timeout=10)
    paths = {os.fsdecode(path) for path in diff.split(b"\0") if path}
    routes = [
        ROUTES.get(path, PLAN if path.startswith("packages/core/cloudwright/exporter/") else ()) for path in paths
    ]
    if not routes or any(not suites for suites in routes):
        return paths, set(TESTS)
    return paths, {suite for suites in routes for suite in suites}


def test_engine_mutation_gate(tmp_path):
    changed, suites = selected_suites()
    print("Changed paths:", sorted(changed))
    print("Test suites:", sorted(suites))
    blocked = {
        "CLOUDWRIGHT_API_KEY",
        "CLOUDWRIGHT_REQUIRE_AUTH",
        "CLOUDWRIGHT_LLM_PROVIDER",
        "ANTHROPIC_AUTH_TOKEN",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_PROFILE",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "CLOUDWRIGHT_TEST_TF_EXPORT_MIRROR",
        "CLOUDWRIGHT_TEST_TF_EXPORT_LOCK",
        "CLOUDWRIGHT_TEST_TF_MIRROR",
    }
    env = {key: value for key, value in os.environ.items() if key not in blocked} | {
        "HOME": str(tmp_path),
        "PYTHONUSERBASE": site.getuserbase(),
        "PYTHONPATH": os.pathsep.join(str(ROOT / "packages" / package) for package in PACKAGES),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHON_DOTENV_DISABLED": "1",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "ANTHROPIC_API_KEY": "",
        "OPENAI_API_KEY": "",
        "ANTHROPIC_BASE_URL": "http://127.0.0.1:9",
        "OPENAI_BASE_URL": "http://127.0.0.1:9",
        "AWS_EC2_METADATA_DISABLED": "true",
        "CHECKPOINT_DISABLE": "1",
    }
    subprocess.run(
        [
            sys.executable,
            "-c",
            "from pathlib import Path; import importlib,sys; "
            "assert all(Path(importlib.import_module(name).__file__).resolve().is_relative_to(Path(sys.argv[1])) "
            "for name in ('cloudwright','cloudwright_cli','cloudwright_web','cloudwright_mcp'))",
            str(ROOT),
        ],
        cwd=ROOT,
        env=env,
        timeout=15,
        check=True,
    )
    for package in (*PACKAGES, "action"):
        test_root = (
            ROOT / ".github/actions/cloudwright-pr-comment/tests"
            if package == "action"
            else ROOT / "packages" / package / "tests"
        )
        selected = {selector for suite in suites if suite.startswith(package + "-") for selector in TESTS[suite]}
        selectors = sorted(
            selector for selector in selected if not any(selector.startswith(parent + "::") for parent in selected)
        )
        if not selectors:
            continue
        args = []
        for selector in selectors:
            module, separator, case = selector.partition("::")
            args.append(str(test_root / (module + ".py")) + separator + case)
        command = [
            sys.executable,
            "-m",
            "pytest",
            "-xq",
            "-p",
            "pytest_asyncio.plugin",
            "-m",
            "not slow and not e2e",
            "-k",
            EXCLUSIONS,
            *args,
        ]
        result = subprocess.run(command, cwd=ROOT, env=env, timeout=150, check=False)
        assert result.returncode == 0, f"{package} selected cases exited {result.returncode}"
