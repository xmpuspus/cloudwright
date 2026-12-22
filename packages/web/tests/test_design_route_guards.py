"""What the design, modify and chat routes refuse, and what they tell the browser."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from cloudwright.cost import CostEngine
from cloudwright.design_constraints import DesignOptions, assess_design
from cloudwright.designer import Architect
from cloudwright.errors import SpecValueError
from cloudwright.spec import ArchSpec, Component
from fastapi.testclient import TestClient

DESCRIPTION = "Build the thing described here"
QUANTITY_REASON = "Pricing quantities must be finite and non-negative. Check count of web."


@pytest.fixture
def client():
    from cloudwright_web.app import app

    return TestClient(app, raise_server_exceptions=False)


def _spec(count: object = 1) -> ArchSpec:
    return ArchSpec(
        name="X",
        provider="aws",
        region="us-east-1",
        components=[Component(id="web", service="ec2", provider="aws", label="Web", config={"count": count})],
    )


class ModelDouble:
    model_name = "fixture"
    pricing = {"input": 0.0, "output": 0.0}

    def __init__(self, count: str):
        self.text = _spec().to_json().replace('"count": 1', f'"count": {count}')
        assert f'"count": {count}' in self.text

    def generate(self, messages, system, max_tokens):
        return self.text, {}

    generate_fast = generate


def _events(response) -> dict:
    def refuse(value):
        raise AssertionError(f"the browser cannot read {value}")

    lines = (line[5:] for line in response.text.splitlines() if line.startswith("data:"))
    return {event["stage"]: event for event in (json.loads(line, parse_constant=refuse) for line in lines)}


def _body(path: str, count: object = 1) -> dict:
    if "modify" in path:
        return {"spec": _spec(count).model_dump(), "instruction": "Rename it"}
    return {"description": DESCRIPTION}


@pytest.mark.parametrize("path", ["/api/design/stream", "/api/modify/stream"])
@pytest.mark.parametrize("error", [ValueError("proxy-secret"), RuntimeError("proxy-secret")], ids=repr)
def test_stream_logs_a_model_error_and_does_not_send_its_text(client, caplog, path, error):
    architect = MagicMock(last_usage={})
    architect.design.side_effect = error
    architect.modify.side_effect = error
    with patch("cloudwright_web.singletons.get_architect", return_value=architect):
        response = client.post(path, json=_body(path))
    assert _events(response)["error"]["message"] == "Internal server error"
    assert "proxy-secret" not in response.text
    assert any(record.exc_info and record.exc_info[1] is error for record in caplog.records)


@pytest.mark.parametrize("path", ["/api/design/stream", "/api/modify/stream"])
def test_stream_keeps_the_text_of_a_refused_design_value(client, path):
    architect = MagicMock(last_usage={})
    architect.design.side_effect = SpecValueError("Unsupported pricing tier: weekly.")
    architect.modify.side_effect = architect.design.side_effect
    with patch("cloudwright_web.singletons.get_architect", return_value=architect):
        response = client.post(path, json=_body(path))
    assert _events(response)["error"]["message"] == "Unsupported pricing tier: weekly."


def test_modify_stream_without_a_provider_names_the_missing_key(client, monkeypatch):
    from cloudwright_web import singletons

    monkeypatch.setattr(singletons, "_architect", None)
    monkeypatch.setenv("CLOUDWRIGHT_LLM_PROVIDER", "openai")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    response = client.post("/api/modify/stream", json=_body("/api/modify/stream"))
    error = _events(response)["error"]
    assert error["code"] == "missing_api_key"
    assert "OPENAI_API_KEY" in error["message"]


@pytest.mark.parametrize("path", ["/api/design", "/api/design/stream"])
@pytest.mark.parametrize(("value", "shown"), [("1e400", None), ("7", 7)])
def test_a_number_in_a_text_field_gets_a_reason(client, path, value, shown):
    body = f'{{"description": "{DESCRIPTION}", "provider": {value}}}'
    response = client.post(path, content=body, headers={"Content-Type": "application/json"})
    assert response.status_code == 422
    [detail] = response.json()["detail"]
    assert detail["loc"] == ["body", "provider"]
    assert detail["msg"] == "Input should be a valid string"
    assert detail.get("input") == shown


@pytest.mark.parametrize("path", ["/api/modify", "/api/modify/stream"])
@pytest.mark.parametrize(
    ("count", "reason"),
    [
        (-1, QUANTITY_REASON),
        ("many", QUANTITY_REASON),
        (1.5, "VM count must be a whole number, zero or more. Check web."),
    ],
)
def test_modify_refuses_a_bad_quantity_in_the_request_before_the_model(client, path, count, reason):
    architect = MagicMock(last_usage={})
    with patch("cloudwright_web.singletons.get_architect", return_value=architect):
        response = client.post(path, json=_body(path, count))
    assert response.status_code == 422, response.text
    assert response.json() == {"detail": reason}
    architect.modify.assert_not_called()


@pytest.mark.parametrize("path", ["/api/design", "/api/design/stream", "/api/modify", "/api/modify/stream"])
def test_a_bad_quantity_without_an_assessment_is_not_priced(client, path):
    negative = ArchSpec(
        name="X",
        components=[Component(id="store", service="s3", provider="aws", label="Store", config={"storage_gb": -1000})],
    )
    architect = MagicMock(last_usage={})
    architect.design.return_value = negative
    architect.modify.return_value = negative
    with (
        patch("cloudwright_web.singletons.get_architect", return_value=architect),
        patch("cloudwright_web.singletons.get_cost_engine", return_value=CostEngine()),
    ):
        response = client.post(path, json=_body(path))
    assert response.status_code == 200, response.text
    spec = _events(response)["done"]["spec"] if path.endswith("/stream") else response.json()["spec"]
    assert "cost_estimate" not in spec


@pytest.mark.parametrize("path", ["/api/design", "/api/design/stream", "/api/modify", "/api/modify/stream"])
@pytest.mark.parametrize("count", ["NaN", "Infinity"])
def test_a_model_number_that_json_cannot_carry_is_refused(client, path, count):
    architect = Architect(llm=ModelDouble(count), two_stage=False, repair=False)
    with patch("cloudwright_web.singletons.get_architect", return_value=architect):
        response = client.post(path, json=_body(path))
    if path.endswith("/stream"):
        events = _events(response)
        assert events["error"]["message"] == QUANTITY_REASON
        assert "done" not in events
    else:
        assert response.status_code == 422, response.text
        assert response.json() == {"detail": QUANTITY_REASON}


@pytest.mark.parametrize("path", ["/api/modify", "/api/modify/stream"])
def test_a_quantity_too_large_to_total_leaves_the_cost_unknown(client, path):
    architect = Architect(llm=ModelDouble("1e308"), two_stage=False, repair=False)
    with patch("cloudwright_web.singletons.get_architect", return_value=architect):
        response = client.post(path, json=_body(path))
    assert response.status_code == 200, response.text
    spec = _events(response)["done"]["spec"] if path.endswith("/stream") else response.json()["spec"]
    assert "cost_estimate" not in spec


@pytest.mark.parametrize("path", ["/api/chat", "/api/chat/stream"])
def test_chat_refuses_a_model_number_that_json_cannot_carry(client, path):
    architect = MagicMock(llm=ModelDouble("NaN"))
    session = MagicMock(history=[], last_usage={}, current_spec=_spec(float("nan")))
    session.send.return_value = ("Done", session.current_spec)

    async def chunks(message):
        yield "Done"

    session.send_stream_async = chunks
    with (
        patch("cloudwright_web.singletons.get_architect", return_value=architect),
        patch("cloudwright_web.routers.chat.ConversationSession", return_value=session),
    ):
        response = client.post(path, json={"message": DESCRIPTION})
    if path.endswith("/stream"):
        events = _events(response)
        assert events["error"]["message"] == QUANTITY_REASON
        assert "done" not in events
    else:
        assert response.status_code == 422, response.text
        assert response.json() == {"detail": QUANTITY_REASON}


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (RuntimeError("proxy-secret"), "Internal server error"),
        (RuntimeError("No LLM provider configured: OPENAI_API_KEY is not set."), None),
    ],
    ids=["unexpected", "missing-provider"],
)
def test_chat_stream_reports_a_setup_error_as_an_event(client, error, message):
    with patch("cloudwright_web.singletons.get_architect", side_effect=error):
        response = client.post("/api/chat/stream", json={"message": DESCRIPTION})
    assert response.status_code == 200
    assert _events(response)["error"]["message"] == (message or str(error))
    assert "proxy-secret" not in response.text


def test_chat_stream_logs_a_model_error_and_does_not_send_its_text(client, caplog):
    error = ValueError("proxy-secret")
    session = MagicMock(history=[])

    async def chunks(message):
        raise error
        yield

    session.send_stream_async = chunks
    with (
        patch("cloudwright_web.singletons.get_architect"),
        patch("cloudwright_web.routers.chat.ConversationSession", return_value=session),
    ):
        response = client.post("/api/chat/stream", json={"message": DESCRIPTION})
    assert _events(response)["error"]["message"] == "Internal server error"
    assert "proxy-secret" not in response.text
    assert any(record.exc_info and record.exc_info[1] is error for record in caplog.records)


def _cost_request(client, spec: ArchSpec, **options):
    response = client.post("/api/cost", json={"spec": spec.model_dump(mode="json"), **options})
    assert response.status_code == 200, response.text
    return response.json()


def test_cost_route_reprices_a_saved_quote_under_the_requested_tier_and_workload(client):
    saved = CostEngine().price(_spec())
    assert saved.cost_estimate.pricing_tier == "on_demand"
    fresh = CostEngine().estimate(saved, pricing_tier="reserved_1yr", workload_profile="large")
    assert fresh.monthly_total != saved.cost_estimate.monthly_total

    _cost_request(client, saved)
    result = _cost_request(client, saved, pricing_tier="reserved_1yr", workload_profile="large")
    assert result["estimate"] == fresh.model_dump(mode="json")


@pytest.mark.parametrize("assess", [False, True])
def test_cost_route_refuses_a_bad_quantity_with_and_without_an_assessment(client, assess):
    body = {"spec": _spec(-1).model_dump(), "assess_requirements": assess, "compare_providers": ["gcp"]}
    response = client.post("/api/cost", json=body)
    assert response.status_code == 422
    assert response.json() == {"detail": QUANTITY_REASON}


@pytest.mark.parametrize("path", ["/api/modify", "/api/modify/stream"])
@pytest.mark.parametrize(
    "change",
    [
        {"connections": [{"source": "web", "target": "web", "estimated_monthly_gb": -1}]},
        {"components": [{}] * 2000},
    ],
    ids=["negative", "many"],
)
def test_modify_refuses_a_design_that_does_not_match_the_schema(client, path, change):
    body = _body(path)
    body["spec"].update(change)
    response = client.post(path, json=body)
    assert response.status_code == 400
    assert response.json()["code"] == "invalid_spec"
    assert len(response.content) < 5000


def test_design_route_checks_the_requested_availability(client, monkeypatch):
    from cloudwright_web import singletons

    monkeypatch.setattr(singletons, "_architect", Architect(defer_provider=True))
    body = {"description": "AWS three-tier 3-tier web app with RDS and ALB", "availability": 99.99}
    results = client.post("/api/design", json=body).json()["spec"]["metadata"]["requirements"]
    assert next(item for item in results if item["name"] == "availability")["limit"] == pytest.approx(0.9999)


@pytest.mark.parametrize("only_a_quote", [False, True])
def test_cost_route_assesses_with_the_saved_rate_unless_the_request_sets_one(client, only_a_quote):
    options = DesignOptions(pricing_tier="reserved_3yr", workload_profile="large")
    saved = assess_design(_spec(), options)
    if only_a_quote:
        saved.metadata.pop("design_pricing")
    result = _cost_request(client, saved, assess_requirements=True)
    assert result["estimate"]["monthly_total"] == saved.cost_estimate.monthly_total
    chosen = _cost_request(client, saved, assess_requirements=True, pricing_tier="on_demand", workload_profile="small")[
        "estimate"
    ]
    assert (chosen["pricing_tier"], chosen["workload_profile"]) == ("on_demand", "small")


def test_an_assessment_compares_known_prices_only(client):
    spec = _spec()
    spec.components[0].config["instance_type"] = "m5.unlisted"
    body = {"spec": spec.model_dump(), "assess_requirements": True, "compare_providers": ["gcp"]}
    [gcp] = client.post("/api/cost", json=body).json()["alternatives"]
    assert gcp["monthly_total"] is None
    assert not gcp["total_complete"]


def test_cost_route_assesses_requirements_with_the_saved_design_provider(client):
    saved = _spec().model_copy(update={"metadata": {"design_pricing": {"provider": "gcp"}}})
    result = _cost_request(client, saved, assess_requirements=True)
    statuses = {item["name"]: item["status"] for item in result["requirements"]}
    assert statuses["region"] == "violated"
    assert result["estimate"]["monthly_total"] > 0
