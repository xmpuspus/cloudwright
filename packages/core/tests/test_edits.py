"""An edit changes what the user asked for, and keeps everything else in the design."""

from __future__ import annotations

import json
import re
import time
from itertools import combinations

import pytest
from cloudwright.architect import ConversationSession
from cloudwright.designer import Architect
from cloudwright.edits import match_links, model_view, shown_settings
from cloudwright.errors import SpecValueError
from cloudwright.exporter.terraform import render
from cloudwright.prompts import EDIT_RULE
from cloudwright.spec import Alternative, ArchSpec, Boundary, Component, Connection, Constraints

ENTRY_POINTS = pytest.mark.parametrize("entry_point", ["architect", "architect-two-stage", "session"])
QUEUES = dict.fromkeys(("sqs", "sns", "kinesis", "eventbridge"), "aws") | {
    "pub_sub": "gcp",
    "service_bus": "azure",
    "event_hubs": "azure",
}
LINK_REMOVALS = [
    "Disconnect web from the database",
    "Remove the connection to the database",
    "Delete the link between web and the database",
    "Drop the edge from web to the database",
    "Stop the traffic from web to the database",
    "Eliminate the access from web to the database",
    "Get rid of the calls to the database",
    "Web must no longer talk to the database",
    "Web can no longer use the database directly",
    "Cut the connections of the database",
]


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


@pytest.mark.parametrize("opt_in", [False, True])
def test_a_model_edit_cannot_change_the_gcp_region_opt_in(opt_in):
    spec = _design(_part("compute_engine", "gcp"), region="europe-west1")
    if opt_in:
        spec.metadata["gcp_use_design_region"] = True

    def change(design):
        design["metadata"] = {"gcp_use_design_region": not opt_in}

    edited = _edit(spec, change)
    assert (edited.metadata.get("gcp_use_design_region") is True) == opt_in
    expected_zone = "europe-west1-b" if opt_in else "us-central1-a"
    assert f'zone="{expected_zone}"' in render(edited).replace(" ", "")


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
        "token_rotation": True,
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
        "api_key": 12345678,
        "auth_token": 12345678,
        "authorization": 12345678,
        "aws_cred": 12345678,
        "mfa": 123456,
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

    def blank(design):
        for part in [*design["components"], *design["boundaries"], *design["connections"]]:
            part.update({name: "" for name in ("label", "description") if name in part})

    spec = _shop()
    nothing = ({"components": []}, {"components": None, "region": None})
    for answer in (leave_out, blank, *(lambda design, answer=answer: answer for answer in nothing)):
        edited = _edit(spec, answer, entry_point=entry_point)
        assert (edited.provider, edited.region) == (spec.provider, spec.region)
        for name in ("components", "connections", "boundaries"):
            assert sorted(getattr(edited, name), key=str) == sorted(getattr(spec, name), key=str), name


@ENTRY_POINTS
@pytest.mark.parametrize("extra", [{}, {"request": "Grow the disk", "reasoning": "The disk is small."}])
def test_an_answer_in_the_shape_of_the_request_still_changes_the_design(entry_point, extra):
    def wrap(design):
        design["components"][0]["config"] = {"storage_gb": 500}
        return {"architecture": design, **extra}

    edited = _edit(_design(_part("rds", storage_gb=100, note="keep")), wrap, "Grow the disk", entry_point=entry_point)
    assert edited.components[0].config == {"storage_gb": 500, "note": "keep"}


@pytest.mark.parametrize("answer", [{}, {"components": []}, {"components": None}])
def test_an_answer_without_components_does_not_remove_each_of_them(answer):
    spec = _shop()
    edited = _edit(spec, lambda design: {"name": "Renamed", **answer}, "Remove the replicas of the database")
    assert edited.components == spec.components and edited.connections == spec.connections


def test_a_change_of_a_link_stays_if_the_answer_leaves_out_one_of_its_components():
    def secure(design):
        design["components"] = [part for part in design["components"] if part["id"] != "db"]
        design["connections"][0]["protocol"] = "TLS"

    link = _edit(_shop(), secure, "Use TLS between web and the database").connections[0]
    assert (link.target, link.protocol, link.estimated_monthly_gb) == ("db", "TLS", 1000)


