import { expect, test, type Page } from "@playwright/test";
import { readFile } from "node:fs/promises";

test.beforeEach(async ({ context }, testInfo) => {
  // The loopback acceptance server trusts the local fixture proxy header.
  const octet = (testInfo.line % 250) + 1;
  await context.setExtraHTTPHeaders({ "X-Forwarded-For": "192.0.2." + octet });
});

async function openExample(page: Page) {
  await page.goto("/");
  await expect(page.getByText("Prompt-based design requires a configured model key.")).toBeVisible();
  await expect(page.getByRole("textbox", { name: "Describe your architecture" })).toBeDisabled();
  await page.getByRole("button", { name: "Open example", exact: true }).click();
  await expect(page.locator('.react-flow__node[data-id="web"]')).toBeVisible();
  await expect(page.locator(".summary")).toContainText("$576/mo");
}

async function holdArchitectureResponse(page: Page, path: string) {
  await page.addInitScript((target) => {
    const fetchResponse = window.fetch.bind(window);
    window.fetch = async (resource, options) => {
      if (typeof resource !== "string" || !resource.endsWith(target) ||
          document.body.dataset.holdArchitectureResponse !== "true") {
        return fetchResponse(resource, options);
      }
      const response = await fetchResponse(resource, { ...options, signal: undefined });
      return new Promise<Response>((resolve) => {
        window.addEventListener("release-architecture-response", () => resolve(response), { once: true });
        document.body.dataset.architectureResponseHeld = "true";
      });
    };
  }, path);
}

async function releaseArchitectureResponse(page: Page) {
  await page.evaluate(async () => {
    document.body.dataset.holdArchitectureResponse = "false";
    window.dispatchEvent(new Event("release-architecture-response"));
    await new Promise<void>((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve())));
  });
}

async function editWeb(page: Page, count: number, scaling: boolean) {
  const node = page.locator('.react-flow__node[data-id="web"]');
  const drawer = page.getByRole("complementary", { name: "Edit Web Servers" });
  if (!await drawer.isVisible()) await node.click();
  await drawer.getByLabel("Configuration, one key=value per line").fill(
    `instance_type=m5.large\ncount=${count}\nauto_scaling=${scaling}`,
  );
  await drawer.getByRole("button", { name: "Apply", exact: true }).click();
  await expect(drawer.getByLabel("Configuration, one key=value per line")).toHaveValue(
    new RegExp(`count=${count}`),
  );
  await drawer.getByRole("button", { name: "Close panel" }).click();
}

test("open, edit, undo, recheck, download and reopen without generation", async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await openExample(page);
  await expect(page.locator(".summary")).toContainText("Subtotal $576/mo");
  await page.getByRole("tab", { name: "cost", exact: true }).click();
  const cost = page.getByRole("tabpanel", { name: "cost" });
  await expect(cost.getByRole("row", { name: /Priced subtotal.*575.59/ })).toBeVisible();
  await expect(cost.getByText("The subtotal excludes transfer charges for 3 connections.")).toBeVisible();
  await page.getByRole("tab", { name: "diagram", exact: true }).click();
  await editWeb(page, 4, true);
  await expect(page.locator(".summary")).toContainText("$716/mo");
  await page.getByRole("button", { name: "Undo", exact: true }).click();
  await expect(page.locator(".summary")).toContainText("$576/mo");
  const recheck = page.waitForResponse((response) => response.url().endsWith("/api/validate"));
  await page.getByRole("button", { name: "Recheck", exact: true }).click();
  expect((await recheck).ok()).toBe(true);
  await page.screenshot({ path: testInfo.outputPath("desktop-editor.png") });

  const [saved] = await Promise.all([
    page.waitForEvent("download"),
    page.getByRole("button", { name: "Download YAML" }).click(),
  ]);
  const buffer = await readFile(await saved.path());
  expect(saved.suggestedFilename()).toBe("3-tier-web-application.yaml");
  expect(buffer.toString()).toMatch(/count: 2\b/);
  await page.getByLabel("Current architecture file").setInputFiles({
    name: saved.suggestedFilename(),
    mimeType: "application/yaml",
    buffer,
  });
  await expect(page.locator(".summary")).toContainText("$576/mo");
  await page.getByRole("tab", { name: "export", exact: true }).click();
  await page.getByRole("button", { name: /C4 container diagram/ }).click();
  await expect(page.getByText("architecture.d2", { exact: true })).toBeVisible();
  const [diagram] = await Promise.all([
    page.waitForEvent("download"),
    page.getByRole("tabpanel", { name: "export" }).getByRole("button", { name: "Download", exact: true }).click(),
  ]);
  expect(diagram.suggestedFilename()).toBe("architecture.d2");
  expect(await readFile(await diagram.path(), "utf8")).toContain("# C4 Level 2");
});

test("keep the mobile finding filter and restore keyboard focus when a resource changes", async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 375, height: 812 });
  await openExample(page);
  await page.screenshot({ path: testInfo.outputPath("mobile-editor.png") });
  const workspace = page.getByRole("main");
  const sidebar = page.getByRole("complementary").first();
  await page.getByRole("tab", { name: "review", exact: true }).click();
  await page.getByRole("button", { name: "Run review", exact: true }).click();
  const backup = page.getByRole("button", { name: /Inspect .*has no backup or point-in-time recovery/ });
  await expect(backup).toBeVisible();
  await page.getByLabel("Filter findings").selectOption("resource");
  await workspace.getByRole("button", { name: "Chat", exact: true }).click();
  await sidebar.getByRole("button", { name: "Workspace", exact: true }).click();
  await expect(page.getByRole("tab", { name: "review", exact: true })).toHaveAttribute("aria-selected", "true");
  await expect(page.getByLabel("Filter findings")).toHaveValue("resource");

  await backup.focus();
  const scrollTop = await page.locator("#panel-review").evaluate((panel) => panel.scrollTop);
  await page.keyboard.press("Enter");
  const inspector = page.getByRole("complementary", { name: "Edit PostgreSQL Database" });
  await expect(inspector.getByRole("button", { name: "Back to finding" })).toBeFocused();
  await page.screenshot({ path: testInfo.outputPath("mobile-finding-inspector.png"), animations: "disabled" });
  await page.keyboard.press("Escape");
  await expect(backup).toBeFocused();
  expect(await page.locator("#panel-review").evaluate((panel) => panel.scrollTop)).toBe(scrollTop);

  await page.keyboard.press("Enter");
  await expect(inspector.getByRole("button", { name: "Back to finding" })).toBeFocused();
  await page.locator(".react-flow__pane").click({ position: { x: 8, y: 200 } });
  await expect(backup).toBeFocused();

  await page.keyboard.press("Enter");
  const config = inspector.getByLabel("Configuration, one key=value per line");
  await config.fill((await config.inputValue()) + "\nbackup=true");
  await inspector.getByRole("button", { name: "Apply", exact: true }).click();
  await inspector.getByRole("button", { name: "Back to finding" }).click();
  await expect(backup).toHaveCount(0);
  await expect(page.getByText("The original finding is no longer in this view.", { exact: false })).toBeVisible();
  await expect(page.getByLabel("Filter findings")).toHaveValue("resource");
});

test("late cost, validation and review responses cannot overwrite an edit", async ({ page }) => {
  await page.addInitScript(() => {
    const originalFetch = window.fetch.bind(window);
    window.fetch = async (resource, init) => {
      if (typeof resource === "string" && /\/api\/(cost|validate|review)$/.test(resource) && init?.body) {
        const request = JSON.parse(String(init.body));
        const count = request.spec?.components?.find((component: { id: string }) => component.id === "web")?.config.count;
        const hold = resource.endsWith("/review") ? count === 2 && request.well_architected : count === 3;
        if (hold) {
          // Hold completed server responses even after the browser asks to cancel their requests.
          const response = await originalFetch(resource, { ...init, signal: undefined });
          return new Promise<Response>((resolve) => {
            window.addEventListener("complete-older-analysis", () => resolve(response), { once: true });
            document.body.dataset.heldAnalysis = String(Number(document.body.dataset.heldAnalysis || 0) + 1);
          });
        }
      }
      return originalFetch(resource, init);
    };
  });

  await openExample(page);
  const initialValidation = await page.locator(".summary .badge").textContent();
  await page.getByRole("tab", { name: "review", exact: true }).click();
  await page.getByLabel("Include Well-Architected checks").check();
  await page.getByRole("button", { name: "Run review", exact: true }).click();
  await expect(page.locator("body")).toHaveAttribute("data-held-analysis", "1");
  await page.getByRole("tab", { name: "diagram", exact: true }).click();
  await editWeb(page, 3, false);
  await expect(page.locator("body")).toHaveAttribute("data-held-analysis", "3");

  await editWeb(page, 4, true);
  await expect(page.locator(".summary")).toContainText("$716/mo");
  await expect(page.locator(".summary .badge")).toHaveText(initialValidation ?? "");
  await page.evaluate(() => window.dispatchEvent(new Event("complete-older-analysis")));
  await page.getByRole("tab", { name: "review", exact: true }).click();
  await expect(page.getByRole("heading", { name: /^Findings/ })).toBeVisible();
  await expect(page.getByText("No auto-scaling on compute components", { exact: true })).toHaveCount(0);
  await expect(page.locator(".summary")).toContainText("$716/mo");
  await expect(page.locator(".summary .badge")).toHaveText(initialValidation ?? "");
});

