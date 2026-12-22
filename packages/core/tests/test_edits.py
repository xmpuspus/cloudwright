"""An edit changes what the user asked for, and keeps everything else in the design."""

from __future__ import annotations

import json

import pytest
from cloudwright.architect import ConversationSession
from cloudwright.designer import Architect
from cloudwright.edits import model_view, shown_settings
from cloudwright.exporter.terraform import render
from cloudwright.prompts import EDIT_RULE
from cloudwright.spec import Alternative, ArchSpec, Boundary, Component, Connection, Constraints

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


def _configure(**config):
    """A model that answers with this config for the first component."""
    return lambda design: design["components"][0].update(config=config)


def _part(service="ec2", provider="aws", part="part", **config):
    return Component(
        id=part, service=service, provider=provider, label="Part", tier=3, description="Old", config=config
    )


def _design(*components, **fields):
    fields = {"provider": components[0].provider, "region": "eu-west-1"} | fields
    return ArchSpec(name="Design", components=components, **fields)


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
            Connection(source="web", target="files", kind="batch"),
        ],
        boundaries=[
            Boundary(id="vpc", kind="vpc", label="Main", component_ids=["web", "db"], config={"note": "hidden"}),
            Boundary(id="web", kind="subnet", parent="vpc", component_ids=["web"], config={"cidr": "10.0.0.0/24"}),
        ],
    )


def _pairs(spec):
    return {(link.source, link.target) for link in spec.connections}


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
        "adminPin": 1234,
        "accessCode": 1234,
        "note": "hidden",
        "backup": {"password": "hidden"},
        "rules": [{"header": "hidden"}],
    }
    assert shown_settings(shown | hidden) == shown


def test_a_model_does_not_get_the_other_places_that_can_hold_a_password():
    old = ArchSpec(name="Old", components=[_part(password="hidden")])
    spec = _shop()
    spec.metadata = {"note": "hidden"}
    spec.alternatives = [Alternative(provider="gcp", monthly_total=5, key_differences=["gke"], spec=old)]
    view = model_view(spec)
    assert "hidden" not in json.dumps(view)
    assert view["alternatives"][0]["key_differences"] == ["gke"]
    assert view["boundaries"][1]["config"] == {"cidr": "10.0.0.0/24"}


@ENTRY_POINTS
def test_a_rename_changes_only_the_name(entry_point, caplog):
    spec = _shop()
    model = EditModel(lambda design: None)
    edited = _edit(spec, entry_point=entry_point, model=model)
    assert edited.name == "Renamed"
    for name in ("provider", "region", "components", "connections", "boundaries"):
        assert getattr(edited, name) == getattr(spec, name), name
    assert "hidden" not in model.sent and "hidden" not in caplog.text
    assert EDIT_RULE in model.sent


@ENTRY_POINTS
def test_an_answer_that_leaves_things_out_does_not_remove_them(entry_point):
    def leave_out(design):
        parts = [{"id": part["id"]} for part in design["components"] if part["id"] != "db"]
        boundaries = [{"id": "vpc", "kind": "vpc"}]
        links = [{"source": "web", "target": "files"}]
        return {"name": "Renamed", "components": parts, "connections": links, "boundaries": boundaries}

    spec = _shop()
    for answer in (leave_out, lambda design: {"components": []}, lambda design: {"components": None, "region": None}):
        edited = _edit(spec, answer, entry_point=entry_point)
        assert (edited.provider, edited.region) == (spec.provider, spec.region)
        for name in ("components", "connections", "boundaries"):
            assert sorted(getattr(edited, name), key=str) == sorted(getattr(spec, name), key=str), name


@pytest.mark.parametrize(("provider", "service"), [("azure", "azure_sql"), ("gcp", "cloud_sql")])
def test_an_answer_without_a_provider_keeps_the_cloud(provider, service):
    spec = _design(_part(service, provider, storage_gb=300, note="keep"), region="westeurope")
    edited = _edit(spec, lambda design: {"components": [{"id": "part", "service": service}]})
    assert (edited.provider, edited.region, edited.components) == (provider, "westeurope", spec.components)


