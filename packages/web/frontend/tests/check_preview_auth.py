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
    "components": [
        {"id": "web", "provider": "aws", "service": "ec2", "tier": 2, "label": "Web", "config": {"count": 2}}
    ],
    "connections": [],
}


def open_panel(
    browser, key, *, storage_fails=False, hold_response=False, protected_design=False, design_fallback=False
):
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
    if hold_response:
        page.add_init_script("""
            const originalFetch = window.fetch.bind(window);
            window.fetch = async (resource, options) => {
                if (resource !== "/api/plan" || document.body.dataset.holdPlanResponse !== "true") {
                    return originalFetch(resource, options);
                }
                const response = await originalFetch(resource, { ...options, signal: undefined });
                return new Promise((resolve) => {
                    window.addEventListener("release-plan-fixture", () => {
                        document.body.dataset.oldPlanAborted = String(options.signal.aborted);
                        resolve(response);
                    }, { once: true });
                    document.body.dataset.oldPlanHeld = "true";
                });
            };
        """)
    requests = []
    other_requests = []
    state = {
        "redirect": False,
        "old_result": False,
        "counts": [],
        "design_requests": [],
        "analysis_requests": [],
        "protect_panels": False,
    }

    def reply(route):
        request = route.request
        if request.url.startswith(OTHER + "/"):
            other_requests.append(True)
            return route.abort()
        if not request.url.startswith(ORIGIN + "/"):
            return route.abort()
        path = request.url[len(ORIGIN) :]
        if path == "/api/health/catalog":
            return route.fulfill(
                json={"capabilities": {"catalog_ready": True, "generation_configured": protected_design}}
            )
        if path == "/api/spec/example":
            return route.fulfill(json={"spec": SPEC})
        if protected_design and path in ("/api/design/stream", "/api/design", "/api/modify/stream", "/api/modify"):
            accepted = request.header_value("x-api-key") == key
            state["design_requests"].append((path, accepted))
            if not accepted:
                return route.fulfill(status=401, json={"detail": "Invalid or missing API key"})
            if design_fallback and path.endswith("/stream"):
                return route.fulfill(status=503, json={"detail": "Fixture stream unavailable"})
            event = {"stage": "done", "spec": SPEC, "yaml": "name: Plan fixture"}
            if path.endswith("/stream"):
                return route.fulfill(content_type="text/event-stream", body=f"data: {json.dumps(event)}\n\n")
            return route.fulfill(json=event)
        if path in ("/api/cost", "/api/validate"):
            validate_panel = (
                state["protect_panels"] and path == "/api/validate" and request.post_data_json["compliance"] == ["soc2"]
            )
            if protected_design or validate_panel:
                accepted = request.header_value("x-api-key") == key
                state["analysis_requests"].append((path, accepted))
                if not accepted:
                    return route.fulfill(status=401, json={"detail": "Invalid or missing API key"})
            return route.fulfill(json={"estimate": None} if path == "/api/cost" else {"results": []})
        if path == "/api/download" and state["protect_panels"]:
            accepted = request.header_value("x-api-key") == key
            state["analysis_requests"].append((path, accepted))
            if not accepted:
                return route.fulfill(status=401, json={"detail": "Invalid or missing API key"})
            return route.fulfill(content_type="text/yaml", body="name: Plan fixture\n")
        if path == "/api/plan":
            data = request.post_data_json
            state["counts"].append(data["spec"]["components"][0]["config"]["count"])
            accepted = request.header_value("x-api-key") == key
            requests.append((data["target"], data["run_plan"], accepted))
            if not accepted:
                return route.fulfill(status=401, json={"detail": "Invalid or missing API key"})
            if state["redirect"]:
                return route.fulfill(status=302, headers={"Location": OTHER + "/redirect-fixture"})
            message = "Result from old architecture" if state["old_result"] else "Fixture passed"
            stage = {"status": "passed", "message": message}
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
    if protected_design:
        prompt = page.get_by_label("Describe your architecture")
        prompt.fill("Show a local plan fixture")
        prompt.press("Enter")
        field = page.get_by_label("Server API key")
        field.wait_for()
        assert state["design_requests"] == [("/api/design/stream", False)]
        assert field.evaluate("(element) => element === document.activeElement && element.type === 'password'")
        field.fill(key)
        page.get_by_role("button", name="Retry design", exact=True).click()
        page.get_by_text("Designed", exact=False).wait_for()
    else:
        page.get_by_role("button", name="Open example", exact=True).click()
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