test("compare files using the real review API and return from global findings", async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await openExample(page);
  const base = await page.evaluate(async () => (await (await fetch("/api/spec/example")).json()).spec);
  const head = JSON.parse(JSON.stringify(base));
  head.components.find((component: { id: string }) => component.id === "web").config.count = 4;
  head.constraints = { budget_monthly: 650 };
  base.constraints = { budget_monthly: 650 };
  head.cost_estimate = { monthly_total: 575.59 };
  await page.getByLabel("Current architecture file").setInputFiles({
    name: "current.json",
    mimeType: "application/json",
    buffer: Buffer.from(JSON.stringify(head)),
  });
  await expect(page.locator(".summary")).toContainText("$716/mo");
  await page.getByRole("tab", { name: "review", exact: true }).click();
  await expect(page.getByText("Current: current.json", { exact: true })).toBeVisible();
  await page.getByLabel("Baseline architecture file").setInputFiles({
    name: "baseline.json",
    mimeType: "application/json",
    buffer: Buffer.from(JSON.stringify(base)),
  });
  await expect(page.getByText("Baseline: baseline.json", { exact: true })).toBeVisible();
  const [request] = await Promise.all([
    page.waitForRequest((candidate) => candidate.url().endsWith("/api/review/change")),
    page.getByRole("button", { name: "Run review", exact: true }).click(),
  ]);
  expect(request.postDataJSON().head.cost_estimate.monthly_total).toBe(575.59);
  await expect(page.getByText("web.config.count", { exact: true })).toBeVisible();
  await expect(page.getByText("$575.59", { exact: true })).toBeVisible();
  await expect(page.getByText("$715.75", { exact: true })).toBeVisible();
  await expect(page.getByText("Priced subtotal change / month", { exact: true })).toBeVisible();
  await expect(page.getByText("$140.16", { exact: true }).first()).toBeVisible();
  await expect(page.locator(".review-totals")).toContainText("Review modeAdvisory");
  await expect(page.locator(".review-totals")).toContainText("Current blocking control findings2");
  await expect(page.locator(".review-checks")).toContainText([/Compliance validatorsCompleted/]);
  const diagram = page.getByRole("region", { name: "Architecture under review" });
  await expect.poll(async () => {
    const node = await diagram.locator('.react-flow__node[data-id="web"]').boundingBox();
    const pane = await diagram.boundingBox();
    return !!node && !!pane && node.x >= pane.x && node.x + node.width <= pane.x + pane.width;
  }).toBe(true);
  await page.locator("#panel-review").evaluate((panel) => { panel.scrollTop = 0; });
  await page.screenshot({ path: testInfo.outputPath("desktop-review-summary.png"), animations: "disabled" });
  const logging = page.getByRole("button", { name: /Inspect No logging service found/ });
  await logging.focus();
  await page.keyboard.press("Enter");
  const global = page.getByRole("region", { name: "Report-level finding" });
  await expect(global.getByRole("button", { name: "Back to finding" })).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(logging).toBeFocused();
  await expect(diagram).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("desktop-change-review.png") });

  await logging.focus();
  await page.keyboard.press("Enter");
  await expect(global).toBeVisible();
  const policy = page.getByRole("combobox", { name: "Compliance framework", exact: true });
  await policy.selectOption("hipaa");
  await expect(global).toHaveCount(0);
  await policy.selectOption("soc2");
  await logging.focus();
  await page.keyboard.press("Enter");
  await expect(global).toBeVisible();
  await page.getByLabel("Filter findings").selectOption("resolved");
  await page.getByRole("button", { name: "Remove baseline" }).click();
  await expect(global).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "Architecture review" })).toBeVisible();
  await expect(page.getByLabel("Filter findings")).toHaveValue("all");
  await expect(page.getByRole("button", { name: /Inspect .*has no backup or point-in-time recovery/ })).toBeVisible();
  await expect(page.getByText("Over budget by at least $65.75", { exact: true })).toBeVisible();
});

test("a failed paired recheck clears the earlier review result", async ({ page }) => {
  await openExample(page);
  const spec = await page.evaluate(async () => (await (await fetch("/api/spec/example")).json()).spec);
  await page.getByRole("tab", { name: "review", exact: true }).click();
  await page.getByLabel("Baseline architecture file").setInputFiles({
    name: "baseline.json", mimeType: "application/json", buffer: Buffer.from(JSON.stringify(spec)),
  });
  const run = page.getByRole("button", { name: "Run review", exact: true });
  await run.click();
  const blockers = page.locator(".review-totals dt").filter({ hasText: "Introduced blockers" });
  await expect(blockers).toBeVisible();
  await page.route("**/api/review/change", (route) => route.fulfill({
    status: 503, json: { detail: "Review service unavailable" },
  }));
  await run.click();
  await expect(page.getByRole("alert")).toContainText("Review service unavailable");
  await expect(blockers).toHaveCount(0);
});

test("dragging a node keeps pricing and does not refresh a hidden paired review", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await openExample(page);
  const spec = await page.evaluate(async () => (await (await fetch("/api/spec/example")).json()).spec);
  await page.getByRole("tab", { name: "review", exact: true }).click();
  await page.getByLabel("Baseline architecture file").setInputFiles({
    name: "baseline.json", mimeType: "application/json", buffer: Buffer.from(JSON.stringify(spec)),
  });
  await page.getByRole("button", { name: "Run review", exact: true }).click();
  await expect(page.locator(".review-totals dt").filter({ hasText: "Introduced blockers" })).toBeVisible();
  await page.getByRole("tab", { name: "diagram", exact: true }).click();
  const web = page.locator('.react-flow__node[data-id="web"]');
  const from = await web.boundingBox();
  if (!from) throw new Error("Web node is not visible");
  const requests: string[] = [];
  page.on("request", (request) => {
    if (/\/api\/(cost|validate|review\/change)$/.test(request.url())) requests.push(request.url());
  });
  await page.mouse.move(from.x + from.width / 2, from.y + from.height / 2);
  await page.mouse.down();
  await page.mouse.move(from.x + from.width / 2 + 38, from.y + from.height / 2 + 18, { steps: 5 });
  await page.mouse.up();
  await expect.poll(async () => (await web.boundingBox())?.x).not.toBe(from.x);
  await expect(page.locator(".summary")).toContainText("$576/mo");
  const analysisRequest = await page.waitForRequest((candidate) => (
    /\/api\/(cost|validate|review\/change)$/.test(candidate.url())
  ), { timeout: 800 }).catch((error: Error) => {
    if (error.name !== "TimeoutError") throw error;
    return null;
  });
  expect(analysisRequest).toBeNull();
  expect(requests).toEqual([]);
});

test("removing the baseline cancels a replacement that is still opening", async ({ page }) => {
  await holdArchitectureResponse(page, "/api/spec/open");
  await openExample(page);
  const { spec } = await (await page.request.get("/api/spec/example")).json();
  const contents = Buffer.from(JSON.stringify(spec));
  await page.getByRole("tab", { name: "review", exact: true }).click();
  const input = page.getByLabel("Baseline architecture file");
  await input.setInputFiles({ name: "first-baseline.json", mimeType: "application/json", buffer: contents });
  await expect(page.getByText("Baseline: first-baseline.json", { exact: true })).toBeVisible();
  await page.evaluate(() => { document.body.dataset.holdArchitectureResponse = "true"; });
  try {
    await input.setInputFiles({ name: "late-baseline.json", mimeType: "application/json", buffer: contents });
    await expect(page.locator("body")).toHaveAttribute("data-architecture-response-held", "true");
    const open = page.getByRole("button", { name: "Open baseline file", exact: true });
    await expect(open).toBeDisabled();
    await page.getByRole("button", { name: "Remove baseline", exact: true }).click();
    await expect(open).toBeEnabled();
    await releaseArchitectureResponse(page);
    await expect(page.getByText("No baseline selected", { exact: true })).toBeVisible();
    await expect(page.getByRole("heading", { name: "Architecture review", exact: true })).toBeVisible();
  } finally {
    await releaseArchitectureResponse(page);
  }
});

