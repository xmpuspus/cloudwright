"""Properties that hold for every ArchSpec the exporters accept.

1. User text never changes the structure of a program, a D2 or Mermaid diagram, or a report.
2. A Pulumi program binds each top-level name once, and no resource takes a reserved name.
3. A Pulumi program compiles.
"""

from __future__ import annotations

import ast
import builtins
import html
import io
import itertools
import json
import keyword
import random
import re
import shutil
import subprocess
import sys
import time
import tokenize
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from html.parser import HTMLParser
from types import SimpleNamespace

import pytest
import yaml
from cloudwright.compliance import ComplianceFinding, ComplianceReport, render_markdown
from cloudwright.differ import Differ
from cloudwright.exporter import (
    c4,
    cloudformation,
    compliance_report,
    d2,
    export_spec,
    html_report,
    mermaid,
    presentation,
)
from cloudwright.exporter.diff_diagram import render_diff_d2
from cloudwright.exporter.pulumi import (
    aws_python,
    azure_python,
    gcp_python,
    project_files_python,
    project_files_ts,
    render_pulumi_python,
    render_pulumi_ts,
)
from cloudwright.exporter.terraform import aws, azure, databricks, gcp, render
from cloudwright.exporter.terraform.common import provider_block
from cloudwright.exporter.text import d2_id, d2_quoted, markdown_text
from cloudwright.registry import ServiceRegistry
from cloudwright.spec import (
    ArchSpec,
    Boundary,
    Component,
    ComponentCost,
    Connection,
    Constraints,
    CostEstimate,
    ValidationCheck,
    ValidationResult,
)

SEEDS = range(6)
PROVIDERS = ("aws", "azure", "gcp", "databricks")

_REGISTRY = ServiceRegistry()
_SUPPORTED = {"aws": aws_python.SUPPORTED, "azure": azure_python.SUPPORTED, "gcp": gcp_python.SUPPORTED}
_TERRAFORM = {"aws": aws, "azure": azure, "gcp": gcp, "databricks": databricks}
# The AWS Terraform renderer handles these, but they are not in its RESOURCES table.
_EXTRA = {"aws": {"kms", "cloudtrail", "guardduty", "kinesis", "ecr", "cloudwatch", "ebs", "codepipeline", "vpc"}}
SERVICES = {
    provider: sorted(
        {definition.service_key for definition in _REGISTRY.list_services(provider)}
        | _SUPPORTED.get(provider, set())
        | set(_TERRAFORM[provider].RESOURCES)
        | _EXTRA.get(provider, set())
        | {"legacy_storage"}
    )
    for provider in PROVIDERS
}

PYTHON_RESERVED = {
    *keyword.kwlist,
    "__debug__",
    "__builtins__",
    *"""
    pulumi aws gcp azure_native config db_username azure_config gcp_project gcp_region subnet vnet resource_group
    default_vpc default_subnets amazon_linux_ami lambda_role_arn eks_role_arn cloudfront_origin_domain trail_bucket
    task_definition_arn lambda_deployment_package
    """.split(),
}
# The names that a TypeScript header or preamble binds for the resources.
JS_SHARED = set(
    """
    pulumi aws gcp azure config dbUsername azureConfig gcpProject gcpRegion subnet vnet resourceGroup defaultVpc
    defaultSubnets amazonLinuxAmi lambdaRoleArn eksRoleArn cloudfrontOriginDomain trailBucket taskDefinitionArn
    lambdaDeploymentPackage
    """.split()
)
JS_RESERVED = JS_SHARED | {
    *"""
    arguments await break case catch class const continue debugger default delete do else enum eval export extends
    false finally for function if implements import in instanceof interface let new null package private protected
    public return static super switch this throw true try typeof var void while with yield
    """.split(),
    # A compiled CommonJS module owns these.
    "exports",
    "require",
    "module",
    "Object",
    "architectureName",
}

HOSTILE_IDS = sorted(
    PYTHON_RESERVED
    | JS_RESERVED
    | set(
        """
        a-b a_b a--b a__b web web_bucket webBucket web_cluster webCluster web_service webService web_nic webNic
        web_server webServer web_db webDb web_plan webPlan _cw_pulumi _cw_web azure-native undefined match
        __dirname __filename __importStar __importDefault __createBinding __setModuleDefault __name__ __file__
        """.split()
    )
)

HOSTILE_TEXT = (
    'x"\'\\`${a}%{b}\nresource "aws_iam_user" "owned" {}\n#',
    "x\u2028import os\u2029\x0b\x0c\x85pulumi = 1",
    "x\x00\x01\x1b\x7f\udc80",
    "coding: utf-7 +AAo-raise SystemExit",
    '\\"}); process.exit(1); //\r\n${process.env}',
    "x\rimport os\t$${a} $$$${b} %%{c}",
    "x\u202e\u2066y\ufffe\uffff\u061c\u200e\u200f",
    "x</td><img src=x onerror=alert(1)><script>alert(1)</script><!--",
    'x" {\n}\nadded: "y" {\n  icon: /etc/hosts\n}\nz: "',
)
NOT_NUMBERS = (*HOSTILE_TEXT, ["x"], {"x": 1}, float("inf"), float("nan"))


class UserDict(dict):
    """Answers every string lookup with user text and every other lookup with the default."""

    def __init__(self, text, entries=None):
        super().__init__(entries or {"_": None})
        self.text = text

    def get(self, key, default=None):
        if key in self:
            return self[key]
        return self.text() if isinstance(default, str) else default


