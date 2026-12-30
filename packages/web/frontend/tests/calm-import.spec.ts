import { expect, test } from "@playwright/test";
import { readFile } from "node:fs/promises";

const inputs = "../../../../packages/core/tests/fixtures/calm-import/";

test("recover the CALM input and review both its visible and mapped architectures", async ({ page, context }) => {
  await context.setExtraHTTPHeaders({ "X-Forwarded-For": "192.0.2.239" });
  await page.goto("/");
  await page.getByRole("tab", { name: "spec", exact: true }).click();
  await page.getByText("Import CALM architecture", { exact: true }).click();
  const original = await readFile(new URL(inputs + "signup.filled.json", import.meta.url));
  await page.getByLabel("CALM file", { exact: true }).setInputFiles({
    name: "signup.filled.json", mimeType: "application/json", buffer: original,
  });
  await page.getByLabel("CALM deployment mapping", { exact: true }).setInputFiles({
    name: "sku-map.json", mimeType: "application/json",
    buffer: await readFile(new URL(inputs + "sku-map.json", import.meta.url)),
  });
  await page.getByRole("button", { name: "Import CALM", exact: true }).click();
  const report = page.getByRole("region", { name: "CALM import result" });
  await expect(report).toContainText("5 source nodes · 4 source relationships");
  await expect(report).toContainText("deployed-in-k8s-cluster · deployed-in · retained-in-source");
  const [recovered] = await Promise.all([
    page.waitForEvent("download"),
    page.getByRole("button", { name: "Download original", exact: true }).click(),
  ]);
  expect(await readFile(await recovered.path())).toEqual(original);
  const [loss] = await Promise.all([
    page.waitForEvent("download"),
    page.getByRole("button", { name: "Download mapping report", exact: true }).click(),
  ]);
  expect(JSON.parse(await readFile(await loss.path(), "utf8")).nodes).toHaveLength(5);
  const [mapped] = await Promise.all([
    page.waitForEvent("download"),
    page.getByRole("button", { name: "Download mapped projection", exact: true }).click(),
  ]);
  expect(JSON.parse(await readFile(await mapped.path(), "utf8")).components).toHaveLength(3);

  await page.getByRole("button", { name: "Open selected view", exact: true }).click();
  await expect(page.locator('.react-flow__node[data-id="k8s-cluster"]')).toBeVisible();
  await expect(page.locator(".summary")).toContainText("Subtotal");
  await page.getByRole("tab", { name: "cost", exact: true }).click();
  await expect(page.getByRole("row", { name: /k8s-cluster.*price unknown/ })).toBeVisible();
  await page.getByRole("tab", { name: "spec", exact: true }).click();
  await page.getByRole("button", { name: "Open mapped projection", exact: true }).click();
  await expect(page.locator(".summary")).toContainText("$533/mo");
  await expect(page.locator('.react-flow__node[data-id="k8s-cluster"]')).toHaveCount(0);
});
