from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest
from cloudwright import ArchSpec
from cloudwright.change_review import ChangeReviewOptions
from cloudwright.pattern_hub import WORKSHOP_DIGEST, PatternDocument, PatternRef
from cloudwright.pattern_store import PatternStore
from cloudwright_cli.main import app
from typer.testing import CliRunner

ROOT = Path(__file__).resolve().parents[3]
RUNNER = CliRunner()


def run(*args):
    return RUNNER.invoke(app, ["--json", "patterns", *args])


def test_two_operator_projects_use_independent_approvals(tmp_path, monkeypatch):
    variables = {
        "DB": str(tmp_path / "patterns.db"),
        "PROJECT": "retail",
        "NAME": "retail-policy",
        "ACTOR": "retail-owner",
    }
    for key, value in variables.items():
        monkeypatch.setenv(f"CLOUDWRIGHT_PATTERN_{key}", value)
    assert run("init").exit_code == 0
    assert run("grant", "read-only", "reviewer").exit_code == 0
    result = run("approve", "1.0.0", WORKSHOP_DIGEST, "--bundled")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["data"]["pattern"]["digest"] == WORKSHOP_DIGEST

    monkeypatch.setenv("CLOUDWRIGHT_PATTERN_PROJECT", "platform")
    monkeypatch.setenv("CLOUDWRIGHT_PATTERN_NAME", "platform-policy")
    monkeypatch.setenv("CLOUDWRIGHT_PATTERN_ACTOR", "platform-owner")
    assert run("init").exit_code == 0
    source = ROOT / "examples/calm/by-id.pattern.json"
    document = PatternDocument.from_file(PatternRef("local", "three-tier", "1.0.0"), source)
    local_digest = document.approved_pattern.digest
    result = run(
        "approve", "1.0.0", local_digest, "--namespace", "local", "--lookup-id", "three-tier", "--path", str(source)
    )
    assert result.exit_code == 0, result.output
    result = run("lookup")
    assert json.loads(result.stdout)["data"]["pattern"]["digest"] == local_digest
    monkeypatch.setenv("CLOUDWRIGHT_PATTERN_ACTOR", "read-only")
    assert run("lookup").exit_code == 2

    monkeypatch.setenv("CLOUDWRIGHT_PATTERN_PROJECT", "retail")
    monkeypatch.setenv("CLOUDWRIGHT_PATTERN_NAME", "retail-policy")
    assert run("archive").exit_code == 2
    result = run("history")
    events = json.loads(result.stdout)["data"]["history"]["events"]
    assert len(events) == 1 and events[0]["digest"] == WORKSHOP_DIGEST
    assert "retail-owner" not in result.stdout


@pytest.mark.parametrize(("project", "version"), [("retail", "1.0.0"), ("platform", "2.0.0")])
@pytest.mark.asyncio
async def test_cli_and_terminal_require_the_project_pin(tmp_path, monkeypatch, project, version):
    pytest.importorskip("textual")
    from cloudwright_cli.terminal_review import TerminalReview

    if not shutil.which(os.environ.get("CLOUDWRIGHT_CALM_BIN", "calm")):
        pytest.skip("The pinned validator is needed for project terminal review")
    store = PatternStore(tmp_path / "patterns.db")
    source = ROOT / "examples/calm/by-id.pattern.json"
    digests = {}
    for namespace, release in (("retail", "1.0.0"), ("platform", "2.0.0")):
        owner, reviewer = f"{namespace}-owner", f"{namespace}-reviewer"
        store.initialize_project(namespace, owner)
        store.grant(namespace, owner, reviewer, "reviewer")
        ref = PatternRef("local", "three-tier", release)
        policy = json.loads(source.read_text())
        policy["description"] = f"{namespace} project pattern {release}"
        document = PatternDocument.from_bytes(ref, json.dumps(policy).encode())
        digest = document.approved_pattern.digest
        store.approve(namespace, owner, "three-tier", document, digest)
        digests[namespace] = digest
    assert len(set(digests.values())) == 2
    digest = digests[project]
    assert store.resolve(project, f"{project}-reviewer", "three-tier").ref.version == version
    for key, value in {
        "DB": str(store.path),
        "PROJECT": project,
        "ACTOR": f"{project}-reviewer",
        "NAME": "three-tier",
    }.items():
        monkeypatch.setenv(f"CLOUDWRIGHT_PATTERN_{key}", value)
    monkeypatch.setenv("CLOUDWRIGHT_CALM_RELATIONSHIPS_FILE", str(source.with_name("by-id.relationships.json")))
    monkeypatch.delenv("CLOUDWRIGHT_CALM_PATTERN_FILE", raising=False)
    monkeypatch.delenv("CLOUDWRIGHT_CALM_PATTERN_SHA256", raising=False)
    baseline = ROOT / "examples/change-review/base.yaml"
    base = ArchSpec.from_file(baseline)
    proposal = base.model_copy(deep=True)
    proposal.connections[-1].source = "alb"
    current = tmp_path / "proposal.yaml"
    current.write_text(proposal.to_yaml())
    result = RUNNER.invoke(app, ["--json", "check", str(baseline), str(current), "--require", "calm-pattern"])
    assert result.exit_code == 1, result.output
    review = json.loads(result.stdout)["data"]["review"]
    assert review["decision"] == "violated"
    assert review["calm"]["pattern_digest"] == digest

    terminal = TerminalReview(
        proposal,
        base,
        ChangeReviewOptions(requirements=["calm-pattern"]),
        current_path=current,
        baseline_path=baseline,
    )
    async with terminal.run_test(size=(100, 30)) as pilot:
        for _ in range(100):
            if terminal.report is not None:
                break
            await pilot.pause(0.1)
        assert terminal.report is not None and terminal.report.calm is not None
        assert terminal.report.calm.pattern_digest == digest
        assert terminal.report.calm.pattern.state == "failed"
