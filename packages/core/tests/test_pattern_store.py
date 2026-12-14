from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest
from cloudwright.calm_review import CalmReviewInputs
from cloudwright.pattern_hub import (
    MAX_BYTES,
    WORKSHOP_DIGEST,
    FinosPatternHub,
    PatternDocument,
    PatternIntegrityError,
    PatternNotFound,
    PatternRef,
    workshop_pattern,
)
from cloudwright.pattern_store import PatternAccessDenied, PatternStore
from cloudwright.spec import ArchSpec

RETAIL = "retail-maintainer"
PLATFORM = "platform-maintainer"
REVIEWER = "local-reviewer"
PATTERN = "conference-signup"
WORKSHOP = "/api/calm/namespaces/workshop/patterns"


@pytest.fixture
def store(tmp_path):
    service = PatternStore(tmp_path / "patterns.db")
    service.initialize_project("retail", RETAIL)
    service.initialize_project("platform", PLATFORM)
    service.grant("retail", RETAIL, REVIEWER, "reviewer")
    return service


def updated_workshop(version="2.0.0") -> bytes:
    document = workshop_pattern().approved_pattern.document()
    document["$id"] = document["$id"].replace("1.0.0", version)
    document["description"] = "Simulated next version with changed requirements"
    return json.dumps(document).encode()


@pytest.fixture
def hub():
    routes = {
        WORKSHOP: {"values": [{"id": "2", "name": "Conference Signup Pattern", "versionCount": 2}]},
        f"{WORKSHOP}/2/versions": {"values": ["2.0.0", "1.0.0"]},
        f"{WORKSHOP}/2/versions/1.0.0": workshop_pattern().approved_pattern.content,
        f"{WORKSHOP}/2/versions/2.0.0": updated_workshop(),
    }
    reads = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            reads.append(self.path)
            value = routes.get(self.path, 404)
            if isinstance(value, int):
                self.send_response(value)
                if value == 302:
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/unsafe")
                self.end_headers()
                return
            body = value if isinstance(value, bytes) else json.dumps(value).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield FinosPatternHub(f"http://127.0.0.1:{server.server_port}"), routes, reads
        finally:
            server.shutdown()
            thread.join(timeout=5)


def test_discovery_by_name_preserves_lookup_and_authored_identifiers(hub):
    adapter, _, reads = hub
    catalog = adapter.discover("workshop", "Conference Signup Pattern")
    assert catalog.lookup_id == "2" and set(catalog.versions) == {"1.0.0", "2.0.0"}
    selected = adapter.fetch(PatternRef("workshop", catalog.lookup_id, "1.0.0"))
    assert selected.ref.lookup_id == "2"
    assert selected.authored_id.endswith("/patterns/1/versions/1.0.0")
    assert selected.approved_pattern.digest == workshop_pattern().approved_pattern.digest == WORKSHOP_DIGEST
    assert reads == [WORKSHOP, f"{WORKSHOP}/2/versions", f"{WORKSHOP}/2/versions/1.0.0"]
    with pytest.raises(PatternNotFound):
        adapter.fetch(PatternRef("workshop", catalog.lookup_id, "9.9.9"))
    with pytest.raises(ValueError, match="exact"):
        PatternRef("workshop", catalog.lookup_id, "latest")


def test_namespaces_roles_versions_and_explicit_rollback(store, hub):
    adapter, _, _ = hub
    first = workshop_pattern()
    first_pin = store.approve("retail", RETAIL, PATTERN, first, WORKSHOP_DIGEST)
    assert store.approve("retail", RETAIL, PATTERN, first, WORKSHOP_DIGEST) == first_pin
    store.approve("platform", PLATFORM, PATTERN, first, WORKSHOP_DIGEST)
    second = adapter.fetch(PatternRef("workshop", "2", "2.0.0"))
    stored = store.approve("platform", PLATFORM, PATTERN, second, second.approved_pattern.digest)
    assert stored.ref.version == "2.0.0"
    assert store.resolve("retail", REVIEWER, PATTERN).ref.version == "1.0.0"
    with pytest.raises(PatternAccessDenied):
        store.resolve("platform", REVIEWER, PATTERN)
    with pytest.raises(PatternAccessDenied):
        store.approve("retail", REVIEWER, PATTERN, second, second.approved_pattern.digest)
    with pytest.raises(PatternAccessDenied):
        store.grant("retail", REVIEWER, "intruder", "maintainer")
    with pytest.raises(PatternAccessDenied):
        store.initialize_project("retail", "intruder")
    with pytest.raises(PatternAccessDenied, match="retain"):
        store.grant("retail", RETAIL, RETAIL, "reviewer")
    with pytest.raises(PatternIntegrityError, match="rollback digest"):
        store.rollback("platform", PLATFORM, PATTERN, "1.0.0", "a" * 64)
    with pytest.raises(ValueError, match="explicit rollback"):
        store.approve("platform", PLATFORM, PATTERN, first, WORKSHOP_DIGEST)
    restored = store.rollback("platform", PLATFORM, PATTERN, "1.0.0", WORKSHOP_DIGEST)
    assert restored.ref.version == "1.0.0" and restored.sequence > stored.sequence
    assert store.resolve("retail", REVIEWER, PATTERN) == first_pin
    history = store.history("platform", PLATFORM)
    assert [event["action"] for event in history["events"]] == ["approve", "approve", "rollback"]
    redacted = json.dumps(history)
    assert PLATFORM not in redacted and "authored_id" not in redacted and "Simulated next version" not in redacted
    store.revoke("retail", RETAIL, REVIEWER)
    with pytest.raises(PatternAccessDenied):
        store.history("retail", REVIEWER)


