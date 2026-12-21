"""Run the composite action's actual shell steps against isolated Git and CLI doubles."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import yaml

ACTIONS = Path(__file__).resolve().parents[2]
MARKER = "<!-- cloudwright-pr-comment -->"
CANARY = "CANARY_DO_NOT_RENDER"


class ActionHarness:
    def __init__(self, tmp_path, *, live=False):
        self.workspace = tmp_path / "repo"
        self.workspace.mkdir()
        self.runner = tmp_path / "runner"
        self.runner.mkdir()
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        self.summary = tmp_path / "summary.md"
        self.output = tmp_path / "output"
        self.calls_path = tmp_path / "cli-calls.jsonl"
        self.service_path = tmp_path / "comment-service.json"
        self.live = live
        self.env = {
            **os.environ,
            "PATH": os.pathsep.join(
                [str(self.bin), str(Path(sys.executable).parent), os.environ.get("PATH", os.defpath)]
            ),
            "RUNNER_TEMP": str(self.runner),
            "GITHUB_STEP_SUMMARY": str(self.summary),
            "GITHUB_OUTPUT": str(self.output),
            "GITHUB_WORKSPACE": str(self.workspace),
            "GITHUB_REPOSITORY": "test-owner/test-repo",
            "CW_EVENT": "pull_request",
            "CW_SPEC": "spec.yaml",
            "CW_PR": "42",
            "CW_MARKER": MARKER,
            "CW_COMPLIANCE": "soc2",
            "CW_FAIL_ON": "none",
            "CW_CAN_COMMENT": "true",
            "TEST_CLI_CALLS": str(self.calls_path),
            "TEST_COMMENT_SERVICE": str(self.service_path),
        }
        for key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GH_TOKEN", "GITHUB_TOKEN"):
            self.env.pop(key, None)
        self.git("init", "-q", "--template=", "-b", "main")
        if not live:
            self._double("cloudwright", CLI)
        self._double("gh", GH)

    def _double(self, name, source):
        path = self.bin / name
        path.write_text(f"#!{sys.executable}\n{source}", encoding="utf-8")
        path.chmod(0o755)

    def git(self, *args):
        completed = subprocess.run(
            [
                "git",
                "-c",
                "user.name=Review Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            cwd=self.workspace,
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        return completed.stdout.strip()

    def put(self, path, content):
        target = self.workspace / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    def commit(self, message):
        self.git("add", "--", "spec.yaml") if (self.workspace / "spec.yaml").exists() else None
        for path in self.workspace.iterdir():
            if path.name not in (".git", "spec.yaml"):
                self.git("add", "--", path.name)
        self.git("add", "-u")
        self.git("commit", "-qm", message, "--allow-empty")
        return self.git("rev-parse", "HEAD")

    def pair(self, left="base", right="head-saved", *, spec="spec.yaml"):
        self.put(spec, f"fixture: {left}\n")
        base = self.commit("Baseline")
        self.put(spec, f"fixture: {right}\n")
        head = self.commit("Proposal")
        self.env.update(CW_BASE_SHA=base, CW_HEAD_SHA=head, CW_SPEC=spec)
        return base, head

    def seed_service(self, *, denied=False):
        self.service_path.write_text(
            json.dumps(
                {
                    "sha": self.env["CW_HEAD_SHA"],
                    "base_sha": self.env["CW_BASE_SHA"],
                    "comments": [{"id": 8, "user": {"login": "ordinary-user"}, "body": f"{MARKER}\nForeign comment"}],
                    "writes": [],
                    "denied": denied,
                }
            )
        )

    def service(self):
        return json.loads(self.service_path.read_text())

    def calls(self):
        return [json.loads(line) for line in self.calls_path.read_text().splitlines()]

    def step(self, action, name, **env):
        action_path = ACTIONS / action
        definition = yaml.safe_load((action_path / "action.yml").read_text())
        step = next(row for row in definition["runs"]["steps"] if row.get("name") == name)
        return subprocess.run(
            ["bash", "-e", "-o", "pipefail", "-c", step["run"]],
            cwd=self.workspace,
            env={**self.env, "GITHUB_ACTION_PATH": str(action_path), **env},
            capture_output=True,
            text=True,
            timeout=45,
        )

    def collect(self, action, **env):
        self.output.write_text("")
        result = self.step(action, "Assess architecture revisions", **env)
        assert result.returncode == 0, result.stderr
        outputs = dict(line.split("=", 1) for line in self.output.read_text().splitlines())
        artifact = Path(outputs["report_path"])
        assert "review.json" == artifact.name
        assert artifact.parent.name == outputs["artifact_id"]
        assert sorted(file.name for file in artifact.parent.iterdir()) == ["comment.md", "review.json"]
        markdown = Path(outputs["comment_body_path"]).read_text()
        assert CANARY not in markdown and CANARY not in artifact.read_text() and CANARY not in self.summary.read_text()
        return outputs, json.loads(artifact.read_text()), markdown

    def post(self, action, outputs, **env):
        return self.step(
            action, "Create or update the Cloudwright comment", CW_COMMENT_PATH=outputs["comment_body_path"], **env
        )

    def guarded_post(self, action, outputs):
        steps = yaml.safe_load((ACTIONS / action / "action.yml").read_text())["runs"]["steps"]
        post = next(step for step in steps if step["name"] == "Create or update the Cloudwright comment")
        assert post["if"] == "steps.review.outputs.can_comment == 'true'"
        return self.post(action, outputs) if outputs["can_comment"] == "true" else None

    def gate(self, action, outputs):
        return self.step(action, "Set check conclusion", CW_EXIT=outputs["exit_code"])


CLI = r"""
import json
import os
import sys
from pathlib import Path