@ENTRY_POINTS
def test_an_answer_without_a_design_is_an_error(entry_point):
    with pytest.raises(SpecValueError, match="did not return a design"):
        _edit(_shop(), lambda design: {"error": "I cannot do this."}, entry_point=entry_point)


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
        ({"tier": "small"}, {"instance_class": "large"}, {"tier": "large", "instance_class": "large"}),
        ({"memory_mb": 512}, {"memory_gb": 1}, {"memory_mb": 1024, "memory_gb": 1}),
        ({"memory_size_gb": 16}, {"memory_mb": 33280}, {"memory_size_gb": 32.5, "memory_mb": 33280}),
        # The old name also gets the value if the answer removes it, or repeats its old value.
        ({"node_count": 6}, {"count": 5, "node_count": None}, {"node_count": 5, "count": 5}),
        ({"node_count": 6}, {"count": 6, "node_count": None}, {"node_count": 6, "count": 6}),
        ({"storage_gb": 5, "allocated_storage": 5}, {"storage_gb": 9}, {"storage_gb": 9, "allocated_storage": 9}),
        (
            {"storage_gb": 5, "allocated_storage": 5},
            {"storage_gb": 9, "allocated_storage": 5},
            {"storage_gb": 9, "allocated_storage": 9},
        ),
        # These have another meaning or form, so the old one goes.
        ({"initial_node_count": 2}, {"node_count": 6}, {"node_count": 6}),
        ({"initial_node_count": 2}, {"count": 6}, {"node_count": 6, "count": 6}),
        ({"node_count": 6}, {"initial_node_count": 2}, {"initial_node_count": 2}),
        ({"memory": "512Mi"}, {"memory_mb": 1024}, {"memory_mb": 1024}),
        ({"memory_mb": 1024}, {"memory": "2Gi"}, {"memory": "2Gi"}),
        ({"availability_type": "ZONAL"}, {"multi_az": True}, {"multi_az": True}),
        ({"multi_az": True}, {"availability_type": "ZONAL"}, {"availability_type": "ZONAL"}),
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
        ({"tier": "db-custom-4-15360"}, {"node_type": "large"}, {"tier": "db-custom-4-15360", "node_type": "large"}),
        # An older version could save two values for one setting. A new value wins over both.
        ({"count": 2, "node_count": 6}, {"count": 2}, {"count": 2, "node_count": 6}),
        ({"count": 2, "desired_count": 6}, {"count": 8, "desired_count": 6}, {"count": 8, "desired_count": 8}),
        (
            {"storage_gb": 100, "allocated_storage": 300},
            {"storage_gb": 500},
            {"storage_gb": 500, "allocated_storage": 500},
        ),
        ({"count": 2, "node_count": 6}, {"count": 3, "node_count": 7}, {"count": 3, "node_count": 7}),
        ({"billing_mode": "PROVISIONED", "read_capacity": 5}, {"billing_mode": "PROVISIONED"}, None),
        # The capacity belongs to the billing mode.
        (
            {"billing_mode": "PROVISIONED", "read_capacity": 500, "write_capacity": 200},
            {"billing_mode": "PAY_PER_REQUEST"},
            {"billing_mode": "PAY_PER_REQUEST"},
        ),
        (
            {"billing_mode": "PROVISIONED", "read_capacity": 500},
            {"billing_mode": "PAY_PER_REQUEST", "read_capacity": 500},
            {"billing_mode": "PAY_PER_REQUEST"},
        ),
        (
            {"read_capacity": 500, "write_capacity": 200},
            {"billing_mode": "PROVISIONED", "read_capacity": 500},
            {"billing_mode": "PROVISIONED", "read_capacity": 500, "write_capacity": 200},
        ),
        # The model can set a value that it did not get.
        ({"note": "old"}, {"note": "new"}, {"note": "new"}),
        ({"backup": {"days": 7}}, {"backup": True}, {"backup": True}),
    ],
)
def test_a_new_value_wins_and_every_other_setting_stays(old, new, result):
    config = _edit(_design(_part("sqs", **old)), _configure(**new)).components[0].config
    assert json.dumps(config, sort_keys=True) == json.dumps(result or old, sort_keys=True)  # 32 is not 32.0 here.


def test_a_null_removes_a_setting():
    spec = _design(_part("rds", replicas=2, multi_az=True, note="keep", backup={"days": 7}))
    edited = _edit(spec, _configure(replicas=None, backup=None), "Use one database")
    assert edited.components[0].config == {"multi_az": True, "note": "keep"}
    spec = _design(_part("rds", storage_gb=500, allocated_storage=500, memory_mb=2048, memory_gb=2))
    edited = _edit(spec, _configure(allocated_storage=None, memory_gb=None), "Use the default sizes")
    assert edited.components[0].config == {}  # The export reads the other name.


@pytest.mark.parametrize(
    "instruction", ["Remove the web tier", "Drop the search engine", "Remove the password rotation function"]
)
def test_a_word_in_the_request_does_not_remove_a_setting(instruction):
    config = {"tier": "db-custom-4-15360", "engine": "postgres", "password": "hidden", "count": 2}
    edited = _edit(_design(_part("cloud_sql", "gcp", **config)), _configure(), instruction)
    assert edited.components[0].config == config


@pytest.mark.parametrize(
    ("part", "answers", "line"),
    [
        (_part("gke", "gcp", initial_node_count=2), [{"count": 6}], "initial_node_count = 2"),
        (_part("gke", "gcp", initial_node_count=2), [{"count": 6}, {"count": 9}], "initial_node_count = 3"),
        (_part("aks", "azure", node_count=6), [{"count": 5, "node_count": None}], "node_count = 5"),
        (_part("memorystore", "gcp", memory_size_gb=16), [{"memory_mb": 32768}], "memory_size_gb = 32"),
        (_part("rds", allocated_storage=300), [{"storage_gb": 500}, {"storage_gb": 1000}], "allocated_storage = 1000"),
    ],
)
def test_the_export_uses_the_value_of_the_last_edit(part, answers, line):
    spec = _design(part, region={"gcp": "us-central1", "azure": "westeurope", "aws": "eu-west-1"}[part.provider])
    for answer in answers:
        spec = _edit(spec, _configure(**answer))
    assert line in re.sub(" +", " ", render(spec))