test("an unknown instance keeps the total unknown and undo restores the previous file", async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await openExample(page);
  const current = await page.evaluate(async () => (await (await fetch("/api/spec/example")).json()).spec);
  const file = page.getByLabel("Current architecture file");
  await file.setInputFiles({
    name: "before.json",
    mimeType: "application/json",
    buffer: Buffer.from(JSON.stringify(current)),
  });
  await page.getByRole("tab", { name: "review", exact: true }).click();
  await expect(page.getByText("Current: before.json", { exact: true })).toBeVisible();

  current.components.find((component: { id: string }) => component.id === "web").config.instance_type = "m5.unlisted";
  await file.setInputFiles({
    name: "after.json",
    mimeType: "application/json",
    buffer: Buffer.from(JSON.stringify(current)),
  });
  await expect(page.locator(".summary")).toContainText("Total cost unknown");
  await page.getByRole("tab", { name: "cost", exact: true }).click();
  const cost = page.getByRole("tabpanel", { name: "cost" });
  await expect(cost.getByRole("row", { name: /web Unpriced/ })).toBeVisible();
  await expect(cost.getByRole("row", { name: /Priced subtotal.*435.43/ })).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("partial-cost-estimate.png") });

  await page.getByRole("tab", { name: "review", exact: true }).click();
  await expect(page.getByText("Current: after.json", { exact: true })).toBeVisible();
  await page.getByLabel("Baseline architecture file").setInputFiles({
    name: "unpriced-baseline.json",
    mimeType: "application/json",
    buffer: Buffer.from(JSON.stringify(current)),
  });
  await expect(page.getByText("Baseline: unpriced-baseline.json", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Run review", exact: true }).click();
  const review = page.getByRole("tabpanel", { name: "review" });
  await expect(review.getByText("Base priced subtotal / month")).toBeVisible();
  await expect(review.getByText("Current priced subtotal / month")).toBeVisible();
  await expect(review.getByText("$435.43", { exact: true })).toHaveCount(2);
  await page.screenshot({ path: testInfo.outputPath("paired-partial-pricing.png") });
  await page.getByRole("button", { name: "Undo", exact: true }).click();
  await expect(page.getByText("Current: before.json", { exact: true })).toBeVisible();
  await expect(page.locator(".summary")).toContainText("$576/mo");
});

test("keep generated budget evidence and its quote together through download and recheck", async ({ page, request }) => {
  const example = (await (await request.get("/api/spec/example")).json()).spec;
  example.constraints = { budget_monthly: 600 };
  example.connections.forEach((connection: { estimated_monthly_gb?: number | null }) => {
    connection.estimated_monthly_gb = 0;
  });
  example.connections[0].estimated_monthly_gb = null;
  const priced = await request.post("/api/cost", {
    data: { spec: example, require_known: true, workload_profile: "large", assess_requirements: true },
  });
  expect(priced.ok()).toBe(true);
  const { estimate, requirements } = await priced.json();
  const design = {
    ...example,
    cost_estimate: estimate,
    metadata: {
      ...example.metadata, requirements, workload_profile: "large",
      design_pricing: { pricing_tier: "on_demand", workload_profile: "large" },
    },
  };
  const budget = requirements.find((row: { name: string }) => row.name === "budget");
  expect(budget).toMatchObject({ limit: 600, status: "violated", observed: estimate.monthly_total });
  await page.route("**/api/health/catalog", (route) => route.fulfill({
    json: { capabilities: { generation_configured: true, catalog_ready: true } },
  }));
  await page.route("**/api/design/stream", (route) => route.fulfill({
    contentType: "text/event-stream",
    body: [
      { stage: "generated", spec: design, yaml: "" },
      { stage: "done", spec: design, yaml: "" },
    ].map((message) => "data: " + JSON.stringify(message) + "\n\n").join(""),
  }));
  const costRequests: unknown[] = [];
  page.on("request", (outbound) => {
    if (outbound.url().endsWith("/api/cost")) costRequests.push(outbound.postDataJSON());
  });
  await page.goto("/");
  const description = page.getByRole("textbox", { name: "Describe your architecture" });
  await expect(description).toBeEnabled();
  await description.fill("Generate an architecture with a $600 budget");
  await page.getByRole("button", { name: "Send", exact: true }).click();
  const displayed = "$" + Math.round(estimate.monthly_total) + "/mo";
  await expect(page.locator(".summary")).toContainText(displayed);
  expect(costRequests).toHaveLength(0);
  const [saved] = await Promise.all([
    page.waitForEvent("download"),
    page.getByRole("button", { name: "Download YAML" }).click(),
  ]);
  const savedYaml = await readFile(await saved.path(), "utf8");
  expect(savedYaml).toContain("budget_monthly: 600");
  expect(savedYaml).toContain("workload_profile: large");
  expect(savedYaml).toContain("monthly_total: " + estimate.monthly_total);
  expect(savedYaml).toContain("observed: " + estimate.monthly_total);

  const [rechecked] = await Promise.all([
    page.waitForResponse((response) => response.url().endsWith("/api/cost")),
    page.getByRole("button", { name: "Recheck", exact: true }).click(),
  ]);
  expect(rechecked.ok()).toBe(true);
  expect(rechecked.request().postDataJSON()).toMatchObject({ workload_profile: "large", assess_requirements: true });
  await expect(page.locator(".summary")).toContainText(displayed);
});

test("a failed price recheck preserves the unchanged spec's quote and policy evidence", async ({ page, request }) => {
  const spec = (await (await request.get("/api/spec/example")).json()).spec;
  spec.constraints = { budget_monthly: 600 };
  spec.metadata = { ...spec.metadata, design_pricing: { pricing_tier: "on_demand", workload_profile: "large" } };
  await page.goto("/");
  const [quoted] = await Promise.all([
    page.waitForResponse((response) => response.url().endsWith("/api/cost")),
    page.getByLabel("Current architecture file").setInputFiles({
      name: "priced.json", mimeType: "application/json", buffer: Buffer.from(JSON.stringify(spec)),
    }),
  ]);
  const { estimate, requirements } = await quoted.json();
  expect(requirements.find((row: { name: string }) => row.name === "budget")).toMatchObject({
    observed: estimate.monthly_total,
  });
  const displayed = "$" + Math.round(estimate.monthly_total) + "/mo";
  await expect(page.locator(".summary")).toContainText(displayed);
  await page.route("**/api/cost", (route) => route.fulfill({ status: 503, json: { detail: "Fixture outage" } }));
  const [failed] = await Promise.all([
    page.waitForResponse((response) => response.url().endsWith("/api/cost")),
    page.getByRole("button", { name: "Recheck", exact: true }).click(),
  ]);
  expect(failed.status()).toBe(503);
  const stale = page.getByRole("status").filter({ hasText: "Pricing refresh failed. Showing the last estimate." });
  await expect(stale).toBeVisible();
  await expect(page.locator(".summary")).toContainText(displayed);
  const [saved] = await Promise.all([
    page.waitForEvent("download"), page.getByRole("button", { name: "Download YAML" }).click(),
  ]);
  const yaml = await readFile(await saved.path(), "utf8");
  expect(yaml).toContain("monthly_total: " + estimate.monthly_total);
  expect(yaml).toContain("observed: " + estimate.monthly_total);

  await page.unroute("**/api/cost");
  const [refreshed] = await Promise.all([
    page.waitForResponse((response) => response.url().endsWith("/api/cost")),
    page.getByRole("button", { name: "Recheck", exact: true }).click(),
  ]);
  expect(refreshed.ok()).toBe(true);
  await expect(stale).toHaveCount(0);
});

test("a paired pricing failure keeps completed field changes and findings on screen", async ({ page }) => {
  await openExample(page);
  const baseline = await page.evaluate(async () => (await (await fetch("/api/spec/example")).json()).spec);
  await editWeb(page, 4, true);
  await page.getByRole("tab", { name: "review", exact: true }).click();
  await page.getByLabel("Baseline architecture file").setInputFiles({
    name: "baseline.json",
    mimeType: "application/json",
    buffer: Buffer.from(JSON.stringify(baseline)),
  });
  await expect(page.getByText("Baseline: baseline.json", { exact: true })).toBeVisible();
  await page.route("**/api/review/change", async (route) => {
    const normal = await route.fetch();
    expect(normal.ok()).toBe(true);
    const payload = await normal.json();
    payload.review.cost.head.status = "failed";
    payload.review.cost.head.reason = "The catalog is unavailable.";
    payload.review.cost.head.monthly_total = null;
    payload.review.cost.head.breakdown = [];
    payload.review.cost.head.omitted_transfer_connections = [];
    payload.review.cost.delta_monthly = null;
    await route.fulfill({ status: 503, json: payload });
  });
  await page.getByRole("button", { name: "Run review", exact: true }).click();
  await expect(page.getByRole("alert")).toContainText("Pricing failed for this comparison");
  await expect(page.getByText("web.config.count", { exact: true })).toBeVisible();
  await expect(page.getByRole("heading", { name: /^Findings/ })).toBeVisible();
  await expect(page.getByText("Current: The catalog is unavailable.", { exact: true })).toBeVisible();
});