class BadNumberDict(dict):
    """Answers ``bad_key`` with ``value`` and records each key that expects a number or a flag."""

    def __init__(self, value=None, bad_key=None):
        super().__init__({"_": None})
        self.value, self.bad_key, self.seen = value, bad_key, set()

    def get(self, key, default=None):
        if not isinstance(default, str):
            self.seen.add(key)
        return self.value if key == self.bad_key else default


def _build(parts, text=None):
    """An ArchSpec for ``parts``, a list of (provider, service, id). ``text`` supplies all user text."""
    user = text or (lambda: "x")
    components = [
        Component(id=identifier, service=service, provider=provider, label=user(), tier=3)
        for provider, service, identifier in parts
    ]
    spec = ArchSpec(name=user(), provider=parts[0][0], region=user(), components=components)
    if text:
        for number, component in enumerate(spec.components):
            # Fargate adds a block, so half of the components keep that launch type.
            component.config = UserDict(text, {"launch_type": "FARGATE"} if number % 2 else None)
        module = {
            "approved": True,
            "component_ids": [parts[0][2]],
            "terraform": {"source": text(), "version": text()},
        }
        spec.metadata = UserDict(
            text, {"gcp_project": text(), "gcp_region": text(), "modules": {"instances": {text(): module}}}
        )
    return spec


def _random_parts(seed, providers):
    rng = random.Random(seed)
    services = [(provider, service) for provider in providers for service in SERVICES[provider]]
    rng.shuffle(services)
    ids = rng.sample(HOSTILE_IDS + [f"c{number}" for number in range(len(services))], len(services))
    return [(provider, service, identifier) for (provider, service), identifier in zip(services, ids)]


def _cases():
    cases = [_random_parts(seed, [provider]) for seed in SEEDS for provider in PROVIDERS]
    cases += [_random_parts(seed, PROVIDERS) for seed in SEEDS]

    plain = {"aws": "vpc", "azure": "aks", "gcp": "cloud_storage"}
    derived = {"aws": ("s3", "ecs"), "azure": ("virtual_machines", "azure_sql", "azure_functions")}
    twins = [identifier for identifier in HOSTILE_IDS if identifier.startswith("web") and identifier != "web"]
    for provider, services in derived.items():
        for service in services:
            others = [(provider, plain[provider], identifier) for identifier in twins]
            cases.append([(provider, service, "web"), *others])
            cases.append([*others, (provider, service, "web")])

    for provider, service in [*plain.items(), ("aws", "ecs"), ("azure", "virtual_machines")]:
        cases.append([(provider, service, identifier) for identifier in HOSTILE_IDS])
    cases.append([(p, plain[p], identifier) for identifier in HOSTILE_IDS for p in ("aws", "azure", "gcp")])
    cases.append([("aws", "s3", "same"), ("aws", "s3", "same"), ("azure", "virtual_machines", "same")])
    cases.append([("AWS", "s3", "web"), ("AWS", "vpc", "web_bucket"), ("AWS", "vpc", "webBucket")])
    return cases


CASES = _cases()
RENDERERS = {"terraform": render, "pulumi-ts": render_pulumi_ts, "pulumi-python": render_pulumi_python}

_STRING = r'"(?:\\.|[^"\\\n])*"'
_CONTROL = re.compile(
    "[\x00-\x09\x0b-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069\ud800-\udfff]"
)


def _hostile(number):
    rng = random.Random(number)
    return lambda: rng.choice(HOSTILE_TEXT)


def _blank(source, target):
    """The program without the content of its string literals and comments."""
    if target == "pulumi-python":
        return [
            (token.type, "" if token.type in (tokenize.STRING, tokenize.COMMENT) else token.string)
            for token in tokenize.tokenize(io.BytesIO(source.encode(errors="replace")).readline)
            if token.type != tokenize.ENCODING
        ]
    comment = r"#[^\n]*" if target == "terraform" else "//[^\n\r\u2028\u2029]*"
    return re.sub(f"({_STRING})|{comment}", lambda match: '""' if match[1] else "comment", source).split("\n")


@pytest.mark.parametrize("target", RENDERERS)
def test_user_text_never_changes_program_structure(target):
    for number, parts in enumerate(CASES):
        hostile = RENDERERS[target](_build(parts, _hostile(number)))
        harmless = RENDERERS[target](_build(parts, lambda: "x"))

        assert not _CONTROL.findall(hostile), number
        assert _blank(hostile, target) == _blank(harmless, target), number
        if target == "terraform":
            for literal in re.findall(_STRING, re.sub(r"^\s*#.*", "", hostile, flags=re.MULTILINE)):
                assert not re.search(r"[$%]\{", re.sub(r"\$\$\{|%%\{", "", literal)), literal
            for header in re.findall(r"^resource .*", hostile, flags=re.MULTILINE):
                assert re.fullmatch(r'resource "\w+" "[\w-]+" \{', header), header
            for header in re.findall(r"^module .*", hostile, flags=re.MULTILINE):
                assert re.fullmatch(r'module "[a-z_]\w*" \{', header), header


def _diagram_spec(text):
    """A spec with every field that a diagram or a report shows. ``text`` supplies all user text."""

    def component(identifier, service, tier, **config):
        fields = {"provider": text(), "label": text(), "description": text()}
        return Component(id=identifier, service=service, tier=tier, config=config, **fields)

    return ArchSpec(
        name=text(),
        provider=text(),
        region=text(),
        components=[
            component("user", text(), 0),
            component("api", "ecs", 2, containers=[{"name": "job", "label": text()}]),
            component("db", "rds", 3, engine=text()),
        ],
        connections=[
            Connection(source="user", target="api", label=text(), protocol=text(), port=443),
            Connection(source="api", target="db", protocol=text()),
            Connection(source="db", target="user"),
        ],
        boundaries=[Boundary(id="net", kind="vpc", label=text(), component_ids=["api"])],
        cost_estimate=CostEstimate(
            monthly_total=1, breakdown=[ComponentCost(component_id=text(), service=text(), monthly=1, notes=text())]
        ),
    )


