import { expect, test, type Page } from "@playwright/test";
import { readFile } from "node:fs/promises";

async function openExample(page: Page) {
  await page.goto("/");
  await expect(page.getByText("Prompt-based design requires a configured model key.")).toBeVisible();
  await expect(page.getByRole("textbox", { name: "Describe your architecture" })).toBeDisabled();
  await page.getByRole("button", { name: "Open example", exact: true }).click();
  await expect(page.locator('.react-flow__node[data-id="web"]')).toBeVisible();
  await expect(page.locator(".summary")).toContainText("$576/mo");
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

test("open the example on mobile and preserve the selected workspace tab", async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 375, height: 812 });
  await openExample(page);
  await page.screenshot({ path: testInfo.outputPath("mobile-editor.png") });
  const workspace = page.getByRole("main");
  const sidebar = page.getByRole("complementary").first();
  await page.getByRole("tab", { name: "spec", exact: true }).click();
  await workspace.getByRole("button", { name: "Chat", exact: true }).click();
  await sidebar.getByRole("button", { name: "Workspace", exact: true }).click();
  await expect(page.getByRole("tab", { name: "spec", exact: true })).toHaveAttribute("aria-selected", "true");
});

test("late cost, validation and review responses cannot overwrite an edit", async ({ page }) => {
  await page.addInitScript(() => {
    const originalFetch = window.fetch.bind(window);
    window.fetch = async (resource, init) => {
      if (typeof resource === "string" && /\/api\/(cost|validate|review)$/.test(resource) && init?.body) {
        const spec = JSON.parse(String(init.body))?.spec;
        if (spec?.components?.find((component: { id: string }) => component.id === "web")?.config.count === 3) {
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
  await editWeb(page, 3, false);
  await page.getByRole("tab", { name: "review", exact: true }).click();
  await page.getByRole("button", { name: "Run review", exact: true }).click();
  await expect(page.locator("body")).toHaveAttribute("data-held-analysis", "3");

  await page.getByRole("tab", { name: "diagram", exact: true }).click();
  await editWeb(page, 4, true);
  await expect(page.locator(".summary")).toContainText("$716/mo");
  await expect(page.locator(".summary .badge")).toHaveText(initialValidation ?? "");
  await page.evaluate(() => window.dispatchEvent(new Event("complete-older-analysis")));
  await page.getByRole("tab", { name: "review", exact: true }).click();
  await expect(page.locator(".summary")).toContainText("$716/mo");
  await expect(page.locator(".summary .badge")).toHaveText(initialValidation ?? "");
});
