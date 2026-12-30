"""The CALM projection and policy use the handoff's fixed external fixtures."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from cloudwright.calm import CALM_SCHEMA, SCHEMA_DIGEST, VALIDATOR_VERSION, ApprovedPattern, validate
from cloudwright.exporter import FORMATS
from cloudwright.exporter.calm import CalmIdentityError, CalmRelationshipMap, project
from cloudwright.spec import ArchSpec, Connection
from pydantic import ValidationError

CORE = Path(__file__).resolve().parents[1]
ROOT = CORE.parents[1]
EXAMPLE = ROOT / "examples" / "calm"
TEST_FIXTURES = Path(__file__).parent / "fixtures" / "calm"
APPROVED_DIGEST = "3cc53ea59b01efa48d93471c3e6d19dcc416259fb0b390bd911daffe3c2c5113"


@pytest.fixture
def base() -> ArchSpec:
    return ArchSpec.from_file(CORE / "cloudwright" / "data" / "templates" / "three_tier_web.yaml")


@pytest.fixture
def mapping() -> CalmRelationshipMap:
    return CalmRelationshipMap.from_file(EXAMPLE / "by-id.relationships.json")


@pytest.fixture
def policy() -> ApprovedPattern:
    return ApprovedPattern.from_file(EXAMPLE / "by-id.pattern.json", APPROVED_DIGEST)


@pytest.fixture
def validator() -> str:
    configured = os.environ.get("CLOUDWRIGHT_CALM_BIN")
    executable = shutil.which(configured or "calm")
    if configured and not executable:
        pytest.fail("CLOUDWRIGHT_CALM_BIN does not identify an executable")
    if not executable:
        pytest.skip(f"Install the pinned CALM validator {VALIDATOR_VERSION} for strict integration checks")
    return str(Path(executable).resolve())


def _relationship(document: dict, relationship_id: str) -> dict:
    return next(edge for edge in document["relationships"] if edge["unique-id"] == relationship_id)


def test_projection_preserves_typed_nodes_sizing_ports_and_allowlisted_metadata(base, mapping):
    web = next(component for component in base.components if component.id == "web")
    web.config.update({"region": "us-west-2", "estimated_gb": 0, "api_key": "PRIVATE_VALUE", "unknown": [True]})
    result = project(base, mapping)
    nodes = {node["unique-id"]: node for node in result.architecture["nodes"]}
    assert result.architecture["$schema"] == CALM_SCHEMA
    assert {name: node["node-type"] for name, node in nodes.items()} == {
        "alb": "network",
        "cdn": "network",
        "db": "database",
        "web": "service",
    }
    metadata = nodes["web"]["metadata"]["cloudwright"]
    assert (metadata["provider"], metadata["region"], metadata["service"], metadata["tier"]) == (
        "aws",
        "us-west-2",
        "ec2",
        2,
    )
    assert metadata["config"] == {
        "count": 2,
        "instance_type": "m5.large",
        "auto_scaling": True,
        "estimated_gb": 0,
    }
    assert "PRIVATE_VALUE" not in result.to_json()
    db_edge = _relationship(result.architecture, "database-access")
    assert db_edge["protocol"] == "TCP"
    assert db_edge["metadata"]["cloudwright"]["port"] == 5432
    assert db_edge["metadata"]["cloudwright"]["destination_interface"] == "db-tcp-5432"
    assert nodes["db"]["interfaces"] == [{"unique-id": "db-tcp-5432", "port": 5432}]
    assert web.config["api_key"] == "PRIVATE_VALUE"


def test_export_format_can_write_architecture_and_relationship_map(base, tmp_path):
    assert "calm" in FORMATS
    base.components[0].config["private_setting"] = "{other_setting}\n"
    payload = base.export("calm", output_dir=str(tmp_path))
    assert json.loads(payload) == json.loads((tmp_path / "architecture.calm.json").read_bytes())
    sidecar = CalmRelationshipMap.from_file(tmp_path / "relationships.calm-map.json")
    assert len(sidecar.relationships) == len(base.connections)
    assert json.loads(project(base, sidecar).to_json()) == json.loads(payload)
    assert "private_setting" not in payload
    with pytest.raises(ValueError, match="dangerous characters"):
        base.export("terraform")


def test_parallel_and_reordered_edges_keep_their_id_and_interface(base, mapping):
    base.connections.extend(
        [
            Connection(source="web", target="db", label="replication", protocol="TCP", port=5432, kind="replication"),
            Connection(source="web", target="db", label="telemetry", protocol="UDP", port=5432, estimated_monthly_gb=0),
        ]
    )
    first = project(base, mapping)
    base.connections.reverse()
    base.components.reverse()
    again = project(base, first.relationships)
    assert again == first
    neighbors = [row for row in again.relationships.relationships if (row.source, row.target) == ("web", "db")]
    assert len({row.id for row in neighbors}) == 3
    node = next(node for node in again.architecture["nodes"] if node["unique-id"] == "db")
    assert len(node["interfaces"]) == 2
    udp = next(edge for edge in again.architecture["relationships"] if edge["description"] == "telemetry")
    assert udp["metadata"]["cloudwright"]["protocol"] == "UDP"
    assert udp["metadata"]["cloudwright"]["estimated_monthly_gb"] == 0
    assert "protocol" not in udp


def test_endpoint_edit_keeps_the_approved_id_and_round_trips_new_selector(base, mapping, tmp_path):
    base.connections[-1].source = "alb"
    projection = project(base, mapping)
    found = _relationship(projection.architecture, "database-access")["relationship-type"]["connects"]
    assert found == {"source": {"node": "alb"}, "destination": {"node": "db"}}
    path = tmp_path / "map.json"
    path.write_text(projection.relationships.model_dump_json(), encoding="utf-8")
    assert project(base, CalmRelationshipMap.from_file(path)) == projection
    assert mapping.relationships[-1].source == "web"


def test_indistinguishable_edges_and_ambiguous_edits_require_an_explicit_choice(base):
    primary = Connection(source="web", target="db", label="connection", protocol="TCP", port=5432)
    other = Connection(source="web", target="db", label="connection", protocol="TCP", port=5433)
    base.connections = [primary, primary.model_copy(update={"estimated_monthly_gb": 900})]
    with pytest.raises(CalmIdentityError, match="Indistinguishable relationships"):
        project(base)

    base.connections = [primary, other]
    original_mapping = project(base).relationships
    base.connections = [primary.model_copy(update={"source": "cdn"}), other.model_copy(update={"source": "alb"})]
    with pytest.raises(CalmIdentityError, match="Ambiguous CALM relationship update"):
        project(base, original_mapping)


def test_sidecar_rejects_duplicate_ids_and_unknown_version(mapping):
    obj = mapping.model_dump()
    obj["relationships"][1]["id"] = obj["relationships"][0]["id"]
    with pytest.raises(ValidationError, match="duplicate relationship IDs"):
        CalmRelationshipMap.model_validate(obj)
    with pytest.raises(ValidationError, match="1.0"):
        CalmRelationshipMap.model_validate({"version": "2.0"})


def test_dependency_unavailable_keeps_export_useful_and_missing_policy_evidence_visible(base, policy, tmp_path):
    projection = project(base)
    missing = tmp_path / "missing-calm"
    result = validate(projection.architecture, policy, executable=missing)
    assert result.schema.state == "unavailable"
    assert result.pattern.state == "unavailable"
    assert result.validator_version is None
    assert result.pattern_digest == APPROVED_DIGEST
    assert len(projection.architecture["nodes"]) == 4
    assert validate(projection.architecture, executable=missing).pattern.state == "skipped"


@pytest.mark.parametrize("version", ["1.74.0", "2.0.0"])
def test_unpinned_validator_is_unavailable(base, monkeypatch, version):
    path = Path(sys.executable).resolve()
    calls = []

    def fake_validator(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout=version + "\n", stderr="")

    monkeypatch.setattr("cloudwright.calm.subprocess.run", fake_validator)
    result = validate(project(base).architecture, executable=path)
    assert result.schema.state == "unavailable"
    assert VALIDATOR_VERSION in result.schema.reason
    assert calls == [[str(path), "--version"]]


@pytest.mark.parametrize(
    ("fixture", "verdict"),
    [("base", "passed"), ("proposed", "passed"), ("reordered", "passed"), ("redirected", "failed")],
)
def test_supplied_fixed_architectures_validate_offline_in_two_directories(
    validator, policy, fixture, verdict, tmp_path, monkeypatch
):
    document = json.loads((TEST_FIXTURES / f"{fixture}.architecture.json").read_bytes())
    start = validate(document, policy, executable=validator)
    monkeypatch.chdir(tmp_path)
    disconnected = validate(document, policy, executable=validator)
    assert start == disconnected
    assert disconnected.validator_version == VALIDATOR_VERSION
    assert disconnected.schema_digest == SCHEMA_DIGEST
    assert disconnected.pattern_digest == APPROVED_DIGEST
    assert disconnected.schema.state == "passed"
    assert disconnected.pattern.state == verdict
    if fixture == "redirected":
        assert len(disconnected.pattern.diagnostics) == 1
        (mismatch,) = disconnected.pattern.diagnostics
        assert (mismatch.subject, mismatch.expected, mismatch.actual) == (
            "database-access",
            ("web", "db"),
            ("alb", "db"),
        )


def test_projected_edits_are_checked_against_the_same_approved_rule(base, mapping, policy, validator):
    assert validate(project(base, mapping).architecture, policy, executable=validator).pattern.state == "passed"
    next(component for component in base.components if component.id == "web").config["count"] = 4
    base.connections.reverse()
    projection = project(base, mapping)
    assert validate(projection.architecture, policy, executable=validator).pattern.state == "passed"
    next(connection for connection in base.connections if connection.target == "db").source = "alb"
    redirected = validate(project(base, projection.relationships).architecture, policy, executable=validator)
    assert redirected.schema.state == "passed"
    assert redirected.pattern.state == "failed"
    assert redirected.pattern.diagnostics[0].expected == ("web", "db")
    assert redirected.pattern.diagnostics[0].actual == ("alb", "db")


def test_endpoints_of_unknown_node_fail_schema_and_block_pattern(base, mapping, policy, validator):
    document = project(base, mapping).architecture
    _relationship(document, "database-access")["relationship-type"]["connects"]["source"]["node"] = "missing"
    result = validate(document, policy, executable=validator)
    assert result.schema.state == "failed"
    assert result.pattern.state == "skipped"


def test_mismatched_digest_and_unmapped_url_leave_approval_open(base, mapping, policy, validator):
    architecture = project(base, mapping).architecture
    changed = ApprovedPattern(policy.content + b"\n", APPROVED_DIGEST)
    stale = validate(architecture, changed, executable=validator)
    assert (stale.schema.state, stale.pattern.state) == ("passed", "error")
    assert "pinned digest" in stale.pattern.reason
    semantic = policy.document()
    semantic["$ref"] = "https://offline-unknown.example/reference.json"
    content = json.dumps(semantic).encode()
    unmapped = ApprovedPattern(content, hashlib.sha256(content).hexdigest())
    failed = validate(architecture, unmapped, executable=validator)
    assert (failed.schema.state, failed.pattern.state) == ("passed", "unavailable")
    assert "absent from the pinned local mapping" in failed.pattern.reason