def _diff_diagram(spec):
    old = spec.model_copy(deep=True)
    old.components[1].service = f"{spec.name} before"
    old.components[1].config["size"] = f"{spec.name} before"
    # The removed connections start or end at a component that stays.
    old.components[2].id = old.connections[1].target = old.connections[2].source = "cache"
    old.cost_estimate.monthly_total = 5
    return render_diff_d2(old, spec, Differ().diff(old, spec))


D2_DIAGRAMS = {
    "d2": d2.render,
    "d2-tiers": partial(d2.render, show_boundaries=False),
    "c4-1": partial(c4.render, level=1),
    "c4-2": partial(c4.render, level=2),
    "c4-3": partial(c4.render, level=3),
    "diff": _diff_diagram,
}


@pytest.mark.parametrize("diagram", D2_DIAGRAMS)
def test_user_text_never_changes_d2_structure(diagram):
    harmless = _blank(D2_DIAGRAMS[diagram](_diagram_spec(lambda: "x")), "terraform")
    for number in range(60):
        spec = _diagram_spec(_hostile(number))
        source = D2_DIAGRAMS[diagram](spec)
        assert not _CONTROL.findall(source), number
        # C4 makes the id of the outer box from the spec name.
        box = rf"\b{re.sub(r'[^a-zA-Z0-9_]', '_', spec.name)}\b"
        assert [re.sub(box, "x", line) for line in _blank(source, "terraform")] == harmless, number
        for literal in re.findall(_STRING, re.sub(r"^#.*", "", source, flags=re.MULTILINE)):
            # D2 replaces "${name}" and refuses each other "$" without a backslash.
            assert "$" not in re.sub(r"\\.", "", literal), literal


@pytest.mark.parametrize("diagram", D2_DIAGRAMS)
@pytest.mark.parametrize("place", [0, 1, 2])
@pytest.mark.parametrize("word", ["link", "Icon", "_"])
def test_a_d2_keyword_never_names_a_node(diagram, word, place):
    def shape(name):
        spec = _diagram_spec(lambda: "x")
        spec.name = spec.components[place].id = spec.boundaries[0].id = name
        for connection in spec.connections:
            connection.source, connection.target = (
                name if end == ("user", "api", "db")[place] else end for end in (connection.source, connection.target)
            )
        return _blank(D2_DIAGRAMS[diagram](spec), "terraform")

    # C4 level 3 also makes "<id>_job", which is never a keyword.
    names = rf"\b(?:{d2_id(word)}\b|{word}(?=_job\b))"
    assert [re.sub(names, "plain", line) for line in shape(word)] == shape("plain")


def test_d2_ids_are_never_keywords_and_stay_apart():
    words = """
        3d animated annotation bold class classes constraint direction fill filled font height icon italic label layers
        layout left link multiple near opacity scenarios shadow shape steps stroke style tooltip top underline vars width
    """.split()
    ids = [d2_id(case + "_" * count) for word in words for case in (word, word.upper()) for count in range(3)]
    ids += [d2_id(name) for name in ("", "_", "__", "web", "web_")]
    assert len(set(ids)) == len(ids)
    assert not {"_", *words} & {name.lower() for name in ids}


@pytest.mark.parametrize("mark", ["\u061c", "\u200e", "\u200f"])
def test_a_direction_mark_adds_no_space_to_a_d2_label(mark):
    assert d2_quoted(f"\u05e9\u05dc{mark}\u05d5\u05dd (API){mark} v2") == '"\u05e9\u05dc\u05d5\u05dd (API) v2"'


def test_d2_labels_keep_joiners_and_line_breaks():
    assert d2_quoted("Developer \U0001f469\u200d\U0001f4bb\nمی\u200cخواهم") == (
        '"Developer \U0001f469\u200d\U0001f4bb\\nمی\u200cخواهم"'
    )


@pytest.mark.skipif(shutil.which("d2") is None, reason="d2 not installed")
def test_d2_compiles_each_diagram(tmp_path):
    sources = {}
    for name, render_diagram in (D2_DIAGRAMS | {"d2": partial(d2.render, show_icons=False)}).items():
        if name == "d2-tiers":
            render_diagram = partial(d2.render, show_boundaries=False, show_icons=False)
        for number in range(4):
            sources[f"{name}-{number}"] = render_diagram(_diagram_spec(_hostile(number)))
        keyword_spec = _diagram_spec(lambda: "x")
        keyword_spec.name = keyword_spec.components[0].id = keyword_spec.connections[0].source = "link"
        sources[f"{name}-keyword"] = render_diagram(keyword_spec)

    def compile_diagram(name):
        path = tmp_path / f"{name}.d2"
        path.write_text(sources[name], encoding="utf-8")
        result = subprocess.run(["d2", str(path)], capture_output=True, text=True, timeout=30)
        if result.returncode:
            # D2 draws a tooltip as plain text, but it refuses one with an unbalanced HTML tag.
            tooltip = name.startswith("diff") and "malformed Markdown" in result.stderr
            return None if tooltip else f"{name}: {result.stderr}"
        svg = path.with_suffix(".svg").read_text(encoding="utf-8")
        return f"{name}: a label became a link or an image" if re.search(r"<(?:a|image)\b", svg) else None

    with ThreadPoolExecutor(max_workers=4) as pool:
        failures = [failure for failure in pool.map(compile_diagram, sources) if failure]
    assert not failures, f"{len(failures)} of {len(sources)} failed\n{failures[0]}"


