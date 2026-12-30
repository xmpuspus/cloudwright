"""Check the packaged canvas with a loopback-only browser fixture."""

import importlib.util
import json
import os
import subprocess
import sys
from functools import partial
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[4]
STATIC = ROOT / "packages/web/cloudwright_web/static"
ORIGIN = "http://127.0.0.1:19817"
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
UNSENDABLE = "The browser cannot send this key. Remove any emoji or other unusual character."
UNSENDABLE_KEYS = ("fixture-\U0001f511", "fixture\x00key")
STOPPED_BY_EDIT = "The canvas changed, so this request stopped. Send it again if you still need it."
CLOSED_EARLY = "The connection closed before the design was ready. Send the request again if you still need it."
# Hands the page a stream that breaks off, or stays open, after the bytes that the fixture server sent.
CUT_STREAM = """
const send = window.fetch;
window.fetch = async (input, init) => {
    const response = await send(input, init);
    const cut = window.fixtureCut;
    if (!cut || !String(input).endsWith("/stream") || !response.ok) return response;
    if (cut === "unsupported") return new Response(null);
    const chunk = new Uint8Array(await response.arrayBuffer());
    let delivered = false;
    return new Response(new ReadableStream({
        start(controller) {
            init.signal.addEventListener("abort", () => controller.error(new DOMException("Aborted", "AbortError")));
        },
        pull(controller) {
            if (!delivered) {
                delivered = true;
                controller.enqueue(chunk);
            } else if (cut === "drop") {
                controller.error(new TypeError("network error"));
            } else {
                return new Promise(() => {});
            }
        },
    }));
};
"""
STOPPED_AFTER_DESIGN = "Stopped. The new design is on the canvas."
EDITED_AFTER_DESIGN = "The canvas changed, so this request stopped. The new design is already on the canvas."
KEY_REQUIRED = "This server requires its API key."
KEY_REJECTED = "The server rejected this key."
# Lets a check send a stream one event at a time.
FED_STREAM = """
const send = window.fetch;
window.fetch = async (input, init) => {
    if (!window.fixtureFed || !String(input).endsWith("/stream")) return send(input, init);
    return new Response(new ReadableStream({
        start(controller) {
            window.fixturePush = (event) => controller.enqueue(
                new TextEncoder().encode(`data: ${JSON.stringify(event)}\\n\\n`));
            window.fixtureClose = () => controller.close();
        },
    }));
};
"""
# Answers one stream request with the real route, on a host that has no model key.
NO_PROVIDER = """
import sys
from fastapi.testclient import TestClient
from cloudwright_web.app import app
response = TestClient(app, raise_server_exceptions=False).post(
    sys.argv[1], content=sys.argv[2], headers={"Content-Type": "application/json"}
)
assert response.status_code == 200, response.status_code
sys.stdout.write(response.text)
"""
SAVED_KEY = "fixture-saved-key"
RECORD_FETCHES = f"""
sessionStorage.setItem("cloudwright-api-key", "{SAVED_KEY}");
window.fixtureFetches = [];
const send = window.fetch;
window.fetch = (input, init = {{}}) => {{
    const key = new Headers(init.headers).get("X-API-Key");
    // The health probe is public. It carries no key.
    if (String(input) !== "/api/health") {{
        window.fixtureFetches.push([String(input).split("?")[0], key, init.redirect ?? null]);
    }}
    return send(input, init);
}};
"""
KEYED_PATHS = {
    "/api/design/stream",
    "/api/modify/stream",
    "/api/modify",
    "/api/cost",
    "/api/validate",
    "/api/compliance",
    "/api/plan",
    "/api/review",
    "/api/export",
    "/api/download",
    "/api/diagram",
    "/api/catalog/services",
    "/api/modules",
    "/api/modules/fixture-queue",
    "/api/canvas/validate",
    "/api/migration/demo",
    "/api/migration/packs",
}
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


def events(route, *sent):
    body = "".join(f"data: {json.dumps(event)}\n\n" for event in sent)
    return route.fulfill(content_type="text/event-stream", body=body)


def stream(route, spec):
    return events(route, {"stage": "done", "spec": spec, "yaml": "name: Plan fixture"})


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
    state = {"key": key, "design_requests": [], "analysis_requests": []}

    def reply(route):
        request = route.request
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
        # The end of the turn opens the diagram, so an earlier tab click does not last.
        page.get_by_text("Designed", exact=False).wait_for()
        page.locator("#tab-plan").click()
    return page, requests, state


class Canvas:
    """A page on the fixture server that can hold a response back until the check releases it."""

    def __init__(self, browser, script=None, health=None, viewport=None):
        self.hold = set()
        self.held = {}
        self.sent = []
        self.keys = []
        self.errors = []
        self.key = None
        self.modified = None
        self.events = None
        self.stream_fails = False
        self.stream_status = None
        self.price = None
        self.results = []
        self.plan = None
        self.plan_status = 200
        self.health = health
        self.spec = None
        self.price_status = 200
        self.review = None
        self.change = None
        self.export = None
        self.aborted = []
        self.page = browser.new_page(viewport=viewport or {"width": 1280, "height": 900})
        self.page.set_default_timeout(8_000)
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.page.on("requestfailed", lambda request: self.aborted.append(request.url[len(ORIGIN) :]))
        if script:
            self.page.add_init_script(script)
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
        if path == "/api/health":
            status, answer = self.health or (503, {"detail": "Fixture stop"})
            return route.fulfill(status=status, json=answer)
        body = route.request.post_data_json
        self.sent.append((path, body))
        self.keys.append((path, route.request.header_value("x-api-key")))
        if path in self.hold:
            self.hold.remove(path)
            self.held[path] = route
            return None
        # A stream that is down answers before the key check, so only the plain request can ask for the key.
        if path == "/api/modify/stream" and self.stream_fails:
            return route.fulfill(status=503, json={"detail": "Fixture stream unavailable"})
        if path.endswith("/stream") and self.stream_status:
            return route.fulfill(status=self.stream_status, json={"detail": "Fixture gateway error"})
        if self.key and route.request.header_value("x-api-key") != self.key:
            return route.fulfill(status=401, json={"detail": "Invalid or missing API key"})
        if path.endswith("/stream") and self.events is not None:
            return events(route, *self.events)
        if path == "/api/design/stream":
            return stream(route, SPEC)
        if path == "/api/modify/stream":
            return stream(route, self.modified or body["spec"])
        if path == "/api/modify":
            return route.fulfill(json={"spec": self.modified or body["spec"], "yaml": "name: Plan fixture"})
        if path == "/api/plan":
            return route.fulfill(status=self.plan_status, json=self.plan)
        if path == "/api/cost":
            return route.fulfill(status=self.price_status, json={"estimate": self.price})
        if path in ("/api/spec/example", "/api/spec/open") and self.spec:
            return route.fulfill(json={"spec": self.spec})
        if path == "/api/review" and self.review:
            return route.fulfill(json=self.review(body))
        if path == "/api/review/change" and self.change:
            return route.fulfill(json=self.change(body))
        if path == "/api/export" and self.export:
            return route.fulfill(json={"content": self.export, "format": body["format"]})
        if path == "/api/validate":
            return route.fulfill(json={"results": self.results})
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
        # The Enter handler reads React state. Wait for the composer to accept the new text.
        expect(self.page.get_by_role("button", name="Send", exact=True)).to_be_enabled()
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
        relabel(self, "web", label)

    def bar(self):
        return self.page.locator(".summary").inner_text()

    def push(self, *sent):
        for event in sent:
            self.page.evaluate("event => window.fixturePush(event)", event)

    def node(self, label):
        return self.page.locator(".react-flow__node").get_by_text(label, exact=True)

    def paths(self, *names):
        return [path for path, _ in self.sent if path in names]

    def paid(self):
        return self.paths("/api/design/stream", "/api/design", "/api/modify/stream", "/api/modify")

    def reply_text(self):
        return self.page.get_by_test_id("msg-assistant").last.inner_text()

    def drag(self):
        self.page.locator("#tab-diagram").click()
        # A diagram that was hidden measures itself again before a node can take a drag.
        self.settle()
        node = self.page.locator('.react-flow__node[data-id="web"]')
        before = node.bounding_box()
        self.page.mouse.move(before["x"] + 20, before["y"] + 20)
        self.page.mouse.down()
        self.page.mouse.move(before["x"] + 140, before["y"] + 100, steps=8)
        self.page.mouse.up()
        self.settle()
        after = node.bounding_box()
        assert (round(after["x"] - before["x"]), round(after["y"] - before["y"])) != (0, 0), "the drag moved nothing"
        return node