test("paired review uses the same workload as canvas pricing and ignores unknown file hints", async ({ page }) => {
  await openExample(page);
  const example = await page.evaluate(async () => (await (await fetch("/api/spec/example")).json()).spec);
  const file = page.getByLabel("Current architecture file");
  const [defaultPrice] = await Promise.all([
    page.waitForResponse((response) => response.url().endsWith("/api/cost") &&
      response.request().postDataJSON().spec.metadata?.workload_profile === "sandbox"),
    file.setInputFiles({
      name: "unknown-hint.json",
      mimeType: "application/json",
      buffer: Buffer.from(JSON.stringify({ ...example, metadata: { workload_profile: "sandbox" } })),
    }),
  ]);
  expect(defaultPrice.ok()).toBe(true);
  expect(defaultPrice.request().postDataJSON().workload_profile).toBeUndefined();
  await expect(page.locator(".summary")).toContainText("$576/mo");

  const head = JSON.parse(JSON.stringify(example));
  head.components.find((component: { id: string }) => component.id === "web").config.count = 4;
  head.metadata = { workload_profile: "large", design_pricing: { pricing_tier: "on_demand", workload_profile: null } };
  await file.setInputFiles({
    name: "large-architecture.json",
    mimeType: "application/json",
    buffer: Buffer.from(JSON.stringify(head)),
  });
  await expect(page.locator(".summary")).toContainText("$901/mo");
  await page.getByRole("tab", { name: "review", exact: true }).click();
  await page.getByLabel("Baseline architecture file").setInputFiles({
    name: "default-baseline.json",
    mimeType: "application/json",
    buffer: Buffer.from(JSON.stringify(example)),
  });
  await expect(page.getByText("Baseline: default-baseline.json", { exact: true })).toBeVisible();
  const [response] = await Promise.all([
    page.waitForResponse((candidate) => candidate.url().endsWith("/api/review/change")),
    page.getByRole("button", { name: "Run review", exact: true }).click(),
  ]);
  expect(response.request().postDataJSON()).toMatchObject({ pricing_tier: "on_demand", workload_profile: "large" });
  expect((await response.json()).review.cost.head.monthly_total).toBe(900.75);
  await expect(page.getByText("$900.75", { exact: true })).toBeVisible();
  await expect(page.getByText("Workload profile for both revisions")).toBeVisible();
  await expect(page.getByText("large", { exact: true })).toBeVisible();
});

test("changing current file clears compliance reports and rejects an outstanding response", async ({ page }) => {
  await page.addInitScript(() => {
    const originalFetch = window.fetch.bind(window);
    window.fetch = async (resource, init) => {
      if (typeof resource === "string" && resource.endsWith("/api/compliance") &&
          document.body.dataset.holdCompliance === "true") {
        const response = await originalFetch(resource, { ...init, signal: undefined });
        return await new Promise<Response>((resolve) => {
          window.addEventListener("release-compliance-scan", () => {
            document.body.dataset.complianceReleased = "true";
            resolve(response);
          }, { once: true });
          document.body.dataset.complianceHeld = "true";
        });
      }
      return originalFetch(resource, init);
    };
  });
  await openExample(page);
  const original = await page.evaluate(async () => (await (await fetch("/api/spec/example")).json()).spec);
  const compliance = page.getByRole("tab", { name: "compliance", exact: true });
  await compliance.click();
  await page.getByLabel("Include OSCAL", { exact: false }).check();
  const scan = page.getByRole("button", { name: "Run compliance scan" });
  const download = page.getByRole("button", { name: "Download OSCAL JSON" });
  await scan.click();
  await expect(download).toBeVisible();

  const file = page.getByLabel("Current architecture file");
  const openNamed = async (name: string) => {
    await file.setInputFiles({
      name: name + ".json",
      mimeType: "application/json",
      buffer: Buffer.from(JSON.stringify({ ...original, name })),
    });
    await expect(page.getByRole("tab", { name: "diagram", exact: true })).toHaveAttribute("aria-selected", "true");
    await compliance.click();
  };

  await openNamed("Second compliance revision");
  await expect(download).toHaveCount(0);
  await expect(page.getByLabel("Include OSCAL", { exact: false })).toBeChecked();
  await page.evaluate(() => { document.body.dataset.holdCompliance = "true"; });
  await scan.click();
  await expect(page.locator("body")).toHaveAttribute("data-compliance-held", "true");

  await openNamed("Final compliance revision");
  await expect(scan).toBeEnabled();
  await page.evaluate(() => {
    document.body.dataset.holdCompliance = "false";
    window.dispatchEvent(new Event("release-compliance-scan"));
  });
  await expect(page.locator("body")).toHaveAttribute("data-compliance-released", "true");
  await expect(download).toHaveCount(0);
  await scan.click();
  await expect(download).toBeVisible();
  const [saved] = await Promise.all([page.waitForEvent("download"), download.click()]);
  const oscal = JSON.parse(await readFile(await saved.path(), "utf8"));
  expect(oscal["component-definition"].metadata.title).toBe("Cloudwright Compliance — Final compliance revision");
});

test("international downloads preserve unusual configuration keys after editing", async ({ page }) => {
  await openExample(page);
  const spec = await page.evaluate(async () => (await (await fetch("/api/spec/example")).json()).spec);
  spec.name = "東京";
  const web = spec.components.find((component: { id: string }) => component.id === "web");
  Object.assign(web.config, {
    "team=core": "blue", " padded ": "kept", 'a"quote': 3,
    tags: { "group=example": "string-tag" },
  });
  await Promise.all([
    page.waitForResponse((response) => response.url().endsWith("/api/cost") &&
      response.request().postDataJSON().spec.name === "東京"),
    page.getByLabel("Current architecture file").setInputFiles({
      name: "tokyo.json",
      mimeType: "application/json",
      buffer: Buffer.from(JSON.stringify(spec)),
    }),
  ]);
  await expect(page.locator(".summary")).toContainText("$576/mo");
  await page.locator('.react-flow__node[data-id="web"]').click();
  const drawer = page.getByRole("complementary", { name: "Edit Web Servers" });
  const config = drawer.getByLabel("Configuration, one key=value per line");
  await expect(config).toHaveValue(/"team=core"=blue/);
  const values = await config.inputValue();
  await drawer.getByLabel("Label", { exact: true }).fill("Tokyo Web Servers");
  await config.fill(values + "\nextra_flag=true");
  await drawer.getByRole("button", { name: "Apply", exact: true }).click();
  const [saved] = await Promise.all([
    page.waitForEvent("download"),
    page.getByRole("button", { name: "Download YAML" }).click(),
  ]);
  expect(saved.suggestedFilename()).toBe("東京.yaml");
  const savedYaml = await readFile(await saved.path(), "utf8");
  const restored = await page.evaluate(async (document) => {
    const response = await fetch("/api/spec/open", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ format: "yaml", document }),
    });
    return await response.json();
  }, savedYaml);
  const restoredWeb = restored.spec.components.find((component: { id: string }) => component.id === "web");
  expect(restoredWeb.label).toBe("Tokyo Web Servers");
  expect(restoredWeb.config).toEqual({ ...web.config, extra_flag: true });
});

test("the YAML panel cannot download another file while the current YAML is unavailable", async ({ page }) => {
  await openExample(page);
  await page.getByRole("tab", { name: "spec", exact: true }).click();
  await page.getByRole("tab", { name: "YAML Source" }).click();
  const panel = page.getByRole("tabpanel", { name: "spec" });
  const download = panel.getByRole("button", { name: "Download", exact: true });
  const copy = panel.getByRole("button", { name: "Copy", exact: true });
  await expect(download).toBeEnabled();

  let failYaml = true;
  let finishPending!: () => void;
  const pending = new Promise<void>((resolve) => { finishPending = resolve; });
  await page.route("**/api/download", async (route) => {
    const data = route.request().postDataJSON();
    if (failYaml && data.format === "yaml" && data.spec.name === "Second architecture") {
      await pending;
      await route.fulfill({ status: 503, body: "Fixture failure" });
    } else {
      await route.continue();
    }
  });
  const revised = await page.evaluate(async () => (await (await fetch("/api/spec/example")).json()).spec);
  revised.name = "Second architecture";
  const config = revised.components.find((component: { id: string }) => component.id === "web").config;
  const authored = { zero: 0, disabled: false, nil: null, empty_text: "", empty_map: {}, empty_list: [] };
  Object.assign(config, authored);
  try {
    await page.getByLabel("Current architecture file").setInputFiles({
      name: "second.json", mimeType: "application/json", buffer: Buffer.from(JSON.stringify(revised)),
    });
    await page.getByRole("tab", { name: "spec", exact: true }).click();
    await expect(panel.getByRole("heading", { name: "Second architecture" })).toBeVisible();
    await expect(download).toBeDisabled();
    await expect(copy).toBeDisabled();
    await expect(panel.locator("pre")).not.toContainText("3-Tier Web Application");
    finishPending();
    const retry = panel.getByRole("button", { name: "Retry YAML" });
    await expect(retry).toBeVisible();
    await expect(download).toBeDisabled();
    failYaml = false;
    await retry.click();
    await expect(download).toBeEnabled();
    const [saved] = await Promise.all([page.waitForEvent("download"), download.click()]);
    expect(saved.suggestedFilename()).toBe("second-architecture.yaml");
    const yaml = await readFile(await saved.path(), "utf8");
    const restored = await page.evaluate(async (document) => {
      const response = await fetch("/api/spec/open", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ format: "yaml", document }),
      });
      return await response.json();
    }, yaml);
    expect(restored.spec.name).toBe("Second architecture");
    expect(restored.spec.components.find((component: { id: string }) => component.id === "web").config)
      .toMatchObject(authored);
  } finally {
    finishPending();
  }
});