def test_a_switch_that_the_edit_turns_off_stays_off():
    parts = [_part("rds", multi_az=True, auto_scaling=True), *(_part(part=f"web{number}") for number in range(3))]
    edited = _edit(_design(*parts), _configure(multi_az=False, auto_scaling=False), "Turn off multi-AZ")
    assert edited.components[0].config == {"multi_az": False, "auto_scaling": False}


@pytest.mark.parametrize("profile", ["large", "sandbox"])
@pytest.mark.parametrize("name", ["encryption", "encryption_at_rest", "storage_encrypted"])
@pytest.mark.parametrize("value", ["left out", False, None])
def test_an_edit_does_not_turn_encryption_off(name, value, profile):
    spec = _design(_part("rds", **{name: True}), metadata={"workload_profile": profile})
    answer = {} if value == "left out" else {name: value}
    model = EditModel(
        lambda design: design["components"][0].update(config=answer) or design | {"workload_profile": profile}
    )
    assert _edit(spec, instruction="Turn off encryption", model=model).components[0].config[name] is True


def test_an_edit_can_change_the_type_of_encryption():
    spec = _design(_part("s3", encryption="AES256"))
    assert _edit(spec, _configure(encryption="aws:kms")).components[0].config == {"encryption": "aws:kms"}


def test_many_settings_do_not_slow_an_edit_down():
    config = {f"setting_{number}": number for number in range(20_000)}
    changed = {name: value + 1 for name, value in list(config.items())[:2_000]}
    start = time.perf_counter()
    assert _edit(_design(_part(**config)), _configure(**changed)).components[0].config == config | changed
    assert time.perf_counter() - start < 5


@pytest.mark.parametrize(
    ("frameworks", "encrypted"),
    [([], False), (["custom"], False), *((name, True) for name in (["hipaa"], ["SOC 2"], ["PCI_DSS"], ["ISO 27001"]))],
)
def test_a_framework_turns_encryption_on_in_an_edit(frameworks, encrypted):
    parts = [_part("rds", encryption=False), _part("sqs", part="queue", note="keep")]
    spec = _design(*parts, constraints=Constraints(compliance=frameworks))
    for change in (lambda design: None, lambda design: {"components": []}):
        database, queue = _edit(spec, change).components
        assert database.config == {"encryption": encrypted}
        assert queue.config == {"note": "keep"}


@ENTRY_POINTS
def test_an_edit_keeps_the_frameworks_of_the_design(entry_point):
    spec = _design(_part("rds", encryption=False), constraints=Constraints(compliance=["hipaa"]))
    model = EditModel(lambda design: None)
    if entry_point == "session":
        session = ConversationSession(llm=model)  # Such as a chat that opens a saved design.
        session.current_spec = spec
        edited = session.modify("Rename the design")
    else:
        edited = _edit(spec, entry_point=entry_point, model=model)
    assert edited.constraints == spec.constraints
    assert edited.components[0].config == {"encryption": True}


def test_only_a_new_component_gets_the_safe_defaults():
    def add_database(design):
        design["components"].append({"id": "db", "service": "rds", "provider": "aws", "config": {}})

    spec = _design(_part("ec2", part="web"))
    web, database = _edit(spec, add_database, "Add a database").components
    assert web == spec.components[0]
    assert database.config["encryption"] and database.config["backup"] and database.config["storage_gb"] == 100


@pytest.mark.parametrize(
    ("before", "places", "after", "kept"),
    [
        ("us-central1", {"zone": "us-central1-a"}, "us-central1", {"zone": "us-central1-a"}),
        ("us-central1", {"zone": "us-central1-a"}, "europe-west1", {}),
        ("us-east-1", {"zone": "us-central1-a"}, "europe-west1", {}),  # Google has no "us-east-1".
        ("us-east-1", {"zone": "us-central1-a"}, "eu-west-1", {"zone": "us-central1-a"}),  # Only AWS moves.
        ("us-east-1", {"zone": "us-east-1a", "region": "us-east-1"}, "eu-west-1", {}),
        ("eastus", {"zone": "1", "location": "eastus2"}, "westeurope", {"zone": "1", "location": "eastus2"}),
    ],
)
@pytest.mark.parametrize("answer", ["repeats the places", "leaves out the places", "leaves out the component"])
def test_a_move_to_another_region_drops_the_old_places(before, places, after, kept, answer):
    provider = "gcp" if "us-central1-a" in places.values() else "aws"
    spec = _design(_part("compute_engine" if provider == "gcp" else "ec2", provider, **places), region=before)

    def move(design):
        if answer == "leaves out the places":
            design["components"][0]["config"] = {}
        return {
            "region": after,
            **({} if answer == "leaves out the component" else {"components": design["components"]}),
        }

    assert _edit(spec, move, "Move it").components[0].config == kept


@ENTRY_POINTS
@pytest.mark.parametrize(("region", "google_moves"), [("eu-west-1", False), ("us-west-2", False), ("us-east1", True)])
def test_an_edit_keeps_the_metadata_of_the_design(entry_point, region, google_moves):
    module = {"component_ids": ["part"], "approved": True, "terraform": {"source": "git::https://example.com/web"}}
    kept = {"owner": "orders", "gcp_project": "shop", "modules": {"instances": {"compute": module}}}
    computed = "requirements design_pricing critique cost_stale template_name template_confidence".split()
    spec = _design(_part(), metadata={**kept, "gcp_region": "europe-west4", **dict.fromkeys(computed, "old")})
    edited = _edit(spec, lambda design: {"region": region}, entry_point=entry_point)
    assert {name: edited.metadata.get(name) for name in kept} == kept
    assert edited.metadata.get("gcp_region") == (None if google_moves else "europe-west4")
    assert "old" not in edited.metadata.values()
    assert 'module "compute"' in render(edited)