def renamed(label):
    return {**SPEC, "components": [{**SPEC["components"][0], "label": label}]}


def price(monthly):
    return {"monthly_total": monthly, "currency": "USD", "breakdown": []}


def scored(passed, total):
    return [{"checks": [{"passed": index < passed} for index in range(total)]}]


def priced_design(browser, script=None):
    canvas = Canvas(browser, script)
    canvas.events = [
        {"stage": "generated", "spec": SPEC, "yaml": "name: Plan fixture"},
        {"stage": "validated", "passed": 9, "total": 9},
        {"stage": "done", "spec": {**SPEC, "cost_estimate": price(10)}, "yaml": "name: Plan fixture"},
    ]
    canvas.design()
    assert "$10/mo" in canvas.bar() and "WA: 9/9" in canvas.bar(), canvas.bar()
    canvas.events = None
    return canvas


def changed(monthly, stage="modified"):
    """A change as a stream sends it, with a price on the new design."""
    spec = {**renamed("Server label"), "cost_estimate": price(monthly)}
    return {"stage": stage, "spec": spec, "yaml": "name: Plan fixture"}


def check_setup_error_shows(browser):
    canvas = Canvas(browser)

    def answer(route):
        env = {**os.environ, "PYTHONPATH": f"{ROOT / 'packages/core'}:{ROOT / 'packages/web'}"}
        env["PYTHON_DOTENV_DISABLED"] = "1"
        for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CLOUDWRIGHT_LLM_PROVIDER", "CLOUDWRIGHT_API_KEY"):
            env.pop(name, None)
        command = [sys.executable, "-c", NO_PROVIDER, "/api/design/stream", route.request.post_data]
        run = subprocess.run(command, env=env, capture_output=True, text=True, timeout=60, check=True)
        start = run.stdout.find("data: ")
        route.fulfill(content_type="text/event-stream", body=run.stdout[start:] if start >= 0 else "")

    canvas.page.route("**/api/design/stream", answer)
    canvas.say(DESCRIPTION)
    canvas.page.locator(".msg--error").wait_for(timeout=60_000)
    assert "No LLM provider configured" in canvas.reply_text(), canvas.reply_text()


def check_change_replaces_price_and_score(browser):
    canvas = priced_design(browser)
    canvas.events = [changed(10), {"stage": "costed", "cost_estimate": price(20)}, changed(20, "done")]
    canvas.price = price(20)
    canvas.results = scored(3, 7)
    canvas.say(MODIFICATION)
    canvas.page.get_by_text("Modified", exact=False).wait_for()
    assert "$20/mo" in canvas.bar() and "WA: 3/7" in canvas.bar(), canvas.bar()


def check_plain_change_drops_old_price_and_score(browser):
    canvas = priced_design(browser)
    canvas.stream_fails = True
    canvas.modified = changed(10)["spec"]
    canvas.say(MODIFICATION)
    canvas.page.get_by_text("Modified", exact=False).wait_for()
    assert "$" not in canvas.bar() and "WA:" not in canvas.bar(), canvas.bar()
    assert "$" not in canvas.reply_text(), canvas.reply_text()


def check_cut_change_is_priced_and_checked(browser, cut):
    canvas = priced_design(browser, CUT_STREAM)
    canvas.events = [changed(10)]
    canvas.price = price(25)
    canvas.results = scored(3, 7)
    canvas.page.evaluate("cut => { window.fixtureCut = cut; }", cut)
    canvas.say(MODIFICATION)
    canvas.page.get_by_text("Modified", exact=False).wait_for()
    assert "$25/mo" in canvas.bar() and "WA: 3/7" in canvas.bar(), canvas.bar()
    assert "$25.00/mo" in canvas.reply_text(), canvas.reply_text()
    assert canvas.paid() == ["/api/design/stream", "/api/modify/stream"], canvas.paid()


def check_cut_change_without_price_shows_none(browser):
    canvas = priced_design(browser, CUT_STREAM)
    canvas.events = [changed(10)]
    canvas.page.evaluate("() => { window.fixtureCut = 'drop'; }")
    canvas.say(MODIFICATION)
    canvas.page.get_by_text("Modified", exact=False).wait_for()
    assert "$" not in canvas.bar() and "WA:" not in canvas.bar(), canvas.bar()
    assert "$" not in canvas.reply_text(), canvas.reply_text()


def check_cut_design_is_priced_and_checked(browser):
    canvas = Canvas(browser)
    canvas.events = [{"stage": "generated", "spec": SPEC, "yaml": "name: Plan fixture"}]
    canvas.price = price(25)
    canvas.results = scored(3, 7)
    canvas.design()
    assert "$25/mo" in canvas.bar() and "WA: 3/7" in canvas.bar(), canvas.bar()
    assert canvas.paid() == ["/api/design/stream"], canvas.paid()


def check_stop_hides_old_price_and_score(browser):
    canvas = priced_design(browser, CUT_STREAM)
    canvas.events = [changed(10)]
    canvas.page.evaluate("() => { window.fixtureCut = 'open'; }")
    canvas.say(MODIFICATION)
    canvas.node("Server label").wait_for()
    canvas.page.get_by_role("button", name="Stop", exact=True).click()
    canvas.page.locator(".msg--error").wait_for()
    canvas.settle()
    assert "$" not in canvas.bar() and "WA:" not in canvas.bar(), canvas.bar()


def check_stop_during_the_late_price(browser):
    canvas = priced_design(browser)
    canvas.events = [changed(10)]
    canvas.hold.add("/api/cost")
    canvas.say(MODIFICATION)
    canvas.wait_for_held("/api/cost")
    canvas.page.get_by_role("button", name="Stop", exact=True).click()
    canvas.page.get_by_text(STOPPED_AFTER_DESIGN, exact=True).wait_for()
    canvas.settle()
    assert canvas.page.get_by_text("Modified", exact=False).count() == 0
    assert canvas.node("Server label").count() == 1


def check_turn_results_keep_positions(browser):
    canvas = Canvas(browser, FED_STREAM).design()
    canvas.page.evaluate("() => { window.fixtureFed = true; }")
    canvas.say(MODIFICATION)
    canvas.page.wait_for_function("() => window.fixturePush")
    canvas.push(changed(10))
    canvas.node("Server label").wait_for()
    node = canvas.drag()
    dragged = node.bounding_box()
    canvas.push({"stage": "costed", "cost_estimate": price(20)})
    canvas.settle()
    assert node.bounding_box() == dragged, "the price of the turn moved the dragged node"
    canvas.push(changed(20, "done"))
    canvas.settle()
    assert node.bounding_box() == dragged, "the final design of the turn moved the dragged node"
    canvas.page.evaluate("() => window.fixtureClose()")
    canvas.page.get_by_text("Modified", exact=False).wait_for()
    canvas.settle()
    assert node.bounding_box() == dragged, "the late check moved the dragged node"


def check_gateway_error_sends_one_request(browser, status):
    canvas = Canvas(browser).design()
    canvas.stream_status = status
    canvas.say(MODIFICATION)
    canvas.page.locator(".msg--error").wait_for()
    canvas.settle()
    assert canvas.paid() == ["/api/design/stream", "/api/modify/stream"], canvas.paid()
    assert canvas.reply_text() == "Error: Fixture gateway error", canvas.reply_text()


def check_rejected_key_has_its_own_message(browser):
    canvas = Canvas(browser)
    canvas.key = "fixture-right-key"
    canvas.say(DESCRIPTION)
    field = canvas.page.get_by_label("Server API key")
    field.wait_for()
    alert = canvas.page.get_by_role("alert")
    alert.get_by_text(KEY_REQUIRED, exact=True).wait_for()
    field.fill("fixture-wrong-key")
    canvas.page.get_by_role("button", name="Retry design", exact=True).click()
    alert.get_by_text(KEY_REJECTED, exact=True).wait_for()


