"""Check the packaged canvas with a loopback-only browser fixture."""

import importlib.util
import json
import os
import sys
from functools import partial
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[4]
STATIC = ROOT / "packages/web/cloudwright_web/static"
ORIGIN = "http://127.0.0.1:19817"
OTHER = "http://127.0.0.1:19818"
SPEC = {
    "name": "Plan fixture",
    "version": 1,
    "provider": "aws",
    "region": "us-east-1",
    "components": [{"id": "web", "provider": "aws", "service": "ec2", "tier": 2, "label": "Web", "config": {}}],
    "connections": [],
}
DESCRIPTION = "Show a local plan fixture"
MODIFICATION = "Add a local backup"
UNSENDABLE = "The browser cannot send this key. Remove any emoji, line break or other unusual character."
UNSENDABLE_KEYS = ("fixture-\U0001f511", "fixture\x00key")
STOPPED_BY_EDIT = "The canvas changed, so this request stopped. Send it again if you still need it."
MODULE = {
    "id": "fixture-queue",
    "name": "Fixture queue",
    "provider": "aws",
    "category": "messaging",
    "approved": True,
    "naming": {"component_id_prefix": "jobs"},
    "required_tags": [],
    "terraform": {"version": "1.0.0"},
    "fragment": {
        "components": [
            {"id": "queue", "provider": "aws", "service": "sqs", "tier": 3, "label": "Job queue", "config": {}}
        ],
        "connections": [],
    },
}


def step(status, message, reason=None):
    return {"status": status, "message": message, "reason": reason, "seconds": 0.1}


def plan_body(validation, preview, initialization=None):
    return {
        "tool": "terraform",
        "available": True,
        "validated": validation["status"] == "passed",
        "plan_ran": preview["status"] == "passed",
        "ok": validation["status"] == "passed",
        "summary": None,
        "messages": [],
        "output_tail": "",
        "initialization": initialization,
        "validation": validation,
        "preview": preview,
    }


INITIALIZED = step("passed", "Providers are ready.")
VALID = step("passed", "The configuration is valid.")
INVALID = step("failed", "The configuration is invalid.")
NOT_REQUESTED = step("skipped", "No preview was requested.")
NEEDS_CREDENTIALS = step("blocked", "The preview needs provider credentials.", "missing_credentials")
PREVIEWED = step("passed", "The preview completed.")
NO_PREVIEW = step("unavailable", "This target has no preview.")
NEEDS_VALIDATION = step("blocked", "The preview needs a valid configuration.", "validation_failed")


def serve_static(route, path):
    file = (STATIC / (path.strip("/") or "index.html")).resolve()
    if not file.is_relative_to(STATIC) or not file.is_file():
        return route.abort()
    return route.fulfill(path=file)


def stream(route, spec):
    event = {"stage": "done", "spec": spec, "yaml": "name: Plan fixture"}
    return route.fulfill(content_type="text/event-stream", body=f"data: {json.dumps(event)}\n\n")


