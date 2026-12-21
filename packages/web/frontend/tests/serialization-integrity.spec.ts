import { expect, test } from "@playwright/test";
import { readFile } from "node:fs/promises";

test.beforeEach(async ({ context }, testInfo) => {
  await context.setExtraHTTPHeaders({ "X-Forwarded-For": `203.0.113.${(testInfo.line % 250) + 1}` });
});

test("reject out-of-range configuration numbers and accept quoted text", async ({ page, request }) => {
  await page.goto("/");
  await page.getByRole("button", { name: "Open example", exact: true }).click();
  const node = page.locator('.react-flow__node[data-id="web"]');
  await node.click();
  const drawer = page.getByRole("complementary", { name: "Edit Web Servers" });
  const config = drawer.getByLabel("Configuration, one key=value per line");
  const label = drawer.getByLabel("Label", { exact: true });
  const apply = drawer.getByRole("button", { name: "Apply", exact: true });
  const original = await config.inputValue();
  const error = page.getByRole("status").filter({ hasText: "This architecture contains a number the editor cannot represent safely." });

  await label.fill("Configuration edit");
  for (const value of ["1e309", "[1e309]"]) {
    await config.fill(`${original}\nlimit=${value}`);
    await apply.click();
    await expect(error).toBeVisible();
    await expect(node).toContainText("Web Servers");
    await error.getByRole("button", { name: "Dismiss" }).click();
  }

  await config.fill(`${original}\nlimit="1e309"`);
  await apply.click();
  await expect(node).toContainText("Configuration edit");
  const [download] = await Promise.all([
    page.waitForEvent("download"),
    page.getByRole("button", { name: "Download YAML" }).click(),
  ]);
  const reopened = await request.post("/api/spec/open", {
    data: { document: await readFile(await download.path(), "utf8"), format: "yaml" },
  });
  expect(reopened.ok()).toBe(true);
  const { spec } = await reopened.json();
  expect(spec.components.find(({ id }: { id: string }) => id === "web").config.limit).toBe("1e309");
});

test("show the YAML byte limit on both download surfaces", async ({ page }) => {
  const filename = "large-architecture.json";
  const message = "YAML downloads must be at most 256 KiB. Reduce the architecture size and try again.";
  const spec = {
    name: "Large architecture",
    components: [{ id: "web", service: "ec2", provider: "aws", label: "Web", config: { instance_type: "m5.large" } }],
    metadata: { items: Array(1000).fill("é".repeat(129)) },
  };
  const buffer = Buffer.from(JSON.stringify(spec));
  expect(buffer.byteLength).toBeLessThanOrEqual(256 * 1024);
  await page.goto("/");
  const [opened] = await Promise.all([
    page.waitForResponse((response) => response.url().endsWith("/api/spec/open")),
    page.getByLabel("Current architecture file").setInputFiles({ name: filename, mimeType: "application/json", buffer }),
  ]);
  expect(opened.ok()).toBe(true);

  const [download] = await Promise.all([
    page.waitForResponse((response) => response.url().endsWith("/api/download")),
    page.getByRole("button", { name: "Download YAML" }).click(),
  ]);
  expect(download.status()).toBe(413);
  const notice = page.getByRole("status").filter({ hasText: message });
  await expect(notice).toBeVisible();
  await notice.getByRole("button", { name: "Dismiss" }).click();

  await page.getByRole("tab", { name: "spec", exact: true }).click();
  await page.getByRole("tab", { name: "YAML Source" }).click();
  const panel = page.getByRole("tabpanel", { name: "spec" });
  await expect(panel.getByRole("alert")).toHaveText(message);
  await expect(panel.getByRole("button", { name: "Download", exact: true })).toBeDisabled();
  await expect(panel.getByRole("button", { name: "Copy", exact: true })).toBeDisabled();
});