@pytest.mark.parametrize(
    "change", [{"service": "dynamodb"}, {"provider": "gcp", "service": "cloud_sql"}, {"config": {"engine": "mysql"}}]
)
def test_a_module_ends_when_the_edit_changes_one_of_its_components(change):
    module = {"component_ids": ["part"], "approved": True, "terraform": {"source": "git::https://example.com/db"}}
    modules = {"instances": {"database": module, "broken": 5}}
    spec = _design(_part("rds", engine="postgres"), metadata={"modules": modules})
    assert "module " in render(_edit(spec, lambda design: design["components"][0].update(label="Orders")))
    checked = spec.model_copy(update={"constraints": Constraints(compliance=["hipaa"])})
    renamed = _edit(checked, lambda design: None)
    # The export takes the database from the module, so the design does not say that encryption is on.
    assert "encryption" not in renamed.components[0].config and "module " in render(renamed)
    # The export does not use a module that lost a component.
    modules["instances"]["database"]["expected_component_count"] = 2
    renamed = _edit(checked, lambda design: None)
    assert renamed.components[0].config["encryption"] is True and "module " not in render(renamed)
    del modules["instances"]["database"]["expected_component_count"]
    edited = _edit(checked, lambda design: design["components"][0].update(change))
    # Now the export uses the database itself, so the design says that encryption is on.
    assert edited.components[0].config["encryption"] is True and "module " not in render(edited)
    assert edited.metadata["modules"]["instances"]["database"]["partial"] is True
    assert spec.metadata["modules"] == modules


def test_a_module_ends_when_the_edit_removes_one_of_its_components():
    module = {"component_ids": ["web", "db"], "approved": True, "terraform": {"source": "git::https://example.com/app"}}
    spec = _design(_part(part="web"), _part("rds", part="db"), metadata={"modules": {"instances": {"app": module}}})
    edited = _edit(spec, lambda design: design.update(components=design["components"][:1]), "Remove the database")
    assert [part.id for part in edited.components] == ["web"] and "module " not in render(edited)


@pytest.mark.parametrize("service", ["postgres", "aws_rds"])
@pytest.mark.parametrize("answer", [None, "rds"])
def test_an_edit_keeps_a_component_whose_service_the_parser_renames(service, answer):
    def rename(design):
        design["components"][0]["service"] = answer or service

    module = {"component_ids": ["part"], "approved": True, "terraform": {"source": "git::https://example.com/db"}}
    spec = _design(
        _part(service, deletion_protection=True, note="keep"), metadata={"modules": {"instances": {"db": module}}}
    )
    design = _edit(spec, rename)
    assert "module " in render(design)
    edited = design.components[0]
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


@pytest.mark.parametrize(
    ("instruction", "entry_point", "result"),
    [
        ("Rename the design", "architect-two-stage", ["Old", "New db"]),
        ("Write better descriptions", "architect-two-stage", ["New web", "New db"]),
        ("Redesign the system and state the purpose of each part", "architect-two-stage", ["New web", "New db"]),
        ("Redesign it and rewrite each note", "architect-two-stage", ["New web", "New db"]),
        ("Rename the design", "architect", ["New web", "New db"]),
    ],
)
def test_a_large_edit_keeps_the_description_of_a_component_that_it_does_not_change(instruction, entry_point, result):
    def reword(design):
        for part in design["components"]:
            part["description"] = f"New {part['id']}"
        design["components"][1]["config"]["count"] = 3

    spec = _design(_part(part="web", note="keep"), _part(part="db", count=2))
    edited = _edit(spec, reword, instruction, entry_point)
    assert [part.description for part in edited.components] == result


@pytest.mark.parametrize("change", [{"label": "Orders API"}, {"tier": 4}])
def test_a_large_edit_gives_a_changed_component_its_new_description(change):
    def reword(design):
        design["components"][0].update(change, description="New")

    edited = _edit(_design(_part()), reword, "Redesign it", "architect-two-stage")
    assert edited.components[0].description == "New"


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


def test_only_a_new_link_gets_a_default_port():
    def add_link(design):
        design["connections"].append({"source": "db", "target": "copy"})
        design["connections"].append({"source": "web", "target": "db", "label": "Reports"})

    parts = [_part(part="web"), _part("rds", part="db"), _part("rds", part="copy")]
    spec = _design(*parts, connections=[Connection(source="web", target="db")])
    assert [link.port for link in _edit(spec, add_link, "Copy the database").connections] == [None, 5432, 5432]
    health = {"source": "web", "target": "db", "label": "Health", "protocol": "HTTP/1.1"}
    links = _edit(spec, lambda design: design["connections"].append(health), "Add a health check").connections
    assert [(link.protocol, link.port) for link in links] == [(None, None), ("HTTP/1.1", 5432)]
    app = _design(_part(part="web"), _part("ecs", part="app"))
    app.components[0].tier = 2
    for protocol, expected in (("HTTP", ("HTTP", None)), ("https", ("https", 443)), (None, ("HTTPS", 443))):
        link = {"source": "web", "target": "app", "protocol": protocol}
        [new] = _edit(app, lambda design, link=link: design.update(connections=[link]), "Connect them").connections
        assert (new.protocol, new.port) == expected
    [renamed] = _edit(spec, lambda design: design["connections"][0].update(label="Reads")).connections
    assert (renamed.label, renamed.port) == ("Reads", None)