def open_panel(browser, key, *, storage_fails=False, protected_design=False, design_fallback=False):
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    page.set_default_timeout(8_000)
    if storage_fails:
        page.add_init_script("""
            sessionStorage.setItem("cloudwright-api-key", "");
            const write = Storage.prototype.setItem;
            Storage.prototype.setItem = function (key, value) {
                if (this === sessionStorage && key === "cloudwright-api-key") {
                    throw new DOMException("Fixture blocks session storage changes", "QuotaExceededError");
                }
                return write.call(this, key, value);
            };
        """)
    requests = []
    other_requests = []
    state = {"redirect": False, "key": key, "design_requests": [], "analysis_requests": []}

    def reply(route):
        request = route.request
        if request.url.startswith(OTHER + "/"):
            other_requests.append(True)
            return route.abort()
        if not request.url.startswith(ORIGIN + "/"):
            return route.abort()
        path = request.url[len(ORIGIN) :]
        if path in ("/api/design/stream", "/api/design", "/api/modify/stream", "/api/modify"):
            if protected_design:
                accepted = request.header_value("x-api-key") == state["key"]
                state["design_requests"].append((path, request.post_data_json, accepted))
                if not accepted:
                    return route.fulfill(status=401, json={"detail": "Invalid or missing API key"})
                if design_fallback and path.endswith("/stream"):
                    return route.fulfill(status=503, json={"detail": "Fixture stream unavailable"})
            if path.endswith("/stream"):
                return stream(route, SPEC)
            return route.fulfill(json={"spec": SPEC, "yaml": "name: Plan fixture"})
        if path in ("/api/cost", "/api/validate"):
            if protected_design:
                accepted = request.header_value("x-api-key") == state["key"]
                state["analysis_requests"].append((path, accepted))
                if not accepted:
                    return route.fulfill(status=401, json={"detail": "Invalid or missing API key"})
            return route.fulfill(json={"estimate": None} if path == "/api/cost" else {"results": []})
        if path == "/api/plan":
            data = request.post_data_json
            accepted = request.header_value("x-api-key") == state["key"]
            requests.append((data["target"], data["run_plan"], accepted))
            if not accepted:
                return route.fulfill(status=401, json={"detail": "Invalid or missing API key"})
            if state["redirect"]:
                return route.fulfill(status=302, headers={"Location": OTHER + "/redirect-fixture"})
            stage = {"status": "passed", "message": "Fixture passed"}
            preview = stage if data["run_plan"] else {"status": "skipped", "message": "Fixture skipped"}
            return route.fulfill(json={"initialization": None, "validation": stage, "preview": preview})
        if path.startswith("/api/"):
            return route.abort()
        return serve_static(route, path)

    page.route("**/*", reply)
    page.goto(ORIGIN)
    if not protected_design:
        prompt = page.get_by_label("Describe your architecture")
        prompt.fill(DESCRIPTION)
        prompt.press("Enter")
        page.locator("#tab-plan").click()
    return page, requests, other_requests, state


class Canvas:
    """A page on the fixture server that can hold a response back until the check releases it."""

    def __init__(self, browser):
        self.hold = set()
        self.held = {}
        self.sent = []
        self.errors = []
        self.key = None
        self.modified = None
        self.stream_fails = False
        self.plan = None
        self.plan_status = 200
        self.page = browser.new_page(viewport={"width": 1280, "height": 900})
        self.page.set_default_timeout(8_000)
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.page.route("**/*", self.reply)
        self.page.goto(ORIGIN)

    def reply(self, route):
        url = route.request.url
        if not url.startswith(ORIGIN + "/"):
            return route.abort()
        path = url[len(ORIGIN) :]
        if not path.startswith("/api/"):
            return serve_static(route, path)
        path = path.partition("?")[0]
        body = route.request.post_data_json
        self.sent.append((path, body))
        if path in self.hold:
            self.hold.remove(path)
            self.held[path] = route
            return None
        if self.key and route.request.header_value("x-api-key") != self.key:
            return route.fulfill(status=401, json={"detail": "Invalid or missing API key"})
        if path == "/api/design/stream":
            return stream(route, SPEC)
        if path == "/api/modify/stream":
            if self.stream_fails:
                return route.fulfill(status=503, json={"detail": "Fixture stream unavailable"})
            return stream(route, self.modified or body["spec"])
        if path == "/api/modify":
            return route.fulfill(json={"spec": self.modified or body["spec"], "yaml": "name: Plan fixture"})
        if path == "/api/plan":
            return route.fulfill(status=self.plan_status, json=self.plan)
        if path == "/api/cost":
            return route.fulfill(json={"estimate": None})
        if path == "/api/validate":
            return route.fulfill(json={"results": []})
        if path == "/api/catalog/services":
            return route.fulfill(json={"services": []})
        if path == "/api/modules":
            return route.fulfill(json={"modules": [MODULE]})
        if path == f"/api/modules/{MODULE['id']}":
            return route.fulfill(json={"module": MODULE})
        return route.fulfill(status=503, json={"detail": "Fixture stop"})

    def design(self):
        self.say(DESCRIPTION)
        self.page.get_by_text("Designed", exact=False).wait_for()
        return self

    def say(self, text):
        prompt = self.page.get_by_label("Describe your architecture")
        prompt.fill(text)
        prompt.press("Enter")

    def wait_for_held(self, path):
        for _ in range(160):
            if path in self.held:
                return self.held.pop(path)
            self.page.wait_for_timeout(50)
        raise AssertionError(f"The page never requested {path}")

    def settle(self):
        # Each caller asserts that nothing changed, so a late response needs time to land first.
        self.page.wait_for_timeout(600)

    def relabel(self, label):
        self.page.locator('.react-flow__node[data-id="web"]').click()
        drawer = self.page.get_by_role("complementary", name="Edit ")
        drawer.get_by_label("Label", exact=True).fill(label)
        drawer.get_by_role("button", name="Apply", exact=True).click()
        self.node(label).wait_for()

    def node(self, label):
        return self.page.locator(".react-flow__node").get_by_text(label, exact=True)

    def paths(self, *names):
        return [path for path, _ in self.sent if path in names]