def check_protected_design(browser, key, *, fallback):
    page, requests, _, state = open_panel(browser, key, protected_design=True, design_fallback=fallback)
    page.get_by_role("button", name="Validate configuration", exact=True).click()
    page.get_by_text("Preview skipped", exact=True).wait_for()
    assert requests == [("terraform", False, True)]
    expected_analysis = [("/api/cost", True), ("/api/validate", True)]
    assert sorted(state["analysis_requests"]) == expected_analysis

    prompt = page.get_by_label("Describe your architecture")
    prompt.fill("Add a local backup")
    prompt.press("Enter")
    page.get_by_text("Modified", exact=False).wait_for()
    expected = [("/api/design/stream", False), ("/api/design/stream", True)]
    if fallback:
        expected.append(("/api/design", True))
    expected.append(("/api/modify/stream", True))
    if fallback:
        expected.append(("/api/modify", True))
    assert state["design_requests"] == expected
    assert sorted(state["analysis_requests"]) == sorted(expected_analysis * 2)
    page.close()


def check_stale_revision(browser, fixture_key):
    page, requests, _, state = open_panel(browser, fixture_key, hold_response=True)
    retry_stage(page, fixture_key, "Validate configuration", "Retry validation", "Preview skipped")
    state["old_result"] = True
    page.evaluate("document.body.dataset.holdPlanResponse = 'true'")
    page.get_by_role("button", name="Run preview", exact=True).click()
    page.locator("body[data-old-plan-held=true]").wait_for()
    page.get_by_role("tab", name="diagram", exact=True).click()
    page.locator('.react-flow__node[data-id="web"]').click()
    inspector = page.get_by_role("complementary", name="Edit Web")
    inspector.get_by_label("Configuration, one key=value per line").fill("count=3")
    inspector.get_by_role("button", name="Apply", exact=True).click()
    inspector.get_by_role("button", name="Close panel").click()
    page.locator("#tab-plan").click()
    page.get_by_text("No infrastructure check has run.").wait_for()
    page.evaluate("""async () => {
        document.body.dataset.holdPlanResponse = "false";
        window.dispatchEvent(new Event("release-plan-fixture"));
        await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    }""")
    assert page.locator("body").get_attribute("data-old-plan-aborted") == "true"
    assert page.get_by_text("Result from old architecture", exact=True).count() == 0
    state["old_result"] = False
    page.get_by_role("button", name="Run preview", exact=True).click()
    page.get_by_text("Preview passed", exact=True).wait_for()
    assert state["counts"] == [2, 2, 2, 3]
    assert requests[-1] == ("terraform", True, True)
    page.close()


def check_protected_tabs(browser, fixture_key):
    page, _, _, state = open_panel(browser, fixture_key)
    retry_stage(page, fixture_key, "Validate configuration", "Retry validation", "Preview skipped")
    state["protect_panels"] = True
    page.get_by_role("tab", name="validate", exact=True).click()
    with page.expect_response("**/api/validate") as validation:
        page.get_by_role("button", name="SOC 2", exact=True).click()
    assert validation.value.ok
    page.get_by_role("tab", name="spec", exact=True).click()
    with page.expect_response("**/api/download") as download:
        page.get_by_role("tab", name="YAML Source", exact=True).click()
    assert download.value.ok
    assert state["analysis_requests"] == [("/api/validate", True), ("/api/download", True)], state["analysis_requests"]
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
        check_protected_tabs(browser, fixture_key)
        check_stale_revision(browser, fixture_key)
        browser.close()
    print(
        "Product Preview authentication, stage retry, target change, storage, redirect, "
        "open-server and stale-revision checks passed."
    )
    print("Protected design, editing, and analysis checks passed.")


if __name__ == "__main__":
    main()