def test_remote_outage_missing_version_and_tamper_preserve_local_approval(store, hub):
    adapter, routes, reads = hub
    first = workshop_pattern()
    pin = store.approve("retail", RETAIL, PATTERN, first, WORKSHOP_DIGEST)
    path = f"{WORKSHOP}/2/versions/1.0.0"
    assert store.refresh("retail", REVIEWER, PATTERN, adapter).status == "hub_verified"
    routes[path] = 503
    result = store.refresh("retail", REVIEWER, PATTERN, adapter)
    assert (result.status, result.reason, result.pin) == ("offline_pinned", "hub_unavailable", pin)
    routes[path] = 404
    result = store.refresh("retail", REVIEWER, PATTERN, adapter)
    assert (result.status, result.reason, result.pin) == ("refresh_failed", "version_missing", pin)
    routes[path] = updated_workshop("1.0.0")
    result = store.refresh("retail", REVIEWER, PATTERN, adapter)
    assert (result.status, result.reason, result.pin) == ("refresh_failed", "digest_mismatch", pin)
    routes[path] = first.approved_pattern.content
    assert store.refresh("retail", REVIEWER, PATTERN, adapter).status == "hub_verified"
    assert reads and set(reads) == {path}
    assert len(store.history("retail", RETAIL)["events"]) == 1


def test_immutable_local_pattern_and_archive_keep_auditable_history(store):
    root = Path(__file__).resolve().parents[3]
    local = PatternDocument.from_file(
        PatternRef("local", "three-tier", "1.0.0"), root / "examples/calm/by-id.pattern.json"
    )
    with pytest.raises(PatternIntegrityError, match="SHA-256"):
        store.approve("retail", RETAIL, "three-tier", local, "a" * 64)
    original = store.approve("retail", RETAIL, "three-tier", local, local.approved_pattern.digest)
    assert (
        CalmReviewInputs(original.approved_pattern).fingerprint_inputs()["approved_pattern"]
        == local.approved_pattern.digest
    )
    modified = local.approved_pattern.document()
    modified["description"] = " changed"
    conflicting = PatternDocument.from_bytes(local.ref, json.dumps(modified).encode())
    with pytest.raises(PatternIntegrityError, match="cannot change"):
        store.approve("retail", RETAIL, "three-tier", conflicting, conflicting.approved_pattern.digest)
    store.archive("retail", RETAIL, "three-tier")
    with pytest.raises(PatternNotFound, match="No approved pattern"):
        store.resolve("retail", REVIEWER, "three-tier")
    restored_db = PatternStore(store.path)
    assert [event["action"] for event in restored_db.history("retail", REVIEWER)["events"]] == ["approve", "archive"]
    restored = restored_db.rollback("retail", RETAIL, "three-tier", "1.0.0", local.approved_pattern.digest)
    assert restored.approved_pattern == original.approved_pattern


def test_reported_version_wrong_identity_redirect_and_large_file_are_rejected(hub):
    adapter, routes, reads = hub
    path = f"{WORKSHOP}/2/versions/1.0.0"
    ref = PatternRef("workshop", "2", "1.0.0")
    for bad, message in (
        (updated_workshop(), "different version"),
        (b"x" * (MAX_BYTES + 1), "size limit"),
        (302, "rejected"),
    ):
        routes[path] = bad
        with pytest.raises(PatternIntegrityError, match=message):
            adapter.fetch(ref)
    assert set(reads) == {path}
    with pytest.raises(PatternIntegrityError, match="could not be read"):
        PatternDocument.from_bytes(ref, b'{"$id":"x","$id":"y"}')


def test_review_loads_the_trusted_project_pin_and_ignores_architecture_changes(store, monkeypatch):
    first = workshop_pattern()
    store.approve("retail", RETAIL, PATTERN, first, WORKSHOP_DIGEST)
    read_only = PatternStore(store.path, read_only=True)
    with pytest.raises(PatternAccessDenied, match="opened read-only"):
        read_only.archive("retail", RETAIL, PATTERN)
    monkeypatch.setenv("CLOUDWRIGHT_PATTERN_DB", str(store.path))
    monkeypatch.setenv("CLOUDWRIGHT_PATTERN_PROJECT", "retail")
    monkeypatch.setenv("CLOUDWRIGHT_PATTERN_ACTOR", REVIEWER)
    monkeypatch.setenv("CLOUDWRIGHT_PATTERN_NAME", PATTERN)
    monkeypatch.delenv("CLOUDWRIGHT_CALM_PATTERN_FILE", raising=False)
    monkeypatch.delenv("CLOUDWRIGHT_CALM_PATTERN_SHA256", raising=False)
    monkeypatch.delenv("CLOUDWRIGHT_CALM_RELATIONSHIPS_FILE", raising=False)
    from cloudwright.calm_review import assess

    base = ArchSpec(name="Baseline", provider="aws")
    edited = base.model_copy(update={"name": "Edited design"})
    _, before = assess(base, None)
    _, after = assess(edited, None)
    assert before == after and after["approval"]["version"] == "1.0.0"
    assert after["approved_pattern"] == WORKSHOP_DIGEST
    monkeypatch.setenv("CLOUDWRIGHT_PATTERN_PROJECT", "platform")
    unavailable, identity = assess(edited, None)
    assert unavailable.pattern.state == "unavailable" and identity == {}