def check_late_price_after_new(browser):
    canvas = Canvas(browser).design()
    canvas.hold.add("/api/cost")
    canvas.relabel("New local label")
    late = canvas.wait_for_held("/api/cost")
    canvas.page.get_by_role("button", name="New", exact=True).click()
    canvas.page.get_by_role("button", name="Discard and start fresh", exact=True).click()
    late.fulfill(json={"estimate": price(5)})
    canvas.settle()
    assert canvas.page.locator(".react-flow__node").count() == 0, "a late price brought the discarded design back"


def check_late_check_result_after_edit(browser):
    canvas = Canvas(browser).design()
    canvas.hold.add("/api/validate")
    canvas.relabel("First label")
    late = canvas.wait_for_held("/api/validate")
    canvas.relabel("Second label")
    canvas.settle()
    late.fulfill(json={"results": scored(3, 7)})
    canvas.settle()
    assert "WA:" not in canvas.bar(), "the check result of an older edit shows"


def check_stop_during_the_plain_request(browser):
    canvas = Canvas(browser).design()
    canvas.stream_fails = True
    canvas.hold.add("/api/modify")
    canvas.say(MODIFICATION)
    canvas.wait_for_held("/api/modify")
    canvas.page.get_by_role("button", name="Stop", exact=True).click()
    canvas.page.get_by_text("Stopped.", exact=True).wait_for()


def check_late_price_keeps_running_preview(browser):
    canvas = Canvas(browser).design()
    canvas.hold.add("/api/cost")
    canvas.relabel("New local label")
    late_price = canvas.wait_for_held("/api/cost")
    canvas.hold.add("/api/plan")
    canvas.page.locator("#tab-plan").click()
    canvas.page.get_by_role("button", name="Run preview", exact=True).click()
    late_plan = canvas.wait_for_held("/api/plan")
    late_price.fulfill(json={"estimate": price(5)})
    canvas.page.get_by_text("$5/mo", exact=False).wait_for()
    late_plan.fulfill(json=plan_body(VALID, PREVIEWED, INITIALIZED))
    canvas.page.get_by_text(PREVIEWED["message"], exact=True).wait_for()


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


def check_edit_keeps_the_node_visible(browser):
    canvas = Canvas(browser).design()
    canvas.node("Web").wait_for()
    canvas.page.locator('.react-flow__node[data-id="web"]').evaluate("""node => {
        window.fixtureHidden = false;
        new MutationObserver(() => {
            if (getComputedStyle(node).visibility === "hidden") window.fixtureHidden = true;
        }).observe(node, { attributes: true, attributeFilter: ["style"] });
    }""")
    canvas.relabel("Renamed service")
    canvas.settle()
    assert canvas.node("Renamed service").is_visible()
    assert not canvas.page.evaluate("window.fixtureHidden"), "the canvas hid a measured node during an edit"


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
    canvas.drag()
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
    assert canvas.page.locator("#panel-plan").get_by_text("Deployable").count() == 0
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


def check_stream_cut_after_design(browser, cut):
    canvas = Canvas(browser, CUT_STREAM).design()
    canvas.events = [{"stage": "modified", "spec": renamed("Server label"), "yaml": "name: Plan fixture"}]
    canvas.page.evaluate("cut => { window.fixtureCut = cut; }", cut)
    canvas.say(MODIFICATION)
    canvas.page.get_by_text("Modified", exact=False).wait_for()
    canvas.settle()
    assert canvas.paid() == ["/api/design/stream", "/api/modify/stream"], canvas.paid()
    assert canvas.node("Server label").count() == 1


def check_stream_error(browser, path, *, partial_design=False):
    canvas = Canvas(browser)
    if path == "modify":
        canvas.design()
    canvas.events = [{"stage": "error", "code": "llm_timeout", "message": "Request timed out"}]
    if partial_design:
        design = {"stage": "modified", "spec": renamed("Server label"), "yaml": "name: Plan fixture"}
        canvas.events.insert(0, design)
    before = canvas.paid()
    canvas.say(MODIFICATION if path == "modify" else DESCRIPTION)
    canvas.page.locator(".msg--error").wait_for()
    canvas.settle()
    assert canvas.paid() == [*before, f"/api/{path}/stream"], canvas.paid()
    assert canvas.reply_text() == "Error: Request timed out"
    if partial_design:
        assert canvas.node("Server label").count() == 1


def check_stream_without_design(browser, path, cut):
    canvas = Canvas(browser, CUT_STREAM)
    if path == "modify":
        canvas.design()
    canvas.events = [{"stage": "generating", "message": "Working"}]
    canvas.page.evaluate("cut => { window.fixtureCut = cut; }", cut)
    before = canvas.paid()
    canvas.say(MODIFICATION if path == "modify" else DESCRIPTION)
    canvas.page.locator(".msg--error").wait_for()
    canvas.settle()
    assert canvas.paid() == [*before, f"/api/{path}/stream"], canvas.paid()
    assert canvas.reply_text() == f"Error: {CLOSED_EARLY}", canvas.reply_text()


def check_browser_without_streams(browser):
    canvas = Canvas(browser, CUT_STREAM).design()
    canvas.page.evaluate("() => { window.fixtureCut = 'unsupported'; }")
    canvas.say(MODIFICATION)
    canvas.page.get_by_text("Modified", exact=False).wait_for()
    assert canvas.paid()[1:] == ["/api/modify/stream", "/api/modify"], canvas.paid()


def check_retry_after_plain_401(browser):
    canvas = Canvas(browser).design()
    canvas.stream_fails = True
    canvas.key = "fixture-plain-key"
    canvas.say(MODIFICATION)
    field = canvas.page.get_by_label("Server API key")
    field.wait_for()
    field.fill(canvas.key)
    canvas.page.get_by_role("button", name="Retry modification", exact=True).click()
    canvas.page.get_by_text("Modified", exact=False).wait_for()
    assert canvas.paid()[1:] == ["/api/modify/stream", "/api/modify", "/api/modify"], canvas.paid()


def check_stop(browser):
    canvas = Canvas(browser).design()
    canvas.hold.add("/api/modify/stream")
    canvas.say(MODIFICATION)
    canvas.wait_for_held("/api/modify/stream")
    before = len(canvas.sent)
    canvas.page.get_by_role("button", name="Stop", exact=True).click()
    canvas.page.get_by_text("Stopped.", exact=True).wait_for()
    canvas.settle()
    assert len(canvas.sent) == before, canvas.sent[before:]


def check_stop_after_design(browser):
    canvas = Canvas(browser, CUT_STREAM).design()
    canvas.events = [{"stage": "modified", "spec": renamed("Server label"), "yaml": "name: Plan fixture"}]
    canvas.page.evaluate("() => { window.fixtureCut = 'open'; }")
    canvas.say(MODIFICATION)
    canvas.node("Server label").wait_for()
    before = len(canvas.sent)
    canvas.page.get_by_role("button", name="Stop", exact=True).click()
    canvas.page.get_by_text(STOPPED_AFTER_DESIGN, exact=True).wait_for()
    canvas.settle()
    assert len(canvas.sent) == before, canvas.sent[before:]
    assert canvas.page.get_by_text("Modified", exact=False).count() == 0


def check_drag_keeps_plan_result(browser):
    canvas = open_plan(browser, plan_body(VALID, PREVIEWED, INITIALIZED))
    canvas.page.get_by_role("button", name="Run preview", exact=True).click()
    canvas.page.get_by_text(PREVIEWED["message"], exact=True).wait_for()
    canvas.drag()
    canvas.page.locator("#tab-plan").click()
    assert canvas.page.locator("#panel-plan dl > div").count() == 3, "a drag cleared the plan result"


def check_drag_keeps_running_preview(browser):
    canvas = open_plan(browser, None)
    canvas.hold.add("/api/plan")
    canvas.page.get_by_role("button", name="Run preview", exact=True).click()
    late = canvas.wait_for_held("/api/plan")
    canvas.drag()
    canvas.page.locator("#tab-plan").click()
    late.fulfill(json=plan_body(VALID, PREVIEWED, INITIALIZED))
    canvas.page.get_by_text(PREVIEWED["message"], exact=True).wait_for()
    assert canvas.paths("/api/plan") == ["/api/plan"]


