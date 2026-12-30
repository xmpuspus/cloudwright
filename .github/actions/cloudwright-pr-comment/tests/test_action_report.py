"""Run the shell steps of both actions on real Git repositories, with the real packages and a fake GitHub.

No test contacts a network host or a model.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[4]
ACTIONS = ROOT / ".github/actions"
EXAMPLES = ROOT / "examples/change-review"
BOTH = ("cloudwright-pr-comment", "cloudwright")
SPEC = importlib.util.spec_from_file_location("publisher", ACTIONS / "cloudwright-pr-comment/publish_trusted.py")
publisher = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(publisher)

REPO = "owner/repository"
RUN = 987
REPO_ID = 123

GH = r"""
import json, os, sys
from pathlib import Path

state_path = Path(os.environ["FAKE_GITHUB"])
state = json.loads(state_path.read_text())
args = sys.argv[2:]
endpoint = args[0]
method = args[args.index("--method") + 1] if "--method" in args else "GET"
bot = {"login": "github-actions[bot]"}
if method != "GET" and state.get("read_only"):
    sys.exit(1)
if "/artifacts/" in endpoint:
    sys.stdout.buffer.write(Path(state["zip"]).read_bytes())
    sys.exit()
if "/artifacts?" in endpoint:
    reply = state["listing"]
elif "/actions/runs/" in endpoint:
    reply = state["run"]
elif "/pulls/" in endpoint:
    reply = state["pull"]
elif "?per_page" in endpoint:
    mine = [c["id"] for c in state["comments"] if c["user"] == bot and c["body"].startswith(state["marker"])]
    reply = {"count": len(state["comments"]), "ids": mine}
else:
    number = endpoint.rsplit("/", 1)[1]
    body = json.loads(sys.stdin.read())["body"] if "--input" in args else None
    if method == "POST":
        reply = {"id": 100 + len(state["comments"]), "user": bot, "body": body}
        state["comments"].append(reply)
    else:
        reply = next(c for c in state["comments"] if c["id"] == int(number))
        if method == "PATCH":
            reply["body"] = body
    if method != "GET":
        state["writes"].append(method)
        state_path.write_text(json.dumps(state))