@pytest.mark.parametrize("report", [html_report.render, presentation.render_html])
def test_user_text_never_adds_an_html_tag(report):
    def tags(text):
        parser = HTMLParser()
        found = []
        parser.handle_starttag = lambda tag, attrs: found.append((tag, attrs))
        parser.feed(report(_diagram_spec(text)))
        return found

    harmless = tags(lambda: "x")
    assert ("table", []) in harmless
    for number in range(60):
        assert tags(_hostile(number)) == harmless, number


@pytest.mark.parametrize("target", RENDERERS)
def test_a_value_that_is_not_a_number_is_refused_or_never_reaches_the_program(target):
    def shape(source):
        return re.sub(r"\b(?:true|false)\b", "flag", str(_blank(source, target)), flags=re.IGNORECASE)

    compared = set()
    for provider in PROVIDERS:
        for service in SERVICES[provider]:
            spec = _build([(provider, service, "store")])
            harmless = spec.components[0].config = BadNumberDict()
            expected = shape(RENDERERS[target](spec))
            # One key at a time, so an error for one key cannot hide the next key.
            for key, value in itertools.product(sorted(harmless.seen), NOT_NUMBERS):
                spec.components[0].config = BadNumberDict(value, key)
                try:
                    source = RENDERERS[target](spec)
                except (OverflowError, TypeError, ValueError):
                    continue
                compared.add((provider, service, key))
                assert shape(source) == expected, (provider, service, key, value)
    assert compared


def test_terraform_declares_every_variable_and_lookup_that_it_uses():
    for number, parts in enumerate(CASES):
        source = render(_build(parts))
        variables = re.findall(r'^variable "(\w+)"', source, flags=re.MULTILINE)
        lookups = [f"{kind}.{name}" for kind, name in re.findall(r'^data "(\w+)" "(\w+)"', source, flags=re.MULTILINE)]
        # A resource can have the name "var" or "data", so a preceding dot is not a reference.
        assert set(re.findall(r"(?<![\w.])var\.(\w+)", source)) <= set(variables), number
        assert set(re.findall(r"(?<![\w.])data\.(\w+\.\w+)", source)) <= set(lookups), number


@pytest.mark.parametrize("name", [*HOSTILE_TEXT, "123", "true", "null", "- item", "a: b # c", "---"])
def test_user_text_never_changes_the_pulumi_project_files(name):
    spec = ArchSpec(name=name, provider="aws", region="us-east-1")
    package = json.loads(project_files_ts(spec)["package.json"])
    assert set(package) == {"name", "main", "devDependencies", "dependencies"}
    assert re.fullmatch(r"[a-z0-9.-]+", package["name"])
    for files, runtime in ((project_files_ts(spec), "nodejs"), (project_files_python(spec), "python")):
        manifest = yaml.safe_load(files["Pulumi.yaml"])
        assert manifest == {"name": package["name"], "runtime": runtime, "description": name}


def _bindings(source, typescript):
    if typescript:
        return re.findall(r"^(?:(?:export )?const|import \* as) (\S+)", source, flags=re.MULTILINE)
    names = []
    for node in ast.parse(source.encode(errors="replace")).body:
        if isinstance(node, ast.Import):
            names += [alias.asname or alias.name for alias in node.names]
        elif isinstance(node, ast.Assign):
            names += [target.id for target in node.targets]
    return names


@pytest.mark.parametrize("hostile", [False, True])
@pytest.mark.parametrize("target", ["pulumi-ts", "pulumi-python"])
def test_pulumi_binds_each_name_once_and_no_resource_takes_a_reserved_name(target, hostile):
    typescript = target == "pulumi-ts"
    marker, reserved = ("// Resources", JS_RESERVED) if typescript else ("# Resources", PYTHON_RESERVED)
    for number, parts in enumerate(CASES):
        spec = _build(parts, _hostile(number) if hostile else None)
        source = RENDERERS[target](spec)
        names = _bindings(source, typescript)

        assert sorted(names) == sorted(set(names)), number
        resources = source.split(f"\n{marker}\n")[1]
        resources = re.sub(r"^export const .*", "", resources, flags=re.MULTILINE)
        assert not reserved & set(_bindings(resources, typescript)), number
        # Node, tsc and Python bind names of this form.
        assert not [name for name in _bindings(resources, typescript) if name.startswith("__")], number
        if typescript:
            # A name before a colon is a property, not a reference.
            words = re.findall(r"(?<![\w.$])[a-zA-Z_]\w*\b(?!\s*:)", "\n".join(_blank(source, target)))
            assert JS_SHARED & set(words) <= set(names), number
        else:
            loaded = {
                node.id
                for node in ast.walk(ast.parse(source.encode(errors="replace")))
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
            }
            assert not loaded - set(names) - set(dir(builtins)), number


@pytest.mark.parametrize("hostile", [False, True])
def test_pulumi_python_program_compiles(hostile):
    for number, parts in enumerate(CASES):
        source = render_pulumi_python(_build(parts, _hostile(number) if hostile else None))
        # Bytes, so that an encoding declaration in a comment takes effect as it does for a file.
        code = compile(source.encode(errors="replace"), f"case{number}", "exec")
        assert "pulumi" in code.co_names, number


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_pulumi_typescript_program_passes_node_check(tmp_path):
    files = []
    for number, parts in enumerate(CASES):
        for name, text in (("hostile", _hostile(number)), ("plain", None)):
            path = tmp_path / f"{name}{number}.mjs"
            path.write_text(render_pulumi_ts(_build(parts, text)), encoding="utf-8", errors="replace")
            files.append(path)

    def check(path):
        result = subprocess.run(["node", "--check", str(path)], capture_output=True, text=True, timeout=30)
        return None if result.returncode == 0 else f"{path.name}: {result.stderr}"

    with ThreadPoolExecutor(max_workers=8) as pool:
        failures = [failure for failure in pool.map(check, files) if failure]
    assert not failures, f"{len(failures)} of {len(files)} failed\n{failures[0]}"


