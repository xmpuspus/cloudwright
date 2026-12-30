import { expect, test } from "@playwright/test";
import { readFile } from "node:fs/promises";
import { resolve } from "node:path";

const fixtures = resolve("../../../examples/finops-reconciliation");

for (const width of [1440, 375]) {
  test(`reconcile local billing excerpts and download redacted results at ${width}px`, async ({ page }, testInfo) => {
    await page.setViewportSize({ width, height: width === 375 ? 812 : 900 });
    await page.context().setExtraHTTPHeaders({ "X-Forwarded-For": `192.0.2.${width === 375 ? 214 : 215}` });
    await page.goto("/");
    await page.getByRole("complementary").first().getByRole("button", { name: "Open the example", exact: true }).click();
    await expect(page.getByText("Opened 3-Tier Web Application.", { exact: true })).toBeAttached();
    await page.getByRole("tab", { name: "cost", exact: true }).click();
    await expect(page.getByRole("heading", { name: "Cost Forecast" })).toBeVisible();

    const panel = page.getByRole("region", { name: "Billing reconciliation" });
    await panel.getByLabel("Forecast and mapping JSON").setInputFiles(resolve(fixtures, "aws-mapping.json"));
    const actual = panel.getByLabel("AWS FOCUS CSV");
    await actual.setInputFiles(resolve(fixtures, "aws-four.csv"));
    await panel.getByRole("button", { name: "Reconcile bills" }).click();
    await expect(panel.getByRole("status")).toContainText("Partial coverage");
    await expect(panel.getByRole("region", { name: "matched", exact: true })).toContainText("3.624");
    await expect(panel.getByRole("region", { name: "unmatched", exact: true })).toContainText("-0.9897");
    await expect(panel.getByRole("region", { name: "total", exact: true })).toContainText("2.6343");
    await panel.getByRole("status").scrollIntoViewIfNeeded();
    await page.screenshot({ path: testInfo.outputPath("billing-reconciliation.png"), animations: "disabled" });

    const downloadPending = page.waitForEvent("download");
    await panel.getByRole("button", { name: "Download reconciliation" }).click();
    const reportText = await readFile((await (await downloadPending).path())!, "utf8");
    expect(JSON.parse(reportText).total.effective).toBe("3.00000000000");
    expect(reportText).not.toContain("1234567890123");
    expect(reportText).not.toContain("i-021f2ebl49063f9l1");

    await actual.setInputFiles(resolve(fixtures, "aws-sample.csv"));
    await expect(panel.getByRole("status")).toHaveCount(0);
    await panel.getByRole("button", { name: "Reconcile bills" }).click();
    await expect(panel.getByRole("region", { name: "total", exact: true })).toContainText("13.6164825497");
    await expect(panel.getByRole("region", { name: "total", exact: true })).toContainText("225");
  });
}