def renamed(label):
    return {**SPEC, "components": [{**SPEC["components"][0], "label": label}]}


def check_late_401_after_edit(browser):
    canvas = Canvas(browser).design()
    canvas.hold.add("/api/modify/stream")
    canvas.say(MODIFICATION)
    late = canvas.wait_for_held("/api/modify/stream")
    canvas.relabel("New local label")
    late.fulfill(status=401, json={"detail": "Invalid or missing API key"})
    canvas.settle()
    assert canvas.page.get_by_label("Server API key").count() == 0, "a late 401 opened the retry form"
    assert canvas.node("New local label").count() == 1
    assert canvas.page.get_by_text(STOPPED_BY_EDIT, exact=True).count() == 1
    assert canvas.page.get_by_label("Describe your architecture").is_enabled()


def check_late_result_after_edit(browser):
    canvas = Canvas(browser).design()
    canvas.hold.add("/api/modify/stream")
    canvas.say(MODIFICATION)
    late = canvas.wait_for_held("/api/modify/stream")
    canvas.relabel("New local label")
    stream(late, renamed("Server label"))
    canvas.settle()
    assert canvas.node("Server label").count() == 0, "a late result replaced the edited canvas"
    assert canvas.node("New local label").count() == 1
    assert canvas.page.get_by_text("Modified", exact=False).count() == 0


def check_dragged_node_keeps_the_request(browser):
    canvas = Canvas(browser).design()
    canvas.hold.add("/api/modify/stream")
    canvas.say(MODIFICATION)
    late = canvas.wait_for_held("/api/modify/stream")
    node = canvas.page.locator('.react-flow__node[data-id="web"]')
    before = node.bounding_box()
    canvas.page.mouse.move(before["x"] + 20, before["y"] + 20)
    canvas.page.mouse.down()
    canvas.page.mouse.move(before["x"] + 140, before["y"] + 100, steps=8)
    canvas.page.mouse.up()
    canvas.settle()
    after = node.bounding_box()
    assert (round(after["x"] - before["x"]), round(after["y"] - before["y"])) != (0, 0), "the drag moved nothing"
    assert canvas.page.get_by_text(STOPPED_BY_EDIT, exact=True).count() == 0, "a drag stopped the request"
    stream(late, renamed("Server label"))
    canvas.page.get_by_text("Modified", exact=False).wait_for()
    assert canvas.node("Server label").count() == 1


def check_late_result_after_new(browser):
    canvas = Canvas(browser).design()
    canvas.hold.add("/api/modify/stream")
    canvas.say(MODIFICATION)
    late = canvas.wait_for_held("/api/modify/stream")
    canvas.page.get_by_role("button", name="New", exact=True).click()
    canvas.page.get_by_role("button", name="Discard and start fresh", exact=True).click()
    stream(late, renamed("Server label"))
    canvas.settle()
    assert canvas.page.locator(".react-flow__node").count() == 0, "a late result refilled a discarded session"
    assert canvas.page.get_by_test_id("msg-assistant").count() == 0
    canvas.design()