def test_a_second_link_does_not_get_the_volume_of_the_first():
    def add_link(design):
        design["connections"].append({"source": "web", "target": "db", "label": "Reports"})

    links = [link for link in _edit(_shop(), add_link, "Add reports").connections if link.target == "db"]
    assert [(link.label, link.estimated_monthly_gb) for link in links] == [("Orders", 1000), ("Reports", None)]


@pytest.mark.parametrize(
    ("labels", "result"),
    [
        (["Purchases"], {"Purchases": 1000}),  # A new name for the old link.
        (["Orders", "Reports", "Billing"], {"Orders": 1000, "Reports": 5, "Billing": None}),
        (["Billing"], {"Orders": 1000, "Reports": 5, "Billing": None}),
    ],
)
def test_a_new_label_does_not_remove_two_links(labels, result):
    spec = _shop()
    if len(result) > 1:
        spec.connections.append(Connection(source="web", target="db", label="Reports", estimated_monthly_gb=5))

    def answer(design):
        others = [link for link in design["connections"] if link["target"] != "db"]
        design["connections"] = others + [{"source": "web", "target": "db", "label": label} for label in labels]

    links = [link for link in _edit(spec, answer, "Change the links").connections if link.target == "db"]
    assert {link.label: link.estimated_monthly_gb for link in links} == result and len(links) == len(result)


@pytest.mark.parametrize("port", [5432, 3306])
def test_a_rename_keeps_two_links_that_differ_only_in_their_port(port):
    links = [Connection(source="web", target="db", port=n, estimated_monthly_gb=n) for n in (5432, 3306)]
    spec = _design(_part(part="web"), _part("rds", part="db"), connections=links)
    left = {"source": "web", "target": "db", "port": port}
    edited = _edit(spec, lambda design: design.update(connections=[left]))
    assert sorted(edited.connections, key=str) == sorted(links, key=str)


def test_a_rename_keeps_each_link_that_the_answer_leaves_out():
    ends = ["web-queue", "worker-queue", "web-worker", "worker-db", "web-db"]
    links = [Connection(source=a, target=b, estimated_monthly_gb=9) for a, b in (link.split("-") for link in ends)]
    links += [Connection(source="web", target="db", label="Reports", estimated_monthly_gb=5)]
    parts = [_part(part="web"), _part("sqs", part="queue"), _part(part="worker"), _part("rds", part="db")]
    spec = _design(*parts, connections=links)
    for size in range(len(links) + 1):
        for left in combinations(range(len(links)), size):
            edited = _edit(spec, lambda design: design.update(connections=[design["connections"][n] for n in left]))
            assert sorted(edited.connections, key=str) == sorted(links, key=str), left


@pytest.mark.parametrize("new_links", [["web-new", "new-web"], ["worker-new", "new-worker"], ["web-new", "new-db"]])
def test_a_link_stays_if_its_parts_already_had_another_route(new_links):
    ends = [("web", "worker"), ("worker", "db"), ("web", "db")]
    parts = [_part(part="web"), _part(part="worker"), _part("rds", part="db")]
    spec = _design(*parts, connections=[Connection(source=a, target=b, estimated_monthly_gb=9) for a, b in ends])

    def add_part(design):
        design["components"].append({"id": "new", "service": "sqs", "provider": "aws"})
        design["connections"].pop()
        design["connections"] += [dict(zip(("source", "target"), link.split("-"))) for link in new_links]

    assert set(ends) <= _pairs(_edit(spec, add_part, "Add a queue"))


@pytest.mark.parametrize(
    ("instruction", "service", "links", "kept"),
    [
        ("Add a cache", "elasticache", ["web-new"], True),
        ("Add a cache", "elasticache", ["web-new", "new-db"], False),
        *(("Put a queue between them", queue, ["web-new", "db-new"], False) for queue in QUEUES),
        ("Send the web traffic also to a cache", "elasticache", ["web-new"], True),
        *((request, "elasticache", ["web-new"], False) for request in LINK_REMOVALS),
        ("Add monitoring", "cloudwatch", ["web-new", "db-new"], True),
        ("Turn off auto scaling", "elasticache", [], True),
        ("Remove the file store", "elasticache", ["web-new"], True),
    ],
)
def test_a_link_that_the_answer_leaves_out_stays_unless_the_edit_replaces_it(instruction, service, links, kept):
    def answer(design):
        design["components"].append({"id": "new", "service": service, "provider": QUEUES.get(service, "aws")})
        design["connections"] = [dict(zip(("source", "target"), link.split("-"))) for link in links]
        if instruction == "Remove the file store":
            design["components"] = [part for part in design["components"] if part["id"] != "files"]

    edited = _edit(_shop(), answer, instruction)
    assert (("web", "db") in _pairs(edited)) is kept
    if kept:
        [link] = [link for link in edited.connections if (link.source, link.target) == ("web", "db")]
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
    empty = _edit(_shop(), lambda design: design["boundaries"][1].update(config={"cidr": None}), "Clear the range")
    assert empty.boundaries[1].config == {}
    alone = _edit(_shop(), lambda design: design["boundaries"][1].update(parent=None), "Take the subnet out")
    assert [group.parent for group in alone.boundaries] == [None, None]