print(json.dumps(reply))
"""


def design(name="base", **changes):
    spec = yaml.safe_load((EXAMPLES / f"{name}.yaml").read_text())
    return yaml.safe_dump({**spec, **changes}, sort_keys=False)


class Flow:
    def __init__(self, folder):
        self.workspace, self.runner, tools = folder / "repo", folder / "runner", folder / "bin"
        for path in (self.workspace, self.runner, tools):
            path.mkdir()
        (tools / "gh").write_text(f"#!{sys.executable}\n{GH}")
        (tools / "gh").chmod(0o755)
        self.summary, self.output, self.service_path = folder / "summary.md", folder / "output", folder / "github.json"
        self.env = {
            **os.environ,
            "PATH": os.pathsep.join([str(tools), str(Path(sys.executable).parent), os.environ.get("PATH", os.defpath)]),
            "PYTHONPATH": os.pathsep.join(str(ROOT / "packages" / name) for name in ("core", "cli")),
            "PYTHON_DOTENV_DISABLED": "1",
            "RUNNER_TEMP": str(self.runner),
            "GITHUB_STEP_SUMMARY": str(self.summary),
            "GITHUB_OUTPUT": str(self.output),
            "GITHUB_WORKSPACE": str(self.workspace),
            "GITHUB_REPOSITORY": REPO,
            "GITHUB_RUN_ID": str(RUN),
            "GITHUB_RUN_ATTEMPT": "2",
            "FAKE_GITHUB": str(self.service_path),
        }
        for key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GH_TOKEN", "GITHUB_TOKEN"):
            self.env.pop(key, None)
        self.event, self.shas, self.spec = "pull_request", ("", ""), "spec.yaml"
        self.git("init", "-q", "--template=", "-b", "main")

    def git(self, *args):
        settings = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
        result = subprocess.run(
            ["git", *settings, *args], cwd=self.workspace, check=True, capture_output=True, text=True, timeout=30
        )
        return result.stdout.strip()

    def commit(self, files):
        """Write or delete (None) each file, commit, and return the revision."""
        for name, content in files.items():
            path = self.workspace / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if content is None:
                path.unlink()
            else:
                path.write_text(content)
        self.git("add", "-A", ".")
        self.git("commit", "-qm", "change", "--allow-empty")
        return self.git("rev-parse", "HEAD")

    def pair(self, before, after, spec="spec.yaml"):
        base = self.commit(before)
        head = self.commit(after)
        self.shas, self.spec = (base, head), spec
        pull = {"state": "open", "base": {"sha": base}, "head": {"sha": head}}
        self.service_path.write_text(
            json.dumps({"pull": pull, "comments": [], "writes": [], "marker": publisher.MARKER + "\n"})
        )
        return base, head

    def github(self, **changes):
        state = {**json.loads(self.service_path.read_text()), **changes}
        self.service_path.write_text(json.dumps(state))
        return state

    def step(self, action, name, inputs=None, outputs=None):
        """Run one step with the environment that action.yml gives it."""
        folder = ACTIONS / action
        definition = yaml.safe_load((folder / "action.yml").read_text())
        step = next(step for step in definition["runs"]["steps"] if step["name"] == name)
        values = {f"inputs.{key}": value.get("default", "") for key, value in definition["inputs"].items()}
        path_input = "spec-path" if "spec-path" in definition["inputs"] else "spec-file"
        values |= {f"inputs.{path_input}": self.spec, "inputs.compliance": "soc2"}
        values |= {f"inputs.{key.replace('_', '-')}": value for key, value in (inputs or {}).items()}
        on_pull = self.event.startswith("pull_request")
        values |= {
            "github.event_name": self.event,
            "github.token": "token",
            "github.event.pull_request.number": "42" if on_pull else "",
            "github.event.pull_request.base.sha": self.shas[0] if on_pull else "",
            "github.event.pull_request.head.sha": self.shas[1] if on_pull else "",
        }
        values |= {f"steps.review.outputs.{key}": value for key, value in (outputs or {}).items()}
        env = {
            key: re.sub(r"\$\{\{ ([\w.-]+) \}\}", lambda found: values[found[1]], value)
            for key, value in step.get("env", {}).items()
        }
        return subprocess.run(
            ["bash", "-e", "-o", "pipefail", "-c", step["run"]],
            cwd=self.workspace,
            env={**self.env, "GITHUB_ACTION_PATH": str(folder), **env},
            capture_output=True,
            text=True,
            timeout=110,
        )

    def write(self, action="cloudwright-pr-comment", **inputs):
        self.output.write_text("")
        result = self.step(action, "Write the review report", inputs)
        assert result.returncode == 0, result.stdout + result.stderr
        outputs = dict(line.split("=", 1) for line in self.output.read_text().splitlines())
        report = json.loads(Path(outputs["report_path"]).read_text())
        return outputs, report, Path(outputs["comment_body_path"]).read_text(), result.stdout

    def refused(self, action="cloudwright-pr-comment", **inputs):
        self.output.write_text("")
        result = self.step(action, "Write the review report", inputs)
        assert result.returncode == 2 and self.output.read_text() == "exit_code=2\n", result.stdout + result.stderr
        assert not list(self.runner.glob("*/review.json"))
        assert "did not write a report" in self.summary.read_text()
        return result.stdout

    def post(self, action, outputs):
        return self.step(action, "Post or update the pull request comment", outputs=outputs)

    def gate(self, action, outputs):
        return self.step(action, "Set the check result", outputs=outputs).returncode


@pytest.fixture
def flow(tmp_path):
    return Flow(tmp_path)


def test_the_writer_shows_the_change_that_the_producer_measured(flow):
    base, head = flow.pair({"spec.yaml": design()}, {"spec.yaml": design("head-fresh")})
    outputs, report, body, _ = flow.write()
    for line in (
        f"- Base commit `{base}`",
        f"- Head commit `{head}`",
        "- Architecture spec: `spec.yaml`",
        "### Monthly price of the parts with a known price",
        "USD 575.59 → USD 715.75 (change USD +140.16)",
        "- Base components with a price: 4 of 4.",
        "- Head components with a price: 4 of 4.",
        "- Base connections without a transfer price: 3.",
        "- Head price confidence: `low`.",
        "### Architecture changes (1)",
        "- `web.config.count` updated (2 → 4)",
        "- Introduced blockers: 0",
        "- `SOC 2:logging`, high, existing",
        "### Checks",
        "- Required rules: none set",
        "- `pricing`: `partial`",
        "- `compliance`: `ran`",
        "Review outcome: **completed**.",
    ):
        assert f"{line}\n" in body
    assert body == publisher.render(report, REPO, RUN, (base, head))
    assert outputs["cost_delta_monthly"] == "140.16" and flow.gate("cloudwright-pr-comment", outputs) == 0


def test_added_and_resolved_findings_reach_the_comment(flow):
    flow.pair({"spec.yaml": design("with-controls")}, {"spec.yaml": design("with-logging")})
    outputs, _, body, _ = flow.write(require="no-introduced-blockers")
    assert "- Introduced blockers: 1\n- `SOC 2:access_controls`, high, introduced\n" in body
    assert "- Required rules: failed\n" in body and flow.gate("cloudwright-pr-comment", outputs) == 1


def test_a_long_list_says_how_much_it_leaves_out(flow):
    many = yaml.safe_load(design())
    many["components"] += [{"id": f"db{n}", "service": "rds", "provider": "aws", "label": "DB"} for n in range(40)]
    flow.pair({"spec.yaml": design()}, {"spec.yaml": yaml.safe_dump(many)})
    body = flow.write(compliance="soc2,hipaa,gdpr,fedramp,pci-dss")[2]
    assert "### Architecture changes (40)" in body and body.count("` added\n") == 30
    assert "- 10 more changes are in the design files.\n" in body
    assert "- This list has only critical and high findings, and each rule once.\n" in body


def test_the_report_holds_no_config_value_file_content_or_server_path(flow):
    secret = "PRIVATE_VALUE_1234"
    spec = yaml.safe_load(design())
    spec["components"][0]["config"]["password"] = secret
    spec["components"][0]["description"] = secret
    flow.pair({"spec.yaml": design()}, {"spec.yaml": yaml.safe_dump(spec)})
    outputs, report, body, _ = flow.write()
    for text in (json.dumps(report), body, flow.summary.read_text()):
        assert secret not in text and str(flow.workspace) not in text and str(flow.runner) not in text


@pytest.mark.parametrize("action", BOTH)
def test_a_label_cannot_add_a_command_to_the_job_log(flow, action):
    spec = yaml.safe_load(design())
    for part in spec["components"]:
        part["label"] = "##[add-mask]Cloudwright"
    flow.pair({"spec.yaml": design()}, {"spec.yaml": yaml.safe_dump(spec), "##[error]arch.yaml": "a: [\n"})
    log = flow.write(action, **({"checks": "analyze"} if action == "cloudwright" else {}))[3]
    assert "##[" not in log and ("## [add-mask]Cloudwright" in log) == (action == "cloudwright")


@pytest.mark.parametrize("action", BOTH)
def test_two_runs_keep_one_comment(flow, action):
    flow.pair({"spec.yaml": design()}, {"spec.yaml": design("head-fresh")})
    for _ in range(2):
        outputs = flow.write(action)[0]
        posted = flow.post(action, outputs)
        assert posted.returncode == 0 and "Posted the Cloudwright comment." in posted.stdout, posted.stdout
    state = flow.github()
    assert state["writes"] == ["POST", "PATCH"]
    (comment,) = state["comments"]
    assert comment["body"].count(publisher.MARKER) == 1 and "change USD +140.16" in comment["body"]


@pytest.mark.parametrize("action", BOTH)
def test_a_read_only_token_still_gets_the_summary_and_the_report(flow, action):
    flow.pair({"spec.yaml": design()}, {"spec.yaml": design("head-fresh")})
    flow.github(read_only=True)
    outputs = flow.write(action)[0]
    posted = flow.post(action, outputs)
    assert posted.returncode == 0 and "::warning::" in posted.stdout
    assert Path(outputs["report_path"]).is_file() and "change USD +140.16" in flow.summary.read_text()
    assert "could not post the comment" in flow.summary.read_text()


def test_the_trusted_writer_publishes_the_artifact_of_the_preview(flow, tmp_path, monkeypatch):
    base, head = flow.pair({"spec.yaml": design()}, {"spec.yaml": design("head-fresh")})
    outputs = flow.write()[0]
    archive = tmp_path / "artifact.zip"
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.write(outputs["report_path"], Path(outputs["report_path"]).name)
    inputs = yaml.safe_load((ACTIONS / "cloudwright-pr-comment/action.yml").read_text())["inputs"]
    name = inputs["artifact-name"]["default"].replace("${{ github.run_attempt }}", "2")
    workflow = yaml.safe_load((ROOT / publisher.WORKFLOW).read_text())
    assert "artifact-name" not in workflow["jobs"]["preview"]["steps"][-1]["with"]
    repository = {"id": REPO_ID, "full_name": REPO}
    run = {
        "id": RUN,
        "run_attempt": 2,
        "head_sha": head,
        "head_branch": "candidate",
        "path": publisher.WORKFLOW,
        "event": "pull_request",
        "status": "completed",
        "conclusion": "success",
        "repository": repository,
        "head_repository": repository,
        "pull_requests": [{"number": 42, "base": {"sha": base}, "head": {"sha": head}}],
    }
    pull = {
        "state": "open",
        "author_association": "MEMBER",
        "user": {"login": "contributor"},
        "base": {"sha": base, "repo": {"id": REPO_ID}},
        "head": {"sha": head, "ref": "candidate", "repo": {"id": REPO_ID}},
    }
    owner = {"id": RUN, "repository_id": REPO_ID, "head_repository_id": REPO_ID, "head_sha": head}
    artifact = {
        "id": 19,
        "name": name,
        "expired": False,
        "size_in_bytes": archive.stat().st_size,
        "digest": f"sha256:{hashlib.sha256(archive.read_bytes()).hexdigest()}",
        "workflow_run": owner,
    }
    flow.github(run=run, pull=pull, zip=str(archive), listing={"total_count": 1, "artifacts": [artifact]})
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"action": "completed", "repository": repository, "workflow_run": run}))
    monkeypatch.setenv("PATH", flow.env["PATH"])
    monkeypatch.setenv("FAKE_GITHUB", flow.env["FAKE_GITHUB"])
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_run")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    publisher.main()
    (comment,) = flow.github()["comments"]
    assert comment["body"] == Path(outputs["comment_body_path"]).read_text()


def test_a_first_design_sends_the_head_price_and_no_base(flow):
    flow.pair({}, {"spec.yaml": design()})
    outputs, report, body, _ = flow.write()
    cost = report["review"]["cost"]
    assert cost["base"] is None and cost["delta_monthly"] is None
    assert cost["head"]["priced_subtotal"] == pytest.approx(575.59)
    assert "unknown → USD 575.59 (change unknown)" in body
    assert "The base has no design." in body and "- Introduced blockers: unknown\n" in body
    assert outputs["cost_delta_monthly"] == "" and flow.gate("cloudwright-pr-comment", outputs) == 0


def test_a_partial_price_sends_the_subtotal_and_the_parts_that_it_leaves_out(flow):
    spec = yaml.safe_load(design())
    spec["components"].append({"id": "odd", "service": "no_such_service", "provider": "aws", "label": "Odd"})
    flow.pair({"spec.yaml": design()}, {"spec.yaml": yaml.safe_dump(spec)})
    report, body = flow.write()[1:3]
    head = report["review"]["cost"]["head"]
    assert head["status"] == "partial" and head["monthly_total"] is None
    assert (head["priced_rows"], head["reported_rows"], head["unpriced_count"]) == (4, 5, 1)
    assert "- Head components with a price: 4 of 5.\n" in body
    assert "USD 575.59 → USD 575.59 (change unknown)" in body


def test_a_renamed_design_is_compared_with_its_old_path(flow):
    flow.pair({"old-spec.yaml": design()}, {"old-spec.yaml": None, "spec.yaml": design("head-fresh")})
    for configured in ("old-spec.yaml", "spec.yaml"):
        report, body = flow.write(spec_path=configured)[1:3]
        assert report["head_spec"] == "spec.yaml" and "change USD +140.16" in body


def test_a_later_change_of_the_base_is_not_a_change_of_the_pull_request(flow):
    start = flow.commit({"spec.yaml": design("with-controls")})
    base = flow.commit({"spec.yaml": design("with-logging")})
    flow.git("checkout", "-q", "-b", "candidate", start)
    flow.shas = (base, flow.commit({"readme.txt": "a"}))
    outputs, report, body, _ = flow.write(require="no-introduced-blockers")
    assert report["review"]["change_count"] == 0 and flow.gate("cloudwright-pr-comment", outputs) == 0
    assert f"- Base commit `{base}`\n" in body
    assert f"- The comparison starts at `{start}`, where this branch left the base.\n" in body


def test_a_rename_on_both_branches_reads_the_design_where_the_branch_started(flow):
    resized = design().replace("count: 2", "count: 3")
    start = flow.commit({"old.yaml": design()})
    base = flow.commit({"old.yaml": None, "spec.yaml": resized})
    flow.git("checkout", "-q", "-b", "candidate", start)
    head = flow.commit({"old.yaml": None, "spec.yaml": design("head-fresh")})
    flow.shas = (base, head)
    body = flow.write()[2]
    assert "`web.config.count` updated (2 → 4)" in body and "change USD +140.16" in body


@pytest.mark.parametrize("action", BOTH)
def test_a_deleted_design_gives_a_report_that_says_so(flow, action):
    flow.pair({"spec.yaml": design()}, {"spec.yaml": None})
    outputs, report, body, _ = flow.write(action)
    assert report["review"] is None and "- The head commit does not contain this design, so its checks" in body
    assert flow.gate(action, outputs) == 0
    outputs = flow.write(action, require="no-introduced-blockers")[0]
    assert flow.gate(action, outputs) == 1


def test_a_terraform_only_change_says_that_it_has_no_preview(flow):
    flow.pair({"readme.txt": "a"}, {"main.tf": "resource {}"})
    outputs, report, body, _ = flow.write()
    assert report["review"] is None and report["terraform_changes"] == 1
    assert report["terraform_plan"]["status"] == "missing"
    assert "Terraform-related paths changed: 1." in body and "Terraform plan evidence unavailable." in body
    assert "does not contain" not in body and flow.gate("cloudwright-pr-comment", outputs) == 0


@pytest.mark.parametrize(("action", "mixed"), [(BOTH[0], False), (BOTH[1], True)])
def test_saved_plan_and_design_evidence_keep_separate_scopes(flow, action, mixed):
    design_changes = {"spec.yaml": design("head-fresh")} if mixed else {}
    base, head = flow.pair({"spec.yaml": design()}, {"main.tf": "# Terraform changed", **design_changes})
    options = saved_plan(flow, head)
    outputs, report, body, log = flow.write(action, require="preview", checks="cost", **options)
    assert (report["review"] is not None) == mixed
    assert report["terraform_plan"]["counts"]["replace"] == 2
    assert report["terraform_plan"]["source_revision"] == head
    assert "2 replace" in body and "Preview check: `passed`" in body
    assert body == publisher.render(report, REPO, RUN, (base, head))
    assert "operator-only" not in json.dumps(report) and "operator-only" not in body
    assert flow.gate(action, outputs) == 0, log


def saved_plan(flow, revision, format_version="1.2"):
    plan_path = flow.runner / "plan.json"
    metadata_path = flow.runner / "metadata.json"
    document = {
        "format_version": format_version,
        "terraform_version": "1.10.0",
        "resource_changes": [
            {
                "address": f"example_resource.replaced{index}",
                "change": {"actions": actions, "after": {"password": "operator-only"}},
            }
            for index, actions in enumerate((["delete", "create"], ["create", "delete"]))
        ],
    }
    raw = json.dumps(document).encode()
    plan_path.write_bytes(raw)
    metadata_path.write_text(
        json.dumps(
            {
                "producer": "terraform",
                "producer_version": document["terraform_version"],
                "source_revision": revision,
                "digest": hashlib.sha256(raw).hexdigest(),
            }
        )
    )
    return {"terraform_plan": str(plan_path), "terraform_plan_metadata": str(metadata_path)}


@pytest.mark.parametrize(("status", "exit_code"), [("stale", 1), ("unsupported", 2)])
def test_required_saved_plan_needs_supported_evidence_for_the_head(flow, status, exit_code):
    base, head = flow.pair({"readme.txt": "a"}, {"main.tf": "# change"})
    options = saved_plan(flow, base if status == "stale" else head, "99.0" if status == "unsupported" else "1.2")
    outputs, report, body, _ = flow.write(require="preview", **options)
    assert report["terraform_plan"]["status"] == status
    assert report["terraform_plan"]["counts"] is None and "Preview check: `unavailable`" in body
    assert flow.gate("cloudwright-pr-comment", outputs) == exit_code


def test_required_calm_cannot_use_a_policy_introduced_in_the_head(flow):
    pattern = '{"nodes":[],"relationships":[]}'
    flow.pair({"spec.yaml": design()}, {"spec.yaml": design(), "policy.json": pattern})
    outputs, report, body, _ = flow.write(
        require="calm-pattern",
        calm_pattern_path="policy.json",
        calm_pattern_sha256=hashlib.sha256(pattern.encode()).hexdigest(),
    )
    assert report["calm"]["pattern"] == "unavailable" and "Pattern result: `unavailable`" in body
    assert flow.gate("cloudwright-pr-comment", outputs) == 1


@pytest.mark.parametrize("action", BOTH)
@pytest.mark.parametrize("project", ["retail", "platform"])
def test_calm_relationship_mapping_keeps_the_host_project_approval(flow, tmp_path, action, project):
    if not shutil.which(os.environ.get("CLOUDWRIGHT_CALM_BIN", "calm")):
        pytest.skip("The project approval integration runs in the pinned CALM job")
    from cloudwright.pattern_hub import PatternDocument, PatternRef
    from cloudwright.pattern_store import PatternStore

    store = PatternStore(tmp_path / "approvals.sqlite")
    for tenant, version in (("retail", "1.0.0"), ("platform", "2.0.0")):
        store.initialize_project(tenant, "owner")
        store.grant(tenant, "owner", f"{tenant}-reader", "reviewer")
        policy = json.loads((ROOT / "examples/calm/by-id.pattern.json").read_text())
        policy["description"] = tenant
        document = PatternDocument.from_bytes(PatternRef("local", "three-tier", version), json.dumps(policy).encode())
        store.approve(tenant, "owner", "three-tier", document, document.approved_pattern.digest)
    actor = f"{project}-reader"
    expected = store.resolve(project, actor, "three-tier").approved_pattern.digest
    for key in (
        "CLOUDWRIGHT_CALM_PATTERN_FILE",
        "CLOUDWRIGHT_CALM_PATTERN_SHA256",
        "CLOUDWRIGHT_CALM_RELATIONSHIPS_FILE",
    ):
        flow.env.pop(key, None)
    flow.env.update(
        CLOUDWRIGHT_PATTERN_DB=str(store.path),
        CLOUDWRIGHT_PATTERN_PROJECT=project,
        CLOUDWRIGHT_PATTERN_ACTOR=actor,
        CLOUDWRIGHT_PATTERN_NAME="three-tier",
    )
    proposal = yaml.safe_load(design())
    next(c for c in proposal["connections"] if c["target"] == "db")["source"] = "alb"
    mapping = (ROOT / "examples/calm/by-id.relationships.json").read_text()
    flow.pair(
        {"spec.yaml": design(), "map.json": mapping},
        {"spec.yaml": yaml.safe_dump(proposal), "map.json": "{}"},
    )
    outputs, report, body, _ = flow.write(action, require="calm-pattern", calm_map_path="map.json")
    assert report["calm"]["pattern_digest"] == expected
    assert report["calm"]["pattern"] == "failed"
    assert report["calm"]["diagnostics"][0]["actual"] == ["alb", "db"]
    assert actor not in body and flow.gate(action, outputs) == 1


def test_calm_project_approval_cannot_come_from_the_reviewed_checkout(flow):
    flow.pair({"spec.yaml": design()}, {"spec.yaml": design("head-fresh")})
    flow.env["CLOUDWRIGHT_PATTERN_DB"] = str(flow.workspace / "approvals.db")
    assert "outside the pull request workspace" in flow.refused(require="calm-pattern")


def test_calm_project_and_base_file_cannot_override_each_other(flow, tmp_path):
    flow.pair({"spec.yaml": design()}, {"spec.yaml": design("head-fresh")})
    flow.env["CLOUDWRIGHT_PATTERN_DB"] = str(tmp_path / "approvals.db")
    message = flow.refused(calm_pattern_path="policy.json", calm_pattern_sha256="a" * 64)
    assert "either a project approval or a base-commit CALM pattern" in message


def test_a_wrong_spec_path_is_a_failure(flow):
    flow.pair({"spec.yaml": design()}, {"spec.yaml": design("head-fresh")})
    assert "typo.yaml is not in the head or the base" in flow.refused(spec_path="typo.yaml")


def test_a_pull_request_does_not_read_a_design_without_a_commit(flow):
    flow.pair({"readme.txt": "a"}, {"readme.txt": "b"})
    (flow.workspace / "spec.yaml").write_text(design())
    assert "A pull request run reads the committed file." in flow.refused()


def test_a_pull_request_says_that_it_does_not_read_the_base_ref_input(flow):
    flow.pair({"spec.yaml": design()}, {"spec.yaml": design("head-fresh")})
    _, _, body, log = flow.write(base_ref="release/1.0")
    assert "::warning::" in log and "does not read base-ref" in log and "change USD +140.16" in body


def test_a_run_on_pull_request_target_compares_the_whole_pull_request(flow):
    base = flow.commit({"spec.yaml": design()})
    flow.commit({"spec.yaml": design("head-fresh")})
    flow.shas, flow.event = (base, flow.commit({"readme.txt": "a"})), "pull_request_target"
    assert "change USD +140.16" in flow.write()[2]


def test_an_older_cloudwright_is_a_failure_with_a_reason(flow, tmp_path):
    (tmp_path / "old/cloudwright").mkdir(parents=True)
    (tmp_path / "old/cloudwright/__init__.py").write_text("ArchSpec = None\n")
    flow.env["PYTHONPATH"] = str(tmp_path / "old")
    flow.pair({"spec.yaml": design()}, {"spec.yaml": design()})
    result = flow.step("cloudwright", "Write the review report")
    assert result.returncode == 2 and "::error::This action needs Cloudwright 1.11.0 or later." in result.stdout


def test_a_price_that_fails_does_not_complete_the_review(flow, tmp_path):
    flow.pair({"spec.yaml": design()}, {"spec.yaml": design("head-fresh")})
    (tmp_path / "broken").mkdir()
    (tmp_path / "broken/sitecustomize.py").write_text(
        "from cloudwright.cost import CostEngine\n"
        "def fail(*args, **kwargs):\n    raise ValueError('no price')\n"
        "CostEngine.estimate = fail\n"
    )
    flow.env["PYTHONPATH"] = os.pathsep.join([str(tmp_path / "broken"), flow.env["PYTHONPATH"]])
    outputs, _, body, log = flow.write()
    assert "Pricing failed." in log and "unknown → unknown (change unknown)" in body
    assert flow.gate("cloudwright-pr-comment", outputs) == 2


def test_a_region_that_nobody_knows_gives_a_finding_code_that_the_writer_accepts(flow):
    flow.pair({"spec.yaml": design()}, {"spec.yaml": design(region="us@east(1)")})
    assert "`GDPR:data_residency:aws _location unknown_`" in flow.write(compliance="gdpr")[2]


def test_a_validator_that_does_not_exist_is_a_failure(flow):
    flow.pair({"spec.yaml": design()}, {"spec.yaml": design("head-fresh")})
    assert "Unsupported compliance framework" in flow.refused(compliance="soc3")


def test_a_required_preview_needs_saved_plan_evidence(flow):
    flow.pair({"spec.yaml": design()}, {"spec.yaml": design()})
    outputs, report, body, _ = flow.write(require="preview")
    assert report["terraform_plan"]["status"] == "missing"
    assert "Preview check: `skipped`" in body and "**required check failed**" in body
    assert flow.gate("cloudwright-pr-comment", outputs) == 1


@pytest.mark.parametrize(
    "content", ["components: [unfinished\n", "name: only a name\ncomponents: 4\n", "::error::x\n\x00"]
)
def test_a_head_design_that_cannot_be_read_is_a_failure(flow, content):
    flow.pair({"spec.yaml": design()}, {"spec.yaml": content})
    log = flow.refused()
    assert log.startswith("::error::") and len(log.strip().splitlines()) == 1


def test_a_base_design_that_cannot_be_read_still_reports_the_head(flow):
    flow.pair({"spec.yaml": "components: [PRIVATE_BAD_BASE\n"}, {"spec.yaml": design()})
    outputs, report, body, log = flow.write("cloudwright", checks="validate,lint")
    assert "could not be compared" in log and "PRIVATE_BAD_BASE" not in body
    assert "unknown → USD 575.59 (change unknown)" in body and "- `lint`: " in body
    assert "The base design could not be read." in body
    assert "- `validate`: `failed`\n" in body and "**execution failed**" in body
    assert flow.gate("cloudwright", outputs) == 2


@pytest.mark.parametrize(("fail_on", "expected"), [("error", 1), ("warning", 1), ("none", 0)])
def test_the_fail_level_applies_to_the_checks_of_the_new_design(flow, fail_on, expected):
    flow.pair({"spec.yaml": design()}, {"spec.yaml": design()})
    outputs, _, body, _ = flow.write("cloudwright", checks="validate,cost,score,analyze", fail_on=fail_on)
    assert "- `validate`: `failed`\n- `score`: `ran`\n- `analyze`: `ran`\n" in body
    assert ("- A failed check is advice in this run." in body) == (fail_on == "none")
    assert flow.gate("cloudwright", outputs) == expected


@pytest.mark.parametrize(
    ("changes", "levels"),
    [
        ({}, {"error": 1, "warning": 1, "none": 0}),  # A database in one zone is an error.
        ({"multi_az": True}, {"error": 0, "warning": 1, "none": 0}),
    ],
)
def test_the_fail_level_applies_to_lint(flow, changes, levels):
    spec = yaml.safe_load(design())
    database = next(part for part in spec["components"] if part["service"] == "rds")
    database["config"] = {**database["config"], "multi_az": False, **changes}
    flow.pair({"spec.yaml": design()}, {"spec.yaml": yaml.safe_dump(spec)})
    for level, expected in levels.items():
        outputs = flow.write("cloudwright", checks="lint", fail_on=level)[0]
        assert flow.gate("cloudwright", outputs) == expected, level


def test_validate_reads_the_frameworks_of_the_design(flow):
    spec = design(constraints={"compliance": ["hipaa"]})
    flow.pair({"spec.yaml": spec}, {"spec.yaml": spec})
    outputs, _, body, _ = flow.write("cloudwright", checks="validate", compliance="")
    assert "- `validate`: `failed`\n" in body and flow.gate("cloudwright", outputs) == 1


def test_two_spellings_of_a_framework_are_one(flow):
    flow.pair({"spec.yaml": design()}, {"spec.yaml": design()})
    assert "- `validate`: `failed`\n" in flow.write("cloudwright", checks="validate", compliance="soc2,SOC2")[2]


def test_a_check_that_cannot_run_fails_the_job_and_keeps_its_reason(flow, tmp_path):
    flow.pair({"spec.yaml": design()}, {"spec.yaml": design()})
    broken = tmp_path / "bin/cloudwright"
    broken.write_text("#!/bin/sh\necho 'scorer exploded' >&2\nexit 3\n")
    broken.chmod(0o755)
    outputs, _, body, log = flow.write("cloudwright", checks="score")
    assert "| scorer exploded" in log and "- `score`: `unavailable`\n" in body
    assert flow.gate("cloudwright", outputs) == 2


def test_the_base_policy_prices_the_new_design_and_ignores_its_own_quote(flow):
    strict = "rules:\n- name: budget\n  check: budget_monthly\n  value: 600\n  severity: deny\n"
    spec = design("head-fresh", cost_estimate={"monthly_total": 1})
    flow.pair({"spec.yaml": design(), "policy.yaml": strict}, {"spec.yaml": spec, "policy.yaml": "rules: []\n"})
    outputs, _, body, log = flow.write("cloudwright", checks="policy", policy_file="policy.yaml")
    assert "The policy of the base applies." in log and "- `policy`: `failed`\n" in body
    assert flow.gate("cloudwright", outputs) == 1


BUDGET = "rules:\n- name: budget\n  check: budget_monthly\n  value: {}\n  severity: {}\n"


def test_a_budget_rule_reads_the_price_of_the_comment(flow):
    parts = [{"id": name, "service": name, "provider": "aws", "label": name, "config": {}} for name in ("ec2", "rds")]
    spec = design(components=parts, connections=[], metadata={"workload_profile": "small"})
    flow.pair({"policy.yaml": BUDGET.format(1000, "deny")}, {"spec.yaml": spec})
    for profile, expected in (("enterprise", 1), ("", 0)):
        outputs, report, _, _ = flow.write(
            "cloudwright", checks="policy", policy_file="policy.yaml", workload_profile=profile
        )
        assert (report["review"]["cost"]["head"]["priced_subtotal"] > 1000) == bool(expected)
        assert flow.gate("cloudwright", outputs) == expected


def test_a_first_policy_applies_and_a_warning_follows_the_fail_level(flow):
    flow.pair({"spec.yaml": design()}, {"spec.yaml": design(), "policy.yaml": BUDGET.format(1, "warn")})
    for level, expected in (("error", 0), ("warning", 1)):
        outputs, _, _, log = flow.write("cloudwright", checks="policy", policy_file="policy.yaml", fail_on=level)
        assert "The policy of the head commit applies." in log and flow.gate("cloudwright", outputs) == expected


def test_a_policy_check_without_a_policy_shows_as_skipped(flow):
    flow.pair({"spec.yaml": design()}, {"spec.yaml": design()})
    outputs, _, body, log = flow.write("cloudwright", checks="policy")
    assert "- `policy`: `skipped`\n" in body and "needs the policy-file input" in log
    assert flow.gate("cloudwright", outputs) == 0


def test_discovery_keeps_a_configured_design_that_the_change_touches(flow):
    flow.pair(
        {"spec.yaml": design("with-controls")},
        {"spec.yaml": design("with-logging"), ".cloudwright/a.yaml": design()},
    )
    report, body = flow.write(discover_spec="true")[1:3]
    assert report["head_spec"] == "spec.yaml" and "- Introduced blockers: 1\n" in body


def test_discovery_does_not_hide_a_broken_design(flow):
    flow.pair(
        {".cloudwright/shop-spec.yaml": design(), "default.yaml": design()},
        {".cloudwright/shop-spec.yaml": "unfinished: [\n"},
        spec="default.yaml",
    )
    flow.refused(discover_spec="true")


def test_discovery_picks_the_changed_design_and_skips_broken_settings(flow):
    flow.pair(
        {".cloudwright/shop.json": json.dumps(yaml.safe_load(design())), "default.yaml": design()},
        {
            ".cloudwright/shop.json": json.dumps(yaml.safe_load(design("head-fresh"))),
            ".cloudwright/settings.yaml": "unfinished: [\n",
        },
        spec="default.yaml",
    )
    report, body = flow.write(discover_spec="true")[1:3]
    assert report["head_spec"] == ".cloudwright/shop.json" and "change USD +140.16" in body


@pytest.mark.parametrize("action", BOTH)
def test_a_manual_run_reviews_a_design_that_a_step_generated(flow, action):
    head = flow.commit({"readme.txt": "a"})
    (flow.workspace / "spec.yaml").write_text(design())
    flow.event = "workflow_dispatch"
    report, body = flow.write(action)[1:3]
    assert report["head_sha"] == head and report["review"]["cost"]["base"] is None
    assert "unknown → USD 575.59" in body


def test_a_manual_run_can_compare_with_a_local_base_file(flow):
    flow.commit({"spec.yaml": design("head-fresh")})
    (flow.workspace / "old.yaml").write_text(design())
    flow.event = "workflow_dispatch"
    report, body = flow.write("cloudwright", old_spec_file="old.yaml")[1:3]
    assert report["base_sha"] == "unavailable" and "change USD +140.16" in body
    (flow.workspace / "old.yaml").unlink()
    gone = flow.step("cloudwright", "Write the review report", {"old_spec_file": "old.yaml"})
    assert gone.returncode == 2 and "old.yaml is not in the workspace" in gone.stdout


def test_a_shallow_checkout_is_a_failure(flow, tmp_path):
    flow.pair({"spec.yaml": design()}, {"spec.yaml": design("head-fresh")})
    shallow = tmp_path / "shallow"
    flow.git("clone", "-q", "--depth", "1", f"file://{flow.workspace}", str(shallow))
    flow.workspace = shallow
    flow.env["GITHUB_WORKSPACE"] = str(shallow)
    flow.event = "push"
    assert "fetch-depth: 0" in flow.refused()


@pytest.mark.parametrize("action", BOTH)
def test_an_action_installs_the_named_release_and_nothing_else(flow, action):
    steps = yaml.safe_load((ACTIONS / action / "action.yml").read_text())["runs"]["steps"]
    install = next(step for step in steps if step["name"] == "Install Cloudwright")
    assert install["if"] == "inputs.cloudwright-version != ''"
    (flow.workspace.parent / "bin/python").write_text('#!/bin/sh\necho "$@"\n')
    (flow.workspace.parent / "bin/python").chmod(0o755)
    named = flow.step(action, "Install Cloudwright")
    assert named.stdout == "-I -m pip install --no-input cloudwright-ai[cli]==2.0.0\n"
    assert flow.step(action, "Install Cloudwright", {"cloudwright_version": "latest"}).returncode == 2


@pytest.mark.parametrize("action", BOTH)
def test_a_fork_gets_the_report_and_no_comment(action):
    definition = yaml.safe_load((ACTIONS / action / "action.yml").read_text())
    install, review, upload, post, result = definition["runs"]["steps"][1:]
    assert post["if"].split(" && ") == [
        "inputs.comment == 'true'",
        "github.event_name == 'pull_request'",
        "github.event.pull_request.head.repo.full_name == github.repository",
        "github.actor != 'dependabot[bot]'",
    ]
    assert "if" not in upload and upload["with"]["path"] == "${{ steps.review.outputs.report_path }}"
    assert upload["with"]["name"] == "${{ inputs.artifact-name }}" and review["id"] == "review"
    assert "if" not in result and result["env"] == {"CW_EXIT": "${{ steps.review.outputs.exit_code }}"}
    # The report script writes these names. The test of a run reads them.
    assert {name: output["value"] for name, output in definition["outputs"].items()} == {
        "comment-body": "${{ steps.review.outputs.comment_body_path }}",
        "report": "${{ steps.review.outputs.report_path }}",
        "cost-delta-monthly": "${{ steps.review.outputs.cost_delta_monthly }}",
        "exit-code": "${{ steps.review.outputs.exit_code }}",
    }


def test_the_preview_job_can_only_read(flow):
    workflow = yaml.safe_load((ROOT / publisher.WORKFLOW).read_text())
    assert workflow["name"] == "Cloudwright PR Preview"
    assert workflow["permissions"] == {"contents": "read", "pull-requests": "read"}
    assert "permissions" not in workflow["jobs"]["preview"]
