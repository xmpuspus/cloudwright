import hashlib
import json
from pathlib import Path

import pytest
from cloudwright.cost import CostEngine
from cloudwright.importer import import_spec
from cloudwright.importer.calm import import_calm
from cloudwright.spec import CALM_UNMAPPED_SERVICE, ArchSpec, Component, Connection

FIXTURES = Path(__file__).parent / "fixtures" / "calm-import"
RAW = FIXTURES / "signup.architecture.json"
FILLED = FIXTURES / "signup.filled.json"
SCHEMA_MAP = FIXTURES / "mapping.json"
SKU_MAP = FIXTURES / "sku-map.json"


def _architecture(tmp_path, edit):
    doc = json.loads(FILLED.read_bytes())
    edit(doc)
    output = tmp_path / "architecture.json"
    output.write_text(json.dumps(doc))
    return output


@pytest.mark.parametrize("source", [RAW, FILLED])
def test_workshop_source_recovery_and_loss_report(source):
    result = import_calm(source, schema_map=SCHEMA_MAP)
    original = source.read_bytes()
    assert result.original == original
    assert result.report["source_sha256"] == hashlib.sha256(original).hexdigest()
    assert result.report["schema"]["version"] == "1.3"
    assert (
        result.report["schema"]["pattern_sha256"]
        == hashlib.sha256((FIXTURES / "signup.pattern.json").read_bytes()).hexdigest()
    )
    assert len(result.spec.components) == 5
    assert len(result.spec.connections) == 3
    assert {node.service for node in result.spec.components} == {CALM_UNMAPPED_SERVICE}
    assert len(result.report["relationships"]) == 4
    grouping = result.report["relationships"][-1]
    assert grouping["type"] == "deployed-in"
    assert grouping["status"] == "retained-in-source"
    assert grouping["notes"][0]["nodes"] == ["load-balancer", "attendees", "attendees-store"]
    assert result.report["retained"]["metadata"] == [{"kubernetes": {"namespace": "conference"}}]
    assert result.report["control_evidence"] == "authored references only"
    assert result.spec.constraints is None
    estimate = CostEngine().estimate(result.spec, workload_profile="large")
    assert estimate.breakdown == []
    assert estimate.unpriced_components == [node.id for node in result.spec.components]
    assert estimate.omitted_transfer_connections == [0, 1, 2]
    assert estimate.defaulted_transfer_connections == []


def test_supplied_mapping_estimates_only_mapped_workload():
    result = import_calm(FILLED, schema_map=SCHEMA_MAP, mapping=SKU_MAP)
    assert {row["id"]: row["status"] for row in result.report["nodes"]} == {
        "conference-website": "non-deployment",
        "load-balancer": "mapped",
        "attendees": "mapped",
        "attendees-store": "mapped",
        "k8s-cluster": "non-deployment",
    }
    estimate = CostEngine().estimate(result.spec)
    assert estimate.unpriced_components == ["conference-website", "k8s-cluster"]
    assert estimate.monthly_total == pytest.approx(533.09)
    assert {row.component_id: row.monthly for row in estimate.breakdown} == {
        "load-balancer": 16.43,
        "attendees": 140.16,
        "attendees-store": 376.50,
    }
    for fmt in ("terraform", "opentofu", "tofu", "pulumi-ts", "pulumi-python", "cloudformation", "cfn"):
        with pytest.raises(ValueError, match="conference-website, k8s-cluster"):
            result.spec.export(fmt)

    supported = result.supported_projection()
    assert [row.service for row in supported.components] == ["alb", "ec2", "rds"]
    assert len(supported.connections) == 2
    assert ArchSpec.from_yaml(supported.to_yaml()) == supported
    assert CostEngine().estimate(supported).monthly_total == pytest.approx(533.09)
    assert "resource" in supported.export("terraform")


def test_selection_requires_explicit_relationship_endpoints():
    result = import_calm(
        FILLED,
        schema_map=SCHEMA_MAP,
        mapping=SKU_MAP,
        node_ids=["attendees", "attendees-store"],
        relationship_ids=["attendees-attendees-store"],
    )
    assert {node.id for node in result.spec.components} == {"attendees", "attendees-store"}
    assert [conn.target for conn in result.spec.connections] == ["attendees-store"]
    assert [row["status"] for row in result.report["relationships"]].count("excluded") == 3
    derived = import_calm(FILLED, schema_map=SCHEMA_MAP, node_ids=["attendees", "attendees-store"])
    assert [row["status"] for row in derived.report["relationships"]].count("excluded-by-node-selection") == 3
    with pytest.raises(ValueError, match="selecting both endpoints"):
        import_calm(
            FILLED, schema_map=SCHEMA_MAP, node_ids=["attendees"], relationship_ids=["attendees-attendees-store"]
        )
    with pytest.raises(ValueError, match="Unknown CALM node IDs"):
        import_calm(FILLED, schema_map=SCHEMA_MAP, node_ids=["unlisted"])