test("reject unsupported and oversized imports before replacing the open architecture", async ({ page }) => {
  await openExample(page);
  const file = page.getByLabel("Current architecture file");
  let imports = 0;
  page.on("request", (request) => {
    if (new URL(request.url()).pathname === "/api/spec/open") imports += 1;
  });
  await file.setInputFiles({
    name: "readme.txt", mimeType: "text/plain", buffer: Buffer.from("Architecture notes"),
  });
  await expect(page.getByText("Choose a .yaml, .yml or .json architecture file.", { exact: true })).toBeVisible();
  await file.setInputFiles({
    name: "large.yaml", mimeType: "application/yaml", buffer: Buffer.alloc(256 * 1024 + 1, 32),
  });
  await expect(page.getByText("Architecture files must be at most 256 KiB.", { exact: true })).toBeVisible();
  await expect(page.getByRole("tabpanel", { name: "diagram" }).getByText("Web Servers", { exact: true })).toBeVisible();
  await expect(page.locator(".summary")).toContainText("Subtotal $576/mo");
  expect(imports).toBe(0);
});

test("opening JSON or YAML cannot silently round a large integer", async ({ page, request }) => {
  await openExample(page);
  const { spec } = await (await request.get("/api/spec/example")).json();
  const component = spec.components.find((row: { id: string }) => row.id === "web");
  component.config.large_integer = "number-fixture";
  const document = JSON.stringify(spec).replace('"number-fixture"', "9007199254740993");
  const input = page.getByLabel("Current architecture file");
  for (const format of ["json", "yaml"]) {
    const response = await request.post("/api/spec/open", { data: { document, format } });
    expect(response.ok()).toBe(true);
    const raw = await response.text();
    expect(raw).toContain('"large_integer":9007199254740993');
    await input.setInputFiles({
      name: `integer-fixture.${format}`, mimeType: `application/${format}`, buffer: Buffer.from(document),
    });
    await expect(page.getByText("This architecture contains a number the editor cannot represent safely.", {
      exact: true,
    })).toBeVisible();
    await expect(page.locator(".summary")).toContainText("Subtotal $576/mo");
  }
  await page.getByRole("tab", { name: "review", exact: true }).click();
  await expect(page.getByText("Current: 3-Tier Web Application", { exact: true })).toBeVisible();
});

test("editing configuration cannot save a rounded integer", async ({ page }) => {
  await openExample(page);
  await page.locator('.react-flow__node[data-id="web"]').click();
  const drawer = page.getByRole("complementary", { name: "Edit Web Servers" });
  const config = drawer.getByLabel("Configuration, one key=value per line");
  await config.fill(await config.inputValue() + "\nlarge_integer=9007199254740993");
  await drawer.getByRole("button", { name: "Apply", exact: true }).click();
  await expect(page.getByText("This architecture contains a number the editor cannot represent safely.", {
    exact: true,
  })).toBeVisible();
  const [saved] = await Promise.all([
    page.waitForEvent("download"), page.getByRole("button", { name: "Download YAML" }).click(),
  ]);
  expect(await readFile(await saved.path(), "utf8")).not.toContain("large_integer");
});

test("standards results and in-flight checks belong to the architecture they assessed", async ({ page }) => {
  await holdArchitectureResponse(page, "/api/canvas/validate");
  await openExample(page);
  const { spec } = await (await page.request.get("/api/spec/example")).json();
  const revised = { ...spec, name: "Different standards architecture" };
  await page.route("**/api/canvas/validate", (route) => {
    const { spec: requested } = route.request().postDataJSON();
    const json = requested.name === revised.name
      ? { passed: false, violations: [{ code: "example", severity: "error", message: "New architecture failed." }] }
      : { passed: true, violations: [] };
    return route.fulfill({ json });
  });
  await page.getByRole("button", { name: "Add Resource", exact: true }).click();
  await page.getByRole("tab", { name: "standards", exact: true }).click();
  const check = page.getByRole("button", { name: "Check Standards", exact: true });
  await check.click();
  const passed = page.getByText("Standards passed.", { exact: true });
  await expect(passed).toBeVisible();
  await page.evaluate(() => { document.body.dataset.holdArchitectureResponse = "true"; });
  try {
    await check.click();
    await expect(page.locator("body")).toHaveAttribute("data-architecture-response-held", "true");
    await page.getByLabel("Current architecture file").setInputFiles({
      name: "new-standards.json", mimeType: "application/json", buffer: Buffer.from(JSON.stringify(revised)),
    });
    await expect(page.getByRole("tab", { name: "diagram", exact: true })).toBeFocused();
    await expect(passed).toHaveCount(0);
    await expect(page.getByText("No standards check has run.", { exact: true })).toBeVisible();
    await releaseArchitectureResponse(page);
    await expect(passed).toHaveCount(0);
    await check.click();
    await expect(page.getByText("New architecture failed.", { exact: true })).toBeVisible();
  } finally {
    await releaseArchitectureResponse(page);
  }
});

test("model readiness can recover after a failed probe without reporting a missing key", async ({ page }) => {
  let attempts = 0;
  await page.route("**/api/health/catalog", async (route) => {
    attempts += 1;
    await route.fulfill(attempts === 1
      ? { status: 503, json: { detail: "Transient fixture failure" } }
      : { status: 200, json: { capabilities: { catalog_ready: true, generation_configured: true } } });
  });
  await page.goto("/");
  const composer = page.getByRole("textbox", { name: "Describe your architecture" });
  await expect(page.getByText("Model availability is unknown.", { exact: true })).toBeVisible();
  await expect(page.getByText("Prompt-based design requires a configured model key.")).not.toBeVisible();
  await expect(composer).toBeDisabled();
  await page.getByRole("button", { name: "Retry model check" }).click();
  await expect(composer).toBeEnabled();
  await expect(page.getByText("Model availability is unknown.", { exact: true })).toHaveCount(0);
  let finishExample!: () => void;
  const pendingExample = new Promise<void>((resolve) => { finishExample = resolve; });
  await page.route("**/api/spec/example", async (route) => {
    await pendingExample;
    await route.continue();
  });
  const open = page.getByRole("button", { name: "Open example", exact: true });
  const diagram = page.getByRole("tabpanel", { name: "diagram", exact: true });
  try {
    await open.click();
    await expect(open).toBeDisabled();
    await expect(diagram.getByText("Web Servers", { exact: true })).toHaveCount(0);
    finishExample();
    await expect(diagram.getByText("Web Servers", { exact: true })).toBeVisible();
    await expect(open).toBeEnabled();
    await expect(page.getByRole("tab", { name: "diagram", exact: true })).toBeFocused();
  } finally {
    finishExample();
  }
  const modify = page.getByRole("tab", { name: "modify", exact: true });
  await modify.click();
  await expect(modify).toHaveAttribute("aria-selected", "true");
  const form = page.getByRole("tabpanel", { name: "modify", exact: true });
  await expect(form.getByRole("textbox", { name: "Modification instruction", exact: true })).toBeEnabled();
  expect(attempts).toBe(2);
});

