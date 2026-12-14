from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest
from cloudwright import ArchSpec
from cloudwright.pattern_hub import PatternDocument, PatternRef
from cloudwright.pattern_store import PatternStore
from cloudwright_web.app import app
from fastapi.testclient import TestClient


@pytest.mark.parametrize("project", ["retail", "platform"])
def test_review_uses_the_hosts_independent_project_approval(monkeypatch, tmp_path, project):
    if not shutil.which(os.environ.get("CLOUDWRIGHT_CALM_BIN", "calm")):
        pytest.skip("The pinned validator is required for project review integration")
    root = Path(__file__).resolve().parents[3]
    examples = root / "examples/calm"
    policy = examples / "by-id.pattern.json"
    base = ArchSpec.from_file(root / "examples/change-review/base.yaml")
    proposal = base.model_copy(deep=True)
    proposal.connections[-1].source = "alb"
    store = PatternStore(tmp_path / "patterns.db")
    pins = {}
    for namespace, version in (("retail", "1.0.0"), ("platform", "2.0.0")):
        owner, actor = f"{namespace}-owner", f"{namespace}-reader"
        store.initialize_project(namespace, owner)
        store.grant(namespace, owner, actor, "reviewer")
        document = PatternDocument.from_file(PatternRef("local", "three-tier", version), policy)
        if namespace == "platform":
            revised = document.approved_pattern.document()
            revised["description"] = "Platform's updated release policy"
            document = PatternDocument.from_bytes(document.ref, json.dumps(revised).encode())
        pins[namespace] = store.approve(namespace, owner, "three-tier", document, document.approved_pattern.digest)
    monkeypatch.setenv("CLOUDWRIGHT_PATTERN_DB", str(store.path))
    monkeypatch.setenv("CLOUDWRIGHT_PATTERN_PROJECT", project)
    monkeypatch.setenv("CLOUDWRIGHT_PATTERN_ACTOR", f"{project}-reader")
    monkeypatch.setenv("CLOUDWRIGHT_PATTERN_NAME", "three-tier")
    monkeypatch.setenv("CLOUDWRIGHT_CALM_RELATIONSHIPS_FILE", str(examples / "by-id.relationships.json"))
    monkeypatch.delenv("CLOUDWRIGHT_CALM_PATTERN_FILE", raising=False)
    monkeypatch.delenv("CLOUDWRIGHT_CALM_PATTERN_SHA256", raising=False)
    client = TestClient(app)
    response = client.post(
        "/api/review/change",
        json={
            "base": base.model_dump(mode="json"),
            "head": proposal.model_dump(mode="json"),
            "requirements": ["calm-pattern"],
        },
    )
    assert response.status_code == 200, response.text
    report = response.json()["review"]
    assert report["decision"] == "violated"
    assert report["calm"]["pattern_digest"] == pins[project].approved_pattern.digest
    assert report["calm"]["pattern"]["diagnostics"][0]["expected"] == ["web", "db"]
