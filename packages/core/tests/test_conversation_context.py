"""Tests for history trimming and context token estimation."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest
from cloudwright.architect import ConversationSession
from cloudwright.designer import Architect
from cloudwright.exporter.terraform import render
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


@pytest.mark.parametrize("entry_point", ["architect", "session"])
@pytest.mark.parametrize("selector", ["size", "vm_size", "instance_type", "machine_type"])
def test_a_rename_preserves_the_azure_vm_sku(entry_point, selector):
    class RenameModel:
        model_name = "fixture"
        pricing = {"input": 0, "output": 0}

        def generate(self, messages, system, max_tokens):
            prompt = messages[-1]["content"]
            if prompt.startswith("Current architecture:\n"):
                payload = prompt.removeprefix("Current architecture:\n").split("\n\nModification: ", 1)[0]
                design = json.loads(payload)
            else:
                design = json.loads(prompt)["architecture"]
            design["name"] = "Renamed Azure design"
            return json.dumps(design), {}

        generate_fast = generate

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
        updated = Architect(llm=RenameModel(), repair=False).modify(spec, "Rename the design")
    else:
        session = ConversationSession(llm=RenameModel())
        session.current_spec = spec
        updated = session.modify("Rename the design")
    assert updated.name == "Renamed Azure design"
    assert updated.components[0].config[selector] == size
    assert "password" not in updated.components[0].config
    assert f'size="{size}"' in render(updated).replace(" ", "")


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