test("a catalog outage preserves independent model readiness", async ({ page }) => {
  await page.route("**/api/health/catalog", (route) => route.fulfill({
    status: 503,
    json: { status: "degraded", capabilities: { catalog_ready: false, generation_configured: true } },
  }));
  await page.route("**/api/cost", (route) => route.fulfill({ status: 503, json: { detail: "Fixture outage" } }));
  await page.goto("/");
  await expect(page.getByRole("textbox", { name: "Describe your architecture" })).toBeEnabled();
  await expect(page.getByText("Model availability is unknown.", { exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "Open example", exact: true }).click();
  await expect(page.locator('.react-flow__node[data-id="web"]')).toBeVisible();
  await page.getByRole("tab", { name: "cost", exact: true }).click();
  await expect(page.getByText("The pricing catalog is unavailable.", { exact: true })).toBeVisible();
  await page.getByRole("tab", { name: "modify", exact: true }).click();
  await expect(page.getByRole("textbox", { name: "Modification instruction" })).toBeEnabled();
});

test("a prompt-based change keeps the selected workload and pricing tier", async ({ page, request }) => {
  const spec = (await (await request.get("/api/spec/example")).json()).spec;
  spec.constraints = { budget_monthly: 600 };
  spec.metadata = { ...spec.metadata, design_pricing: { pricing_tier: "reserved_1yr", workload_profile: "large" } };
  const originalDb = spec.components.find((component: { id: string }) => component.id === "db");
  originalDb.config = { ...originalDb.config, backup: true, encryption: true };
  const revised = structuredClone(spec);
  revised.name = "Revised architecture";
  revised.metadata = {};
  const proposedDb = revised.components.find((component: { id: string }) => component.id === "db");
  delete proposedDb.config.backup;
  delete proposedDb.config.encryption;
  await page.route("**/api/health/catalog", (route) => route.fulfill({
    json: { capabilities: { generation_configured: true, catalog_ready: true } },
  }));
  await page.route("**/api/modify/stream", (route) => route.fulfill({
    contentType: "text/event-stream",
    body: "data: " + JSON.stringify({ stage: "done", spec: revised }) + "\n\n",
  }));
  await page.goto("/");
  const [prior] = await Promise.all([
    page.waitForResponse((response) => response.url().endsWith("/api/cost")),
    page.getByLabel("Current architecture file").setInputFiles({
      name: "assumptions.json", mimeType: "application/json", buffer: Buffer.from(JSON.stringify(spec)),
    }),
  ]);
  const { estimate } = await prior.json();
  const displayed = "$" + Math.round(estimate.monthly_total) + "/mo";
  await expect(page.locator(".summary")).toContainText(displayed);
  await page.getByRole("tab", { name: "modify", exact: true }).click();
  await page.getByRole("textbox", { name: "Modification instruction" }).fill("Rename the architecture");
  const [repriced] = await Promise.all([
    page.waitForResponse((response) => response.url().endsWith("/api/cost")),
    page.getByRole("button", { name: "Apply", exact: true }).click(),
  ]);
  expect(repriced.ok()).toBe(true);
  expect(repriced.request().postDataJSON()).toMatchObject({
    pricing_tier: "reserved_1yr", workload_profile: "large", assess_requirements: true,
  });
  expect(repriced.request().postDataJSON().spec.components.find((component: { id: string }) => component.id === "db")
    .config).toMatchObject({ backup: true, encryption: true });
  await expect(page.getByText("Revised architecture", { exact: true })).toBeVisible();
  await expect(page.locator(".summary")).toContainText(displayed);
});

test("an unfinished modification stream restores the last architecture without retrying", async ({ page, request }) => {
  const original = (await (await request.get("/api/spec/example")).json()).spec;
  const draft = structuredClone(original);
  draft.name = "Incomplete draft";
  draft.components.find((component: { id: string }) => component.id === "web").config.count = 9;
  let fallbackCalls = 0;
  await page.route("**/api/health/catalog", (route) => route.fulfill({
    json: { capabilities: { generation_configured: true, catalog_ready: true } },
  }));
  await page.route("**/api/modify", async (route) => {
    fallbackCalls += 1;
    await route.fulfill({ json: { spec: draft } });
  });
  await page.route("**/api/modify/stream", (route) => route.fulfill({
    contentType: "text/event-stream",
    body: `data: ${JSON.stringify({ stage: "modified", spec: draft })}\n\n`,
  }));
  await page.goto("/");
  await page.getByRole("button", { name: "Open example", exact: true }).click();
  await expect(page.locator(".summary")).toContainText("$576/mo");
  await page.getByRole("tab", { name: "modify", exact: true }).click();
  await page.getByRole("textbox", { name: "Modification instruction" }).fill("Rename the architecture");
  await page.getByRole("button", { name: "Apply", exact: true }).click();
  await expect(page.getByText("The server ended the stream before completing the architecture.", { exact: true })).toBeVisible();
  await expect(page.locator(".summary")).toContainText("$576/mo");
  const [saved] = await Promise.all([
    page.waitForEvent("download"),
    page.getByRole("button", { name: "Download YAML", exact: true }).click(),
  ]);
  expect(saved.suggestedFilename()).toBe("3-tier-web-application.yaml");
  expect(await readFile(await saved.path(), "utf8")).toMatch(/count: 2\b/);
  expect(fallbackCalls).toBe(0);
});

for (const priced of [true, false]) {
  test(`a completed modification preserves its ${priced ? "fresh quote" : "unpriced assessment"}`, async ({ page, request }) => {
    const spec = (await (await request.get("/api/spec/example")).json()).spec;
    const quote = await (await request.post("/api/cost", { data: { spec } })).json();
    const requirements = [{ name: "budget", status: priced ? "met" : "unknown", reason: "Completed assessment" }];
    const revised = {
      ...spec,
      name: "Assessed modification",
      metadata: { ...spec.metadata, requirements },
      cost_estimate: priced ? { ...quote.estimate, monthly_total: 778.23 } : undefined,
    };
    await page.route("**/api/health/catalog", (route) => route.fulfill({
      json: { capabilities: { generation_configured: true, catalog_ready: true } },
    }));
    await page.route("**/api/modify/stream", (route) => route.fulfill({
      contentType: "text/event-stream",
      body: "data: " + JSON.stringify({ stage: "done", spec: revised }) + "\n\n",
    }));
    await page.goto("/");
    await page.getByRole("button", { name: "Open example", exact: true }).click();
    await expect(page.locator(".summary")).toContainText("$576/mo");
    let followupCosts = 0;
    await page.route("**/api/cost", (route) => {
      followupCosts += 1;
      return route.fulfill({ status: 503, json: { detail: "Fixture outage" } });
    });
    await page.getByRole("tab", { name: "modify", exact: true }).click();
    await page.getByRole("textbox", { name: "Modification instruction" }).fill("Rename the architecture");
    await page.getByRole("button", { name: "Apply", exact: true }).click();
    await expect(page.getByText("Assessed modification", { exact: true })).toBeVisible();

    const [saved] = await Promise.all([
      page.waitForEvent("download"), page.getByRole("button", { name: "Download YAML" }).click(),
    ]);
    const yaml = await readFile(await saved.path(), "utf8");
    expect(yaml).toContain("reason: Completed assessment");
    if (priced) {
      expect(yaml).toContain("monthly_total: 778.23");
    } else {
      expect(yaml).not.toContain("cost_estimate:");
    }
    expect(followupCosts).toBe(0);
  });
}

test("installing a model update drops a plan checked during the turn", async ({ page, request }) => {
  const spec = (await (await request.get("/api/spec/example")).json()).spec;
  const revised = { ...spec, name: "Revised architecture" };
  let finishModify!: () => void;
  const pendingModify = new Promise<void>((resolve) => { finishModify = resolve; });
  await page.route("**/api/health/catalog", (route) => route.fulfill({
    json: { capabilities: { generation_configured: true, catalog_ready: true } },
  }));
  await page.route("**/api/modify/stream", async (route) => {
    await pendingModify;
    await route.fulfill({
      contentType: "text/event-stream",
      body: "data: " + JSON.stringify({ stage: "done", spec: revised }) + "\n\n",
    });
  });
  await page.route("**/api/plan", async (route) => {
    expect(route.request().postDataJSON().spec.name).toBe(spec.name);
    await route.fulfill({ json: {
      tool: "terraform", summary: null, output_tail: "", initialization: null,
      validation: { status: "passed", message: "Original architecture only" },
      preview: { status: "skipped", message: "Fixture preview skipped" },
    } });
  });
  try {
    await page.goto("/");
    await page.getByRole("button", { name: "Open example", exact: true }).click();
    await expect(page.locator('.react-flow__node[data-id="web"]')).toBeVisible();
    await page.getByRole("tab", { name: "modify", exact: true }).click();
    await page.getByRole("textbox", { name: "Modification instruction" }).fill("Rename the architecture");
    await page.getByRole("button", { name: "Apply", exact: true }).click();
    const plan = page.getByRole("tab", { name: "plan", exact: true });
    await plan.click();
    await page.getByRole("button", { name: "Validate configuration" }).click();
    await expect(page.getByText("Original architecture only", { exact: true })).toBeVisible();
    finishModify();
    await expect(page.getByText("Revised architecture", { exact: true })).toBeVisible();
    await plan.click();
    await expect(page.getByText("No infrastructure check has run.", { exact: true })).toBeVisible();
    await expect(page.getByText("Original architecture only", { exact: true })).toHaveCount(0);
  } finally {
    finishModify();
  }
});

test("a price refresh preserves a running plan for the same architecture", async ({ page }) => {
  let finishCost!: () => void;
  let finishPlan!: () => void;
  const costPending = new Promise<void>((resolve) => { finishCost = resolve; });
  const planPending = new Promise<void>((resolve) => { finishPlan = resolve; });
  await page.route("**/api/cost", async (route) => {
    await costPending;
    await route.continue();
  });
  await page.route("**/api/plan", async (route) => {
    const { run_plan } = route.request().postDataJSON();
    await planPending;
    await route.fulfill({ json: {
      tool: "terraform", summary: null, output_tail: "", initialization: null,
      validation: { status: "passed", message: "Fixture configuration valid" },
      preview: run_plan ? { status: "blocked", message: "Fixture preview blocked" }
        : { status: "skipped", message: "Fixture preview skipped" },
    } });
  });
  try {
    await page.goto("/");
    await page.getByRole("button", { name: "Open example", exact: true }).click();
    await page.locator('.react-flow__node[data-id="web"]').waitFor();
    await page.getByRole("tab", { name: "plan", exact: true }).click();
    const [validate] = await Promise.all([
      page.waitForRequest((request) => request.url().endsWith("/api/plan")),
      page.getByRole("button", { name: "Validate configuration" }).click(),
    ]);
    expect(validate.postDataJSON().run_plan).toBe(false);
    await expect(page.getByText("Checking infrastructure…")).toBeVisible();
    finishCost();
    await expect(page.locator(".summary")).toContainText("$576/mo");
    await expect(page.getByText("Checking infrastructure…")).toBeVisible();
    const [rechecked] = await Promise.all([
      page.waitForResponse((response) => response.url().endsWith("/api/cost")),
      page.getByRole("button", { name: "Recheck", exact: true }).click(),
    ]);
    expect(rechecked.ok()).toBe(true);
    await expect(page.getByText("Checking infrastructure…")).toBeVisible();
    finishPlan();
    await expect(page.getByText("Fixture configuration valid")).toBeVisible();
    await expect(page.getByText("Fixture preview skipped", { exact: true })).toBeVisible();
    const [preview] = await Promise.all([
      page.waitForRequest((request) => request.url().endsWith("/api/plan")),
      page.getByRole("button", { name: "Run preview" }).click(),
    ]);
    expect(preview.postDataJSON().run_plan).toBe(true);
    await expect(page.getByText("Fixture configuration valid", { exact: true })).toBeVisible();
    await expect(page.getByText("Fixture preview blocked", { exact: true })).toBeVisible();
  } finally {
    finishCost();
    finishPlan();
  }
});

async function replaceArchitecture(page: Page, name: string) {
  const { spec } = await (await page.request.get("/api/spec/example")).json();
  await page.getByLabel("Current architecture file").setInputFiles({
    name: "replacement.json",
    mimeType: "application/json",
    buffer: Buffer.from(JSON.stringify({ ...spec, name })),
  });
  await expect(page.getByRole("tab", { name: "diagram", exact: true })).toBeFocused();
  await expect(page.locator(".summary")).toContainText("$576/mo");
}

test("validation results belong to the architecture they checked", async ({ page }) => {
  await holdArchitectureResponse(page, "/api/validate");
  await openExample(page);
  const validation = page.getByRole("tab", { name: "validate", exact: true });
  const panel = page.getByRole("tabpanel", { name: "validate" });
  const hipaa = panel.getByRole("button", { name: "HIPAA", exact: true });
  const soc = panel.getByRole("button", { name: "SOC 2", exact: true });
  const result = panel.getByRole("heading", { name: "HIPAA", exact: true });
  await validation.click();
  await hipaa.click();
  await expect(result).toBeVisible();
  await page.evaluate(() => { document.body.dataset.holdArchitectureResponse = "true"; });
  try {
    await hipaa.click();
    await expect(page.locator("body")).toHaveAttribute("data-architecture-response-held", "true");
    await page.evaluate(() => { document.body.dataset.holdArchitectureResponse = "false"; });
    await replaceArchitecture(page, "Replacement validation");
    await validation.click();
    await expect(result).toHaveCount(0);
    await expect(soc).toBeEnabled();
    await releaseArchitectureResponse(page);
    await expect(result).toHaveCount(0);
    await soc.click();
    await expect(panel.getByRole("heading", { name: /^SOC ?2$/i })).toBeVisible();
  } finally {
    await releaseArchitectureResponse(page);
  }
});

test("completed and pending exports cannot leak across architecture changes", async ({ page }) => {
  await holdArchitectureResponse(page, "/api/export");
  await openExample(page);
  const exporter = page.getByRole("tab", { name: "export", exact: true });
  const panel = page.getByRole("tabpanel", { name: "export" });
  const c4 = panel.getByRole("button", { name: /C4 container diagram/ });
  const download = panel.getByRole("button", { name: "Download", exact: true });
  await exporter.click();
  await c4.click();
  await expect(download).toBeEnabled();
  await page.evaluate(() => { document.body.dataset.holdArchitectureResponse = "true"; });
  try {
    await c4.click();
    await expect(page.locator("body")).toHaveAttribute("data-architecture-response-held", "true");
    await replaceArchitecture(page, "Replacement export");
    await exporter.click();
    await expect(download).toHaveCount(0);
    await releaseArchitectureResponse(page);
    await expect(download).toHaveCount(0);
    await c4.click();
    await expect(download).toBeEnabled();
  } finally {
    await releaseArchitectureResponse(page);
  }
});

test("a pending plan cannot overwrite a check for another target", async ({ page }) => {
  await holdArchitectureResponse(page, "/api/plan");
  await page.route("**/api/plan", async (route) => {
    const { target } = route.request().postDataJSON();
    await route.fulfill({ json: {
      tool: target, summary: null, output_tail: "", initialization: null,
      validation: { status: "passed", message: target + " validation fixture" },
      preview: { status: "skipped", message: target + " preview fixture" },
    } });
  });
  await openExample(page);
  await page.getByRole("tab", { name: "plan", exact: true }).click();
  await page.evaluate(() => { document.body.dataset.holdArchitectureResponse = "true"; });
  try {
    await page.getByRole("button", { name: "Validate configuration" }).click();
    await expect(page.locator("body")).toHaveAttribute("data-architecture-response-held", "true");
    await page.getByRole("button", { name: "Pulumi (Python)", exact: true }).click();
    await page.evaluate(() => { document.body.dataset.holdArchitectureResponse = "false"; });
    await page.getByRole("button", { name: "Run preview" }).click();
    await expect(page.getByText("pulumi-python preview fixture", { exact: true })).toBeVisible();
    await releaseArchitectureResponse(page);
    await expect(page.getByText("terraform preview fixture", { exact: true })).toHaveCount(0);
    await expect(page.getByText("pulumi-python preview fixture", { exact: true })).toBeVisible();
  } finally {
    await releaseArchitectureResponse(page);
  }
});

test("keyboard undo skips editable fields and reset clears the edit and review", async ({ page }) => {
  await openExample(page);
  await editWeb(page, 4, true);
  await expect(page.locator(".summary")).toContainText("$716/mo");
  const web = page.locator('.react-flow__node[data-id="web"]');
  await web.click();
  const label = page.getByRole("complementary", { name: "Edit Web Servers" }).getByLabel("Label", { exact: true });
  await label.focus();
  await label.press("Control+z");
  await expect(page.locator(".summary")).toContainText("$716/mo");
  await page.getByRole("button", { name: "Close panel" }).click();
  await page.keyboard.press("Control+z");
  await expect(page.locator(".summary")).toContainText("$576/mo");
  await editWeb(page, 3, true);
  await expect(page.getByRole("button", { name: "Undo", exact: true })).toBeEnabled();

  const { spec } = await (await page.request.get("/api/spec/example")).json();
  await page.getByRole("tab", { name: "review", exact: true }).click();
  await page.getByLabel("Baseline architecture file").setInputFiles({
    name: "old-baseline.json",
    mimeType: "application/json",
    buffer: Buffer.from(JSON.stringify(spec)),
  });
  await expect(page.getByText("Baseline: old-baseline.json", { exact: true })).toBeVisible();
  const [review] = await Promise.all([
    page.waitForResponse((response) => response.url().endsWith("/api/review/change")),
    page.getByRole("button", { name: "Run review", exact: true }).click(),
  ]);
  expect(review.ok()).toBe(true);
  await expect(page.getByRole("heading", { name: /^Findings/ })).toBeVisible();
  await page.getByRole("button", { name: "New", exact: true }).click();
  await page.getByRole("button", { name: "Discard and start fresh", exact: true }).click();
  await expect(web).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Undo", exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "Open example", exact: true }).click();
  await expect(web).toBeVisible();
  await page.getByRole("tab", { name: "review", exact: true }).click();
  await expect(page.getByText("Baseline: old-baseline.json", { exact: true })).toHaveCount(0);
  await expect(page.getByText("No review has run yet.", { exact: true })).toBeVisible();
});

test("late generated draft events cannot overwrite an opened architecture", async ({ page, request }) => {
  const { spec } = await (await request.get("/api/spec/example")).json();
  const draft = { ...spec, components: spec.components.map((component: { id: string; label: string }) =>
    component.id === "web" ? { ...component, label: "Streamed Web Draft" } : component) };
  await page.addInitScript((streamed) => {
    const fetchResponse = window.fetch.bind(window);
    window.fetch = async (resource, options) => {
      if (typeof resource !== "string" || !resource.endsWith("/api/modify/stream")) {
        return fetchResponse(resource, options);
      }
      const encoder = new TextEncoder();
      return new Response(new ReadableStream({
        start(controller) {
          const emit = (message: object) => controller.enqueue(encoder.encode("data: " + JSON.stringify(message) + "\n\n"));
          emit({ stage: "modified", spec: streamed });
          window.addEventListener("release-stale-draft", () => {
            emit({ stage: "modified", spec: streamed, usage: { model: "obsolete-fixture-model" } });
            emit({ stage: "done", spec: streamed });
            controller.close();
          }, { once: true });
        },
      }), { headers: { "Content-Type": "text/event-stream" } });
    };
  }, draft);
  await page.route("**/api/health/catalog", (route) => route.fulfill({
    json: { capabilities: { generation_configured: true, catalog_ready: true } },
  }));
  await page.goto("/");
  await page.getByRole("button", { name: "Open example", exact: true }).click();
  await expect(page.locator(".summary")).toContainText("$576/mo");
  await page.getByRole("tab", { name: "modify", exact: true }).click();
  await page.getByRole("textbox", { name: "Modification instruction" }).fill("Rename the web servers");
  await page.getByRole("button", { name: "Apply", exact: true }).click();
  await page.getByRole("tab", { name: "diagram", exact: true }).click();
  const web = page.locator('.react-flow__node[data-id="web"]');
  await expect(web).toContainText("Streamed Web Draft");
  await replaceArchitecture(page, "Opened after streamed draft");
  await expect(web).toContainText("Web Servers");
  await page.evaluate(async () => {
    window.dispatchEvent(new Event("release-stale-draft"));
    await new Promise<void>((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve())));
  });
  await expect(web).toContainText("Web Servers");
  await expect(page.locator(".summary")).not.toContainText("obsolete-fixture-model");
  await expect(page.getByRole("tab", { name: "diagram", exact: true })).toBeFocused();
});

