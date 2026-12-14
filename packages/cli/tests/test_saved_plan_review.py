from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from cloudwright_cli.main import app
from typer.testing import CliRunner

ROOT = Path(__file__).resolve().parents[3]
RAW_PLAN = ROOT / "packages/core/tests/fixtures/terraform_plan/mixed.json"
ARCHITECTURES = ROOT / "examples/change-review"
HEAD = "a" * 40
COUNTS = {"create": 1, "update": 1, "delete": 1, "replace": 2, "read": 0, "move": 0}


def _producer(content, *, source=HEAD, digest=None, version=None):
    return {
        "producer": "terraform",
        "producer_version": version or json.loads(content)["terraform_version"],
        "source_revision": source,
        "digest": digest or hashlib.sha256(content).hexdigest(),
    }


def _invoke(tmp_path, content, metadata, *, terraform_only=False):
    args = ["--json", "check"]
    if not terraform_only:
        args.extend(str(ARCHITECTURES / f"{name}.yaml") for name in ("base", "head-saved"))
    else:
        args.append("--terraform-only")
    if content is not None:
        plan_file = tmp_path / "plan.json"
        plan_file.write_bytes(content)
        args.extend(("--terraform-plan", str(plan_file)))
    if metadata is not None:
        metadata_file = tmp_path / "producer.json"
        metadata_file.write_text(json.dumps(metadata))
        args.extend(("--terraform-plan-metadata", str(metadata_file)))
    args.extend(("--head-sha", HEAD, "--require", "preview"))
    result = CliRunner().invoke(app, args)
    assert "CANARY_DO_NOT_RENDER" not in result.output
    return result, json.loads(result.stdout)["data"]["review"]


@pytest.mark.parametrize("terraform_only", [False, True])
def test_review_accepts_a_plan_bound_to_the_head_revision(tmp_path, terraform_only):
    raw = RAW_PLAN.read_bytes()
    result, review = _invoke(tmp_path, raw, _producer(raw), terraform_only=terraform_only)
    assert result.exit_code == 0 and review["decision"] == "satisfied"
    plan = review["terraform_plan"]
    assert plan["status"] == "complete" and plan["revision_status"] == "matched"
    assert plan["digest"] == hashlib.sha256(raw).hexdigest()
    assert plan["source_revision"] == HEAD and plan["counts"] == COUNTS
    assert any(row["unknown_paths"] for row in plan["changes"])
    assert ("cost" not in review) == terraform_only


@pytest.mark.parametrize(
    ("problem", "status", "code"),
    [
        ("absent", "missing", 1),
        ("stale", "stale", 1),
        ("tampered", "invalid", 2),
        ("wrong_version", "invalid", 2),
        ("no_metadata", "missing", 1),
        ("malformed", "invalid", 2),
        ("unsupported", "unsupported", 2),
    ],
)
def test_unusable_plan_keeps_status_and_cannot_pass_policy(tmp_path, problem, status, code):
    raw = RAW_PLAN.read_bytes()
    version = json.loads(raw)["terraform_version"]
    if problem == "malformed":
        raw = b'{"CANARY_DO_NOT_RENDER":'
    elif problem == "unsupported":
        raw = json.dumps({**json.loads(raw), "format_version": "2.0"}).encode()
    metadata = _producer(
        raw,
        source="b" * 40 if problem == "stale" else HEAD,
        digest="0" * 64 if problem == "tampered" else None,
        version="0.1.0" if problem == "wrong_version" else version,
    )
    if problem in ("absent", "no_metadata"):
        metadata = None
    if problem == "absent":
        raw = None
    result, review = _invoke(tmp_path, raw, metadata, terraform_only=True)
    assert result.exit_code == code and review["decision"] == "missing-evidence"
    assert review["terraform_plan"]["status"] == status
    assert review["terraform_plan"]["counts"] is None