def check_late_plan_after_edit(browser):
    canvas = open_plan(browser, None)
    canvas.hold.add("/api/plan")
    canvas.page.get_by_role("button", name="Run preview", exact=True).click()
    late = canvas.wait_for_held("/api/plan")
    canvas.page.locator("#tab-diagram").click()
    canvas.relabel("New local label")
    late.fulfill(json=plan_body(VALID, PREVIEWED, INITIALIZED))
    canvas.settle()
    canvas.page.locator("#tab-plan").click()
    assert canvas.page.get_by_text(PREVIEWED["message"], exact=True).count() == 0, "a late plan result showed"


def check_late_price_keeps_positions(browser):
    canvas = Canvas(browser).design()
    canvas.hold.add("/api/cost")
    canvas.relabel("New local label")
    late = canvas.wait_for_held("/api/cost")
    canvas.page.get_by_role("button", name="Close panel", exact=True).click()
    canvas.hold.add("/api/modify/stream")
    canvas.say(MODIFICATION)
    canvas.wait_for_held("/api/modify/stream")
    node = canvas.drag()
    dragged = node.bounding_box()
    late.fulfill(json={"estimate": None})
    canvas.settle()
    assert node.bounding_box() == dragged, "a late price moved the dragged node"


def check_stored_unsendable_key(browser):
    canvas = Canvas(browser).design()
    canvas.page.evaluate("() => sessionStorage.setItem('cloudwright-api-key', 'fixture-\\u{1F511}')")
    canvas.page.locator("#tab-spec").click()
    canvas.page.get_by_role("tab", name="YAML Source", exact=True).click()
    canvas.settle()
    assert not canvas.errors, canvas.errors
    assert canvas.paths("/api/download") == ["/api/download"]
    canvas.say(MODIFICATION)
    canvas.page.get_by_text("Modified", exact=False).wait_for()


def use_every_panel(browser):
    """Sends each kind of canvas request to a server that needs the saved key."""
    canvas = Canvas(browser, RECORD_FETCHES)
    canvas.key = SAVED_KEY
    canvas.plan = plan_body(VALID, NOT_REQUESTED)
    page = canvas.design().page

    def click(tab, name, path):
        if tab:
            page.locator(f"#tab-{tab}").click()
        page.get_by_role("button", name=name, exact=True).click()
        for _ in range(160):
            if canvas.paths(path):
                return
            page.wait_for_timeout(50)
        raise AssertionError(f"The page never requested {path}")

    canvas.say(MODIFICATION)
    page.get_by_text("Modified", exact=False).wait_for()
    canvas.stream_fails = True
    canvas.say(MODIFICATION)
    page.get_by_text("Modified", exact=False).nth(1).wait_for()
    click("validate", "HIPAA", "/api/validate")
    click("compliance", "Run compliance scan", "/api/compliance")
    click("plan", "Validate configuration", "/api/plan")
    click("review", "Run review", "/api/review")
    page.locator("#tab-export").click()
    page.locator("#panel-export button").first.click()
    click(None, "Download Terraform", "/api/download")
    page.locator("#tab-diagram").click()
    canvas.relabel("New local label")
    page.get_by_role("button", name="Close panel", exact=True).click()
    page.get_by_title("Download the diagram as SVG").click()
    click(None, "Add Resource", "/api/modules")
    page.get_by_role("tab", name="modules").click()
    page.get_by_role("button", name="Fixture queue").click()
    canvas.node("Job queue").wait_for()
    page.get_by_role("tab", name="standards").click()
    click(None, "Check Standards", "/api/canvas/validate")
    click("migration", "Run PH telco proof project", "/api/migration/demo")
    canvas.settle()
    assert {path for path, _ in canvas.keys} == KEYED_PATHS, KEYED_PATHS ^ {path for path, _ in canvas.keys}
    return canvas


def check_every_request_has_the_key(browser):
    canvas = use_every_panel(browser)
    missing = [path for path, key in canvas.keys if key != SAVED_KEY]
    assert not missing, f"no key on {missing}"


def check_keyed_requests_refuse_redirects(browser):
    canvas = use_every_panel(browser)
    fetches = canvas.page.evaluate("() => window.fixtureFetches")
    assert len(fetches) == len(canvas.keys), (len(fetches), len(canvas.keys))
    followed = [url for url, key, redirect in fetches if key and redirect != "error"]
    assert not followed, f"a redirect can carry the key from {followed}"


def check_edit_during_the_late_price(browser):
    canvas = priced_design(browser)
    canvas.events = [changed(10), {"stage": "costed", "cost_estimate": price(10)}, changed(10, "done")]
    canvas.hold.add("/api/cost")
    canvas.say(MODIFICATION)
    canvas.wait_for_held("/api/cost")
    canvas.relabel("New local label")
    canvas.page.get_by_text(EDITED_AFTER_DESIGN, exact=True).wait_for()
    assert canvas.page.get_by_text(STOPPED_BY_EDIT, exact=True).count() == 0


def check_stop_before_the_design(browser):
    canvas = Canvas(browser, CUT_STREAM).design()
    canvas.events = [{"stage": "modifying", "message": "Working"}]
    canvas.page.evaluate("() => { window.fixtureCut = 'open'; }")
    canvas.say(MODIFICATION)
    canvas.settle()
    canvas.page.get_by_role("button", name="Stop", exact=True).click()
    canvas.page.locator(".msg--error").wait_for()
    assert canvas.reply_text() == "Stopped.", canvas.reply_text()


NO_MODEL = (503, {"capabilities": {"generation_configured": False, "catalog_ready": True}})
NO_MODEL_TEXT = "Design from a description needs a model key."
EXAMPLE = {
    **SPEC,
    "name": "Example fixture",
    "components": [
        {"id": "web", "provider": "aws", "service": "ec2", "tier": 2, "label": "Web", "config": {}},
        {"id": "db", "provider": "aws", "service": "rds", "tier": 3, "label": "Database", "config": {}},
    ],
    "connections": [{"source": "web", "target": "db", "label": "TCP"}],
}


WIDE = {"width": 1440, "height": 900}


def finding(code, message, component=None, severity="high"):
    return {
        "severity": severity,
        "source": "linter",
        "code": code,
        "message": message,
        "recommendation": f"Fix {code}.",
        "component": component,
    }


BACKUP = finding("no_backup", "Database has no backup", "db")
MONITOR = finding("no_monitoring", "No monitoring service")
WAF = finding("no_waf", "No firewall", severity="medium")


def single_review(body):
    database = next((c for c in body["spec"]["components"] if c["id"] == "db"), None)
    missing = database and not database["config"].get("backup")
    findings = [*([BACKUP] if missing else []), MONITOR, WAF]
    return {"score": 50, "grade": "C", "findings": findings, "blocking_count": 2, "summary": ""}


def change_review(body):
    subtotal = {"monthly_total": None, "priced_subtotal": 90, "unpriced_components": ["db"]}
    rows = [("introduced", BACKUP), ("worsened", MONITOR), ("existing", WAF)]
    changes = [{"subject": "db", "path": ["db", "config", "multi_az"], "operation": "updated"}]
    return {
        "review": {
            "changes": [{**changes[0], "before": True, "after": False}],
            "findings": [
                *({"id": state, "disposition": state, "before": None, "after": row} for state, row in rows),
                {"id": "gone", "disposition": "resolved", "after": None, "before": finding("old", "Old fault", "web")},
            ],
            "cost": {
                "base": {"monthly_total": 70, "priced_subtotal": 70, "unpriced_components": []},
                "head": subtotal,
                "delta_monthly": None,
            },
            "checks": [{"name": "preview", "status": "skipped", "reason": "No preview evidence was supplied."}],
            "decision": "advisory",
        }
    }


def opened(browser, **options):
    """A server without a model key, with the example open."""
    canvas = Canvas(browser, health=NO_MODEL, **options)
    canvas.spec = EXAMPLE
    canvas.review = single_review
    canvas.change = change_review
    canvas.price = price(70)
    canvas.results = scored(3, 7)
    canvas.page.get_by_role("button", name="Open the example", exact=True).first.click()
    canvas.node("Database").wait_for()
    canvas.page.get_by_text("$70/mo", exact=False).wait_for()
    return canvas