VM_PROVIDERS = {"aws": "ec2", "azure": "virtual_machines", "gcp": "compute_engine"}
# Above one, zero, and both next to a single instance.
REPLICA_COUNTS = ((2,), (0,), (3, 0, 1))
# Each of these ids equals a name that a replica of "web" can make.
REPLICA_TWINS = ["web", "web_replica", "web-replica", "web_nic", "web-replica-2", "web_nic_replica", "_cw_web_replica"]


def _replica_cases():
    cases = []
    for provider, service in VM_PROVIDERS.items():
        for identifiers in (HOSTILE_IDS, REPLICA_TWINS, REPLICA_TWINS[::-1]):
            cases.append([(provider, service, identifier) for identifier in identifiers])
    mixed = [
        (provider, service, identifier) for identifier in REPLICA_TWINS for provider, service in VM_PROVIDERS.items()
    ]
    return [*cases, mixed]


def _replica_spec(parts, counts, text=None):
    spec = _build(parts, text)
    for component, count in zip(spec.components, itertools.cycle(counts)):
        component.config["count"] = count
    return spec


@pytest.mark.parametrize("counts", REPLICA_COUNTS)
@pytest.mark.parametrize("target", RENDERERS)
def test_user_text_never_changes_a_program_with_replicas(target, counts):
    for number, parts in enumerate(_replica_cases()):
        hostile = RENDERERS[target](_replica_spec(parts, counts, _hostile(number)))
        harmless = RENDERERS[target](_replica_spec(parts, counts, lambda: "x"))

        assert not _CONTROL.findall(hostile), number
        assert _blank(hostile, target) == _blank(harmless, target), number


@pytest.mark.parametrize("counts", REPLICA_COUNTS)
@pytest.mark.parametrize("hostile", [False, True])
def test_pulumi_python_replicas_give_each_variable_its_own_name(hostile, counts):
    for number, parts in enumerate(_replica_cases()):
        source = render_pulumi_python(_replica_spec(parts, counts, _hostile(number) if hostile else None))
        data = source.encode(errors="replace")
        compile(data, f"case{number}", "exec")
        nodes = list(ast.walk(ast.parse(data)))
        imported = [
            alias.asname or alias.name for node in nodes if isinstance(node, ast.Import) for alias in node.names
        ]
        assigned = [target.id for node in nodes if isinstance(node, ast.Assign) for target in node.targets]
        names = imported + assigned
        loaded = {node.id for node in nodes if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)}

        assert sorted(names) == sorted(set(names)), number
        assert not loaded - set(names) - set(dir(builtins)), number