def check_late_fallback_cost_after_edit(browser):
    canvas = Canvas(browser).design()
    canvas.stream_fails = True
    canvas.modified = renamed("Server label")
    canvas.hold.add("/api/cost")
    canvas.say(MODIFICATION)
    late = canvas.wait_for_held("/api/cost")
    # The fallback prices before it draws, so the canvas still shows the old spec here.
    canvas.relabel("New local label")
    late.fulfill(json={"estimate": None})
    canvas.settle()
    assert canvas.node("Server label").count() == 0, "a late fallback result replaced the edited canvas"
    assert canvas.node("New local label").count() == 1


def check_late_edit_cost_after_modification(browser):
    canvas = Canvas(browser).design()
    canvas.hold.add("/api/cost")
    canvas.relabel("New local label")
    late = canvas.wait_for_held("/api/cost")
    canvas.modified = renamed("Server label")
    canvas.say(MODIFICATION)
    canvas.page.get_by_text("Modified", exact=False).wait_for()
    late.fulfill(json={"estimate": None})
    canvas.settle()
    assert canvas.node("Server label").count() == 1, "a late estimate restored an older canvas"


def check_retry_uses_edited_spec(browser):
    canvas = Canvas(browser).design()
    canvas.key = "fixture-retry-key"
    canvas.say(MODIFICATION)
    field = canvas.page.get_by_label("Server API key")
    field.wait_for()
    canvas.relabel("New local label")
    assert canvas.paths("/api/modify/stream", "/api/modify") == ["/api/modify/stream"]
    field.fill(canvas.key)
    canvas.page.get_by_role("button", name="Retry modification", exact=True).click()
    canvas.page.get_by_text("Modified", exact=False).wait_for()
    body = [body for path, body in canvas.sent if path == "/api/modify/stream"][-1]
    # The edit drawer adds an empty description to the component it saves.
    edited = renamed("New local label")
    edited["components"][0]["description"] = ""
    assert body == {"spec": edited, "instruction": MODIFICATION}, body
    assert canvas.node("New local label").count() == 1


def check_late_module_insert_keeps_edit(browser):
    canvas = Canvas(browser).design()
    page = canvas.page
    page.get_by_role("button", name="Add Resource").click()
    page.get_by_role("tab", name="modules").click()
    canvas.hold.add(f"/api/modules/{MODULE['id']}")
    page.get_by_role("button", name="Fixture queue").click()
    late = canvas.wait_for_held(f"/api/modules/{MODULE['id']}")
    page.get_by_role("button", name="Close catalog").click()
    canvas.relabel("New local label")
    late.fulfill(json={"module": MODULE})
    canvas.node("Job queue").wait_for()
    assert canvas.node("New local label").count() == 1, "a late module insert undid the canvas edit"


def check_unsendable_key(canvas, field, submit):
    before = len(canvas.sent)
    for key in UNSENDABLE_KEYS:
        field.fill(key)
        canvas.page.get_by_role("button", name=submit, exact=True).click()
        canvas.page.get_by_text(UNSENDABLE, exact=True).wait_for()
        assert field.is_visible()
        assert canvas.page.evaluate("() => sessionStorage.getItem('cloudwright-api-key')") is None
        assert len(canvas.sent) == before


def check_unsendable_design_key(browser):
    canvas = Canvas(browser)
    canvas.key = "fixture-design-key"
    canvas.say(DESCRIPTION)
    field = canvas.page.get_by_label("Server API key")
    field.wait_for()
    check_unsendable_key(canvas, field, "Retry design")
    field.fill(canvas.key)
    canvas.page.get_by_role("button", name="Retry design", exact=True).click()
    canvas.page.get_by_text("Designed", exact=False).wait_for()
    assert not canvas.errors, canvas.errors