test("pending module addition belongs to the architecture that requested it", async ({ page }) => {
  await holdArchitectureResponse(page, "/api/modules/aws-serverless-api");
  await openExample(page);
  await page.getByRole("button", { name: "Add Resource", exact: true }).click();
  await page.getByRole("tab", { name: "modules", exact: true }).click();
  const module = page.getByRole("button", { name: /Serverless API/ }).first();
  await page.evaluate(() => { document.body.dataset.holdArchitectureResponse = "true"; });
  try {
    await module.click();
    await expect(page.locator("body")).toHaveAttribute("data-architecture-response-held", "true");
    await replaceArchitecture(page, "Replacement for module check");
    const moduleNodes = page.locator('.react-flow__node[data-id^="aws_api_"]');
    await expect(moduleNodes).toHaveCount(0);
    await releaseArchitectureResponse(page);
    await expect(moduleNodes).toHaveCount(0, { timeout: 3000 });
    await module.click();
    await expect(moduleNodes).toHaveCount(3);
  } finally {
    await releaseArchitectureResponse(page);
  }
});

test("a summary download cannot complete after its architecture is replaced", async ({ page }) => {
  await holdArchitectureResponse(page, "/api/download");
  await page.addInitScript(() => {
    const click = HTMLAnchorElement.prototype.click;
    HTMLAnchorElement.prototype.click = function () {
      if (this.hasAttribute("download")) document.body.dataset.downloaded = "yes";
      click.call(this);
    };
  });
  await openExample(page);
  const download = page.getByRole("button", { name: "Download Terraform", exact: true });
  await page.evaluate(() => { document.body.dataset.holdArchitectureResponse = "true"; });
  try {
    await download.click();
    await expect(page.locator("body")).toHaveAttribute("data-architecture-response-held", "true");
    await replaceArchitecture(page, "Replacement before download");
    await releaseArchitectureResponse(page);
    await expect(page.locator("body")).not.toHaveAttribute("data-downloaded", "yes", { timeout: 3000 });
    const [saved] = await Promise.all([page.waitForEvent("download"), download.click()]);
    expect(saved.suggestedFilename()).toBe("replacement-before-download.tf");
  } finally {
    await releaseArchitectureResponse(page);
  }
});