@pytest.mark.parametrize("counts", REPLICA_COUNTS)
def test_pulumi_typescript_replicas_give_each_variable_its_own_name(counts):
    for number, parts in enumerate(_replica_cases()):
        source = render_pulumi_ts(_replica_spec(parts, counts, _hostile(number)))
        names = re.findall(r"^ *(?:for \()?(?:export )?(?:const|let|import \* as) (\w+)", source, flags=re.MULTILINE)

        assert sorted(names) == sorted(set(names)), number
        assert not JS_RESERVED & set(names) - JS_SHARED - {"architectureName"}, number


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_pulumi_typescript_replicas_pass_node_check(tmp_path):
    for number, parts in enumerate(_replica_cases()):
        path = tmp_path / f"replicas{number}.mjs"
        source = render_pulumi_ts(_replica_spec(parts, (3, 0, 1), _hostile(number)))
        path.write_text(source, encoding="utf-8", errors="replace")
        result = subprocess.run(["node", "--check", str(path)], capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("counts", REPLICA_COUNTS)
def test_terraform_replicas_keep_one_block_header_and_one_count(counts):
    for number, parts in enumerate(_replica_cases()):
        source = render(_replica_spec(parts, counts, _hostile(number)))
        blocks = [block for block in source.split("\n\n") if block.startswith("resource ")]
        for block in blocks:
            assert re.match(r'resource "\w+" "[\w-]+" \{\n', block), number
            assert len(re.findall(r"^  count +=", block, flags=re.MULTILINE)) <= 1, number
            assert ("count.index" in block) <= bool(re.search(r"^  count +=", block, flags=re.MULTILINE)), number


@pytest.mark.parametrize("text", HOSTILE_TEXT)
def test_provider_block_returns_a_fixed_notice_for_an_unknown_provider(text):
    spec = ArchSpec(name=text, region=text, metadata={"gcp_project": text})

    assert provider_block(text, spec) == "# Unsupported provider"
    for provider in PROVIDERS:
        block = provider_block(provider, spec)
        assert not _CONTROL.findall(block)
        assert re.sub(_STRING, '""', block) == re.sub(
            _STRING, '""', provider_block(provider, ArchSpec(name="x", region="x", metadata={"gcp_project": "x"}))
        )


MERMAID_TEXT = (
    'x"] --> owned["y',
    '"`**bold**`"',
    "a|b| c -->|d| e",
    '#quot; &amp; <b>x</b> %%{init: {"theme": "forest"}}%% $$x$$',
    "end\n    subgraph owned\n    click db call alert()",
    "lifestyle: #1 fa:fa-car ~~s~~ __init__",
    "   ",
    "a direction TB b",
    "a direction\ufeffTB b",
)
MERMAID_WORDS = """
    end subgraph graph flowchart class classDef click style linkStyle default interpolate direction href call
    _self _blank _parent _top End
""".split()
# A node or a boundary: its id and then the bracket that opens its label.
_MERMAID_DECLARATION = re.compile(r'^\s*(?:subgraph )?(\w+)[\[({/]+"', flags=re.MULTILINE)


def _mermaid_shape(source):
    return re.sub(r'"[^"\n]*"', '""', source).split("\n")


def test_user_text_never_changes_mermaid_structure():
    harmless = _mermaid_shape(mermaid.render(_diagram_spec(lambda: "x")))
    for number in range(80):
        source = mermaid.render(_diagram_spec(partial(random.Random(number).choice, HOSTILE_TEXT + MERMAID_TEXT)))

        assert not _CONTROL.findall(source), number
        assert _mermaid_shape(source) == harmless, number
        for literal in re.findall(r'"([^"\n]*)"', source):
            assert not re.search(r"[<>&`\\$%*~]|#(?!\d+;)", literal.replace("<br/>", "")), literal


@pytest.mark.parametrize("place", [0, 1, 2])
@pytest.mark.parametrize("word", MERMAID_WORDS)
def test_a_mermaid_keyword_never_names_a_node(word, place):
    spec = _diagram_spec(lambda: "x")
    spec.components[place].id = spec.boundaries[0].id = word
    for connection in spec.connections:
        connection.source, connection.target = (
            word if end == ("user", "api", "db")[place] else end for end in (connection.source, connection.target)
        )

    declared = _MERMAID_DECLARATION.findall(mermaid.render(spec))
    assert not {name.lower() for name in MERMAID_WORDS} & {identifier.lower() for identifier in declared}
    assert len(set(declared)) == len(declared) == 4


@pytest.mark.parametrize("bounded", [False, True])
def test_mermaid_ids_are_used_once(bounded):
    ids = ["a-b", "a_b", "end", "end_", "tier_2", "net"]
    spec = ArchSpec(
        name="x",
        components=[Component(id=name, service="ec2", provider="aws", label=name) for name in ids],
        connections=[Connection(source=name, target="net") for name in ids],
        boundaries=[Boundary(id=name, kind="vpc", component_ids=[name]) for name in ("net", "a_b")] if bounded else [],
    )
    source = mermaid.render(spec)
    declared = _MERMAID_DECLARATION.findall(source)

    assert len(set(declared)) == len(declared) == len(ids) + (2 if bounded else 1)
    edges = re.findall(r"^    (\w+) --> (\w+)$", source, flags=re.MULTILINE)
    assert len({start for start, _ in edges}) == len(ids)
    assert {name for edge in edges for name in edge} <= set(declared)


def test_mermaid_keeps_plain_labels_and_joiners():
    spec = _diagram_spec(lambda: "x")
    spec.components[0].label = "Web (v2): \U0001f469\u200d\U0001f4bb\nمی\u200cخواهم"
    spec.components[1].label = "web_server: R&D"
    source = mermaid.render(spec)

    assert '"Web (v2): \U0001f469\u200d\U0001f4bb<br/>می\u200cخواهم"' in source
    assert '"web_server#58; R#38;D"' in source


def _mmdc(source, directory, name):
    path = directory / f"{name}.mmd"
    path.write_text(source, encoding="utf-8")
    svg = path.with_suffix(".svg")
    command = ["mmdc", "-q", "-i", str(path), "-o", str(svg)]
    result = subprocess.run(command, capture_output=True, text=True, timeout=90)
    if "Could not find Chrome" in result.stderr:
        pytest.skip("mmdc has no browser")
    assert result.returncode == 0, f"{name}: {result.stderr}\n{source}"
    return svg.read_text(encoding="utf-8")


@pytest.mark.skipif(shutil.which("mmdc") is None, reason="mmdc not installed")
def test_mmdc_draws_each_label_as_written(tmp_path):
    texts = [
        'x"] --> owned["y',
        "a|b #quot; & <b>x</b> $$x$$ %%{init}%% `c` \\n",
        "lifestyle: #1 fa:fa-car **b** __i__ ~~s~~",
        "- item",
        "a direction TB b",
        "a direction\ufeffTB b",
    ]
    # One service for each node shape.
    services = ["ec2", "rds", "lambda", "s3", "sqs", "cloudfront"]
    for number, text in enumerate(texts):
        components = [
            Component(id=f"c{place}", service=service, provider="aws", label=text)
            for place, service in enumerate(services)
        ]
        spec = ArchSpec(
            name="x",
            components=components,
            connections=[Connection(source="c0", target="c1", label=text)],
            boundaries=[Boundary(id="net", kind="vpc", label=text, component_ids=["c0"])],
        )
        svg = _mmdc(mermaid.render(spec), tmp_path, f"text{number}")
        found = re.findall(r'<span[^>]*class="(?:node|edge)Label[^"]*"[^>]*>(?:<p>)?(.*?)(?:</p>)?</span>', svg)
        labels = [html.unescape(label) for label in found]
        # The nodes, the boundary and the connection.
        assert labels.count(text) == len(services) + 2, labels


@pytest.mark.skipif(shutil.which("mmdc") is None, reason="mmdc not installed")
def test_mmdc_accepts_keyword_ids_and_empty_labels(tmp_path):
    spec = ArchSpec(
        name="x",
        components=[Component(id=word, service="ec2", provider="aws", label="") for word in MERMAID_WORDS],
        connections=[Connection(source=word, target="end") for word in MERMAID_WORDS],
        boundaries=[Boundary(id=word, kind="vpc", component_ids=[word]) for word in MERMAID_WORDS],
    )
    svg = _mmdc(mermaid.render(spec), tmp_path, "keywords")

    assert len(re.findall(r'id="[\w-]*flowchart-\w+-\d+"', svg)) == len(MERMAID_WORDS)


C4_TEXT = (*MERMAID_TEXT, "x) <br/> Rel(a, b", '"]["', "# head; end")
# An alias: the first argument of an element or a boundary.
_C4_DECLARATION = re.compile(
    r"^ +(?:System|System_Ext|Container|ContainerDb|Component|Container_Boundary)\((\w*),", re.M
)


def _c4_mermaid(spec, level):
    return c4.render(spec, level=level, output_format="mermaid")


def _c4_shape(source, name):
    box = re.sub(r"[^a-zA-Z0-9_]", "_", name)
    source = re.sub(r'"[^"\n]*"', '""', source)
    source = re.sub(r"^  title .*", "  title", source, flags=re.M)
    return re.sub(rf"\b{box}\b", "x", source).split("\n")


@pytest.mark.parametrize("level", [1, 2, 3])
def test_user_text_never_changes_c4_mermaid_structure(level):
    harmless = _c4_shape(_c4_mermaid(_diagram_spec(lambda: "x"), level), "x")
    for number in range(80):
        spec = _diagram_spec(partial(random.Random(number).choice, HOSTILE_TEXT + C4_TEXT))
        source = _c4_mermaid(spec, level)

        assert not _CONTROL.findall(source), number
        assert _c4_shape(source, spec.name) == harmless, number
        titles = re.findall(r"^  title (.*)", source, flags=re.M)
        for text in re.findall(r'"([^"\n]*)"', source) + titles:
            assert not re.search(r'["<>&%]|#(?!\d+;)|direction\s+(TB|BT|RL|LR)', text.replace("<br/>", "")), text
        assert ";" not in re.sub(r"#\d+;", "", titles[0]), number


@pytest.mark.parametrize("level", [1, 2, 3])
def test_c4_mermaid_aliases_are_used_once(level):
    ids = ["user", "a-b", "a_b", "system", "end", "api_job"]
    components = [Component(id=i, service="ec2", provider="aws", label=i, tier=2) for i in ids]
    components[0].tier = 0
    components.append(Component(id="api", service="ecs", provider="aws", label="api", config={"containers": ["job"]}))
    spec = ArchSpec(
        name="a_b",
        components=components,
        connections=[Connection(source="user", target=i) for i in [*ids[1:], "api"]],
    )
    source = _c4_mermaid(spec, level)
    declared = _C4_DECLARATION.findall(source)

    assert len(set(declared)) == len(declared)
    # Mermaid cannot draw a connection that ends on a boundary.
    elements = set(declared) - set(re.findall(r"Container_Boundary\((\w+),", source))
    assert {end for pair in re.findall(r"Rel\((\w+), (\w+),", source) for end in pair} <= elements


def test_c4_mermaid_keeps_plain_names():
    spec = ArchSpec(
        name="My Shop (v2): web_app",
        components=[
            Component(id="user", service="cloudfront", provider="aws", label="Web CDN", tier=0),
            Component(id="db", service="rds", provider="aws", label="Orders_DB", config={"engine": "postgres"}),
        ],
        connections=[Connection(source="user", target="db", protocol="HTTPS", port=443, label="read/write")],
    )

    assert _c4_mermaid(spec, 1).split("\n") == [
        "C4Context",
        "  title My Shop (v2): web_app - System Context",
        "",
        '  System_Ext(user, "Web CDN", "Cloudfront")',
        '  System(My_Shop__v2___web_app, "My Shop (v2): web_app", "Cloud architecture system")',
        "",
        '  Rel(user, My_Shop__v2___web_app, "read/write (HTTPS/443)")',
    ]
    assert '    ContainerDb(db, "Orders_DB", "Rds Postgres", "Orders_DB")' in _c4_mermaid(spec, 2)


@pytest.mark.skipif(shutil.which("mmdc") is None, reason="mmdc not installed")
@pytest.mark.parametrize("level", [1, 2, 3])
def test_mmdc_draws_each_c4_label_as_written(level, tmp_path):
    text = 'a "b" #1; <c> %% R&D x_y'
    spec = ArchSpec(
        name=text,
        components=[
            Component(id="user", service="cloudfront", provider="aws", label=text, tier=0),
            Component(id="api", service="ecs", provider="aws", label=text, config={"containers": [text]}),
            Component(id="db", service="rds", provider="aws", label=text, description="a direction TB b"),
        ],
        connections=[Connection(source="user", target="api", label=text), Connection(source="api", target="db")],
    )
    svg = _mmdc(_c4_mermaid(spec, level), tmp_path, f"c4-{level}")
    found = [html.unescape(re.sub("<[^>]+>", "", t)) for t in re.findall(r"<text[^>]*>(.*?)</text>", svg, re.S)]

    # The elements, the box or the boundaries, and the connection.
    assert found.count(text) >= {1: 3, 2: 4, 3: 6}[level], found
    assert f"{text} - {['System Context', 'Container Diagram', 'Component Diagram'][level - 1]}" in found
    assert level == 1 or "a direction TB b" in found


MARKDOWN_TEXT = (
    "**b** _i_ `c` ~~s~~ a|b",
    "[x](http://evil.example) ![i](file:///etc/passwd)",
    "x\n\n# Heading\n\n- item\n\n    code",
    "- item",
    "1. item",
    "---",
    "__init__ <http://evil.example> <img src=x onerror=alert(1)>",
)


def _report(text):
    spec = ArchSpec(
        name=text(),
        provider=text(),
        region=text(),
        components=[Component(id="__db__", service=text(), provider=text(), label=text())],
    )
    # "baa" makes the report name the service of each component.
    check = ValidationCheck(
        name=f"{text()} baa", category=text(), passed=False, severity=text(), detail=text(), recommendation=text()
    )
    return spec, ValidationResult(framework=text(), passed=False, score=0.5, checks=[check])


def test_user_text_never_changes_the_compliance_pdf(monkeypatch):
    pytest.importorskip("markdown2")
    pages = []
    page = SimpleNamespace(write_pdf=lambda path: None)
    monkeypatch.setitem(sys.modules, "weasyprint", SimpleNamespace(HTML=lambda string: pages.append(string) or page))

    def tags(text):
        compliance_report.render_pdf(*_report(lambda: text), "unused.pdf")
        parser = HTMLParser()
        found = []
        parser.handle_starttag = lambda tag, attrs: found.append((tag, attrs))
        parser.feed(pages[-1])
        return found

    harmless = tags("x")
    for text in (*HOSTILE_TEXT, *MARKDOWN_TEXT, "my_web_server"):
        assert tags(text) == harmless, text


@pytest.mark.parametrize("text", [*HOSTILE_TEXT, *MARKDOWN_TEXT])
def test_user_text_adds_no_markup_to_the_compliance_report(text):
    def shape(value):
        report = compliance_report.render(*_report(lambda: value))
        return report.count("\n"), re.findall(r"[<>`\[\]*]", report)

    assert shape(text) == shape("x")


@pytest.mark.parametrize("frameworks", [[], ["hipaa", "pci-dss", "soc2", "fedramp", "gdpr"]])
def test_user_text_adds_no_markup_to_the_compliance_export(frameworks):
    def shape(value):
        spec = _diagram_spec(lambda: value)
        for component in spec.components:
            component.config = {}
        spec.constraints = Constraints(compliance=[*frameworks, value])
        report = export_spec(spec, "compliance")
        return report.count("\n"), re.findall(r"[<>`\[\]*]", report)

    harmless = shape("x")
    for text in (*HOSTILE_TEXT, *MARKDOWN_TEXT):
        assert shape(text) == harmless, text


@pytest.mark.parametrize("seed", SEEDS)
def test_cloudformation_keeps_each_component(seed):
    rng = random.Random(seed)
    ids = ["orders_db", "orders-db", "Orders_DB", "ORDERS-db", "orders__db", "OrdersDb", "ordersdb", "orders_db2"]
    ids += ["_", "__"]
    rng.shuffle(ids)
    types = cloudformation._CFN_TYPES
    parts = [Component(id=i, service=rng.choice(sorted(types)), provider="aws", label=i) for i in ids]
    spec = ArchSpec(name="x", provider="aws", region="us-east-1", components=parts)
    resources = yaml.safe_load(cloudformation.render(spec))["Resources"]

    assert [resource["Type"] for resource in resources.values()] == [types[part.service] for part in parts]
    assert all(re.fullmatch(r"[A-Za-z0-9]+", key) for key in resources)


@pytest.mark.parametrize("text", [*HOSTILE_TEXT, *MARKDOWN_TEXT])
def test_user_text_adds_no_markup_to_the_control_report(text):
    def shape(value):
        finding = ComplianceFinding(
            severity="high", rule="r", component_id="db", message=value, remediation=value, source=value, category=None
        )
        spec = ArchSpec(name=value, provider=value, components=[])
        report = render_markdown(spec, ComplianceReport(passed=False, findings=[finding], scanner=value))
        # "&#96;" is how a mark is written, so its "#" is not a heading.
        return report.count("\n"), re.findall(r"[<>`\[\]*|]|(?<!&)#", report)

    assert shape(text) == shape("x")


def test_compliance_report_keeps_plain_names():
    report = compliance_report.render(*_report(lambda: "my_web_server (v2): R&D"))

    assert "# Compliance Report: my_web_server (v2): R&amp;D\n" in report
    assert "- `__db__`: service=my_web_server (v2): r&amp;d" in report


def test_an_invisible_mark_does_not_make_a_direction_command():
    spec = _diagram_spec(lambda: "a direction\ufeffTB b")

    for source in (mermaid.render(spec), _c4_mermaid(spec, 2)):
        assert "direction\ufeff" not in source


@pytest.mark.parametrize("start", ["1.", "1)", "123.", "123456789)"])
def test_a_report_text_that_starts_with_a_number_starts_no_list(start):
    assert markdown_text(f"{start} item") == f"{start[:-1]}&#{ord(start[-1])}; item"


def test_mermaid_ids_stay_fast_when_many_are_equal():
    start = time.monotonic()
    ids = mermaid._unique_ids(["a"] * 4000 + ["a_2"])

    assert time.monotonic() - start < 3
    assert ids[:3] == ["a", "a_2", "a_3"] and ids[-1] == "a_2_2" and len(set(ids)) == len(ids)


def test_render_pdf_hands_the_report_to_the_pdf_tools(monkeypatch, tmp_path):
    calls = {}

    def markdown(text, extras):
        calls["extras"] = extras
        return f"<p>{len(text)}</p>"

    def html_document(string):
        calls["html"] = string
        return SimpleNamespace(write_pdf=lambda path: calls.update(path=path))

    monkeypatch.setitem(sys.modules, "markdown2", SimpleNamespace(markdown=markdown))
    monkeypatch.setitem(sys.modules, "weasyprint", SimpleNamespace(HTML=html_document))
    spec, result = _report(lambda: "x")
    compliance_report.render_pdf(spec, result, str(tmp_path / "report.pdf"))

    assert "code-friendly" in calls["extras"]
    assert f"<body><p>{len(compliance_report.render(spec, result))}</p></body>" in calls["html"]
    assert calls["path"] == str(tmp_path / "report.pdf")