def check_unsendable_plan_key(browser):
    canvas = Canvas(browser).design()
    canvas.key = "fixture-plan-key"
    canvas.plan = plan_body(VALID, NOT_REQUESTED)
    canvas.page.locator("#tab-plan").click()
    canvas.page.get_by_role("button", name="Validate configuration", exact=True).click()
    field = canvas.page.get_by_label("Server API key")
    field.wait_for()
    check_unsendable_key(canvas, field, "Retry validation")
    field.fill(canvas.key)
    canvas.page.get_by_role("button", name="Retry validation", exact=True).click()
    canvas.page.get_by_text("Validation passed", exact=True).wait_for()
    assert canvas.page.get_by_text(UNSENDABLE, exact=True).count() == 0


def check_unsendable_migration_key(browser):
    canvas = Canvas(browser)
    canvas.key = "fixture-migration-key"
    canvas.page.locator("#tab-migration").click()
    canvas.page.get_by_role("button", name="Run PH telco proof project", exact=True).click()
    field = canvas.page.get_by_label("Server API key")
    field.wait_for()
    check_unsendable_key(canvas, field, "Save and retry")
    field.fill(canvas.key)
    canvas.page.get_by_role("button", name="Save and retry", exact=True).click()
    canvas.page.get_by_text("Fixture stop", exact=True).wait_for()
    assert canvas.page.get_by_text(UNSENDABLE, exact=True).count() == 0


def open_plan(browser, body, status=200):
    canvas = Canvas(browser).design()
    canvas.plan = body
    canvas.plan_status = status
    canvas.page.locator("#tab-plan").click()
    return canvas


def check_plan_rows(browser, validation, preview):
    canvas = open_plan(browser, plan_body(validation, preview, INITIALIZED))
    canvas.page.get_by_role("button", name="Run preview", exact=True).click()
    rows = canvas.page.locator("#panel-plan dl > div")
    rows.first.wait_for()
    shown = [(row.locator("dt").inner_text(), row.locator("dd").inner_text()) for row in rows.all()]
    assert shown == [
        (f"Initialization {INITIALIZED['status']}", INITIALIZED["message"]),
        (f"Validation {validation['status']}", validation["message"]),
        (f"Preview {preview['status']}", preview["message"]),
    ], shown


def check_plan_without_steps(browser):
    body = plan_body(VALID, PREVIEWED)
    for name in ("initialization", "validation", "preview"):
        del body[name]
    body["messages"] = ["terraform validate: configuration is valid."]
    canvas = open_plan(browser, body)
    canvas.page.get_by_role("button", name="Run preview", exact=True).click()
    panel = canvas.page.locator("#panel-plan")
    panel.get_by_text("This server did not report check steps.", exact=True).wait_for()
    panel.get_by_text(body["messages"][0], exact=True).wait_for()
    assert panel.locator("dt").count() == 0
    assert not canvas.errors, canvas.errors


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"scripts/{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check_capture(browser, script, function, body, status=200, error=None):
    capture = getattr(load_script(script), function)
    canvas = open_plan(browser, body, status)
    try:
        capture(canvas.page)
    except RuntimeError as raised:
        assert error and error in str(raised), str(raised)
    else:
        assert error is None, f"{function} accepted a response that must fail with: {error}"


def retry_stage(page, key, action, retry, outcome, screenshot=None):
    page.get_by_role("button", name=action, exact=True).click()
    page.get_by_role("alert").get_by_text("This server requires its API key.").wait_for()
    field = page.get_by_label("Server API key")
    field.wait_for()
    assert field.evaluate("(element) => element === document.activeElement")
    if screenshot:
        page.locator("#panel-plan").screenshot(path=screenshot)
    field.fill(key)
    page.get_by_role("button", name=retry, exact=True).click()
    page.get_by_text(outcome, exact=True).wait_for()
    assert page.get_by_label("Server API key").count() == 0