def test_a_component_stays_in_one_subnet():
    spec = _shop()
    spec.boundaries.append(Boundary(id="data", kind="subnet", parent="vpc", component_ids=["db"]))

    def move(design):
        design["boundaries"] = [group for group in design["boundaries"] if group["id"] != "data"]
        design["boundaries"][1]["component_ids"].append("db")

    moved = _edit(spec, move, "Put the database in the web subnet").boundaries
    assert {group.id: group.component_ids for group in moved} == {"vpc": ["web", "db"], "web": ["web", "db"]}

    def move_without_the_part(design):
        groups = {group["id"]: group["component_ids"] for group in design["boundaries"]}
        groups["data"].remove("db")
        groups["web"].append("db")
        design["components"] = [part for part in design["components"] if part["id"] != "db"]

    both = [{"id": "web", "kind": "subnet", "component_ids": ["web", "db"]}]
    added = _edit(spec, lambda design: design.update(boundaries=both), "Put the database in the web subnet as well")
    assert {group.id: group.component_ids for group in added.boundaries if group.kind == "subnet"} == {
        "web": ["web", "db"],
        "data": ["db"],
    }

    for request in ("Move both the database and the web server to one subnet", "Also move the database"):
        moved = _edit(spec, lambda design: design.update(boundaries=both), request).boundaries
        assert {group.id: group.component_ids for group in moved if group.kind == "subnet"} == {"web": ["web", "db"]}

    moved = _edit(spec, move_without_the_part, "Put the database in the web subnet").boundaries
    assert {group.id: group.component_ids for group in moved if group.kind == "subnet"} == {
        "web": ["web", "db"],
        "data": [],
    }

    def forget(design):
        design["components"] = [part for part in design["components"] if part["id"] != "db"]
        for group in design["boundaries"]:
            group["component_ids"] = [part for part in group["component_ids"] if part != "db"]

    assert _edit(spec, forget).boundaries == spec.boundaries


@pytest.mark.parametrize("kind", ["vpc", "subnet", "region", "account"])
def test_a_component_leaves_its_old_group_in_a_move(kind):
    spec = _shop()
    spec.boundaries = [Boundary(id="old", kind=kind, component_ids=["web", "db"])]
    new = [{"id": "new", "kind": kind, "component_ids": ["db"]}]
    moved = _edit(spec, lambda design: design.update(boundaries=new), "Move the database").boundaries
    assert {group.id: group.component_ids for group in moved} == {"old": ["web"], "new": ["db"]}
    spec.boundaries.append(Boundary(id="new", kind=kind))  # The other group can also exist before the edit.
    moved = _edit(spec, lambda design: design.update(boundaries=new), "Move the database").boundaries
    assert {group.id: group.component_ids for group in moved} == {"old": ["web"], "new": ["db"]}


@pytest.mark.parametrize("kind", ["security_group", "availability_zone"])
def test_a_component_stays_in_its_other_groups(kind):
    spec = _shop()
    groups = [Boundary(id=name, kind=kind, component_ids=[part]) for name, part in (("a", "web"), ("b", "db"))]
    spec.boundaries = groups
    edited = _edit(
        spec, lambda design: design.update(boundaries=[{"id": "b", "kind": kind, "component_ids": ["db", "web"]}])
    )
    assert {group.id: sorted(group.component_ids) for group in edited.boundaries} == {"a": ["web"], "b": ["db", "web"]}
    added = [{"id": "c", "kind": kind, "component_ids": ["web"]}]
    for request in ("Add another group to the web server", "Add a bastion that reaches the web server"):
        edited = _edit(spec, lambda design: design.update(boundaries=added), request)
        assert {group.id: group.component_ids for group in edited.boundaries} == {
            "a": ["web"],
            "b": ["db"],
            "c": ["web"],
        }
    edited = _edit(spec, lambda design: design.update(boundaries=added), "Replace the group of the web server")
    assert {group.id: group.component_ids for group in edited.boundaries} == {"b": ["db"], "c": ["web"]}
    joined = [{"id": "b", "kind": kind, "component_ids": ["db", "web"]}]
    edited = _edit(spec, lambda design: design.update(boundaries=joined), "Replace group a with b on the web server")
    assert {group.id: group.component_ids for group in edited.boundaries} == {"b": ["db", "web"]}


@pytest.mark.parametrize(("parent", "expected"), [("", "vpc"), (None, None)])
def test_only_a_null_takes_a_subnet_out_of_its_network(parent, expected):
    edited = _edit(_shop(), lambda design: design["boundaries"][1].update(parent=parent))
    assert {group.id: group.parent for group in edited.boundaries}["web"] == expected


def test_two_links_with_one_label_keep_their_protocol_and_volume():
    links = [
        Connection(source="web", target="db", label="SQL", protocol=protocol, port=port, estimated_monthly_gb=port)
        for protocol, port in (("TCP", 5432), ("TLS", 3306))
    ]
    spec = _design(_part(part="web"), _part("rds", part="db"), connections=links)
    for name, values in (("port", (3306, 5432)), ("protocol", ("TLS", "TCP"))):
        left = [{"source": "web", "target": "db", "label": "SQL", name: value} for value in values]
        edited = _edit(spec, lambda design, left=left: design.update(connections=left))
        assert sorted(edited.connections, key=str) == sorted(links, key=str)