def choose(canvas, label, name, text="name: Fixture"):
    canvas.page.get_by_label(label).set_input_files(
        files=[{"name": name, "mimeType": "text/plain", "buffer": text.encode()}]
    )


def relabel(canvas, node, label):
    target = canvas.page.locator(f'.react-flow__node[data-id="{node}"]')
    target.wait_for()
    # FitOnChange schedules a refit after mount. A click can start before the
    # animation and finish on the pane, closing the inspector instead.
    target.evaluate("""node => new Promise((resolve, reject) => {
        const start = performance.now();
        let last, since;
        function sample(now) {
            const { x, y, width, height } = node.getBoundingClientRect();
            const rect = [x, y, width, height].join();
            if (rect !== last) { last = rect; since = now; }
            if (!node.isConnected || now - since >= 150) resolve();
            else if (now - start > 4000) reject(new Error("The diagram kept moving before the edit"));
            else requestAnimationFrame(sample);
        }
        requestAnimationFrame(sample);
    })""")
    target.click()
    drawer = canvas.page.get_by_role("complementary", name="Edit ")
    # The inspector copies the selected component into its inputs after it renders.
    # Wait for that copy before editing, including when reopening a different node.
    field = drawer.get_by_label("Label", exact=True)
    field.wait_for()
    canvas.page.wait_for_function(
        """() => {
          const field = document.getElementById("resource-label");
          return field && field.closest("[aria-label^='Edit ']")?.getAttribute("aria-label") === "Edit " + field.value;
        }"""
    )
    field.fill(label)
    assert field.input_value() == label, "the inspector lost the edit before Apply"
    drawer.get_by_role("button", name="Apply", exact=True).click()
    canvas.node(label).wait_for()


def run_review(canvas):
    canvas.page.locator("#tab-review").click()
    canvas.page.get_by_role("button", name="Run review", exact=True).click()
    canvas.page.get_by_role("button", name=f"Inspect {BACKUP['message']}").wait_for()
    return canvas


def row(canvas, item):
    return canvas.page.get_by_role("button", name=f"Inspect {item['message']}")


def has_focus(locator):
    for _ in range(40):
        if locator.evaluate("element => element === document.activeElement"):
            return True
        locator.page.wait_for_timeout(50)
    return False


def check_start_screen_without_a_model_key(browser):
    canvas = opened(browser)
    page = canvas.page
    assert page.get_by_label("Describe your architecture").is_disabled()
    assert page.get_by_text(NO_MODEL_TEXT, exact=False).first.is_visible()
    assert canvas.paid() == []
    assert canvas.paths("/api/spec/example", "/api/cost", "/api/validate") == [
        "/api/spec/example",
        "/api/cost",
        "/api/validate",
    ]


def check_start_screen_offers_three_ways(browser):
    canvas = Canvas(browser, health=NO_MODEL)
    page = canvas.page
    for name in ("Open the example", "Open a file"):
        assert page.locator(".sidebar").get_by_role("button", name=name, exact=True).is_visible()
    page.get_by_text(NO_MODEL_TEXT, exact=False).wait_for()
    ready = Canvas(browser)
    ready.settle()
    assert ready.page.get_by_label("Describe your architecture").is_enabled()
    assert ready.page.get_by_text(NO_MODEL_TEXT, exact=False).count() == 0


def check_open_a_file(browser):
    for name, kind in (("design.yaml", "yaml"), ("design.JSON", "json")):
        canvas = Canvas(browser, health=NO_MODEL)
        canvas.spec = EXAMPLE
        choose(canvas, "Architecture file", name)
        canvas.node("Database").wait_for()
        body = next(body for path, body in canvas.sent if path == "/api/spec/open")
        assert body == {"document": "name: Fixture", "format": kind}, body


def check_bad_file_is_named(browser):
    canvas = Canvas(browser, health=NO_MODEL)
    canvas.page.route(
        "**/api/spec/open", lambda route: route.fulfill(status=422, json={"detail": "Invalid ArchSpec fields: name"})
    )
    choose(canvas, "Architecture file", "design.yaml")
    canvas.page.get_by_text("Invalid ArchSpec fields: name", exact=True).wait_for()
    choose(canvas, "Architecture file", "large.yaml", "a" * (256 * 1024 + 1))
    canvas.page.get_by_text("Architecture files must be at most 256 KiB.", exact=True).wait_for()
    assert canvas.page.locator(".react-flow__node").count() == 0


def check_open_asks_for_the_server_key(browser):
    canvas = Canvas(browser, health=NO_MODEL)
    canvas.spec = EXAMPLE
    canvas.key = "fixture-open-key"
    canvas.page.get_by_role("button", name="Open the example", exact=True).first.click()
    canvas.page.get_by_label("Server API key").fill(canvas.key)
    canvas.page.get_by_role("button", name="Retry open", exact=True).click()
    canvas.node("Database").wait_for()


def check_late_open_keeps_the_new_design(browser):
    canvas = Canvas(browser)
    canvas.hold.add("/api/spec/example")
    canvas.page.get_by_role("button", name="Open the example", exact=True).first.click()
    late = canvas.wait_for_held("/api/spec/example")
    canvas.design()
    late.fulfill(json={"spec": EXAMPLE})
    canvas.settle()
    assert canvas.node("Database").count() == 0, "a late file replaced the new design"
    assert canvas.node("Web").count() == 1


def check_edit_shows_at_once_and_cancels_the_older_request(browser):
    canvas = opened(browser)
    canvas.price = price(80)
    canvas.hold.add("/api/cost")
    relabel(canvas, "web", "First label")
    assert "$" not in canvas.bar(), "the price of the old design stays"
    late = canvas.wait_for_held("/api/cost")
    relabel(canvas, "web", "Second label")
    canvas.page.get_by_text("$80/mo", exact=False).wait_for()
    assert "/api/cost" in canvas.aborted, "the older price request still runs"
    late.fulfill(json={"estimate": price(5)})
    canvas.settle()
    assert "$80/mo" in canvas.bar(), canvas.bar()


def check_quick_edits_ask_one_price(browser):
    canvas = opened(browser)
    before = len(canvas.paths("/api/cost"))
    canvas.page.evaluate("""() => {
        const undo = [...document.querySelectorAll('button')].find(b => b.textContent === 'Check again');
        undo.click();
        setTimeout(() => undo.click(), 20);
    }""")
    canvas.settle()
    assert len(canvas.paths("/api/cost")) == before + 1, canvas.paths("/api/cost")[before:]


def check_failed_price_clears_the_old_one(browser):
    canvas = opened(browser)
    canvas.price_status = 500
    relabel(canvas, "web", "New local label")
    canvas.settle()
    assert "$" not in canvas.bar() and "Price unknown" in canvas.bar(), canvas.bar()
    canvas.page.locator("#tab-cost").click()
    canvas.page.get_by_text("No price for this design.", exact=True).wait_for()
    canvas.page.locator("#panel-cost .empty__hint").wait_for()


def check_drag_asks_nothing(browser):
    canvas = opened(browser)
    before = len(canvas.sent)
    canvas.drag()
    assert len(canvas.sent) == before, canvas.sent[before:]
    assert "$70/mo" in canvas.bar(), canvas.bar()


def check_undo_and_check_again(browser):
    canvas = opened(browser)
    undo = canvas.page.get_by_role("button", name="Undo", exact=True)
    assert undo.is_disabled()
    relabel(canvas, "web", "New local label")
    canvas.settle()
    before = len(canvas.paths("/api/cost"))
    undo.click()
    canvas.node("Web").wait_for()
    canvas.settle()
    assert len(canvas.paths("/api/cost")) == before + 1
    assert undo.is_disabled()
    assert has_focus(canvas.page.get_by_role("button", name="Check again", exact=True)), "the last undo lost the focus"
    canvas.price = price(90)
    canvas.page.get_by_role("button", name="Check again", exact=True).click()
    canvas.page.get_by_text("$90/mo", exact=False).wait_for()