def enter_design_key(page, key, action):
    page.get_by_role("alert").get_by_text("This server requires its API key.").wait_for()
    field = page.get_by_label("Server API key")
    assert field.get_attribute("type") == "password"
    assert field.evaluate("(element) => element === document.activeElement")
    field.fill(key)
    page.get_by_role("button", name=action, exact=True).click()
    field.wait_for(state="hidden")


def check_protected_design(browser, key, *, fallback):
    page, requests, _, state = open_panel(browser, key, protected_design=True, design_fallback=fallback)
    assert page.evaluate("() => sessionStorage.getItem('cloudwright-api-key') === null")
    prompt = page.get_by_label("Describe your architecture")
    prompt.fill(DESCRIPTION)
    prompt.press("Enter")
    page.get_by_label("Server API key").wait_for()
    design_body = {"description": DESCRIPTION}
    assert state["design_requests"] == [("/api/design/stream", design_body, False)]
    enter_design_key(page, key, "Retry design")
    page.get_by_text("Designed", exact=False).wait_for()
    assert page.get_by_test_id("msg-user").all_text_contents() == [DESCRIPTION]
    expected = [("/api/design/stream", design_body, False), ("/api/design/stream", design_body, True)]
    if fallback:
        expected.append(("/api/design", design_body, True))
    assert state["design_requests"] == expected

    page.locator("#tab-plan").click()
    page.get_by_role("button", name="Validate configuration", exact=True).click()
    page.get_by_text("Preview skipped", exact=True).wait_for()
    assert requests == [("terraform", False, True)]
    expected_analysis = [("/api/cost", True), ("/api/validate", True)] if fallback else []
    assert sorted(state["analysis_requests"]) == expected_analysis

    replacement_key = key + "-rotated"
    state["key"] = replacement_key
    prompt.fill(MODIFICATION)
    prompt.press("Enter")
    page.get_by_label("Server API key").wait_for()
    modify_body = {"spec": SPEC, "instruction": MODIFICATION}
    expected.append(("/api/modify/stream", modify_body, False))
    assert state["design_requests"] == expected
    enter_design_key(page, replacement_key, "Retry modification")
    page.get_by_text("Modified", exact=False).wait_for()
    expected.append(("/api/modify/stream", modify_body, True))
    if fallback:
        expected.append(("/api/modify", modify_body, True))
    assert state["design_requests"] == expected
    assert sorted(state["analysis_requests"]) == sorted(expected_analysis * 2)
    assert page.get_by_test_id("msg-user").all_text_contents() == [DESCRIPTION, MODIFICATION]
    assert page.evaluate("key => sessionStorage.getItem('cloudwright-api-key') === key", replacement_key)


def check_stage_retry(browser, key, action, retry, outcome, run_plan):
    page, requests, redirect_requests, state = open_panel(browser, key)
    screenshot = os.environ.get("CLOUDWRIGHT_PREVIEW_AUTH_SCREENSHOT") if not run_plan else None
    retry_stage(page, key, action, retry, outcome, screenshot)
    assert requests == [("terraform", run_plan, False), ("terraform", run_plan, True)]
    assert page.evaluate("key => sessionStorage.getItem('cloudwright-api-key') === key", key)
    assert page.evaluate("() => localStorage.getItem('cloudwright-api-key') === null")
    state["redirect"] = True
    page.get_by_role("button", name=action, exact=True).click()
    page.get_by_role("alert").wait_for()
    assert len(requests) == 3 and requests[-1] == ("terraform", run_plan, True) and not redirect_requests


def check_target_change(browser, key):
    page, requests, _, _ = open_panel(browser, key)
    page.get_by_role("button", name="Validate configuration", exact=True).click()
    page.get_by_role("button", name="Retry validation", exact=True).wait_for()
    page.get_by_role("button", name="Pulumi (Python)", exact=True).click()
    page.get_by_label("Server API key").wait_for(state="hidden")
    retry_stage(page, key, "Run preview", "Retry preview", "Preview passed")
    assert requests == [("terraform", False, False), ("pulumi-python", True, False), ("pulumi-python", True, True)]


