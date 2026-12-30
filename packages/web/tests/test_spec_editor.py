"""GET /api/spec/example and POST /api/spec/open work without a model key."""

from __future__ import annotations

import json
import time
from importlib.resources import files

import pytest
from cloudwright import ArchSpec
from cloudwright_web import middleware
from cloudwright_web.routers.spec import router
from fastapi import FastAPI
from fastapi.testclient import TestClient


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(middleware, "_API_KEY", None)
    app = FastAPI()
    app.include_router(router, prefix="/api")
    return TestClient(app, raise_server_exceptions=False)


def _open(client, document: str, format: str = "yaml"):
    # json.dumps escapes a lone surrogate, which the client cannot encode itself.
    body = json.dumps({"document": document, "format": format})
    return client.post("/api/spec/open", content=body, headers={"Content-Type": "application/json"})


def _example() -> ArchSpec:
    template = files("cloudwright").joinpath("data", "templates", "three_tier_web.yaml")
    return ArchSpec.from_yaml(template.read_text(encoding="utf-8"))


def test_example_is_the_packaged_template(client):
    response = client.get("/api/spec/example")
    assert response.status_code == 200
    assert response.json() == {"spec": _example().model_dump(mode="json")}


def test_the_full_app_serves_the_spec_routes(monkeypatch):
    from cloudwright_web.app import create_app

    monkeypatch.setattr(middleware, "_API_KEY", None)
    app = TestClient(create_app())
    assert app.get("/api/spec/example").json()["spec"]["components"]
    assert _open(app, "name: Fixture").json()["spec"]["name"] == "Fixture"


@pytest.mark.parametrize("format", ["json", "yaml"])
def test_open_keeps_zero_and_custom_values(client, format):
    spec = _example()
    spec.connections[0].estimated_monthly_gb = 0
    spec.components[0].config["custom"] = {"enabled": False}
    response = _open(client, spec.to_yaml() if format == "yaml" else spec.to_json(), format)
    assert response.status_code == 200, response.text
    assert response.json()["spec"] == spec.model_dump(mode="json")


UNSAFE = 2**53  # The first integer that a browser can round.


@pytest.mark.parametrize(
    ("format", "document", "field"),
    [
        ("yaml", f"name: x\nmetadata: {{n: {UNSAFE}}}", "metadata.n"),
        ("yaml", f"name: x\nmetadata: {{n: -{UNSAFE}}}", "metadata.n"),
        ("json", f'{{"name": "x", "metadata": {{"n": {UNSAFE}}}}}', "metadata.n"),
        # The model turns this one into a float, so it rounds before the answer is built.
        ("json", f'{{"name": "x", "constraints": {{"budget_monthly": {UNSAFE + 1}}}}}', "constraints.budget_monthly"),
    ],
)
def test_open_refuses_an_integer_that_a_browser_rounds(client, format, document, field):
    response = _open(client, document, format)
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == f"Number too large in ArchSpec field: {field}"


@pytest.mark.parametrize("format", ["json", "yaml"])
def test_open_keeps_the_largest_safe_integers_and_long_digits_in_text(client, format):
    spec = ArchSpec(name="x", metadata={"high": UNSAFE - 1, "low": 1 - UNSAFE, "note": "9" * 40})
    response = _open(client, spec.to_yaml() if format == "yaml" else spec.to_json(), format)
    assert response.status_code == 200, response.text
    assert response.json()["spec"]["metadata"] == spec.metadata


def test_open_keeps_a_small_alias_and_merge_key(client):
    document = "name: Fixture\nmetadata: {a: &d {x: 1}, b: *d, c: {<<: *d, y: 2}}"
    response = _open(client, document)
    assert response.status_code == 200, response.text
    assert response.json()["spec"]["metadata"] == {"a": {"x": 1}, "b": {"x": 1}, "c": {"x": 1, "y": 2}}


@pytest.mark.parametrize(
    ("format", "document", "field"),
    [
        ("json", '{"name": 4242}', "name"),
        ("yaml", "name: Draft\ncomponents: [{id: web, service: ec2, provider: aws}]", "components.0.label"),
        ("yaml", "name: Draft\nconstraints: {budget_monthly: .nan}", "constraints.budget_monthly"),
        ("yaml", 'name: Draft\nconstraints: {budget_monthly: "NaN"}', "constraints.budget_monthly"),
        ("json", '{"name":"Draft","constraints":{"budget_monthly":"Infinity"}}', "constraints.budget_monthly"),
        ("json", '{"name":"Draft","metadata":{"rates":[-Infinity]}}', "metadata.rates.0"),
        ("yaml", "name: Draft\nmetadata: {logo: !!binary /w==}", "metadata.logo"),
        ("yaml", "name: Draft\nmetadata: {labels: {!!binary /w==: v}}", "metadata.labels"),
        ("yaml", "name: Draft\nmetadata: {n: 0x" + "F" * 90 + "}", "metadata.n"),
        ("yaml", "name: Draft\nmetadata: {/srv/secret-4242: .inf}", "metadata.?"),
    ],
)
def test_open_names_the_bad_field_only(client, format, document, field):
    response = _open(client, document, format)
    assert response.status_code == 422, response.text
    assert response.json()["detail"].endswith(f": {field}")
    assert [value for value in ("4242", "/w==", "FFFF", "/srv/") if value in response.text] == []