def check_unpriced_part_is_unknown(browser):
    canvas = opened(browser)
    canvas.price = {
        **price(30),
        "unpriced_components": ["db"],
        "breakdown": [{"component_id": "web", "service": "ec2", "monthly": 30, "notes": ""}],
    }
    canvas.page.get_by_role("button", name="Check again", exact=True).click()
    canvas.page.get_by_text("Subtotal $30/mo", exact=False).wait_for()
    node = canvas.page.locator('.react-flow__node[data-id="db"]')
    assert "price unknown" in node.inner_text(), node.inner_text()
    node.click()
    assert "price unknown" in canvas.page.get_by_role("complementary", name="Edit ").inner_text()
    canvas.page.locator("#tab-cost").click()
    table = canvas.page.locator("#panel-cost table").inner_text()
    assert "price unknown" in table and "Subtotal" in table, table


def check_every_price_asks_for_known_prices_only(browser):
    canvas = opened(browser)
    relabel(canvas, "web", "New local label")
    canvas.settle()
    canvas.page.get_by_role("button", name="Check again", exact=True).click()
    canvas.settle()
    asked = [body.get("require_known") for path, body in canvas.sent if path == "/api/cost"]
    assert asked == [True, True, True], asked


def check_framework_without_checks_shows(browser):
    canvas = opened(browser)
    canvas.page.route("**/api/validate", lambda route: route.fulfill(json={"results": [], "not_covered": ["iso27001"]}))
    canvas.page.locator("#tab-validate").click()
    canvas.page.get_by_role("button", name="HIPAA", exact=True).click()
    canvas.page.get_by_text("Not checked: iso27001.", exact=False).wait_for()


def check_a_less_severe_failure_shows_as_partial(browser):
    canvas = opened(browser)
    checks = [
        {
            "name": n,
            "category": "security",
            "passed": n == "a",
            "severity": "medium",
            "detail": "",
            "recommendation": "",
        }
        for n in "ab"
    ]
    result = {"framework": "SOC 2", "passed": True, "score": 0.5, "checks": checks}
    canvas.page.route("**/api/validate", lambda route: route.fulfill(json={"results": [result], "not_covered": []}))
    canvas.page.locator("#tab-validate").click()
    canvas.page.get_by_role("button", name="SOC 2", exact=True).click()
    canvas.page.locator("#panel-validate .badge").get_by_text("Partial", exact=True).wait_for()


def check_c4_export_names_its_file(browser):
    canvas = opened(browser)
    canvas.export = "web -> db"
    canvas.page.locator("#tab-export").click()
    canvas.page.get_by_role("button", name="C4 container diagram").click()
    with canvas.page.expect_download() as download:
        canvas.page.locator("#panel-export").get_by_role("button", name="Download", exact=True).click()
    assert download.value.suggested_filename == "architecture.d2"
    canvas.page.locator("#tab-diagram").click()
    relabel(canvas, "web", "New local label")
    canvas.page.locator("#tab-export").click()
    assert canvas.page.locator("#panel-export pre").count() == 0, "the export of the older design stays"


def open_image_export(browser, status, **answer):
    canvas = opened(browser)
    canvas.page.route("**/api/diagram", lambda route: route.fulfill(status=status, **answer))
    return canvas


def check_image_button_saves_an_image(browser, name, content_type, data):
    canvas = open_image_export(browser, 200, content_type=content_type, body=data)
    with canvas.page.expect_download() as download:
        canvas.page.get_by_title(f"Download the diagram as {name}").click()
    saved = Path(download.value.path()).read_bytes()
    assert saved[:8] == data[:8], saved[:40]


def check_image_error_saves_no_file(browser):
    error = {"code": "render_failed", "message": "D2 failed on the fixture.", "suggestion": "Check the D2 program."}
    canvas = open_image_export(browser, 502, json=error)
    downloads = []
    canvas.page.on("download", lambda download: downloads.append(download))
    canvas.page.get_by_title("Download the diagram as SVG").click()
    canvas.page.get_by_text(f"{error['message']} {error['suggestion']}", exact=True).wait_for()
    canvas.settle()
    assert not downloads, "an error reply was saved as a file"


def check_review_compares_with_a_baseline(browser):
    canvas = run_review(opened(browser))
    choose(canvas, "Baseline file", "before.yaml")
    panel = canvas.page.locator("#panel-review")
    panel.get_by_text("Changed fields (1)").wait_for()
    body = [body for path, body in canvas.sent if path == "/api/review/change"][-1]
    assert body["base"] == EXAMPLE and body["head"]["name"] == EXAMPLE["name"], body
    text = panel.inner_text()
    for shown in (
        "Baseline: before.yaml",
        "db.config.multi_az",
        "Before: true",
        "After: false",
        "$70.00",
        "$90.00 subtotal",
        "price unknown: db",
        "advisory, no policy set",
        "not run",
        "State: new",
        "State: worse",
        "State: same",
        "State: resolved",
    ):
        assert shown in text, (shown, text)
    panel.get_by_label("Show").select_option("new")
    assert row(canvas, BACKUP).count() == 1 and row(canvas, WAF).count() == 0
    panel.get_by_role("button", name="Remove baseline", exact=True).click()
    row(canvas, BACKUP).wait_for()
    assert panel.get_by_text("Changed fields", exact=False).count() == 0


def check_review_shows_a_framework_without_checks(browser):
    canvas = opened(browser)
    canvas.review = lambda body: {**single_review(body), "findings": [], "not_covered": ["iso27001"]}
    canvas.page.locator("#tab-review").click()
    canvas.page.get_by_role("button", name="Run review", exact=True).click()
    panel = canvas.page.locator("#panel-review")
    panel.get_by_text("Not checked: iso27001.", exact=False).wait_for()
    assert panel.get_by_text("passes every critic", exact=False).count() == 0

    def compare(body):
        answer = change_review(body)
        reason = "The design lists a framework that Cloudwright does not check: iso27001."
        answer["review"]["checks"].append({"name": "compliance", "status": "unavailable", "reason": reason})
        return answer

    canvas.change = compare
    choose(canvas, "Baseline file", "before.yaml")
    panel.get_by_text("The design lists a framework that Cloudwright does not check: iso27001.", exact=False).wait_for()


def check_late_review_after_edit(browser):
    canvas = run_review(opened(browser, viewport=WIDE))
    row(canvas, BACKUP).click()
    canvas.settle()
    canvas.hold.add("/api/review")
    relabel(canvas, "web", "First label")
    late = canvas.wait_for_held("/api/review")
    relabel(canvas, "web", "Second label")
    canvas.settle()
    late.fulfill(json={**single_review({"spec": EXAMPLE}), "findings": [finding("late", "Late fault")]})
    canvas.settle()
    assert canvas.page.get_by_text("Late fault", exact=True).count() == 0, "a late review replaced a newer one"
    assert row(canvas, BACKUP).count() == 1
    assert "/api/review" in canvas.aborted, "the older review request still runs"


def check_hidden_review_asks_nothing(browser):
    canvas = run_review(opened(browser))
    before = len(canvas.paths("/api/review"))
    canvas.page.locator("#tab-diagram").click()
    relabel(canvas, "web", "New local label")
    canvas.settle()
    assert len(canvas.paths("/api/review")) == before, "a hidden tab asked for a review"
    canvas.page.locator("#tab-review").click()
    row(canvas, BACKUP).wait_for()
    canvas.settle()
    assert len(canvas.paths("/api/review")) == before + 1
    canvas.page.locator("#tab-diagram").click()
    canvas.page.locator("#tab-review").click()
    canvas.settle()
    assert len(canvas.paths("/api/review")) == before + 1, "the same design was reviewed twice"


def check_second_inspect_moves_the_drawer(browser):
    canvas = run_review(opened(browser, viewport=WIDE))
    row(canvas, BACKUP).click()
    canvas.page.get_by_role("complementary", name="Edit Database").wait_for()
    canvas.settle()
    canvas.page.locator('.react-flow__node[data-id="web"]').click()
    canvas.page.get_by_role("complementary", name="Edit Web").wait_for()
    row(canvas, BACKUP).click()
    canvas.page.get_by_role("complementary", name="Edit Database").wait_for()