@pytest.mark.parametrize("instruction", ["Remove the queue", "Make the database bigger without downtime"])
def test_a_partial_answer_to_another_request_keeps_each_setting(instruction):
    def answer(design):
        parts = [{"id": part["id"], "config": {}} for part in design["components"]]
        return {"components": parts if "bigger" in instruction else [part for part in parts if part["id"] != "alone"]}

    spec = _shop()
    edited = {part.id: part for part in _edit(spec, answer, instruction).components}
    assert all(edited[part.id] == part for part in spec.components if part.id != "alone")
    assert ("alone" in edited) is ("bigger" in instruction)


@pytest.mark.parametrize(
    ("old", "new", "result"),
    [
        # An export reads one of these names, so both get the value.
        ({"node_count": 6}, {"count": 5}, {"node_count": 5, "count": 5}),
        (
            {"vm_size": "m5.large"},
            {"instance_type": "m5.xlarge"},
            {"vm_size": "m5.xlarge", "instance_type": "m5.xlarge"},
        ),
        ({"memory_size_gb": 16}, {"memory_gb": 32}, {"memory_size_gb": 32, "memory_gb": 32}),
        ({"allocated_storage": 300}, {"storage_gb": 500}, {"allocated_storage": 500, "storage_gb": 500}),
        # These have another unit or form, so the old one goes.
        ({"initial_node_count": 2}, {"node_count": 6}, {"node_count": 6}),
        ({"memory_mb": 512}, {"memory_gb": 1}, {"memory_gb": 1}),
        ({"availability_type": "ZONAL"}, {"multi_az": True}, {"multi_az": True}),
        # These are different settings.
        (
            {"billing_mode": "PROVISIONED", "read_capacity": 500, "write_capacity": 200},
            {"read_capacity": 100},
            {"billing_mode": "PROVISIONED", "read_capacity": 100, "write_capacity": 200},
        ),
        (
            {"sku_name": "Premium", "capacity": 1},
            {"node_type": "large"},
            {"sku_name": "Premium", "capacity": 1, "node_type": "large"},
        ),
        ({"count": 2, "multi_az": True}, {"count": 3}, {"count": 3, "multi_az": True}),
        # The answer repeats one name and leaves another one out.
        ({"count": 2, "node_count": 6}, {"count": 2}, {"count": 2, "node_count": 6}),
        ({"billing_mode": "PROVISIONED", "read_capacity": 5}, {"billing_mode": "PROVISIONED"}, None),
        # The capacity belongs to the billing mode.
        (
            {"billing_mode": "PROVISIONED", "read_capacity": 500, "write_capacity": 200},
            {"billing_mode": "PAY_PER_REQUEST"},
            {"billing_mode": "PAY_PER_REQUEST"},
        ),
        (
            {"billing_mode": "PAY_PER_REQUEST"},
            {"billing_mode": "PROVISIONED", "read_capacity": 5},
            {"billing_mode": "PROVISIONED", "read_capacity": 5},
        ),
        # The model can set a value that it did not get.
        ({"note": "old"}, {"note": "new"}, {"note": "new"}),
        ({"backup": {"days": 7}}, {"backup": True}, {"backup": True}),
    ],
)
def test_a_new_value_wins_and_every_other_setting_stays(old, new, result):
    assert _edit(_design(_part("sqs", **old)), _configure(**new)).components[0].config == (result or old)


def test_a_null_removes_a_setting():
    spec = _design(_part("rds", replicas=2, multi_az=True, note="keep", backup={"days": 7}))
    edited = _edit(spec, _configure(replicas=None, backup=None), "Use one database")
    assert edited.components[0].config == {"multi_az": True, "note": "keep"}