command, *args = sys.argv[2:]
assert sys.argv[1] == "--json"
with Path(os.environ["TEST_CLI_CALLS"]).open("a") as log:
    log.write(json.dumps([sys.argv[1], command, *args]) + "\n")
if command == "check":
    if "--terraform-only" in args:
        head = args[args.index("--head-sha") + 1]
        print(json.dumps({"data": {"review": {
            "head_sha": head,
            "terraform_plan": {"status": "missing", "revision_status": "unverified", "examined_resources": 0,
                               "unsupported_actions": 0},
            "checks": [{"name": "preview", "status": "skipped"}],
        }}}))
        sys.exit(1 if "--require" in args else 0)
    left, right = [Path(path).read_text().strip().split()[1] for path in args[:2]]
    if os.environ.get("TEST_MODE") == "malformed":
        print("non-JSON CANARY_DO_NOT_RENDER")
        print("Invalid config CANARY_DO_NOT_RENDER", file=sys.stderr)
        sys.exit(0)
    if os.environ.get("TEST_MODE") == "invalid_spec":
        print(json.dumps({"error": {"code": "invalid_input", "message": "CANARY_DO_NOT_RENDER"}}))
        sys.exit(2)
    amounts = {"base": 575.59, "head-saved": 715.75, "head-fresh": 715.75, "with-controls": 575.59, "with-logging": 575.59}
    legacy = {"base": {"logging", "access"}, "head-saved": {"logging", "access"}, "head-fresh": {"logging", "access"},
              "with-logging": {"access"}, "with-controls": set()}
    before, after = legacy[left], legacy[right]
    findings = [
        {"disposition": "existing" if key in before & after else "introduced" if key in after else "resolved"}
        for key in sorted(before | after)
    ]
    introduced = len(after - before)
    resized = amounts[left] != amounts[right]
    changes = [
        {"scope": "component", "subject": "web", "operation": "updated",
         "path": ["web", "config", "count"], "before": 2, "after": 4},
        {"scope": "component", "subject": "web", "operation": "updated",
         "path": ["web", "config", "password"], "before": "CANARY_DO_NOT_RENDER", "after": "CANARY_DO_NOT_RENDER"},
    ] if resized else []
    estimates = [{"monthly_total": amounts[fixture], "currency": "USD", "breakdown": [{"monthly": 10}, {"monthly": 20}]}
                 for fixture in (left, right)]
    unavailable = os.environ.get("TEST_MODE") == "no_validator"
    review = {
        "changes": changes, "findings": findings, "introduced_blockers": introduced,
        "base": {"git_sha": args[args.index("--base-sha") + 1] if "--base-sha" in args else None},
        "head": {"git_sha": args[args.index("--head-sha") + 1] if "--head-sha" in args else None},
        "cost": {"base": estimates[0], "head": estimates[1], "delta_monthly": round(amounts[right] - amounts[left], 2)},
        "checks": [{"name": "preview", "status": "skipped", "reason": "not_requested"},
                   {"name": "compliance", "status": "unavailable" if unavailable else "passed",
                    "reason": "CANARY_DO_NOT_RENDER"}],
        "decision": "violated" if introduced else "satisfied",
        "catalog_date": "2026-02-27",
    }
    print(json.dumps({"data": {"review": review}}))
    requirements = [args[index + 1] for index, arg in enumerate(args[:-1]) if arg == "--require"]
    sys.exit(1 if "preview" in requirements or ("no-introduced-blockers" in requirements and (introduced or unavailable)) else 0)