def test_duplicate_relationship_id_rejected_even_when_excluded(tmp_path):
    source = _architecture(tmp_path, lambda doc: doc["relationships"].append(doc["relationships"][0]))
    with pytest.raises(ValueError, match="Duplicate CALM relationships ID: conference-website-load-balancer"):
        import_calm(source, schema_map=SCHEMA_MAP, relationship_ids=[])


def test_unknown_node_type_unmapped_interface_controls_and_flows_are_preserved(tmp_path):
    def edit(doc):
        doc["nodes"][1]["node-type"] = "custom-network"
        doc["nodes"][1]["controls"] = {"described": {"description": "Authored design only"}}
        doc["nodes"][1]["vendor-field"] = {"some": "data"}
        doc["flows"] = [
            {"unique-id": "signup", "transitions": [{"relationship-unique-id": "conference-website-load-balancer"}]}
        ]
        doc["relationships"][0]["relationship-type"]["connects"]["destination"]["interfaces"] = ["no-such-interface"]
        doc["relationships"][1]["relationship-type"]["connects"]["destination"]["interfaces"] = ["attendees-port"]

    source = _architecture(tmp_path, edit)
    result = import_calm(source, schema_map=SCHEMA_MAP, mapping=SKU_MAP)
    assert "unknown-node-type" in result.report["nodes"][1]["notes"]
    assert result.report["nodes"][1]["authored"]["controls"] == {"described": {"description": "Authored design only"}}
    assert result.report["nodes"][1]["authored"]["vendor-field"] == {"some": "data"}
    assert result.report["relationships"][0]["notes"] == [
        {"code": "unmapped-interface", "node": "load-balancer", "interface": "no-such-interface"}
    ]
    assert result.spec.connections[0].port is None
    assert result.spec.connections[1].port == 8443
    assert result.report["retained"]["flows"][0]["unique-id"] == "signup"
    assert result.spec.constraints is None


def test_schema_fails_closed_and_hub_alias_uses_the_pinned_local_pattern(tmp_path):
    with pytest.raises(ValueError, match="Unsupported CALM schema"):
        import_calm(FILLED)
    unsupported = _architecture(
        tmp_path, lambda doc: doc.update({"$schema": "https://calm.finos.org/release/1.2/meta/calm.json"})
    )
    with pytest.raises(ValueError, match="Unsupported CALM schema"):
        import_calm(unsupported, schema_map=SCHEMA_MAP)
    alias = "https://hub.calm.finos.org/api/calm/namespaces/workshop/patterns/2/versions/1.0.0"
    source = _architecture(tmp_path, lambda doc: doc.update({"$schema": alias}))
    assert import_calm(source, schema_map=SCHEMA_MAP).report["schema"]["uri"] == alias
    traversal = tmp_path / "mapping.json"
    traversal.write_text(json.dumps({alias: "../other/signup.pattern.json"}))
    with pytest.raises(ValueError, match="contained in the schema map"):
        import_calm(source, schema_map=traversal)


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-Infinity", "1e9999"])
def test_nonfinite_calm_json_rejected(tmp_path, bad):
    source = tmp_path / "nonfinite.json"
    source.write_text('{"metadata": {"number": ' + bad + "}}")
    with pytest.raises(ValueError, match="Nonfinite JSON number"):
        import_calm(source)


def test_imported_unknown_named_sku_does_not_get_a_fallback_price(tmp_path):
    mapping = json.loads(SKU_MAP.read_text())
    mapping["nodes"]["attendees"]["config"]["instance_type"] = "missing.example-sku"
    path = tmp_path / "sku-map.json"
    path.write_text(json.dumps(mapping))
    result = import_calm(FILLED, schema_map=SCHEMA_MAP, mapping=path)
    assert CostEngine().estimate(result.spec).unpriced_components == ["conference-website", "attendees", "k8s-cluster"]


def test_supported_b2_profile_round_trip(tmp_path):
    from importlib.util import find_spec

    if find_spec("cloudwright.exporter.calm") is None:
        pytest.skip("B2 CALM exporter is exercised on the combined release branch")
    from cloudwright.exporter.calm import project

    original = ArchSpec(
        name="AWS example",
        provider="aws",
        region="us-east-1",
        components=[
            Component(
                id="app",
                service="ec2",
                provider="aws",
                label="Web app",
                description="Handles HTTPS",
                config={"instance_type": "m5.large", "count": 2},
            ),
            Component(
                id="store",
                service="rds",
                provider="aws",
                label="Database",
                description="Stores appointments",
                config={"instance_class": "db.r5.large", "multi_az": True},
            ),
        ],
        connections=[
            Connection(
                source="app",
                target="store",
                label="Write appointment",
                protocol="JDBC",
                port=5432,
                kind="sync_request",
                estimated_monthly_gb=1.5,
            )
        ],
    )
    first = project(original)
    source = tmp_path / "projection.json"
    source.write_text(first.to_json())
    imported = import_calm(source)
    assert import_spec(str(source)) == imported.spec
    assert imported.spec.name == original.name
    assert imported.spec.components == original.components
    assert imported.spec.connections == original.connections
    assert project(imported.supported_projection(), first.relationships).architecture == first.architecture