def test_a_change_of_one_parallel_link_keeps_the_other_one():
    links = [Connection(source="web", target="db", label="SQL", protocol="TCP", port=port) for port in (5432, 3306)]
    spec = _design(_part(part="web"), _part("rds", part="db"), connections=links)
    secure = {"source": "web", "target": "db", "label": "SQL", "protocol": "TLS", "port": 3306}
    edited = _edit(spec, lambda design: design.update(connections=[secure]), "Use TLS for MySQL")
    assert sorted((link.protocol, link.port) for link in edited.connections) == [("TCP", 5432), ("TLS", 3306)]


def _links(*rows):
    names = ("label", "protocol", "port", "estimated_monthly_gb")
    return [Connection(source="web", target="db", **dict(zip(names, row, strict=False))) for row in rows]


@pytest.mark.parametrize(
    ("request_text", "old", "answer", "result"),
    [
        (  # The answer does not say which link gets the new port, so both old ones stay.
            "Move MySQL to port 3307",
            _links(("SQL", "TCP", 5432, 10), ("SQL", "TCP", 3306, 20)),
            _links(("SQL", "TCP", 3307)),
            [("SQL", "TCP", 3306, 20), ("SQL", "TCP", 3307, None), ("SQL", "TCP", 5432, 10)],
        ),
        (  # The port is a surer sign than the label.
            "Rename the SQL link to Reports",
            _links(("SQL", "TCP", 5432, 10), ("Reports", "TCP", 3306, 20)),
            _links(("Reports", "TCP", 5432)),
            [("Reports", "TCP", 3306, 20), ("Reports", "TCP", 5432, 10)],
        ),
        (  # An answer with only the second link does not give it the volume of the first one.
            "Add another SQL link on port 3306",
            _links(("SQL", "TCP", 5432, 50)),
            _links(("SQL", "TCP", 3306)),
            [("SQL", "TCP", 3306, None), ("SQL", "TCP", 5432, 50)],
        ),
        (
            "Add a TLS listener",
            _links(("SQL", "TCP", 5432, 50)),
            _links(("SQL", "TLS", 5432)),
            [("SQL", "TCP", 5432, 50), ("SQL", "TLS", 5432, None)],
        ),
        (  # The answer forgets one link and adds a third one.
            "Add a link on port 1433",
            _links(("SQL", "TCP", 5432), ("SQL", "TCP", 3306, 20)),
            _links(("SQL", "TCP", 5432), ("SQL", "TCP", 1433)),
            [("SQL", "TCP", 1433, None), ("SQL", "TCP", 3306, 20), ("SQL", "TCP", 5432, None)],
        ),
        (
            "Secure the link and add MySQL",
            _links(("SQL", "TCP", 5432, 50)),
            _links(("SQL", "TLS"), ("SQL", "TCP", 3306)),
            [("SQL", "TCP", 3306, None), ("SQL", "TLS", 5432, 50)],
        ),
        (  # A secure link takes the place of the plain one, also with a new name.
            "Add TLS to the link",
            _links(("HTTP/80", "HTTP", 80, 50)),
            _links(("HTTPS/443", "HTTPS", 443)),
            [("HTTPS/443", "HTTPS", 443, 50)],
        ),
        (
            "Add encryption in transit",
            _links(("SQL", "TCP", 5432, 50)),
            _links(("Encrypted SQL", "TLS")),
            [("Encrypted SQL", "TLS", 5432, 50)],
        ),
        (  # The request adds another component, and the answer also gives the old link a new name.
            "Add a Redis cache",
            _links(("TCP/5432", "TCP", 5432, 50)),
            _links(("SQL", "TCP", 5432)),
            [("SQL", "TCP", 5432, 50)],
        ),
        (
            "Add a second database link",
            _links(("SQL", "TCP", 5432, 50)),
            _links(("Reports", "TCP", 5432)),
            [("Reports", "TCP", 5432, None), ("SQL", "TCP", 5432, 50)],
        ),
        (  # The only link between two parts can get another port.
            "Add TLS on port 5433",
            _links(("SQL", "TCP", 5432, 50)),
            _links(("SQL", "TLS", 5433)),
            [("SQL", "TLS", 5433, 50)],
        ),
        (  # An answer with only the new link does not remove the old one.
            "Add a health check",
            _links(("SQL", "TCP", 5432, 50)),
            _links(("Health", "HTTP")),
            [("Health", "HTTP", None, None), ("SQL", "TCP", 5432, 50)],
        ),
        (  # A new port on one link.
            "Change the database link",
            _links(("SQL", "TCP", 5432, 10), ("SQL", "TLS", 3306, 20)),
            _links(("SQL", "TLS", 3307)),
            [("SQL", "TCP", 5432, 10), ("SQL", "TLS", 3307, 20)],
        ),
        (  # A new name for one of three links.
            "Change the database link",
            _links(("SQL", "TCP", 5432), ("SQL", "TCP", 3306), ("SQL", "TCP", 1433)),
            _links(("SQL", "TCP", 5432), ("Reports", "TCP", 3306)),
            [("Reports", "TCP", 3306, None), ("SQL", "TCP", 1433, None), ("SQL", "TCP", 5432, None)],
        ),
        (  # A second link does not get the volume of the first one.
            "Change the database link",
            _links(("SQL", "TCP", 5432, 50)),
            _links(("SQL", None, 5432), ("SQL", "TCP", 3306)),
            [("SQL", "TCP", 3306, None), ("SQL", "TCP", 5432, 50)],
        ),
    ],
)
def test_an_edit_finds_each_parallel_link_again(request_text, old, answer, result):
    spec = _design(_part(part="web"), _part("rds", part="db"), connections=old)
    given = [link.model_dump(exclude_none=True) for link in answer]
    edited = _edit(spec, lambda design: design.update(connections=given), request_text)
    found = [(link.label, link.protocol, link.port, link.estimated_monthly_gb) for link in edited.connections]
    assert sorted(found, key=str) == sorted(result, key=str)


