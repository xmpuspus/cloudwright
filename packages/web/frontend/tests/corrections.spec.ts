import { expect, test } from "@playwright/test";
import { readFile } from "node:fs/promises";

for (const viewport of [{ width: 1440, height: 900 }, { width: 375, height: 812 }]) {
  test(`reprice, refuse and download a cost correction at ${viewport.width}px`, async ({ page, context }, testInfo) => {
    await context.setExtraHTTPHeaders({ "X-Forwarded-For": `192.0.2.${viewport.width === 1440 ? 234 : 235}` });
    await page.setViewportSize(viewport);
    await page.goto("/");
    await page.getByRole("button", { name: "Open example", exact: true }).click();
    await expect(page.locator('.react-flow__node[data-id="web"]')).toBeVisible();
    const fixture = (name: string) => readFile(new URL(`../../../../examples/change-review/${name}.yaml`, import.meta.url));
    await page.getByLabel("Current architecture file").setInputFiles({
      name: "proposed.yaml",
      mimeType: "application/yaml",
      buffer: await fixture("head-saved"),
    });
    await page.getByRole("tab", { name: "review", exact: true }).click();
    await expect(page.getByText("Current: proposed.yaml", { exact: true })).toBeVisible();
    await page.getByLabel("Baseline architecture file").setInputFiles({
      name: "baseline.yaml",
      mimeType: "application/yaml",
      buffer: await fixture("base"),
    });
    await expect(page.getByText("Baseline: baseline.yaml", { exact: true })).toBeVisible();
    await page.getByText("Costed corrections", { exact: true }).click();
    await page.getByLabel("Monthly budget (USD)").fill("600");
    await page.getByLabel("Demand floors").fill("web=2");
    await page.getByLabel("Treat unmeasured transfer as zero").check();
    await page.getByRole("button", { name: "Compare corrections", exact: true }).click();
    const results = page.getByRole("region", { name: "Correction results" });
    await expect(results.getByText("Preferred correction", { exact: true })).toBeVisible();
    await expect(results).toContainText("Current estimate $715.75/month.");
    await expect(results).toContainText("$575.59 per month. Monthly change -$140.16.");
    const [download] = await Promise.all([
      page.waitForEvent("download"),
      results.getByRole("button", { name: "Download correction" }).click(),
    ]);
    const design = JSON.parse(await readFile(await download.path(), "utf8"));
    expect(design.components.find((component: { id: string }) => component.id === "web").config.count).toBe(2);
    await page.screenshot({ path: testInfo.outputPath("preferred-correction.png"), animations: "disabled" });

    await page.getByLabel("Demand floors").fill("web=4");
    await expect(results).toHaveCount(0);
    await page.getByRole("button", { name: "Compare corrections", exact: true }).click();
    await expect(results).toContainText("No eligible corrections.");
    await expect(results).toContainText("count 2 is below the demand floor of 4.");
    await expect(page.getByText("Current: proposed.yaml", { exact: true })).toBeVisible();
  });
}

test("the canvas prices corrections against the current workload assumptions", async ({ page, context }) => {
  await context.setExtraHTTPHeaders({ "X-Forwarded-For": "192.0.2.236" });
  await page.goto("/");
  const example = await page.evaluate(async () => (await (await fetch("/api/spec/example")).json()).spec);
  const head = JSON.parse(JSON.stringify(example));
  head.components.find((component: { id: string }) => component.id === "web").config.count = 4;
  head.metadata = { design_pricing: { pricing_tier: "on_demand", workload_profile: "large" } };
  await page.getByLabel("Current architecture file").setInputFiles({
    name: "proposed-large.json",
    mimeType: "application/json",
    buffer: Buffer.from(JSON.stringify(head)),
  });
  await expect(page.locator(".summary")).toContainText("$901/mo");
  await page.getByRole("tab", { name: "review", exact: true }).click();
  await expect(page.getByText("Current: proposed-large.json", { exact: true })).toBeVisible();
  await page.getByLabel("Baseline architecture file").setInputFiles({
    name: "baseline.json",
    mimeType: "application/json",
    buffer: Buffer.from(JSON.stringify(example)),
  });
  await expect(page.getByText("Baseline: baseline.json", { exact: true })).toBeVisible();
  await page.getByText("Costed corrections", { exact: true }).click();
  await page.getByLabel("Monthly budget (USD)").fill("800");
  await page.getByLabel("Demand floors").fill("web=2");
  const [response] = await Promise.all([
    page.waitForResponse((candidate) => candidate.url().endsWith("/api/review/change")),
    page.getByRole("button", { name: "Compare corrections", exact: true }).click(),
  ]);
  expect(response.request().postDataJSON()).toMatchObject({ pricing_tier: "on_demand", workload_profile: "large" });
  const report = (await response.json()).corrections;
  expect(report.current.monthly_total).toBe(900.75);
  const region = page.getByRole("region", { name: "Correction results" });
  await expect(region).toContainText("on demand pricing · large");
  await expect(region).toContainText("$760.59 per month. Monthly change -$140.16.");
});
