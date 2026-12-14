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