def check_failed_review_does_not_say_that_a_finding_is_gone(browser):
    canvas = run_review(opened(browser, viewport=WIDE))
    row(canvas, BACKUP).click()
    canvas.settle()
    canvas.review = None
    relabel(canvas, "db", "Orders database")
    canvas.page.locator("#panel-review").get_by_role("alert").wait_for()
    canvas.page.keyboard.press("Escape")
    canvas.settle()
    assert canvas.page.get_by_text("That finding is gone", exact=False).count() == 0
    assert has_focus(canvas.page.get_by_role("button", name="Run review", exact=True))


def check_filter_that_hides_a_finding_says_so(browser):
    canvas = run_review(opened(browser, viewport=WIDE))
    canvas.page.get_by_label("Show").select_option("blocking")
    row(canvas, BACKUP).click()
    canvas.settle()
    lower = {**BACKUP, "severity": "medium"}
    canvas.review = lambda body: {**single_review(body), "findings": [lower, MONITOR, WAF]}
    relabel(canvas, "db", "Orders database")
    canvas.settle()
    canvas.page.keyboard.press("Escape")
    canvas.page.get_by_text("The filter hides that finding.", exact=False).wait_for()


def check_escape_on_a_dialog_keeps_the_finding(browser):
    canvas = run_review(opened(browser, viewport=WIDE))
    row(canvas, BACKUP).click()
    drawer = canvas.page.get_by_role("complementary", name="Edit Database")
    drawer.get_by_role("button", name="Delete", exact=False).click()
    canvas.page.locator("dialog[open]").wait_for()
    canvas.page.keyboard.press("Escape")
    canvas.settle()
    assert canvas.page.locator("dialog[open]").count() == 0
    assert drawer.is_visible(), "Escape also closed the inspector"


def check_open_moves_the_focus_and_says_so(browser):
    canvas = opened(browser)
    assert has_focus(canvas.page.locator("#tab-diagram")), "the focus is lost after an open"
    canvas.page.get_by_role("status").get_by_text(f"Opened {EXAMPLE['name']}.", exact=True).wait_for(state="attached")


def check_open_error_shows_on_a_phone(browser):
    canvas = Canvas(browser, health=NO_MODEL, viewport={"width": 375, "height": 812})
    canvas.page.get_by_role("button", name="Workspace", exact=True).click()
    canvas.page.locator("#panel-diagram").get_by_role("button", name="Open the example", exact=True).click()
    canvas.page.get_by_role("alert").get_by_text("Fixture stop", exact=False).wait_for()


def check_missing_key_is_the_one_of_the_chosen_provider(browser):
    canvas = Canvas(browser, health=(503, {**NO_MODEL[1], "missing_key": "OPENAI_API_KEY"}))
    canvas.page.get_by_text("Set OPENAI_API_KEY on the server", exact=False).wait_for()
    assert "ANTHROPIC" not in canvas.page.locator(".sidebar").inner_text()


def check_price_without_transfers_is_a_subtotal(browser):
    canvas = opened(browser)
    canvas.price = {**price(30), "omitted_transfer_connections": [0]}
    canvas.page.get_by_role("button", name="Check again", exact=True).click()
    canvas.page.get_by_text("Subtotal $30/mo", exact=False).wait_for()
    canvas.page.locator("#tab-cost").click()
    cost = canvas.page.locator("#panel-cost").inner_text()
    assert "Subtotal" in cost and "transfer charge of 1 connection," in cost, cost
    canvas.page.locator("#tab-spec").click()
    canvas.page.locator("#panel-spec").get_by_text("Monthly subtotal", exact=False).wait_for()


def check_undo_clears_a_standards_result(browser):
    canvas = opened(browser)
    answer = {"passed": True, "violations": []}
    canvas.page.route("**/api/canvas/validate", lambda route: route.fulfill(json=answer))
    relabel(canvas, "web", "New local label")
    canvas.page.get_by_role("button", name="Add Resource").click()
    canvas.page.get_by_role("tab", name="standards").click()
    canvas.page.get_by_role("button", name="Check Standards", exact=True).click()
    result = canvas.page.get_by_text("Standards passed", exact=False)
    result.wait_for()
    canvas.page.get_by_role("button", name="Undo", exact=True).click()
    result.wait_for(state="detached")


def check_design_text_is_not_markup(browser):
    canvas = opened(browser)
    hostile = "<img src=x onerror=window.hacked=1>"
    relabel(canvas, "web", hostile)
    canvas.review = lambda body: {**single_review(body), "findings": [{**MONITOR, "message": hostile}]}
    canvas.page.locator("#tab-review").click()
    canvas.page.get_by_role("button", name="Run review", exact=True).click()
    canvas.page.get_by_role("button", name=f"Inspect {hostile}").wait_for()
    assert canvas.page.evaluate("window.hacked") is None


def check_database_finding_shows_its_part(browser, back):
    canvas = run_review(opened(browser, viewport={"width": 1440, "height": 900}))
    page = canvas.page
    row(canvas, BACKUP).click()
    node = page.locator('.react-flow__node[data-id="db"]')
    assert has_focus(node), "the database node has no focus"
    drawer = page.get_by_role("complementary", name="Edit Database")
    assert drawer.is_visible() and page.locator("#panel-review").is_visible()
    canvas.settle()
    part, inspector = node.bounding_box(), drawer.bounding_box()
    assert part["x"] + part["width"] <= inspector["x"], ("the inspector covers the part", part, inspector)
    if back == "Esc":
        page.keyboard.press("Escape")
    else:
        page.get_by_role("button", name=back, exact=True).click()
    assert has_focus(row(canvas, BACKUP)), "the focus did not return to the row"
    assert drawer.count() == 0


def check_finding_without_a_part_shows_in_the_report(browser):
    canvas = run_review(opened(browser))
    row(canvas, MONITOR).click()
    box = canvas.page.get_by_role("region", name="Report-level finding")
    assert MONITOR["recommendation"] in box.inner_text()
    canvas.page.keyboard.press("Escape")
    assert has_focus(row(canvas, MONITOR))
    assert box.count() == 0
    row(canvas, MONITOR).click()
    box.get_by_role("button", name="Back to finding", exact=True).click()
    assert has_focus(row(canvas, MONITOR))


def check_fixed_finding_moves_the_focus(browser):
    canvas = run_review(opened(browser, viewport={"width": 1440, "height": 900}))
    page = canvas.page
    row(canvas, BACKUP).click()
    drawer = page.get_by_role("complementary", name="Edit Database")
    drawer.get_by_label("Configuration", exact=False).fill("backup=true")
    drawer.get_by_role("button", name="Apply", exact=True).click()
    row(canvas, BACKUP).wait_for(state="detached")
    page.keyboard.press("Escape")
    assert has_focus(row(canvas, MONITOR)), "the next finding has no focus"
    page.get_by_role("status").get_by_text("That finding is gone.", exact=False).wait_for()


def check_phone_keeps_the_place(browser):
    canvas = opened(browser, viewport={"width": 1280, "height": 900})
    page = canvas.page
    page.set_viewport_size({"width": 375, "height": 812})
    last = page.get_by_role("button", name="Download YAML", exact=True).bounding_box()
    assert last["x"] + last["width"] <= 375, ("a summary action is cut off", last)
    run_review(canvas)
    panel = page.locator("#panel-review")
    panel.get_by_label("Show").select_option("blocking")
    row(canvas, BACKUP).scroll_into_view_if_needed()
    row(canvas, BACKUP).evaluate("element => element.closest('#panel-review').scrollBy(0, 60)")
    top = panel.evaluate("element => element.scrollTop")
    assert top > 0
    row(canvas, BACKUP).click()
    assert panel.is_hidden() and page.locator("#panel-diagram").is_visible()
    page.get_by_role("button", name="Back to finding", exact=True).click()
    assert has_focus(row(canvas, BACKUP))
    assert panel.get_by_label("Show").input_value() == "blocking"
    assert panel.evaluate("element => element.scrollTop") == top
    for name in ("Chat", "Workspace"):
        page.locator(".app__pane--active .pane-switch").get_by_role("button", name=name).click()
    assert panel.evaluate("element => element.scrollTop") == top
    assert panel.get_by_label("Show").input_value() == "blocking"
    assert page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth")