@pytest.mark.parametrize(
    ("instruction", "removed"),
    [
        ("Remove the replicas", "replicas"),
        ("Delete the replica", "replicas"),
        ("Switch off multi az", "multi_az"),
        ("Turn off multi-AZ", "multi_az"),
        ("Disable auto scaling", "auto_scaling"),
        ("Drop the backups", "backup"),
        ("Rename the replicas", None),
        ("Remove the queue", None),
        ("Remove the replicated account", None),
    ],
)
def test_an_edit_can_remove_a_setting_by_its_name(instruction, removed):
    config = {"multi_az": True, "replicas": 2, "auto_scaling": True, "backup": True, "count": 2}
    edited = _edit(_design(_part("rds", **config)), _configure(), instruction)
    assert edited.components[0].config == {name: value for name, value in config.items() if name != removed}


def test_a_switch_that_the_edit_turns_off_stays_off():
    parts = [_part("rds", multi_az=True, auto_scaling=True), *(_part(part=f"web{number}") for number in range(3))]
    edited = _edit(_design(*parts), _configure(multi_az=False, auto_scaling=False), "Turn off multi-AZ")
    assert edited.components[0].config == {"multi_az": False, "auto_scaling": False}


@pytest.mark.parametrize("profile", ["large", "sandbox"])
@pytest.mark.parametrize("answer", [{}, {"encryption": False}, {"encryption": None}])
def test_an_edit_does_not_turn_encryption_off(answer, profile):
    spec = _design(_part("rds", encryption=True), metadata={"workload_profile": profile})
    model = EditModel(
        lambda design: design["components"][0].update(config=answer) or design | {"workload_profile": profile}
    )
    assert _edit(spec, instruction="Turn off encryption", model=model).components[0].config["encryption"] is True


@pytest.mark.parametrize(("frameworks", "encrypted"), [([], False), (["hipaa"], True)])
def test_a_framework_turns_encryption_on_in_an_edit(frameworks, encrypted):
    parts = [_part("rds", encryption=False), _part("sqs", part="queue", note="keep")]
    spec = _design(*parts, constraints=Constraints(compliance=frameworks))
    for change in (lambda design: None, lambda design: {"components": []}):
        database, queue = _edit(spec, change).components
        assert database.config == {"encryption": encrypted}
        assert queue.config == {"note": "keep"}


def test_only_a_new_component_gets_the_safe_defaults():
    def add_database(design):
        design["components"].append({"id": "db", "service": "rds", "provider": "aws", "config": {}})

    spec = _design(_part("ec2", part="web"))
    web, database = _edit(spec, add_database, "Add a database").components
    assert web == spec.components[0]
    assert database.config["encryption"] and database.config["backup"] and database.config["storage_gb"] == 100


@pytest.mark.parametrize(("region", "zone"), [("us-central1", "us-central1-a"), ("europe-west1", None)])
def test_a_move_to_another_region_drops_the_old_zone(region, zone):
    spec = _design(_part("compute_engine", "gcp", zone="us-central1-a", count=2), region="us-central1")
    model = EditModel(lambda design: design["components"][0].update(config={}) or design | {"region": region})
    assert _edit(spec, instruction="Move it", model=model).components[0].config == {
        "count": 2,
        **({"zone": zone} if zone else {}),
    }


@pytest.mark.parametrize("service", ["postgres", "aws_rds"])
@pytest.mark.parametrize("answer", [None, "rds"])
def test_an_edit_keeps_a_component_whose_service_the_parser_renames(service, answer):
    def rename(design):
        design["components"][0]["service"] = answer or service

    edited = _edit(_design(_part(service, deletion_protection=True, note="keep")), rename).components[0]
    assert (edited.service, edited.description) == ("rds", "Old")
    assert edited.config["deletion_protection"] is True and edited.config["note"] == "keep"


@pytest.mark.parametrize("change", [{"service": "aurora"}, {"provider": "gcp", "service": "cloud_sql"}])
def test_another_service_does_not_get_the_old_settings(change):
    edited = _edit(_design(_part("rds", note="old")), lambda design: design["components"][0].update(change, config={}))
    assert "note" not in edited.components[0].config
    assert edited.components[0].description == ""


def test_a_component_on_a_second_cloud_stays_there_without_a_provider_in_the_answer():
    spec = _design(_part(part="web"), _part("cloud_storage", "gcp", part="files", note="keep"))

    def leave_out(design):
        del design["components"][1]["provider"]

    assert _edit(spec, leave_out).components[1] == spec.components[1]


