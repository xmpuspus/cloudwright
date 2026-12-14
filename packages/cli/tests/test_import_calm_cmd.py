"""Exercise the normal import and cost commands on the independent FINOS fixture."""

import json
from pathlib import Path

from cloudwright.spec import ArchSpec
from cloudwright_cli.main import app
from typer.testing import CliRunner

FIXTURES = Path(__file__).parents[2] / "core" / "tests" / "fixtures" / "calm-import"
RUNNER = CliRunner()


def _command(source=None):
    return [
        "import",
        str(source or FIXTURES / "signup.filled.json"),
        "--schema-map",
        str(FIXTURES / "mapping.json"),
        "--mapping",
        str(FIXTURES / "sku-map.json"),
    ]


def test_machine_import_recovers_source_mapping_and_supported_yaml(tmp_path):
    source = FIXTURES / "signup.architecture.json"
    output = tmp_path / "selected.yaml"
    original = tmp_path / "original.json"
    report = tmp_path / "mapping-report.json"
    supported = tmp_path / "supported.yaml"
    result = RUNNER.invoke(
        app,
        [
            "--json",
            *_command(source),
            "--name",
            "Signup",
            "--output",
            str(output),
            "--original-output",
            str(original),
            "--report-output",
            str(report),
            "--supported-output",
            str(supported),
        ],
    )
    assert result.exit_code == 0, result.output
    assert original.read_bytes() == source.read_bytes()
    payload = json.loads(result.stdout)["data"]
    assert json.loads(report.read_bytes()) == payload["report"]
    assert ArchSpec.from_file(output).name == "Signup"
    assert ArchSpec.from_file(supported).model_dump(mode="json") == payload["supported_projection"]
    assert len(payload["spec"]["components"]) == 5
    assert len(payload["supported_projection"]["components"]) == 3
    assert len(payload["report"]["relationships"]) == 4

    cost = RUNNER.invoke(app, ["--json", "cost", str(output)])
    assert cost.exit_code == 0, cost.output
    estimate = json.loads(cost.stdout)["data"]["estimate"]
    assert estimate["monthly_total"] is None
    assert estimate["priced_subtotal"] == 533.09
    assert estimate["unpriced_components"] == ["conference-website", "k8s-cluster"]


def test_human_import_respects_node_and_edge_selection():
    result = RUNNER.invoke(
        app,
        [
            *_command(),
            "--node",
            "attendees",
            "--node",
            "attendees-store",
            "--relationship",
            "attendees-attendees-store",
        ],
    )
    assert result.exit_code == 0, result.output
    spec = ArchSpec.from_yaml(result.stdout)
    assert [row.id for row in spec.components] == ["attendees", "attendees-store"]
    assert [row.target for row in spec.connections] == ["attendees-store"]
    assert "2 mapped deployment components" in result.stderr


def test_existing_artifact_is_preserved_without_partial_output(tmp_path):
    existing = tmp_path / "existing.json"
    existing.write_bytes(b"keep me")
    output = tmp_path / "new.yaml"

    result = RUNNER.invoke(app, ["--json", *_command(), "--output", str(output), "--original-output", str(existing)])
    assert result.exit_code != 0
    assert "already exists" in result.stdout
    assert existing.read_bytes() == b"keep me"
    assert not output.exists()