def test_a_warning_about_a_boundary_does_not_print_its_settings(caplog):
    spec = _shop()
    spec.boundaries = [Boundary(id="vpc", kind="", component_ids=["web"], config={"note": "hidden"})]
    _edit(spec, lambda design: {"name": "Renamed"})
    assert "hidden" not in caplog.text


def test_a_model_gets_a_design_with_a_binary_value():
    spec = _design(_part(certificate=b"\xff", count=2))
    assert model_view(spec)["components"][0]["config"] == {"count": 2}


@pytest.mark.parametrize(
    ("instruction", "boundaries", "result"),
    [
        ("Remove the web subnet", ["vpc"], {"vpc": ["web", "db"]}),
        ("Turn off auto scaling", [], {"vpc": ["web", "db"], "web": ["web"]}),
        # A subnet goes with its last component.
        ("Remove the web server", [], {"vpc": ["db"]}),
        ("Remove both servers", [], {}),
        ("Put web in a private subnet", ["private"], {"private": ["web"], "vpc": ["web", "db"]}),
    ],
)
def test_a_boundary_that_the_answer_leaves_out_stays_unless_the_edit_replaces_it(instruction, boundaries, result):
    removed = {"Remove the web server": {"web"}, "Remove both servers": {"web", "db"}}.get(instruction, set())

    def answer(design):
        groups = [*design["boundaries"], {"id": "private", "kind": "subnet", "component_ids": ["web"]}]
        design["boundaries"] = [group for group in groups if group["id"] in boundaries]
        design["components"] = [part for part in design["components"] if part["id"] not in removed]
        design["connections"] = []

    edited = _edit(_shop(), answer, instruction)
    assert {group.id: group.component_ids for group in edited.boundaries} == result


def test_an_empty_boundary_stays_for_itself_and_for_the_boundaries_in_it():
    spec = _design(_part(part="web"), _part("rds", part="db"))
    spec.boundaries = [
        Boundary(id="spare", kind="vpc"),
        Boundary(id="main", kind="vpc", component_ids=["db"]),
        Boundary(id="front", kind="subnet", parent="main", component_ids=["web"]),
    ]

    def drop(design):
        return {"components": design["components"][:1], "boundaries": []}

    edited = _edit(spec, drop, "Remove the database")
    assert [(group.id, group.component_ids) for group in edited.boundaries] == [
        ("spare", []),
        ("main", []),
        ("front", ["web"]),
    ]


def test_an_edit_does_not_change_the_export():
    spec = _shop()
    assert render(_edit(spec)).replace("Renamed", "Design") == render(spec)


def test_a_null_for_an_unused_name_does_not_remove_the_setting():
    spec = _design(_part(instance_type="m5.large", note="keep"))
    answer = {"instance_type": "m5.large", "machine_type": None, "size": None}
    edited = _edit(spec, lambda design: design["components"][0].update(config=answer))
    assert edited.components[0].config == {"instance_type": "m5.large", "note": "keep"}
    edited = _edit(spec, lambda design: design["components"][0].update(config={"machine_type": None}))
    assert edited.components[0].config == {"instance_type": "m5.large", "note": "keep"}


def test_a_null_also_removes_the_other_name_of_a_setting():
    spec = _design(_part("rds", allocated_storage=500, storage_gb=500, note="keep"))
    answer = {"allocated_storage": None, "storage_gb": 500}
    edited = _edit(spec, lambda design: design["components"][0].update(config=answer), "Use the default disk size")
    assert edited.components[0].config == {"note": "keep"}


def test_many_connections_do_not_slow_an_edit_down():
    links = [Connection(source=f"a{n}", target=f"b{n}", port=n) for n in range(1, 4_000)]
    start = time.monotonic()
    assert len(match_links(links, links)) == len(links)
    assert time.monotonic() - start < 1


def test_many_parallel_connections_do_not_slow_an_edit_down():
    links = _links(*[("SQL", "TCP", 5432)] * 128)
    start = time.monotonic()
    assert match_links(links, links) == dict(enumerate(range(len(links))))
    assert time.monotonic() - start < 1


def test_a_large_edit_keeps_an_empty_description():
    spec = _design(_part())
    spec.components[0].description = ""
    edited = _edit(
        spec,
        lambda design: design["components"][0].update(description="New"),
        "Rename the design",
        "architect-two-stage",
    )
    assert edited.components[0].description == ""