elif command == "validate":
    assert args[1:] == ["--compliance", "soc2"]
    results = [] if os.environ.get("TEST_MODE") == "no_validator" else [
        {"framework": "SOC 2", "passed": False, "detail": "CANARY_DO_NOT_RENDER"}
    ]
    print(json.dumps({"data": {"results": results}}))
elif command == "cost":
    assert len(args) == 1
    print(json.dumps({"data": {"estimate": {"monthly_total": 575.59, "currency": "USD"}}}))
elif command == "lint":
    print(json.dumps({"data": {"warnings": []}}))
else:
    raise AssertionError(command)
"""

GH = r"""
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

assert sys.argv[1] == "api"
endpoint, *args = sys.argv[2:]
path = Path(os.environ["TEST_COMMENT_SERVICE"])
state = json.loads(path.read_text())
if args[:1] == ["--jq"] and "comments?" in endpoint:
    url = urlsplit(endpoint)
    assert url.path == "repos/test-owner/test-repo/issues/42/comments"
    params = parse_qs(url.query)
    assert params["per_page"] == ["50"] and params["direction"] == ["asc"]
    page = int(params["page"][0])
    rows = state["comments"][(page - 1) * 50:page * 50]
    query = args[1]
    author = json.loads(re.search(r'\.user.login == ("[^"]*")', query)[1])
    prefix = json.loads(re.search(r'startswith\(("[^"]*")', query)[1])
    headers = [json.loads(value) for value in re.findall(r'contains\(("[^"]*")', query)]
    ids = [row["id"] for row in rows if row["user"]["login"] == author
           and row["body"].startswith(prefix) and all(header in row["body"] for header in headers)]
    state.setdefault("pages", []).append(page)
    path.write_text(json.dumps(state))
    print(json.dumps({"count": len(rows), "ids": ids}))
elif args[:1] == ["--jq"] and "/issues/comments/" in endpoint:
    comment_id = int(endpoint.rsplit("/", 1)[1])
    comment = next((row for row in state["comments"] if row["id"] == comment_id), None)
    if comment is None:
        sys.exit("not found (HTTP 404)")
    print(json.dumps(comment))
elif args[:1] == ["--jq"]:
    assert endpoint == "repos/test-owner/test-repo/pulls/42"
    assert args[1] == "{base: .base.sha, head: .head.sha}"
    print(json.dumps({"base": state["base_sha"], "head": state["sha"]}))
elif args == ["--method", "DELETE"]:
    assert endpoint == "repos/test-owner/test-repo/issues/comments/12"
    assert state["writes"][-1] == "POST"
    state["comments"] = [entry for entry in state["comments"] if entry["id"] != 12]
    state["writes"].append("DELETE")
    path.write_text(json.dumps(state))
else:
    if state["denied"]:
        sys.exit("gh: Resource not accessible by integration (HTTP 403)")
    payload = json.load(sys.stdin)
    method = args[1]
    assert args == ["--method", method, "--input", "-"]
    if method == "POST":
        assert endpoint == "repos/test-owner/test-repo/issues/42/comments"
        if state.get("racing_create"):
            state["comments"].append({"id": 11, "user": {"login": "github-actions[bot]"}, **payload})
        if state.get("racing_stale_create"):
            stale = payload["body"].replace(state["sha"], "0" * 40)
            state["comments"].append({"id": 11, "user": {"login": "github-actions[bot]"}, "body": stale})
        comment = {"id": 12, "user": {"login": "github-actions[bot]"}, **payload}
        state["comments"].append(comment)
    else:
        assert method == "PATCH" and endpoint == "repos/test-owner/test-repo/issues/comments/12"
        comment = next(entry for entry in state["comments"] if entry["id"] == 12)
        comment.update(payload)
    state["writes"].append(method)
    written = dict(comment)
    revision = state.pop("advance_during_write", None)
    if revision:
        state[revision] = "0" * 40
        if state.get("current_comment_after_advance"):
            comment["body"] = state["current_comment_after_advance"]
    path.write_text(json.dumps(state))
    print(json.dumps({**written, "body": "Different response body"} if state.get("wrong_write_body") else written))
"""
