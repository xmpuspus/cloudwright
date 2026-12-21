"""Tests for history trimming and context token estimation."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest
from cloudwright.architect import ConversationSession
from cloudwright.designer import Architect
from cloudwright.exporter.terraform import render
from cloudwright.parsing import _parse_arch_spec
from cloudwright.spec import ArchSpec, Component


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
    assert "password" not in config
    assert 'availability_type = "REGIONAL"' in render(updated)
    assert "binary_log_enabled = true" in render(updated)


class _CopyArchitectureWithNewName:
    model_name = "fixture"
    pricing = {"input": 0, "output": 0}

    def generate(self, messages, system, max_tokens):
        prompt = messages[-1]["content"]
        if prompt.startswith("Current architecture:\n"):
            payload = prompt.removeprefix("Current architecture:\n").split("\n\nModification: ", 1)[0]
            design = json.loads(payload)
        else:
            design = json.loads(prompt)["architecture"]
        design["name"] = "Renamed " + design["name"]
        return json.dumps(design), {}

    generate_fast = generate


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
    assert "password" not in updated.components[0].config
    assert f'size="{size}"' in render(updated).replace(" ", "")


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
                config={"zone": "europe-west1-b", selector: "n2-standard-8", "count": 1, "private_note": "test"},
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
    assert "private_note" not in components["web"]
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
