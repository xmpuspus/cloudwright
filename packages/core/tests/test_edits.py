"""An edit changes what the user asked for, and keeps everything else in the design."""

from __future__ import annotations

import json

import pytest
from cloudwright.architect import ConversationSession
from cloudwright.designer import Architect
from cloudwright.edits import shown_settings
from cloudwright.exporter.terraform import render
from cloudwright.spec import ArchSpec, Boundary, Component, Connection, Constraints

ENTRY_POINTS = pytest.mark.parametrize("entry_point", ["architect", "architect-two-stage", "session"])


class EditModel:
    """Return the design from the request after ``change``, and keep each text that it got."""

    model_name = "fixture"
    pricing = {"input": 0, "output": 0}

    def __init__(self, change):
        self.change = change
        self.sent = ""

    def generate(self, messages, system, max_tokens):
        self.sent += str(system) + str(messages)
        prompt = messages[-1]["content"]
        if prompt.startswith("Current architecture:\n"):
            design = json.loads(prompt.removeprefix("Current architecture:\n").split("\n\nModification: ", 1)[0])
        else:
            design = json.loads(prompt)["architecture"]
        design["name"] = "Renamed"
        return json.dumps(self.change(design) or design), {}

    generate_fast = generate


def _edit(spec, change=lambda design: None, instruction="Rename the design", entry_point="architect", model=None):
    model = model or EditModel(change)
    if entry_point == "session":
        session = ConversationSession(llm=model, constraints=spec.constraints)
        session.current_spec = spec
        return session.modify(instruction)
    two_stage = entry_point == "architect-two-stage"
    if two_stage:
        instruction = f"Redesign: {instruction}"
    return Architect(llm=model, repair=False, two_stage=two_stage).modify(spec, instruction)


def _part(service="ec2", provider="aws", part="part", **config):
    return Component(
        id=part, service=service, provider=provider, label="Part", tier=3, description="Old", config=config
    )


def _design(*components, **fields):
    return ArchSpec(name="Design", provider=components[0].provider, region="eu-west-1", components=components, **fields)


def _shop():
    return _design(
        _part("ec2", part="web"),
        _part("eks", part="jobs", auto_scaling=False),
        _part(
            "rds", part="db", backup=False, encryption=False, multi_az=False, allocated_storage=300, password="hidden"
        ),
        _part("s3", part="files"),
        _part("sqs", part="alone", tags={"team": "orders"}),
        connections=[
            Connection(source="web", target="db", protocol="HTTP", port=80, estimated_monthly_gb=1000, label="Orders"),
            Connection(source="web", target="files"),
        ],
        boundaries=[Boundary(id="vpc", kind="vpc", component_ids=["web", "db"])],
    )


def test_a_model_gets_numbers_switches_and_known_texts():
    shown = {
        "multi_az": False,
        "deletion_protection": True,
        "memory_size_gb": 16,
        "node_type_id": "i3.xlarge",
        "sku_name": "S0",
        "billing_mode": "PROVISIONED",
        "launch_type": "FARGATE",
        "region": "eu-west-1",
        "zone": "eu-west-1a",
        "availability_type": "REGIONAL",
        "count": "3 nodes",
    }
    hidden = {
        "password": "hidden",
        "db_password": 12345678,
        "pin": 1234,
        "note": "hidden",
        "backup": {"password": "hidden"},
        "rules": [{"header": "hidden"}],
    }
    assert shown_settings(shown | hidden) == shown


@ENTRY_POINTS
def test_a_rename_changes_only_the_name(entry_point, caplog):
    spec = _shop()
    model = EditModel(lambda design: None)
    edited = _edit(spec, entry_point=entry_point, model=model)
    assert edited.name == "Renamed"
    assert edited.region == spec.region
    assert edited.components == spec.components
    assert edited.connections == spec.connections
    assert edited.boundaries == spec.boundaries
    assert "hidden" not in model.sent and "hidden" not in caplog.text


@ENTRY_POINTS
def test_an_answer_that_leaves_things_out_does_not_remove_them(entry_point):
    def leave_out(design):
        parts = [{"id": part["id"], "service": part["service"]} for part in design["components"] if part["id"] != "db"]
        return {"name": "Renamed", "components": parts, "connections": [{"source": "web", "target": "files"}]}

    spec = _shop()
    edited = _edit(spec, leave_out, entry_point=entry_point)
    assert (edited.provider, edited.region, edited.boundaries) == (spec.provider, spec.region, spec.boundaries)
    assert {part.id: part for part in edited.components} == {part.id: part for part in spec.components}
    assert sorted(edited.connections, key=str) == sorted(spec.connections, key=str)
    whole = _edit(spec, lambda design: {"components": design["components"]}, entry_point=entry_point)
    assert whole.connections == spec.connections and whole.name == "Design"


