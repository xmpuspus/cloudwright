"""Check packaged Preview authentication with a loopback-only browser fixture."""

import json
import os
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
            event = {"stage": "done", "spec": SPEC, "yaml": "name: Plan fixture"}
            if path.endswith("/stream"):
                return route.fulfill(content_type="text/event-stream", body=f"data: {json.dumps(event)}\n\n")
            return route.fulfill(json=event)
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
        file = (STATIC / (path.strip("/") or "index.html")).resolve()
        if not file.is_relative_to(STATIC) or not file.is_file():
            return route.abort()
        return route.fulfill(path=file)

    page.route("**/*", reply)
    page.goto(ORIGIN)
    if not protected_design:
        prompt = page.get_by_label("Describe your architecture")
        prompt.fill(DESCRIPTION)
        prompt.press("Enter")
        page.locator("#tab-plan").click()
    return page, requests, other_requests, state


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
    if not fallback:
        state["key"] = replacement_key + "-again"
        prompt.fill("Resize the local service")
        prompt.press("Enter")
        field = page.get_by_label("Server API key")
        field.wait_for()
        assert state["design_requests"] == [
            *expected,
            ("/api/modify/stream", {"spec": SPEC, "instruction": "Resize the local service"}, False),
        ]

        page.locator('.react-flow__node[data-id="web"]').click()
        drawer = page.get_by_role("complementary", name="Edit Web")
        drawer.get_by_label("Label", exact=True).fill("New local label")
        drawer.get_by_role("button", name="Apply", exact=True).click()
        field.wait_for(state="hidden")
        assert page.get_by_text("New local label", exact=True).count() > 0
        assert len(state["design_requests"]) == len(expected) + 1
    page.close()


def main():
    fixture_key = os.environ["CLOUDWRIGHT_PREVIEW_FIXTURE_API_KEY"]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(args=["--disable-background-networking"])
        for action, retry, outcome, run_plan in (
            ("Validate configuration", "Retry validation", "Preview skipped", False),
            ("Run preview", "Retry preview", "Preview passed", True),
        ):
            page, requests, redirect_requests, state = open_panel(browser, fixture_key)
            screenshot = os.environ.get("CLOUDWRIGHT_PREVIEW_AUTH_SCREENSHOT") if not run_plan else None
            retry_stage(page, fixture_key, action, retry, outcome, screenshot)
            assert requests == [("terraform", run_plan, False), ("terraform", run_plan, True)]
            assert page.evaluate("key => sessionStorage.getItem('cloudwright-api-key') === key", fixture_key)
            assert page.evaluate("() => localStorage.getItem('cloudwright-api-key') === null")
            state["redirect"] = True
            page.get_by_role("button", name=action, exact=True).click()
            page.get_by_role("alert").wait_for()
            assert len(requests) == 3 and requests[-1] == ("terraform", run_plan, True) and not redirect_requests
            page.close()

        page, requests, _, _ = open_panel(browser, fixture_key)
        page.get_by_role("button", name="Validate configuration", exact=True).click()
        page.get_by_role("button", name="Retry validation", exact=True).wait_for()
        page.get_by_role("button", name="Pulumi (Python)", exact=True).click()
        page.get_by_label("Server API key").wait_for(state="hidden")
        retry_stage(page, fixture_key, "Run preview", "Retry preview", "Preview passed")
        assert requests == [("terraform", False, False), ("pulumi-python", True, False), ("pulumi-python", True, True)]
        page.close()

        page, requests, _, _ = open_panel(browser, fixture_key, storage_fails=True)
        retry_stage(page, fixture_key, "Validate configuration", "Retry validation", "Preview skipped")
        page.get_by_role("button", name="Run preview", exact=True).click()
        page.get_by_text("Preview passed", exact=True).wait_for()
        assert requests == [("terraform", False, False), ("terraform", False, True), ("terraform", True, True)]
        page.close()

        page, requests, _, _ = open_panel(browser, None)
        page.get_by_role("button", name="Validate configuration", exact=True).click()
        page.get_by_text("Preview skipped", exact=True).wait_for()
        page.get_by_role("button", name="Run preview", exact=True).click()
        page.get_by_text("Preview passed", exact=True).wait_for()
        assert requests == [("terraform", False, True), ("terraform", True, True)]
        check_protected_design(browser, fixture_key, fallback=False)
        check_protected_design(browser, fixture_key, fallback=True)
        browser.close()
    print(
        "Packaged Preview authentication, stage retry, target change, storage, redirect and open-server checks passed."
    )
    print("Protected design, editing, and fallback analysis checks passed.")


if __name__ == "__main__":
    main()