def test_an_edit_can_change_the_text_and_the_tier_of_a_component():
    text = {"label": "Orders", "description": "New", "tier": 1}
    edited = _edit(_design(_part()), lambda design: design["components"][0].update(text)).components[0]
    assert (edited.label, edited.description, edited.tier) == ("Orders", "New", 1)


def test_a_new_link_field_wins_and_an_empty_one_keeps_the_old_value():
    def secure(design):
        design["connections"][0] = {"source": "web", "target": "db", "protocol": "TLS"}

    link = _edit(_shop(), secure, "Use TLS for the database").connections[0]
    assert (link.protocol, link.port, link.estimated_monthly_gb, link.label) == ("TLS", 80, 1000, "Orders")


@pytest.mark.parametrize(("labels", "volumes"), [("rw", [1, 2]), ("rr", [None, None])])
def test_parallel_links_keep_their_own_volumes_if_their_labels_differ(labels, volumes):
    links = [Connection(source="web", target="db", label=label, estimated_monthly_gb=1) for label in labels]
    links[1].estimated_monthly_gb = 2
    spec = _design(_part(part="web"), _part("rds", part="db"), connections=links)

    def forget_volumes(design):
        for link in design["connections"]:
            del link["estimated_monthly_gb"]
        design["connections"].reverse()

    assert [link.estimated_monthly_gb for link in _edit(spec, forget_volumes).connections] == volumes[::-1]
    assert _edit(spec, lambda design: design.update(connections=[])).connections == links


@pytest.mark.parametrize(
    ("instruction", "links", "kept"),
    [
        ("Add a cache", ["web-cache"], True),
        ("Add a cache", ["web-cache", "cache-db"], False),
        ("Put a queue between them", ["web-cache", "db-cache"], False),
        ("Disconnect web from the database", ["web-cache"], False),
        ("Remove the file store", ["web-cache"], True),
    ],
)
def test_a_link_that_the_answer_leaves_out_stays_unless_the_edit_replaces_it(instruction, links, kept):
    def answer(design):
        design["components"].append({"id": "cache", "service": "elasticache", "provider": "aws"})
        design["connections"] = [dict(zip(("source", "target"), link.split("-"))) for link in links]
        if instruction == "Remove the file store":
            design["components"] = [part for part in design["components"] if part["id"] != "files"]

    edited = _edit(_shop(), answer, instruction)
    assert (("web", "db") in _pairs(edited)) is kept
    if kept:
        [link] = [link for link in edited.connections if link.target == "db"]
        assert link.estimated_monthly_gb == 1000


@pytest.mark.parametrize(
    ("instruction", "kept"),
    [("Rename the design", True), ("Remove the database", False), ("Delete the database", False)],
)
def test_a_component_comes_back_with_its_links_unless_the_edit_removes_it(instruction, kept):
    def drop(design):
        design["components"] = [part for part in design["components"] if part["id"] != "db"]
        design["connections"] = [link for link in design["connections"] if link["target"] != "db"]

    edited = _edit(_shop(), drop, instruction)
    assert ("db" in {part.id for part in edited.components}) is kept
    assert (("web", "db") in _pairs(edited)) is kept
    assert ("db" in edited.boundaries[0].component_ids) is kept


def test_an_edit_can_change_a_boundary():
    def answer(design):
        design["boundaries"][1].update(config={"cidr": "10.0.1.0/24"}, component_ids=["web", "files"])

    main, subnet = _edit(_shop(), answer, "Move the files into the subnet").boundaries
    assert main == _shop().boundaries[0]
    assert (subnet.config, subnet.component_ids, subnet.parent) == ({"cidr": "10.0.1.0/24"}, ["web", "files"], "vpc")


def test_an_edit_can_remove_a_boundary():
    kept = _edit(_shop(), lambda design: design["boundaries"].pop(1) and None, "Remove the web subnet").boundaries
    assert [group.id for group in kept] == ["vpc"]


def test_an_edit_does_not_change_the_export():
    spec = _shop()
    assert render(_edit(spec)).replace("Renamed", "Design") == render(spec)