@pytest.mark.parametrize(
    ("old", "new", "result"),
    [
        ({"node_count": 6}, {"count": 5}, {"count": 5}),
        ({"vm_size": "m5.large"}, {"instance_type": "m5.xlarge"}, {"instance_type": "m5.xlarge"}),
        ({"memory_size_gb": 16}, {"memory_gb": 4}, {"memory_gb": 4}),
        ({"allocated_storage": 300}, {"storage_gb": 500}, {"storage_gb": 500}),
        ({"availability_type": "ZONAL"}, {"multi_az": True}, {"multi_az": True}),
        (
            {"billing_mode": "PROVISIONED", "read_capacity": 500},
            {"billing_mode": "PAY_PER_REQUEST"},
            {"billing_mode": "PAY_PER_REQUEST"},
        ),
        ({"count": 2, "multi_az": True}, {"count": 3}, {"count": 3, "multi_az": True}),
        ({"note": "old"}, {"note": "new"}, {"note": "new"}),
        ({"backup": {"days": 7}}, {"backup": True}, {"backup": True}),
    ],
)
def test_a_new_value_wins_also_under_another_name(old, new, result):
    edited = _edit(_design(_part("sqs", **old)), lambda design: design["components"][0].update(config=new))
    assert edited.components[0].config == result


@pytest.mark.parametrize("instruction", ["Remove the replicas", "Turn off multi-AZ", "Disable auto scaling"])
@pytest.mark.parametrize("answer", [{}, {"multi_az": False, "replicas": 0, "auto_scaling": False}])
def test_an_edit_can_take_a_setting_away(instruction, answer):
    database = _part("rds", multi_az=True, replicas=2, auto_scaling=True, note="keep")
    parts = [database, *(_part(part=f"web{number}") for number in range(3))]
    edited = _edit(_design(*parts), lambda design: design["components"][0].update(config=answer), instruction)
    assert edited.components[0].config == {"note": "keep", **answer}


@pytest.mark.parametrize("answer", [{}, {"encryption": False}])
@pytest.mark.parametrize("instruction", ["Rename the design", "Turn off encryption"])
def test_an_edit_does_not_turn_encryption_off(answer, instruction):
    spec = _design(_part("rds", encryption=True))
    edited = _edit(spec, lambda design: design["components"][0].update(config=answer), instruction)
    assert edited.components[0].config["encryption"] is True


@pytest.mark.parametrize(("frameworks", "encrypted"), [([], False), (["hipaa"], True)])
def test_a_framework_turns_encryption_on_in_an_edit(frameworks, encrypted):
    spec = _design(_part("rds", encryption=False), constraints=Constraints(compliance=frameworks))
    assert _edit(spec).components[0].config == {"encryption": encrypted}


def test_only_a_new_component_gets_the_safe_defaults():
    def add_database(design):
        design["components"].append({"id": "db", "service": "rds", "provider": "aws", "config": {}})

    spec = _design(_part("ec2", part="web"))
    web, database = _edit(spec, add_database, "Add a database").components
    assert web == spec.components[0]
    assert database.config["encryption"] and database.config["backup"] and database.config["storage_gb"] == 100


@pytest.mark.parametrize("service", ["postgres", "aws_rds"])
def test_an_edit_keeps_a_component_whose_service_the_parser_renames(service):
    edited = _edit(_design(_part(service, deletion_protection=True, note="keep"))).components[0]
    assert edited.service == "rds"
    assert edited.description == "Old"
    assert edited.config["deletion_protection"] is True and edited.config["note"] == "keep"


@pytest.mark.parametrize("change", [{"service": "aurora"}, {"provider": "gcp", "service": "cloud_sql"}])
def test_another_service_does_not_get_the_old_settings(change):
    edited = _edit(_design(_part("rds", note="old")), lambda design: design["components"][0].update(change, config={}))
    assert "note" not in edited.components[0].config
    assert edited.components[0].description == ""


def test_an_edit_can_change_the_text_and_the_tier_of_a_component():
    text = {"label": "Orders", "description": "New", "tier": 1}
    edited = _edit(_design(_part())).components[0]
    assert (edited.label, edited.description, edited.tier) == ("Part", "Old", 3)
    edited = _edit(_design(_part()), lambda design: design["components"][0].update(text)).components[0]
    assert (edited.label, edited.description, edited.tier) == ("Orders", "New", 1)


def test_a_new_link_field_wins_and_an_empty_one_keeps_the_old_value():
    def secure(design):
        design["connections"][0] = {"source": "web", "target": "db", "protocol": "TLS"}

    link = _edit(_shop(), secure, "Use TLS for the database").connections[0]
    assert (link.protocol, link.port, link.estimated_monthly_gb, link.label) == ("TLS", 80, 1000, "Orders")


def test_parallel_links_keep_their_own_fields():
    links = [
        Connection(source="web", target="db", label=label, estimated_monthly_gb=gb)
        for label, gb in (("a", 1), ("b", 2))
    ]
    spec = _design(_part(part="web"), _part("rds", part="db"), connections=links)

    def forget_volumes(design):
        for link in design["connections"]:
            del link["estimated_monthly_gb"]

    assert [link.estimated_monthly_gb for link in _edit(spec, forget_volumes).connections] == [None, None]


@pytest.mark.parametrize(("instruction", "kept"), [("Rename the design", True), ("Remove the database", False)])
def test_a_component_comes_back_with_its_links_unless_the_edit_removes_it(instruction, kept):
    def drop(design):
        design["components"] = [part for part in design["components"] if part["id"] != "db"]
        design["connections"] = [link for link in design["connections"] if link["target"] != "db"]

    edited = _edit(_shop(), drop, instruction)
    assert ("db" in {part.id for part in edited.components}) is kept
    assert (("web", "db") in {(link.source, link.target) for link in edited.connections}) is kept


def test_an_edit_does_not_change_the_export():
    spec = _shop()
    assert render(_edit(spec)).replace("Renamed", "Design") == render(spec)
