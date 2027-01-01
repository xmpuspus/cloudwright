"""Migration CLI contract tests."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
import yaml
from cloudwright.migration import EvidenceEvaluator, MigrationPlanner, MigrationProject, run_demo
from cloudwright_cli.commands import migrate_cmd
from cloudwright_cli.main import app
from rich.console import Console
from typer.testing import CliRunner

runner = CliRunner()
ROOT = Path(__file__).parents[3]
EXAMPLES = ROOT / "examples" / "migrations"


@pytest.mark.parametrize(
    "target_cost, expected_row, payback",
    [
        (73_234.56, "Monthly increase PHP 1,234.56", False),
        (72_000, "Monthly savings PHP 0.00", False),
        (30_000, "Monthly savings PHP 42,000.00", True),
    ],
)
def test_migrate_plan_monthly_change(tmp_path: Path, target_cost, expected_row, payback):
    project = run_demo().project
    project.metadata["currency"] = "PHP"
    project.target.mappings[0].target_monthly_cost = target_cost
    path = tmp_path / "project.yaml"
    path.write_text(project.to_yaml())

    result = runner.invoke(app, ["migrate", "plan", str(path)])

    assert result.exit_code == 0
    rows = [" ".join(line.replace("│", " ").split()) for line in result.output.splitlines()]
    assert expected_row in rows
    assert ("Payback" in result.output) == payback


def test_migrate_plan_distinguishes_equal_net_costs(tmp_path: Path):
    project = yaml.safe_load((EXAMPLES / "ph-telco-project.yaml").read_text())
    mapping = project["target"]["mappings"][0]
    path = tmp_path / "project.yaml"

    def costs():
        path.write_text(yaml.safe_dump(project))
        result = runner.invoke(app, ["migrate", "plan", str(path)], env={"COLUMNS": "80"})
        assert result.exit_code == 0
        rows = [" ".join(line.replace("│", " ").split()) for line in result.output.splitlines()]
        net = rows.index("Net migration cost USD 1,235,000.00")
        assert rows[net + 1] == "Payback 29.40 months"
        return rows[net - 3 : net]

    assert costs() == [
        "One-time implementation cost USD 600,000.00",
        "Dual-run cost USD 647,000.00",
        "Less decommission credit USD 12,000.00",
    ]
    mapping["dual_run_months"] -= 1
    mapping["one_time_cost"] += 75_000
    assert costs() == [
        "One-time implementation cost USD 675,000.00",
        "Dual-run cost USD 572,000.00",
        "Less decommission credit USD 12,000.00",
    ]


def test_migrate_plan_shows_explicit_zero_costs(tmp_path: Path):
    project = run_demo().project
    project.metadata["currency"] = "PHP"
    for mapping in project.target.mappings:
        mapping.one_time_cost = mapping.dual_run_months = mapping.decommission_credit = 0
    path = tmp_path / "project.yaml"
    path.write_text(project.to_yaml())

    result = runner.invoke(app, ["migrate", "plan", str(path)])

    assert result.exit_code == 0
    assert "Conditional estimates" not in result.output
    rows = [" ".join(line.replace("│", " ").split()) for line in result.output.splitlines()]
    assert "One-time implementation cost PHP 0.00" in rows
    assert "Dual-run cost PHP 0.00" in rows
    assert "Less decommission credit PHP 0.00" in rows


def test_missing_target_prices_qualify_the_economics_table(tmp_path: Path):
    data = yaml.safe_load((EXAMPLES / "ph-telco-project.yaml").read_text())
    path = tmp_path / "project.yaml"
    rows = [row for row in data["target"]["mappings"] if row["disposition"] != "retire"]
    args = ["migrate", "plan", str(path)]

    def table():
        path.write_text(yaml.safe_dump(data))
        result = runner.invoke(app, args)
        assert result.exit_code == 0
        return result.output.split("Migration economics", 1)[1]

    assert "Conditional" not in table()
    for row in rows:
        del row["target_monthly_cost"]
    output = table()
    assert output.index("Missing inputs treated as zero") < output.index("Measure")
    assert "6.51 months" in output
    machine = runner.invoke(app, ["--json", *args])
    assert machine.exit_code == 0
    assert len(json.loads(machine.output)["data"]["assessment"]["transition"]["warnings"]) == 8
    for row in rows:
        row["target_monthly_cost"] = 0
    assert "Conditional" not in table()


def test_migrate_help_lists_offline_commands():
    result = runner.invoke(app, ["migrate", "--help"])

    assert result.exit_code == 0
    assert "packs" in result.output
    assert "plan" in result.output
    assert "verify" in result.output
    assert "demo" in result.output


def test_migrate_packs_supports_human_and_json_output():
    human = runner.invoke(app, ["migrate", "packs"])
    machine = runner.invoke(app, ["--json", "migrate", "packs"])

    assert human.exit_code == 0
    assert "Philippine telecommunications" in human.output
    assert machine.exit_code == 0
    payload = json.loads(machine.output)["data"]
    assert payload["packs"][0]["name"] == "ph_telco"


def test_migrate_plan_renders_waves_and_writes_assessment(tmp_path: Path):
    output = tmp_path / "assessment.yaml"
    result = runner.invoke(
        app,
        ["migrate", "plan", str(EXAMPLES / "ph-telco-project.yaml"), "-o", str(output)],
    )

    assert result.exit_code == 0
    assert "PH telco hybrid service migration" in result.output
    assert "Wave 5" in result.output
    assert "Monthly savings" in result.output
    assert output.exists()
    assessment = yaml.safe_load(output.read_text())
    assert assessment["transition"]["complete"] is True
    assert result.output.count(assessment["assessment_id"]) == 1
    assert "Plan warnings" not in result.output
    assert len(assessment["assurance"]["criteria"]) == 22


@pytest.mark.parametrize("width", [80, 120])
def test_plan_distinguishes_actions_with_the_same_source_name(tmp_path: Path, width: int):
    project = run_demo().project
    for asset in project.estate.assets:
        if asset.id in {"dc-platform", "observability", "legacy-monitor"}:
            asset.name = "Monitor"
    path = tmp_path / "project.yaml"
    path.write_text(project.to_yaml())

    result = runner.invoke(app, ["migrate", "plan", str(path)], env={"COLUMNS": str(width)})

    assert result.exit_code == 0
    actions = [line.split("│")[2].strip() for line in result.output.splitlines() if "Monitor" in line]
    assert actions == [
        "Monitor — dc-platform (relocate)",
        "Monitor — observability (replatform)",
        "Monitor — legacy-monitor (retire)",
    ]


def test_incomplete_plan_shows_id_and_each_planner_warning(tmp_path: Path):
    project = yaml.safe_load((EXAMPLES / "manufacturing-erp-project.yaml").read_text())
    project["estate"]["assets"].append({"id": "archive", "name": "Old archive", "kind": "data"})
    project["target"]["mappings"][0]["rollback"] = ""
    project["name"] = "[red]Plan[/red]"
    project["estate"]["assets"][0]["name"] = "[bold]Network[/bold]\nUnit"
    path = tmp_path / "project.yaml"
    path.write_text(yaml.safe_dump(project))
    args = ["migrate", "plan", str(path)]

    human = runner.invoke(app, args, env={"COLUMNS": "120"})
    machine = runner.invoke(app, ["--json", *args])
    assert human.exit_code == machine.exit_code == 0
    assessment = json.loads(machine.output)["data"]["assessment"]
    assert assessment["transition"]["complete"] is False
    assert "Incomplete" in human.output
    assert human.output.count(f"Assessment ID: {assessment['assessment_id']}") == 1
    assert human.output.count("Plan warnings") == 1
    assert human.output.count("Source asset archive has no target mapping") == 1
    assert human.output.count("Source asset plant-network has no rollback procedure") == 1
    assert "[red]Plan[/red]" in human.output
    assert "[bold]Network[/bold] Unit" in human.output


def test_migrate_plan_has_stable_json_envelope():
    result = runner.invoke(
        app,
        ["--json", "migrate", "plan", str(EXAMPLES / "manufacturing-erp-project.yaml")],
    )

    assert result.exit_code == 0
    payload = json.loads(result.output)["data"]
    assert payload["assessment"]["project_name"] == "Manufacturing ERP and plant data migration"
    assert payload["assessment"]["domain_pack"] is None
    assert len(payload["assessment"]["transition"]["waves"]) == 3


def test_migrate_verify_closes_and_writes_evidence_pack(tmp_path: Path):
    evidence_pack = tmp_path / "evidence-pack.yaml"

    result = runner.invoke(
        app,
        [
            "migrate",
            "verify",
            str(EXAMPLES / "ph-telco-project.yaml"),
            str(EXAMPLES / "ph-telco-evidence.yaml"),
            "-o",
            str(evidence_pack),
        ],
    )

    assert result.exit_code == 0
    assert "Ready to close" in result.output
    assert evidence_pack.exists()
    assert yaml.safe_load(evidence_pack.read_text())["closed"] is True


@pytest.mark.parametrize("scenario, status", [("complete", 0), ("missing-evidence", 2)])
@pytest.mark.parametrize("filename", ["wave.yaml", "wave[blue].yaml", "wave[1].yaml", "wave\npart.yaml"])
def test_verify_confirms_literal_evidence_filename(tmp_path: Path, monkeypatch, scenario, status, filename):
    monkeypatch.chdir(tmp_path)
    demo = run_demo(scenario=scenario)
    Path("project.yaml").write_text(demo.project.to_yaml())
    Path("evidence.yaml").write_text(demo.evidence.to_yaml())
    args = ["migrate", "verify", "project.yaml", "evidence.yaml", "--output", filename]

    result = runner.invoke(app, args)

    assert result.exit_code == status
    assert Path(filename).read_text() == demo.evidence_pack.to_yaml()
    assert result.output.splitlines()[-1] == "Evidence pack written to " + filename.replace("\n", " ")


def test_migrate_verify_returns_nonzero_for_missing_blocking_evidence(tmp_path: Path):
    blocked_evidence = tmp_path / "blocked-evidence.yaml"
    evidence = yaml.safe_load((EXAMPLES / "ph-telco-evidence.yaml").read_text())
    evidence["observations"] = [
        item for item in evidence["observations"] if item["criterion_id"] != "subscriber-record-parity"
    ]
    blocked_evidence.write_text(yaml.safe_dump(evidence, sort_keys=False))

    result = runner.invoke(
        app,
        ["--json", "migrate", "verify", str(EXAMPLES / "ph-telco-project.yaml"), str(blocked_evidence)],
    )

    assert result.exit_code == 2
    payload = json.loads(result.output)["data"]
    assert payload["evidence_pack"]["closed"] is False
    assert payload["evidence_pack"]["passed"] == 21
    assert payload["evidence_pack"]["blocking_failures"] == 1


def test_migrate_verify_locates_each_evidence_exception(tmp_path: Path):
    demo = run_demo()
    demo.evidence.observations = [
        obs for obs in demo.evidence.observations if obs.criterion_id != "subscriber-record-parity"
    ]
    rollback = next(obs for obs in demo.evidence.observations if obs.criterion_id == "wave-2-rollback-ready")
    rollback.value = False
    evidence = tmp_path / "evidence.yaml"
    evidence.write_text(demo.evidence.to_yaml())
    project = tmp_path / "project.yaml"
    project.write_text(demo.project.to_yaml())
    args = ["migrate", "verify", str(project), str(evidence)]

    human = runner.invoke(app, args, env={"COLUMNS": "160"})
    assert human.exit_code == 2
    rows = [line.strip("│").split("│") for line in human.output.split("Evidence exceptions")[0].splitlines()]
    cells = [[cell.strip() for cell in row] for row in rows]
    assert ["Wave 2", "1/1", "0", "1", "0", "1 blocking"] in cells
    assert ["Wave 5", "17/18", "17", "0", "1", "1 blocking"] in cells
    assert ["Project-wide", "No criteria", "—", "—", "—", "—"] in cells
    assert "20 passed | 1 failed | 1 missing | 2 blocking" in human.output
    assert "Wave 2" in human.output and "Failed" in human.output
    assert "Need wave_2_rollback_ready is true from change-record" in human.output
    assert "Wave 5" in human.output and "Missing" in human.output
    assert "Need subscriber_record_parity_percent >= 100 percent from reconciliation-job" in human.output

    receipt = tmp_path / "receipt.yaml"
    machine = runner.invoke(app, ["--json", *args, "-o", str(receipt)])
    assert machine.exit_code == 2
    expected = EvidenceEvaluator().evaluate(demo.assessment, demo.evidence).as_dict()
    assert json.loads(machine.output)["data"] == {"evidence_pack": expected}
    assert yaml.safe_load(receipt.read_text()) == expected


def test_project_wide_advisory_exception_keeps_its_scope(monkeypatch):
    demo = run_demo()
    criterion = next(item for item in demo.assessment.assurance.criteria if item.wave == 1)
    criterion.wave = None
    criterion.blocking = False
    demo.evidence.observations = [obs for obs in demo.evidence.observations if obs.criterion_id != criterion.id]
    pack = EvidenceEvaluator().evaluate(demo.assessment, demo.evidence)
    console = Console(width=160)
    monkeypatch.setattr(migrate_cmd, "console", console)

    with console.capture() as capture:
        migrate_cmd._render_evidence(pack, demo.assessment)
    output = capture.get()
    assert "Ready to close" in output and "0 blocking" in output
    assert "Project-wide" in output and "Advisory" in output and "Missing" in output
    coverage, exceptions = output.split("Evidence exceptions")
    assert "1 advisory" in coverage and "0/1" in coverage
    assert "No criteria" in coverage
    assert "Project-wide" in exceptions and "Wave 1" not in exceptions


@pytest.mark.parametrize("stale", [True, False])
def test_verify_counts_stale_and_zero_values_as_recorded_failures(tmp_path: Path, stale: bool):
    demo = run_demo()
    observation = next(o for o in demo.evidence.observations if o.criterion_id == "subscriber-record-parity")
    if stale:
        observation.observed_at = demo.assessment.evidence_not_before.replace(year=2019)
    else:
        observation.value = 0
    project, evidence = tmp_path / "project.yaml", tmp_path / "evidence.yaml"
    project.write_text(demo.project.to_yaml())
    evidence.write_text(demo.evidence.to_yaml())
    result = runner.invoke(app, ["migrate", "verify", str(project), str(evidence)], env={"COLUMNS": "80"})
    assert result.exit_code == 2
    assert "Wave 5 18/18 17 1 0 1 blocking" in " ".join(result.output.replace("│", " ").split())


def test_verify_explains_incomplete_plan_even_with_all_evidence(tmp_path: Path):
    demo = run_demo()
    data = demo.project.as_dict()
    del data["target"]["mappings"][0]["target_monthly_cost"]
    project, evidence = tmp_path / "project.yaml", tmp_path / "evidence.yaml"
    args = ["migrate", "verify", str(project), str(evidence)]
    for rollback in (True, False):
        if not rollback:
            data["target"]["mappings"][0]["rollback"] = ""
        project.write_text(yaml.safe_dump(data))
        demo.evidence.assessment_id = MigrationPlanner().plan(MigrationProject.model_validate(data)).assessment_id
        evidence.write_text(demo.evidence.to_yaml())
        result = runner.invoke(app, args, env={"COLUMNS": "80"})
        assert result.exit_code == (0 if rollback else 2)
        assert "22 passed | 0 failed | 0 missing | 0 blocking" in result.output
        assert "Conditional estimates" not in result.output
        assert ("no rollback procedure" in result.output) == (not rollback)
        assert "Evidence coverage" in result.output

    demo.evidence.assessment_id = "0" * 64
    evidence.write_text(demo.evidence.to_yaml())
    rejected = runner.invoke(app, args)
    assert rejected.exit_code != 0 and "Evidence coverage" not in rejected.output


def test_migrate_verify_manufacturing_portable_json_pair(tmp_path: Path):
    files = []
    for kind in ("project", "evidence"):
        document = yaml.safe_load((EXAMPLES / f"manufacturing-erp-{kind}.yaml").read_text(encoding="utf-8"))
        path = tmp_path / f"{kind}.json"
        path.write_text(json.dumps(document, default=str), encoding="utf-8")
        files.append(str(path))
    result = runner.invoke(app, ["--json", "migrate", "verify", *files])
    assert result.exit_code == 0
    evidence = json.loads(result.stdout)["data"]["evidence_pack"]
    assert evidence["closed"] is True
    assert evidence["passed"] == 3


def test_migrate_verify_rejects_a_client_supplied_assessment(tmp_path: Path):
    forged_assessment = tmp_path / "forged-assessment.yaml"
    forged_assessment.write_text(
        yaml.safe_dump(
            {
                "project_name": "prod-cutover",
                "transition": {
                    "project_name": "prod-cutover",
                    "complete": True,
                    "waves": [],
                    "economics": {},
                },
                "assurance": {"criteria": []},
            }
        )
    )
    evidence = tmp_path / "evidence.yaml"
    evidence.write_text(yaml.safe_dump({"project_name": "prod-cutover", "observations": []}))

    result = runner.invoke(app, ["migrate", "verify", str(forged_assessment), str(evidence)])

    assert result.exit_code != 0
    assert "Ready to close" not in result.output


def test_migrate_demo_runs_packaged_project_in_human_and_json_modes():
    human = runner.invoke(app, ["migrate", "demo"])
    machine = runner.invoke(app, ["--json", "migrate", "demo"])

    assert human.exit_code == 0
    assert "Ready to close" in human.output
    assert "5 waves" in human.output
    assert machine.exit_code == 0
    payload = json.loads(machine.output)["data"]
    assert payload["assessment"]["domain_pack"] == "ph_telco"
    assert payload["evidence_pack"]["closed"] is True


def test_migrate_demo_streams_one_compact_ndjson_record():
    result = runner.invoke(app, ["--json", "--stream", "migrate", "demo"])

    assert result.exit_code == 0
    lines = result.output.splitlines()
    assert len(lines) == 1
    assert lines[0] == lines[0].strip()
    decoded = json.loads(lines[0])
    assert json.dumps(decoded, separators=(",", ":")) == lines[0]
    payload = decoded["data"]
    assert payload["evidence_pack"]["closed"] is True


def test_migrate_plan_rejects_more_than_200_source_assets(tmp_path: Path):
    project_file = tmp_path / "oversized.yaml"
    project_file.write_text(
        yaml.safe_dump(
            {
                "name": "Oversized move",
                "evidence_not_before": "2026-08-24T00:00:00Z",
                "estate": {
                    "name": "Current",
                    "assets": [
                        {"id": f"asset-{index}", "name": f"Asset {index}", "kind": "application"}
                        for index in range(201)
                    ],
                },
                "target": {
                    "name": "Target",
                    "mappings": [
                        {"source_asset_id": f"asset-{index}", "disposition": "retain"} for index in range(201)
                    ],
                },
            }
        )
    )

    result = runner.invoke(app, ["migrate", "plan", str(project_file)])

    assert result.exit_code == 1
    assert "201 source assets" in result.output


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes are not available")
def test_migrate_plan_rejects_named_pipe_input(tmp_path: Path):
    project_file = tmp_path / "project.yaml"
    os.mkfifo(project_file)

    result = runner.invoke(app, ["migrate", "plan", str(project_file)])

    assert result.exit_code == 1
    assert "regular file" in result.output


def test_migrate_output_write_does_not_follow_swapped_symlink(tmp_path: Path, monkeypatch):
    output = tmp_path / "assessment.yaml"
    output.write_text("old assessment")
    protected = tmp_path / "protected.txt"
    protected.write_text("keep me")

    def swap_output_for_symlink(path: Path, directory_descriptor: int, ctx) -> bool:
        path.unlink()
        path.symlink_to(protected)
        return True

    monkeypatch.setattr(migrate_cmd, "_confirm_output_overwrite", swap_output_for_symlink)

    result = runner.invoke(
        app,
        ["migrate", "plan", str(EXAMPLES / "manufacturing-erp-project.yaml"), "-o", str(output)],
    )

    assert result.exit_code == 0
    assert protected.read_text() == "keep me"
    assert output.is_symlink() is False
    assert yaml.safe_load(output.read_text())["project_name"] == "Manufacturing ERP and plant data migration"


def test_migrate_output_write_stays_bound_to_validated_directory(tmp_path: Path, monkeypatch):
    output_directory = tmp_path / "output"
    output_directory.mkdir()
    output = output_directory / "assessment.yaml"
    output.write_text("old assessment")
    moved_directory = tmp_path / "validated-output"
    redirected_directory = tmp_path / "redirected-output"
    redirected_directory.mkdir()
    redirected_output = redirected_directory / "assessment.yaml"
    redirected_output.write_text("keep me")

    def replace_parent_with_symlink(path: Path, directory_descriptor: int, ctx) -> bool:
        output_directory.rename(moved_directory)
        output_directory.symlink_to(redirected_directory, target_is_directory=True)
        return True

    monkeypatch.setattr(migrate_cmd, "_confirm_output_overwrite", replace_parent_with_symlink)

    result = runner.invoke(
        app,
        ["migrate", "plan", str(EXAMPLES / "manufacturing-erp-project.yaml"), "-o", str(output)],
    )

    assert result.exit_code == 0
    assert redirected_output.read_text() == "keep me"
    assert yaml.safe_load((moved_directory / "assessment.yaml").read_text())["project_name"] == (
        "Manufacturing ERP and plant data migration"
    )