def check_list_keeps_its_scroll(browser):
    canvas = run_review(opened(browser, viewport={"width": 1280, "height": 500}))
    panel = canvas.page.locator("#panel-review")
    row(canvas, BACKUP).scroll_into_view_if_needed()
    panel.evaluate("element => element.scrollBy(0, 40)")
    top = panel.evaluate("element => element.scrollTop")
    assert top > 0
    row(canvas, BACKUP).click()
    canvas.settle()
    panel.evaluate("element => { element.scrollTop = 0; }")
    canvas.page.keyboard.press("Escape")
    assert has_focus(row(canvas, BACKUP))
    assert panel.evaluate("element => element.scrollTop") == top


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


def enter_design_key(page, key, action, message=KEY_REQUIRED):
    page.get_by_role("alert").get_by_text(message).wait_for()
    field = page.get_by_label("Server API key")
    assert field.get_attribute("type") == "password"
    assert field.evaluate("(element) => element === document.activeElement")
    field.fill(key)
    page.get_by_role("button", name=action, exact=True).click()
    field.wait_for(state="hidden")


def check_protected_design(browser, key, *, fallback):
    page, requests, state = open_panel(browser, key, protected_design=True, design_fallback=fallback)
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
    expected_analysis = [("/api/cost", True), ("/api/validate", True)]
    assert sorted(state["analysis_requests"]) == expected_analysis

    replacement_key = key + "-rotated"
    state["key"] = replacement_key
    prompt.fill(MODIFICATION)
    prompt.press("Enter")
    page.get_by_label("Server API key").wait_for()
    modify_body = {"spec": SPEC, "instruction": MODIFICATION}
    expected.append(("/api/modify/stream", modify_body, False))
    assert state["design_requests"] == expected
    enter_design_key(page, replacement_key, "Retry modification", KEY_REJECTED)
    page.get_by_text("Modified", exact=False).wait_for()
    expected.append(("/api/modify/stream", modify_body, True))
    if fallback:
        expected.append(("/api/modify", modify_body, True))
    assert state["design_requests"] == expected
    assert sorted(state["analysis_requests"]) == sorted(expected_analysis * 2)
    assert page.get_by_test_id("msg-user").all_text_contents() == [DESCRIPTION, MODIFICATION]
    assert page.evaluate("key => sessionStorage.getItem('cloudwright-api-key') === key", replacement_key)


def check_stage_retry(browser, key, action, retry, outcome, run_plan):
    page, requests, _ = open_panel(browser, key)
    screenshot = os.environ.get("CLOUDWRIGHT_PREVIEW_AUTH_SCREENSHOT") if not run_plan else None
    retry_stage(page, key, action, retry, outcome, screenshot)
    assert requests == [("terraform", run_plan, False), ("terraform", run_plan, True)]
    assert page.evaluate("key => sessionStorage.getItem('cloudwright-api-key') === key", key)
    assert page.evaluate("() => localStorage.getItem('cloudwright-api-key') === null")


def check_target_change(browser, key):
    page, requests, _ = open_panel(browser, key)
    page.get_by_role("button", name="Validate configuration", exact=True).click()
    page.get_by_role("button", name="Retry validation", exact=True).wait_for()
    page.get_by_role("button", name="Pulumi (Python)", exact=True).click()
    page.get_by_label("Server API key").wait_for(state="hidden")
    assert page.get_by_role("button", name="Validate configuration", exact=True).count() == 0
    retry_stage(page, key, "Run preview", "Retry preview", "Preview passed")
    assert requests == [("terraform", False, False), ("pulumi-python", True, False), ("pulumi-python", True, True)]


def check_blocked_storage(browser, key):
    page, requests, _ = open_panel(browser, key, storage_fails=True)
    retry_stage(page, key, "Validate configuration", "Retry validation", "Preview skipped")
    page.get_by_role("button", name="Run preview", exact=True).click()
    page.get_by_text("Preview passed", exact=True).wait_for()
    assert requests == [("terraform", False, False), ("terraform", False, True), ("terraform", True, True)]


def check_open_server(browser):
    page, requests, _ = open_panel(browser, None)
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
        check_edit_keeps_the_node_visible,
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
        check_browser_without_streams,
        check_retry_after_plain_401,
        check_stop,
        check_stop_after_design,
        check_drag_keeps_plan_result,
        check_drag_keeps_running_preview,
        check_late_plan_after_edit,
        check_late_price_keeps_positions,
        check_stored_unsendable_key,
        check_every_request_has_the_key,
        check_keyed_requests_refuse_redirects,
        check_setup_error_shows,
        check_change_replaces_price_and_score,
        check_plain_change_drops_old_price_and_score,
        check_cut_change_without_price_shows_none,
        check_cut_design_is_priced_and_checked,
        check_stop_hides_old_price_and_score,
        check_stop_during_the_late_price,
        check_turn_results_keep_positions,
        check_rejected_key_has_its_own_message,
        check_late_price_after_new,
        check_late_check_result_after_edit,
        check_stop_during_the_plain_request,
        check_late_price_keeps_running_preview,
        check_edit_during_the_late_price,
        check_stop_before_the_design,
        check_start_screen_without_a_model_key,
        check_start_screen_offers_three_ways,
        check_open_a_file,
        check_bad_file_is_named,
        check_open_asks_for_the_server_key,
        check_late_open_keeps_the_new_design,
        check_edit_shows_at_once_and_cancels_the_older_request,
        check_quick_edits_ask_one_price,
        check_failed_price_clears_the_old_one,
        check_drag_asks_nothing,
        check_undo_and_check_again,
        check_unpriced_part_is_unknown,
        check_every_price_asks_for_known_prices_only,
        check_framework_without_checks_shows,
        check_review_shows_a_framework_without_checks,
        check_hidden_review_asks_nothing,
        check_second_inspect_moves_the_drawer,
        check_failed_review_does_not_say_that_a_finding_is_gone,
        check_filter_that_hides_a_finding_says_so,
        check_escape_on_a_dialog_keeps_the_finding,
        check_open_moves_the_focus_and_says_so,
        check_open_error_shows_on_a_phone,
        check_missing_key_is_the_one_of_the_chosen_provider,
        check_price_without_transfers_is_a_subtotal,
        check_undo_clears_a_standards_result,
        check_design_text_is_not_markup,
        check_a_less_severe_failure_shows_as_partial,
        check_c4_export_names_its_file,
        check_image_error_saves_no_file,
        check_review_compares_with_a_baseline,
        check_late_review_after_edit,
        check_finding_without_a_part_shows_in_the_report,
        check_fixed_finding_moves_the_focus,
        check_phone_keeps_the_place,
        check_list_keeps_its_scroll,
    ):
        yield check.__name__.removeprefix("check_").replace("_", " "), partial(check, browser)

    for back in ("Esc", "Back to finding", "Close panel"):
        yield f"database finding, {back}", partial(check_database_finding_shows_its_part, browser, back)
    for name, content_type, data in (
        ("SVG", "image/svg+xml", b"<svg xmlns='http://www.w3.org/2000/svg'/>"),
        ("PNG", "image/png", b"\x89PNG\r\n\x1a\nfixture"),
    ):
        check = partial(check_image_button_saves_an_image, browser, name, content_type, data)
        yield f"{name} button saves an image", check
    for cut, name in (("", "ends"), ("drop", "drops")):
        yield f"stream {name} after a change", partial(check_stream_cut_after_design, browser, cut)
        for path in ("design", "modify"):
            yield f"stream {name} without a {path}", partial(check_stream_without_design, browser, path, cut)
    for cut, name in (("", "ends"), ("drop", "drops")):
        yield f"stream {name}: the change is priced", partial(check_cut_change_is_priced_and_checked, browser, cut)
    for status in (502, 504):
        yield f"gateway {status} sends one request", partial(check_gateway_error_sends_one_request, browser, status)
    for path in ("design", "modify"):
        yield f"stream error: {path}", partial(check_stream_error, browser, path)
    yield "stream error after a change", partial(check_stream_error, browser, "modify", partial_design=True)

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
                print(f"FAIL {name}: {type(error).__name__}: {error}", flush=True)
            finally:
                for context in browser.contexts:
                    context.close()
        browser.close()
    print(f"{total - len(failed)} of {total} canvas checks passed.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
