"""Tests for history trimming and context token estimation."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest
from cloudwright.architect import ConversationSession
from cloudwright.cost import CostEngine
from cloudwright.design_constraints import DesignOptions, assess_design
from cloudwright.designer import Architect
from cloudwright.exporter.terraform import render
from cloudwright.parsing import _parse_arch_spec
from cloudwright.spec import ArchSpec, Component, Connection


def _mock_llm(responses):
    llm = MagicMock()
    llm.model_name = "mock-model"
    llm.pricing = {"input": 0.003, "output": 0.015}
    llm.generate.side_effect = [(r, {"input_tokens": 10, "output_tokens": 20}) for r in responses]
    llm.estimate_tokens.side_effect = lambda text: len(text) // 4
    return llm


def test_cloud_sql_modify_prompt_preserves_deployment_settings():
    class RenameModel:
        pricing = {"input": 0, "output": 0}

        def generate(self, messages, system, max_tokens):
            assert "excluded" not in str(messages)
            payload = messages[-1]["content"].removeprefix("Current architecture:\n").split("\n\nModification: ", 1)[0]
            design = json.loads(payload)
            design["name"] = "Renamed Cloud SQL design"
            return json.dumps(design), {}

    settings = {"tier": "db-n1-standard-4", "availability_type": "REGIONAL", "database_version": "MYSQL_8_0"}
    session = ConversationSession(llm=RenameModel())
    session.current_spec = ArchSpec(
        name="Cloud SQL design",
        provider="gcp",
        region="us-central1",
        components=[
            Component(
                id="db",
                label="DB",
                service="cloud_sql",
                provider="gcp",
                config={**settings, "password": "excluded"},
            ),
        ],
    )
    updated = session.modify("Rename the design")
    assert updated.name == "Renamed Cloud SQL design"
    config = updated.components[0].config
    assert {key: config.get(key) for key in settings} == settings
    assert config["password"] == "excluded"
    assert 'availability_type = "REGIONAL"' in render(updated)
    assert "binary_log_enabled = true" in render(updated)


class _CopyArchitectureWithNewName:
    model_name = "fixture"
    pricing = {"input": 0, "output": 0}

    def generate(self, messages, system, max_tokens):
        assert "excluded" not in str(messages)
        prompt = messages[-1]["content"]
        if prompt.startswith("Current architecture:\n"):
            payload = prompt.removeprefix("Current architecture:\n").split("\n\nModification: ", 1)[0]
            design = json.loads(payload)
        else:
            design = json.loads(prompt)["architecture"]
        design["name"] = "Renamed " + design["name"]
        return json.dumps(design), {}

    generate_fast = generate


@pytest.mark.parametrize("entry_point", ["architect", "architect-two-stage", "session"])
@pytest.mark.parametrize("edited_count", [None, 0, 4])
def test_model_edits_keep_profile_defaults_distinct_from_authored_quantities(entry_point, edited_count):
    class EditModel(_CopyArchitectureWithNewName):
        def generate(self, messages, system, max_tokens):
            response, usage = super().generate(messages, system, max_tokens)
            design = json.loads(response)
            if edited_count is not None:
                design["components"][0]["config"]["count"] = edited_count
                design["connections"][0]["estimated_monthly_gb"] = 0
            return json.dumps(design), usage

        generate_fast = generate

    spec = ArchSpec(
        name="Saved workload",
        components=[
            Component(id="web", label="Web", service="ec2", provider="aws", config={"instance_type": "m5.large"}),
            Component(id="bucket", label="Data", service="s3", provider="aws", config={"storage_gb": 0}),
        ],
        connections=[Connection(source="web", target="bucket", protocol="HTTPS", port=443)],
    )
    original = assess_design(spec, DesignOptions(workload_profile="medium"))
    assert original.components[0].config["count"] == 3
    model = EditModel()
    if entry_point == "session":
        session = ConversationSession(llm=model)
        session.current_spec = original
        updated = session.modify("Rename the design")
    else:
        two_stage = entry_point == "architect-two-stage"
        instruction = "Redesign the architecture name only" if two_stage else "Rename the design"
        updated = Architect(llm=model, repair=False, two_stage=two_stage).modify(original, instruction)

    assert updated.components[0].config["count"] == (3 if edited_count is None else edited_count)
    engine = CostEngine()
    large = engine.price(updated, workload_profile="large")
    assert large.components[0].config["count"] == (6 if edited_count is None else edited_count)
    assert large.components[1].config["storage_gb"] == 0
    expected_transfer = engine.price(spec, workload_profile="large").connections[0].estimated_monthly_gb
    assert large.connections[0].estimated_monthly_gb == (expected_transfer if edited_count is None else 0)


@pytest.mark.parametrize("entry_point", ["architect", "session"])
@pytest.mark.parametrize("selector", ["size", "vm_size", "instance_type", "machine_type"])
def test_a_rename_preserves_the_azure_vm_sku(entry_point, selector):
    size = "Standard_D2s_v5"
    spec = ArchSpec(
        name="Azure design",
        provider="azure",
        region="eastus",
        components=[
            Component(
                id="web",
                label="Web",
                service="virtual_machines",
                provider="azure",
                config={selector: size, "count": 1, "password": "excluded"},
            ),
        ],
    )
    if entry_point == "architect":
        updated = Architect(llm=_CopyArchitectureWithNewName(), repair=False).modify(spec, "Rename the design")
    else:
        session = ConversationSession(llm=_CopyArchitectureWithNewName())
        session.current_spec = spec
        updated = session.modify("Rename the design")
    assert updated.name == "Renamed Azure design"
    assert updated.components[0].config[selector] == size
    assert updated.components[0].config["password"] == "excluded"
    assert f'size="{size}"' in render(updated).replace(" ", "")


def _rename(spec, entry_point, model=None):
    model = model or _CopyArchitectureWithNewName()
    if entry_point == "session":
        session = ConversationSession(llm=model)
        session.current_spec = spec
        return session.modify("Rename the design")
    two_stage = entry_point == "architect-two-stage"
    instruction = "Redesign the architecture name only" if two_stage else "Rename the design"
    return Architect(llm=model, repair=False, two_stage=two_stage).modify(spec, instruction)


@pytest.mark.parametrize("entry_point", ["architect", "architect-two-stage", "session"])
@pytest.mark.parametrize(
    ("service", "provider", "config"),
    [
        ("rds", "aws", {"allocated_storage": 300, "multi_az": False, "deletion_protection": True}),
        ("ecs", "aws", {"desired_count": 4, "image": "nginx"}),
        ("eks", "aws", {"node_count": 6, "version": "1.31"}),
        ("gke", "gcp", {"initial_node_count": 2}),
        ("aks", "azure", {"num_nodes": 5}),
        ("dynamodb", "aws", {"billing_mode": "PROVISIONED", "hash_key": "order", "read_capacity": 20}),
    ],
)
def test_a_rename_keeps_every_setting_and_the_description(entry_point, service, provider, config):
    part = Component(id="part", label="Part", service=service, provider=provider, description="Orders", config=config)
    spec = ArchSpec(name="Design", provider=provider, region="us-east-1", components=[part])
    after = _rename(spec, entry_point).components[0]
    assert after.description == "Orders"
    assert {key: after.config.get(key) for key in config} == config
    assert not {"count", "storage_gb"} & after.config.keys()


def test_an_edit_can_change_or_remove_a_setting_that_the_model_sees():
    class EditModel(_CopyArchitectureWithNewName):
        def generate(self, messages, system, max_tokens):
            design = json.loads(super().generate(messages, system, max_tokens)[0])
            design["components"][0]["config"]["node_count"] = 3
            design["components"][1]["description"] = "New text"
            del design["components"][1]["config"]["replicas"]
            design["components"][2] |= {"service": "aurora", "config": {}}
            return json.dumps(design), {}

        generate_fast = generate

    spec = ArchSpec(
        name="Design",
        components=[
            Component(id="cluster", label="K", service="eks", provider="aws", config={"node_count": 6}),
            Component(id="db", label="D", service="rds", provider="aws", description="Old", config={"replicas": 2}),
            Component(id="store", label="S", service="rds", provider="aws", config={"parameter_group": "old"}),
        ],
    )
    cluster, database, store = _rename(spec, "architect", EditModel()).components
    assert cluster.config["node_count"] == 3
    assert database.description == "New text"
    assert "replicas" not in database.config
    assert "parameter_group" not in store.config


@pytest.mark.parametrize("entry_point", ["architect", "architect-two-stage", "session"])
@pytest.mark.parametrize(("region", "kept"), [("us-central1", "europe-west4"), ("us-east1", None)])
def test_an_edit_keeps_the_google_project_and_region_of_the_export(entry_point, region, kept):
    class MoveModel(_CopyArchitectureWithNewName):
        def generate(self, messages, system, max_tokens):
            design = json.loads(super().generate(messages, system, max_tokens)[0])
            return json.dumps(design | {"region": region}), {}

        generate_fast = generate

    spec = ArchSpec(
        name="Design",
        provider="gcp",
        region="us-central1",
        components=[Component(id="cache", label="Cache", service="memorystore", provider="gcp")],
        metadata={"gcp_project": "orders-test", "gcp_region": "europe-west4"},
    )
    updated = _rename(spec, entry_point, MoveModel())
    assert updated.metadata["gcp_project"] == "orders-test"
    assert updated.metadata.get("gcp_region") == kept
    assert f'region="{kept or region}"' in render(updated).replace(" ", "")


@pytest.mark.parametrize("entry_point", ["architect", "architect-two-stage", "session"])
@pytest.mark.parametrize("selector", ["machine_type", "instance_type", "vm_size"])
def test_a_rename_preserves_gcp_component_locations_and_vm_sku(entry_point, selector):
    spec = ArchSpec(
        name="GCP design",
        provider="gcp",
        region="europe-west1",
        components=[
            Component(
                id="web",
                label="Web",
                service="compute_engine",
                provider="gcp",
                config={"zone": "europe-west1-b", selector: "n2-standard-8", "count": 1, "private_note": "excluded"},
            ),
            Component(id="bucket", label="Bucket", service="cloud_storage", provider="gcp", config={"location": "EU"}),
            Component(
                id="cache", label="Cache", service="memorystore", provider="gcp", config={"region": "europe-west1"}
            ),
        ],
    )
    llm = _CopyArchitectureWithNewName()
    if entry_point == "session":
        session = ConversationSession(llm=llm)
        session.current_spec = spec
        updated = session.modify("Rename the design")
    else:
        two_stage = entry_point == "architect-two-stage"
        instruction = "Redesign the architecture name only" if two_stage else "Rename the design"
        updated = Architect(llm=llm, repair=False, two_stage=two_stage).modify(spec, instruction)
    assert updated.name == "Renamed GCP design"
    components = {component.id: component.config for component in updated.components}
    assert components["web"]["zone"] == "europe-west1-b"
    assert components["web"][selector] == "n2-standard-8"
    assert components["web"]["private_note"] == "excluded"
    assert components["bucket"]["location"] == "EU"
    assert components["cache"]["region"] == "europe-west1"
    terraform = render(updated).replace(" ", "")
    assert 'machine_type="n2-standard-8"' in terraform
    assert 'zone="europe-west1-b"' in terraform
    assert 'location="EU"' in terraform
    assert 'region="europe-west1"' in terraform


@pytest.mark.parametrize("entry_point", ["parse", "architect", "architect-two-stage", "session"])
@pytest.mark.parametrize("selector", ["instance_type", "machine_type", "vm_size"])
def test_parse_and_rename_preserve_the_aws_ec2_sku(entry_point, selector):
    spec = ArchSpec(
        name="AWS design",
        provider="aws",
        region="us-east-1",
        components=[
            Component(id="web", label="Web", service="ec2", provider="aws", config={selector: "t3.medium", "count": 1}),
        ],
    )
    llm = _CopyArchitectureWithNewName()
    if entry_point == "parse":
        updated = _parse_arch_spec(spec.model_dump(), None)
    elif entry_point == "session":
        session = ConversationSession(llm=llm)
        session.current_spec = spec
        updated = session.modify("Rename the design")
    else:
        two_stage = entry_point == "architect-two-stage"
        instruction = "Redesign the architecture name only" if two_stage else "Rename the design"
        updated = Architect(llm=llm, repair=False, two_stage=two_stage).modify(spec, instruction)
    assert updated.name == (spec.name if entry_point == "parse" else "Renamed AWS design")
    assert updated.components[0].config[selector] == "t3.medium"
    assert 'instance_type="t3.medium"' in render(updated).replace(" ", "")


def test_trim_does_nothing_below_limit():
    llm = _mock_llm(["R1", "R2"])
    session = ConversationSession(llm=llm, max_history_turns=10)

    session.send("design an app on aws")
    session.send("add redis on aws")

    assert len(session.history) == 4


def test_trim_reduces_history():
    # With max_history_turns=2, a no-trim session of 5 sends would have 10 messages.
    # Verify trimming keeps message count below that ceiling.
    responses = ["R1", "R2", "R3", "R4", "R5"]
    llm_notrim = _mock_llm(responses[:])
    session_notrim = ConversationSession(llm=llm_notrim, max_history_turns=50)
    for msg in ["build an aws app", "add redis on aws", "add s3 on aws", "add cloudfront on aws"]:
        session_notrim.send(msg)

    responses2 = ["R1", "R2", "R3", "R4", "R5"]
    llm = _mock_llm(responses2)
    session = ConversationSession(llm=llm, max_history_turns=2)
    for msg in ["build an aws app", "add redis on aws", "add s3 on aws", "add cloudfront on aws"]:
        session.send(msg)

    assert len(session.history) < len(session_notrim.history)


def test_trimmed_history_has_summary():
    responses = ["R1", "R2", "R3"]
    llm = _mock_llm(responses)
    session = ConversationSession(llm=llm, max_history_turns=1)

    session.send("build an aws app")
    session.send("add redis on aws")
    session.send("add s3 on aws")

    # Summary is now stored as a system prompt addition, not in history
    assert hasattr(session, "_trim_summary")
    assert "Earlier conversation summary" in session._trim_summary


def test_estimate_context_tokens():
    llm = _mock_llm(["Hello, here is your aws architecture."])
    session = ConversationSession(llm=llm)

    session.send("design a web app on aws")

    tokens = session.estimate_context_tokens()
    assert isinstance(tokens, int)
    assert tokens > 0


def test_custom_max_history_turns():
    llm = _mock_llm([])
    session = ConversationSession(llm=llm, max_history_turns=5)

    assert session.max_history_turns == 5
