import { expect, test } from "@playwright/test";
import { readFile } from "node:fs/promises";

const configuredPolicy = process.env.CLOUDWRIGHT_BROWSER_CALM_POLICY === "1";

for (const viewport of [{ width: 1440, height: 900 }, { width: 375, height: 812 }]) {
  test(`review a CALM database route and export its sidecar at ${viewport.width}px`, async ({ page, context }, testInfo) => {
    await context.setExtraHTTPHeaders({ "X-Forwarded-For": `192.0.2.${viewport.width === 1440 ? 240 : 241}` });
    await page.setViewportSize(viewport);
    await page.goto("/");
    const base = await page.evaluate(async () => (await (await fetch("/api/spec/example")).json()).spec);
    const head = JSON.parse(JSON.stringify(base));
    head.connections.find((edge: { target: string }) => edge.target === "db").source = "alb";
    await page.getByLabel("Architecture file", { exact: true }).setInputFiles({
      name: "redirected.json",
      mimeType: "application/json",
      buffer: Buffer.from(JSON.stringify(head)),
    });
    await expect(page.locator('.react-flow__node[data-id="web"]')).toBeVisible();
    await page.getByRole("tab", { name: "review", exact: true }).click();
    await page.getByLabel("Baseline file", { exact: true }).setInputFiles({
      name: "approved-baseline.json",
      mimeType: "application/json",
      buffer: Buffer.from(JSON.stringify(base)),
    });
    await expect(page.getByText("Baseline: approved-baseline.json", { exact: true })).toBeVisible();
    await page.getByLabel("CALM pattern").selectOption("required");
    const [response] = await Promise.all([
      page.waitForResponse((candidate) => candidate.url().endsWith("/api/review/change")),
      page.getByRole("button", { name: "Run review", exact: true }).click(),
    ]);
    expect(response.ok()).toBe(true);
    const result = (await response.json()).review;
    if (configuredPolicy) {
      expect(result.decision).toBe("violated");
      await expect(page.getByText("violated", { exact: true })).toBeVisible();
      await expect(page.getByText(/expects web → db\. Observed alb → db\./)).toBeVisible();
      const row = page.getByRole("button", { name: "Inspect edge database-access" });
      await row.focus();
      await page.keyboard.press("Enter");
      const back = page.getByRole("button", { name: "Back to finding" });
      await expect(back).toBeFocused();
      await back.click({ trial: true, timeout: 2500 });
      const diagram = page.getByRole("region", { name: "Architecture under review" });
      await expect.poll(async () => {
        const region = await diagram.boundingBox();
        const canvas = await diagram.locator(".react-flow").boundingBox();
        return !!region && !!canvas && canvas.width >= region.width - 2;
      }).toBe(true);
      const highlighted = page.locator('.react-flow__edge.selected[data-id="edge:alb:db:2"]');
      await expect(highlighted).toBeVisible();
      for (const key of ["Delete", "Backspace"]) {
        await page.keyboard.press(key);
        await expect(highlighted).toBeVisible();
        await expect(page.getByRole("dialog")).toHaveCount(0);
      }
      await page.screenshot({ path: testInfo.outputPath("calm-edge.png"), animations: "disabled" });
      await page.keyboard.press("Escape");
      await expect(row).toBeFocused();
    } else {
      expect(result.decision).toBe("missing-evidence");
      await expect(page.getByText("missing-evidence", { exact: true })).toBeVisible();
    }
    await page.getByRole("tab", { name: "export", exact: true }).click();
    await page.getByRole("button", { name: /CALM 1.3/ }).click();
    await expect(page.getByText("architecture.calm.json", { exact: true })).toBeVisible();
    const trustedMap = await readFile(new URL("../../../../examples/calm/by-id.relationships.json", import.meta.url));
    await page.getByLabel("Load CALM relationship map").setInputFiles({
      name: "approved-map.json", mimeType: "application/json", buffer: trustedMap,
    });
    const [download] = await Promise.all([
      page.waitForEvent("download"),
      page.getByRole("button", { name: "Download relationship map", exact: true }).click(),
    ]);
    const record = JSON.parse(await readFile(await download.path(), "utf8"));
    expect(record.relationships.find((item: { id: string }) => item.id === "database-access").source).toBe("alb");
  });
}