@pytest.mark.parametrize(
    "body",
    [
        '{"document": {"token": "secret-4242"}, "format": "yaml"}',
        '{"document": "name: x", "format": "secret-4242"}',
        '{"document": "name: x", "format": "\\ud800"}',
        '{"document": "secret-4242',
        "[]",
    ],
)
def test_a_bad_request_body_is_not_repeated(client, body):
    response = client.post("/api/spec/open", content=body, headers={"Content-Type": "application/json"})
    assert response.status_code == 422, response.text
    assert "secret-4242" not in response.text


@pytest.mark.parametrize("document", ["[secret-4242", "name: x\nmetadata: {t: !!python/name:os.secret-4242 ''}"])
def test_a_file_that_does_not_parse_is_not_quoted(client, document):
    response = _open(client, document)
    assert response.status_code == 422
    assert response.json() == {"detail": "Invalid architecture file"}


def _alias_bomb(item: str, join) -> str:
    lines = ["name: Bomb", "metadata:", f"  l0: &l0 {item}"]
    lines += [f"  l{n}: &l{n} {join(n - 1)}" for n in range(1, 10)]
    return "\n".join(lines)


HOSTILE = {
    "aliases": _alias_bomb("[x, x, x, x, x, x, x, x, x]", lambda p: "[" + ", ".join([f"*l{p}"] * 9) + "]"),
    # PyYAML reads every merged key again for each alias, although it keeps only one copy.
    "merge keys": "name: x\nmetadata:\n  a: &a {" + "".join(f"k{n}: 1," for n in range(12_000)) + "}\n"
    "  b: {<<: [" + "*a," * 30_000 + "]}",
    "merges of nothing": "name: x\nmetadata:\n  e: &e {}\n  s: &s [" + "*e," * 30_000 + "]\n"
    "  b: [" + "{<<: *s}," * 12_000 + "]",
    "too many values": "name: x\nmetadata:\n  a: &a [" + "1," * 1_000 + "]\n  b: [" + "*a," * 200 + "]",
    "wide aliases": "name: x\nmetadata:\n  a: &a [" + "1," * 30_000 + "]\n  b: [" + "*a," * 30_000 + "]",
    "long text aliases": "name: x\nmetadata:\n  a: &a " + "y" * 100_000 + "\n  b: [" + "*a," * 20_000 + "]",
    "recursion": "name: x\nmetadata: &m\n  linked: *m",
    "deep flow": "name: x\nmetadata: {a: " + "[" * 100_000,
    "deep block": "name: x\nmetadata:\n  a: " + "- " * 50_000 + "1",
    "base 60 number": "name: x\nmetadata: {n: 1" + ":1" * 120_000 + "}",
    "base 60 float": "name: x\nmetadata: {n: 1" + ":1" * 1_000 + ".5}",
    "deep but valid": "name: x\nmetadata: {a: " + "[" * 100 + "]" * 100 + "}",
    "binary": "name: !!binary /w==",
    "nan": "name: x\nversion: .nan",
    "surrogate": chr(0xD800),
    "surrogate value": 'name: x\nmetadata: {v: "\\uD800"}',
    "surrogate key": 'name: x\nmetadata: {"\\uD800": v}',
}


@pytest.mark.parametrize("case", HOSTILE)
def test_a_hostile_file_gets_a_client_error_fast(client, case):
    start = time.monotonic()
    response = _open(client, HOSTILE[case])
    assert response.status_code == 422, response.text[:500]
    assert time.monotonic() - start < 5


def test_open_limits_the_file_to_256_kib_of_utf8(client):
    head = "name: x\n#"
    fits = head + "a" * (256 * 1024 - len(head))
    assert _open(client, fits).status_code == 200
    assert _open(client, fits + "a").status_code == 413
    assert _open(client, head + "é" * (128 * 1024)).status_code == 413


def test_open_applies_the_component_limit(client):
    components = [{"id": f"c{i}", "service": "lambda", "provider": "aws", "label": "L"} for i in range(201)]
    response = _open(client, json.dumps({"name": "Big", "components": components}), "json")
    assert response.status_code == 422
    assert response.json()["code"] == "spec_too_large"


def test_open_rejects_duplicate_component_ids(client):
    spec = _example().model_dump(mode="json")
    spec["components"].append(spec["components"][0])
    response = _open(client, json.dumps(spec), "json")
    assert response.status_code == 422
    assert response.json()["detail"] == "Component IDs must be unique"


def test_spec_routes_need_the_server_key(client, monkeypatch):
    monkeypatch.setattr(middleware, "_API_KEY", "fixture-key")
    key = {"X-API-Key": "fixture-key"}
    body = {"document": "name: Fixture", "format": "yaml"}
    assert client.get("/api/spec/example").status_code == 401
    assert client.post("/api/spec/open", json=body).status_code == 401
    assert client.get("/api/spec/example", headers=key).status_code == 200
    assert client.post("/api/spec/open", json=body, headers=key).status_code == 200


@pytest.mark.parametrize(("method", "path"), [("get", "/api/spec/example"), ("post", "/api/spec/open")])
def test_spec_routes_are_rate_limited(client, monkeypatch, method, path):
    monkeypatch.setattr(middleware._rate_limiter, "_max", 0)
    assert getattr(client, method)(path).status_code == 429
