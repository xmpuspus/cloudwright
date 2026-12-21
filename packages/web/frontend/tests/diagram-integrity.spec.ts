import { expect, test, type Page } from "@playwright/test";

test.beforeEach(async ({ context, page }, testInfo) => {
  await context.setExtraHTTPHeaders({ "X-Forwarded-For": `198.51.100.${(testInfo.line % 250) + 1}` });
  await page.setViewportSize({ width: 1440, height: 900 });
});

async function openExample(page: Page) {
  await page.goto("/");
  await page.getByRole("button", { name: "Open example", exact: true }).click();
  await expect(page.locator('.react-flow__node[data-id="web"]')).toBeVisible();
}

async function openSpec<T extends { name: string }>(page: Page, spec: T) {
  await page.getByLabel("Current architecture file").setInputFiles({
    name: "diagram-fixture.json",
    mimeType: "application/json",
    buffer: Buffer.from(JSON.stringify(spec)),
  });
  await expect(page.getByRole("tab", { name: "diagram", exact: true })).toBeFocused();
}

for (const format of ["svg", "png"] as const) {
  test(`diagram ${format.toUpperCase()} downloads stay with their requesting architecture`, async ({ page }) => {
    await page.addInitScript(() => {
      const anchorClick = HTMLAnchorElement.prototype.click;
      HTMLAnchorElement.prototype.click = function () {
        if (this.hasAttribute("download")) document.body.dataset.diagramDownload = this.download;
        anchorClick.call(this);
      };
      const readBlob = Response.prototype.blob;
      Response.prototype.blob = async function () {
        const blob = await readBlob.call(this);
        if (this.headers.get("X-Diagram-Fixture") === "held") {
          requestAnimationFrame(() => { document.body.dataset.diagramExportRead = "true"; });
        }
        return blob;
      };
    });
    await openExample(page);
    const { spec } = await (await page.request.get("/api/spec/example")).json();
    const replacement = {
      ...spec,
      name: "Replacement diagram",
      components: spec.components.map((component: { id: string }) => (
        component.id === "web" ? { ...component, label: "Replacement web resource" } : component
      )),
    };
    let release!: () => void;
    let requested!: () => void;
    const requestedExport = new Promise<void>((resolve) => { requested = resolve; });
    const held = new Promise<void>((resolve) => { release = resolve; });
    await page.route("**/api/export", async (route) => {
      const body = route.request().postDataJSON();
      if (body.format !== format) return route.continue();
      const stale = body.spec.name === spec.name;
      if (stale) {
        requested();
        await held;
      }
      await route.fulfill({
        headers: { "X-Diagram-Fixture": stale ? "held" : "current" },
        body: "diagram export fixture",
      });
    });
    const button = page.getByRole("group", { name: "Diagram controls" })
      .getByRole("button", { name: format.toUpperCase(), exact: true });
    try {
      await button.click();
      await requestedExport;
      await openSpec(page, replacement);
      await expect(page.getByText("Replacement web resource", { exact: true })).toBeVisible();
      release();
      await expect(page.locator("body")).toHaveAttribute("data-diagram-export-read", "true");
      await expect(page.locator("body")).not.toHaveAttribute("data-diagram-download", /.+/);
      const [download] = await Promise.all([page.waitForEvent("download"), button.click()]);
      expect(download.suggestedFilename()).toBe(`architecture.${format}`);
    } finally {
      release();
    }
  });
}

test("a resource with a boundary-prefixed ID can be edited beside its boundary", async ({ page }) => {
  await openExample(page);
  const { spec } = await (await page.request.get("/api/spec/example")).json();
  const id = "boundary-tier-2";
  await openSpec(page, {
    ...spec,
    name: "Boundary resource diagram",
    components: spec.components.map((component: { id: string }) => (
      component.id === "web" ? { ...component, id, label: "Boundary resource" } : component
    )),
    connections: spec.connections.map((connection: { source: string; target: string }) => ({
      ...connection,
      source: connection.source === "web" ? id : connection.source,
      target: connection.target === "web" ? id : connection.target,
    })),
    boundaries: [{ id: "tier-2", kind: "subnet", label: "Outer boundary", component_ids: [id] }],
    cost_estimate: undefined,
  });
  await expect(page.getByText("Outer boundary", { exact: true })).toBeVisible();
  const node = page.locator(`.react-flow__node-cloudService[data-id="${id}"]`);
  await node.click();
  const inspector = page.getByRole("complementary", { name: "Edit Boundary resource" });
  await inspector.getByLabel("Label", { exact: true }).fill("Renamed boundary resource");
  await inspector.getByRole("button", { name: "Apply", exact: true }).click();
  await expect(node).toContainText("Renamed boundary resource");
  await page.getByRole("complementary", { name: "Edit Renamed boundary resource" })
    .getByRole("button", { name: "Close panel" }).click();
  const bounds = await node.boundingBox();
  if (!bounds) throw new Error("The boundary resource has no position.");
  const x = bounds.x + bounds.width / 2;
  const y = bounds.y + bounds.height / 2;
  await page.mouse.move(x, y);
  await page.mouse.down();
  await page.mouse.move(x + 61, y + 29, { steps: 8 });
  await page.mouse.up();
  const [request] = await Promise.all([
    page.waitForRequest((candidate) => candidate.url().endsWith("/api/download")),
    page.getByRole("button", { name: "Download YAML", exact: true }).click(),
  ]);
  expect(request.postDataJSON().spec.metadata.canvas.nodes[id]).toEqual({
    x: expect.any(Number),
    y: expect.any(Number),
  });
});

test("a second module addition gives a retry while the first finishes", async ({ page }) => {
  await openExample(page);
  let release!: () => void;
  let requested!: () => void;
  let requests = 0;
  const requestStarted = new Promise<void>((resolve) => { requested = resolve; });
  const held = new Promise<void>((resolve) => { release = resolve; });
  await page.route("**/api/modules/aws-serverless-api", async (route) => {
    requests += 1;
    if (requests === 1) {
      requested();
      await held;
    }
    await route.continue();
  });
  await page.getByRole("button", { name: "Add Resource", exact: true }).click();
  await page.getByRole("tab", { name: "modules", exact: true }).click();
  const module = page.getByRole("button", { name: /Serverless API/ }).first();
  const resources = page.locator('.react-flow__node[data-id^="aws_api_"]');
  try {
    await module.click();
    await requestStarted;
    await module.click();
    await expect(page.getByRole("status").getByText("A module is being added. Retry after the current addition finishes."))
      .toBeVisible();
    expect(requests).toBe(1);
    release();
    await expect(resources).toHaveCount(3);
    await module.click();
    await expect(resources).toHaveCount(6);
    expect(requests).toBe(2);
  } finally {
    release();
  }
});