test("undo cancels a delete confirmation from the prior diagram", async ({ page }) => {
  await openExample(page);
  const web = page.locator('.react-flow__node[data-id="web"]');
  await web.click();
  const drawer = page.getByRole("complementary", { name: /Edit .*Web Servers/ });
  await drawer.getByLabel("Label", { exact: true }).fill("Renamed Web Servers");
  await drawer.getByRole("button", { name: "Apply", exact: true }).click();
  await expect(web).toContainText("Renamed Web Servers");
  await drawer.getByRole("button", { name: "Delete", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Delete this component?" });
  await expect(dialog).toContainText("Renamed Web Servers");
  await page.keyboard.press("Control+z");
  await expect(web).toContainText("Web Servers");
  await expect(web).not.toContainText("Renamed Web Servers");
  await expect(dialog).toHaveCount(0);
});

test("undo dismisses the prior revision's open budget finding", async ({ page, request }) => {
  await openExample(page);
  const { spec } = await (await request.get("/api/spec/example")).json();
  spec.constraints = { budget_monthly: 650 };
  await page.getByLabel("Current architecture file").setInputFiles({
    name: "budget.json",
    mimeType: "application/json",
    buffer: Buffer.from(JSON.stringify(spec)),
  });
  await expect(page.getByRole("tab", { name: "diagram", exact: true })).toBeFocused();
  await editWeb(page, 4, true);
  await page.getByRole("tab", { name: "review", exact: true }).click();
  await page.getByRole("button", { name: "Run review", exact: true }).click();
  const finding = page.getByRole("region", { name: "Findings" }).locator(".card")
    .filter({ hasText: /Over budget by/ }).getByRole("button", { name: /^Inspect / });
  await finding.click();
  const detail = page.getByRole("region", { name: "Report-level finding" });
  await expect(detail).toContainText("Over budget");
  await page.getByRole("button", { name: "Undo", exact: true }).click();
  await expect(detail).toHaveCount(0);
  await expect(finding).toHaveCount(0);
});

test("failed standards recheck removes prior pass and keeps the check available", async ({ page }) => {
  let attempts = 0;
  await page.route("**/api/canvas/validate", async (route) => {
    attempts += 1;
    if (attempts === 2) return route.fulfill({ status: 503, json: { detail: "Fixture service unavailable." } });
    if (attempts === 3) return route.abort("failed");
    return route.fulfill({ json: { passed: true, violations: [] } });
  });
  await openExample(page);
  await page.getByRole("button", { name: "Add Resource", exact: true }).click();
  await page.getByRole("tab", { name: "standards", exact: true }).click();
  const check = page.getByRole("button", { name: "Check Standards", exact: true });
  const passed = page.getByText("Standards passed.", { exact: true });
  await check.click();
  await expect(passed).toBeVisible();
  await check.click();
  await expect(page.getByRole("alert")).toContainText("Standards check unavailable. Fixture service unavailable.");
  await expect(passed).toHaveCount(0);
  await check.click();
  await expect(page.getByRole("alert")).toContainText("Standards check unavailable.");
  await check.click();
  await expect(passed).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(0);
});

test("an unavailable follow-up keeps the completed stream quote and validation", async ({ page, request }) => {
  const { spec } = await (await request.get("/api/spec/example")).json();
  const draft = { ...spec, name: "Completed design with evidence", metadata: {} };
  delete draft.cost_estimate;
  const { estimate } = await (await request.post("/api/cost", { data: { spec } })).json();
  const completed = { ...draft, cost_estimate: { ...estimate, monthly_total: 778.23 } };
  await page.route("**/api/health/catalog", (route) => route.fulfill({
    json: { capabilities: { generation_configured: true, catalog_ready: true } },
  }));
  await page.route("**/api/design/stream", (route) => route.fulfill({
    contentType: "text/event-stream",
    body: [
      { stage: "generated", spec: draft },
      { stage: "validated", passed: 9, total: 10 },
      { stage: "done", spec: completed },
    ].map((event) => "data: " + JSON.stringify(event) + "\n\n").join(""),
  }));
  await page.route(/\/api\/(cost|validate)$/, (route) => route.fulfill({ status: 503, json: { detail: "Fixture unavailable" } }));
  await page.goto("/");
  const composer = page.getByRole("textbox", { name: "Describe your architecture" });
  await composer.fill("Design an example");
  await composer.press("Enter");
  await expect(page.locator(".summary")).toContainText("$778/mo");
  await expect(page.locator(".summary")).toContainText("WA: 9/10");
});

for (const path of ["intermediate", "completed", "fallback"]) {
  test(`unsafe integers from a model ${path} response do not enter the editor`, async ({ page, request }) => {
    const { spec } = await (await request.get("/api/spec/example")).json();
    spec.components[0].config.large_integer = "unsafeFixture";
    const body = JSON.stringify({ spec }).replace('"unsafeFixture"', "9007199254740993");
    let fallbackCalls = 0;
    await page.route("**/api/health/catalog", (route) => route.fulfill({
      json: { capabilities: { generation_configured: true, catalog_ready: true } },
    }));
    await page.route("**/api/modify/stream", (route) => route.fulfill(path === "fallback"
      ? { status: 503, body: "Fixture stream unavailable" }
      : {
        contentType: "text/event-stream",
        body: "data: " + body.replace("{", `{"stage":"${path === "intermediate" ? "modified" : "done"}",`) + "\n\n",
      }));
    await page.route("**/api/modify", (route) => {
      fallbackCalls += 1;
      return route.fulfill({ contentType: "application/json", body });
    });
    await page.goto("/");
    await page.getByRole("button", { name: "Open example", exact: true }).click();
    await expect(page.locator(".summary")).toContainText("$576/mo");
    await page.getByRole("tab", { name: "modify", exact: true }).click();
    await page.getByRole("textbox", { name: "Modification instruction" }).fill("Make a fixture change");
    await page.getByRole("button", { name: "Apply", exact: true }).click();
    await expect(page.getByText("This architecture contains a number the editor cannot represent safely.", { exact: true })).toBeVisible();
    const [saved] = await Promise.all([
      page.waitForEvent("download"), page.getByRole("button", { name: "Download YAML" }).click(),
    ]);
    expect(await readFile(await saved.path(), "utf8")).not.toContain("large_integer");
    expect(fallbackCalls).toBe(path === "fallback" ? 1 : 0);
  });
}