def check_blocked_storage(browser, key):
    page, requests, _, _ = open_panel(browser, key, storage_fails=True)
    retry_stage(page, key, "Validate configuration", "Retry validation", "Preview skipped")
    page.get_by_role("button", name="Run preview", exact=True).click()
    page.get_by_text("Preview passed", exact=True).wait_for()
    assert requests == [("terraform", False, False), ("terraform", False, True), ("terraform", True, True)]


def check_open_server(browser):
    page, requests, _, _ = open_panel(browser, None)
    page.get_by_role("button", name="Validate configuration", exact=True).click()
    page.get_by_text("Preview skipped", exact=True).wait_for()
    page.get_by_role("button", name="Run preview", exact=True).click()
    page.get_by_text("Preview passed", exact=True).wait_for()
    assert requests == [("terraform", False, True), ("terraform", True, True)]


def cases(browser, key):
    yield (
        "validation key retry",
        partial(
            check_stage_retry, browser, key, "Validate configuration", "Retry validation", "Preview skipped", False
        ),
    )
    yield (
        "preview key retry",
        partial(check_stage_retry, browser, key, "Run preview", "Retry preview", "Preview passed", True),
    )
    yield "target change drops the retry", partial(check_target_change, browser, key)
    yield "blocked session storage", partial(check_blocked_storage, browser, key)
    yield "open server", partial(check_open_server, browser)
    yield "protected design and modification", partial(check_protected_design, browser, key, fallback=False)
    yield "protected fallback", partial(check_protected_design, browser, key, fallback=True)
    for check in (
        check_late_401_after_edit,
        check_late_result_after_edit,
        check_late_result_after_new,
        check_dragged_node_keeps_the_request,
        check_late_fallback_cost_after_edit,
        check_late_edit_cost_after_modification,
        check_retry_uses_edited_spec,
        check_late_module_insert_keeps_edit,
        check_unsendable_design_key,
        check_unsendable_plan_key,
        check_unsendable_migration_key,
    ):
        yield check.__name__.removeprefix("check_").replace("_", " "), partial(check, browser)

    for name, validation, preview in (
        ("preview blocked for credentials", VALID, NEEDS_CREDENTIALS),
        ("preview passed", VALID, PREVIEWED),
        ("validation failed", INVALID, NEEDS_VALIDATION),
        ("preview unavailable", VALID, NO_PREVIEW),
    ):
        yield f"rows: {name}", partial(check_plan_rows, browser, validation, preview)
    yield "rows: response without steps", partial(check_plan_without_steps, browser)

    error = {"detail": "Fixture plan failure"}
    for script, function, passing, stage in (
        ("record_controls_demo", "capture_validation", plan_body(VALID, NOT_REQUESTED), "validation"),
        ("ui_screenshots", "capture_preview", plan_body(VALID, PREVIEWED), "preview"),
    ):
        check = partial(check_capture, browser, script, function)
        yield f"{function}: success", partial(check, passing)
        yield f"{function}: API error", partial(check, error, 500, f"Plan API error during {stage}")
        yield (
            f"{function}: failed validation",
            partial(check, plan_body(INVALID, NEEDS_VALIDATION), error="Validation failed"),
        )


def main():
    fixture_key = os.environ["CLOUDWRIGHT_PREVIEW_FIXTURE_API_KEY"]
    failed = []
    total = 0
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(args=["--disable-background-networking"])
        for name, check in cases(browser, fixture_key):
            total += 1
            try:
                check()
                print(f"PASS {name}", flush=True)
            except Exception as error:
                failed.append(name)
                print(f"FAIL {name}: {type(error).__name__}: {str(error).partition(chr(10))[0]}", flush=True)
            finally:
                for context in browser.contexts:
                    context.close()
        browser.close()
    print(f"{total - len(failed)} of {total} canvas checks passed.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
