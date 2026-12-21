import { expect, test, type Page } from "@playwright/test";
import { readFile } from "node:fs/promises";

const migrations = "../../../../examples/migrations/";
const inventory = "../../../../packages/core/tests/fixtures/inventory/";

test.beforeEach(async ({ context }, info) => {
  await context.setExtraHTTPHeaders({ "X-Forwarded-For": "192.0.2." + (info.line % 250 + 1) });
});

async function openMigration(page: Page) {
  await page.goto("/");
  const workspace = page.getByRole("complementary").first().getByRole("button", { name: "Workspace", exact: true });
  if (await workspace.isVisible()) await workspace.click();
  await page.getByRole("tab", { name: "migration", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Plan and verify a migration" })).toBeVisible();
}

async function load(page: Page, field: string, directory: string, name: string) {
  await page.getByLabel(field + " file", { exact: true }).setInputFiles({
    name,
    mimeType: name.endsWith(".json") ? "application/json" : "application/yaml",
    buffer: await readFile(new URL(directory + name, import.meta.url)),
  });
}

async function run(page: Page, action: "plan" | "verify" | "inventory") {
  const actionName = { plan: "Plan migration", verify: "Verify evidence", inventory: "Build inventory draft" };
  const [reply] = await Promise.all([
    page.waitForResponse((response) => response.url().endsWith("/api/migration/" + action + "/document")),
    page.getByRole("button", { name: actionName[action], exact: true }).click(),
  ]);
  return reply;
}

async function save(page: Page, name: string) {
  const [file] = await Promise.all([
    page.waitForEvent("download"),
    page.getByRole("button", { name: "Download " + name, exact: true }).click(),
  ]);
  return { filename: file.suggestedFilename(), buffer: await readFile(await file.path()) };
}

test("the packaged demo shows complete and missing subscriber evidence", async ({ page }, info) => {
  await openMigration(page);
  const scenario = page.getByLabel("Example evidence");
  const runDemo = page.getByRole("button", { name: "Run PH telco proof project" });
  const counts = page.getByLabel("Migration result counts");
  await expect(scenario).toHaveValue("complete");
  await runDemo.click();
  await expect(page.getByRole("heading", { name: "Ready to close" })).toBeVisible();
  await expect(counts).toContainText("22 passed");
  await page.getByLabel("Example evidence").selectOption("missing-evidence");
  await expect(page.getByRole("heading", { name: "Ready to close" })).toHaveCount(0);
  await runDemo.click();
  await expect(page.getByRole("heading", { name: "Blocked from closing" })).toBeVisible();
  await expect(counts).toContainText("21 passed");
  await expect(counts).toContainText("1 missing");
  await expect(counts).toContainText("1 blocking");
  const blockers = page.getByRole("region", { name: "Closure blockers" });
  await expect(blockers).toContainText("Required from");
  await page.getByRole("status").filter({ hasText: "Blocked from closing" })
    .screenshot({ path: info.outputPath("demo-blocked.png"), animations: "disabled" });
  await blockers.screenshot({ path: info.outputPath("demo-blockers.png"), animations: "disabled" });
  await scenario.selectOption("complete");
  await runDemo.click();
  await expect(page.getByRole("heading", { name: "Ready to close" })).toBeVisible();
  await expect(page.getByRole("region", { name: "Closure blockers" })).toHaveCount(0);
});

test("retry the same migration verification after entering the server API key", async ({ page }) => {
  const key = "local-migration-fixture-key";
  const attempts: Array<{ authenticated: boolean; body: string | null }> = [];
  await page.route("**/api/migration/verify/document", (route) => {
    const request = route.request();
    expect(request.method()).toBe("POST");
    const authenticated = request.headers()["x-api-key"] === key;
    attempts.push({ authenticated, body: request.postData() });
    return authenticated
      ? route.continue()
      : route.fulfill({ status: 401, json: { detail: "Invalid or missing API key" } });
  });
  await openMigration(page);
  await load(page, "Project", migrations, "ph-telco-project.yaml");
  await load(page, "Evidence", migrations, "ph-telco-evidence.yaml");
  expect((await run(page, "verify")).status()).toBe(401);
  await page.getByLabel("Server API key").fill(key);
  await page.getByRole("button", { name: "Save and retry", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Ready to close" })).toBeVisible();
  expect(attempts.map(({ authenticated }) => authenticated)).toEqual([false, true]);
  expect(attempts[0].body).toBeTruthy();
  expect(attempts[1].body).toBe(attempts[0].body);
});

test("edit and round-trip the five-wave PH telecommunications assessment and evidence", async ({ page }, info) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await openMigration(page);
  await load(page, "Project", migrations, "ph-telco-project.yaml");
  await load(page, "Evidence", migrations, "ph-telco-evidence.yaml");
  await page.getByLabel("Domain pack").selectOption("ph_telco");
  const planned = await run(page, "plan");
  expect(planned.ok()).toBe(true);
  expect((await planned.json()).assessment.transition.waves.map((wave: { order: number }) => wave.order))
    .toEqual([1, 2, 3, 4, 5]);
  await expect(page.getByRole("heading", { name: "Plan ready for evidence" })).toBeVisible();

  const verified = await run(page, "verify");
  expect(verified.ok()).toBe(true);
  const successful = await verified.json();
  expect(successful.evidence_pack).toMatchObject({ closed: true, passed: 22, missing: 0, blocking_failures: 0 });
  await expect(page.getByRole("heading", { name: "Ready to close" })).toBeVisible();
  const assessment = await save(page, "assessment");
  const evidence = await save(page, "evidence");
  expect(JSON.parse(assessment.buffer.toString())).toEqual(successful.assessment);
  const observations = JSON.parse(evidence.buffer.toString());
  expect(observations).toEqual(successful.evidence);
  await page.getByLabel("Evidence file", { exact: true }).setInputFiles({
    name: evidence.filename, mimeType: "application/json", buffer: evidence.buffer,
  });
  expect((await (await run(page, "verify")).json()).evidence_pack.closed).toBe(true);

  observations.observations = observations.observations.filter(
    (row: { criterion_id: string }) => row.criterion_id !== "subscriber-record-parity",
  );
  await page.getByLabel(/^Evidence document/).fill(JSON.stringify(observations));
  await expect(page.getByRole("button", { name: "Download evidence", exact: true })).toHaveCount(0);
  const blocked = (await (await run(page, "verify")).json()).evidence_pack;
  expect(blocked).toMatchObject({ closed: false, passed: 21, missing: 1, blocking_failures: 1 });
  expect(blocked.results.find((row: { criterion_id: string }) => row.criterion_id === "subscriber-record-parity"))
    .toMatchObject({ passed: false, blocking: true, actual: null });
  await expect(page.getByRole("heading", { name: "Blocked", exact: true })).toBeVisible();
  await page.screenshot({ path: info.outputPath("telco-blocked.png"), animations: "disabled" });
});

test("a late telco result cannot replace the manufacturing evidence", async ({ page }, info) => {
  await page.setViewportSize({ width: 375, height: 812 });
  await page.addInitScript(() => {
    const call = window.fetch.bind(window);
    window.fetch = async (input, init) => {
      if (typeof input === "string" && input.endsWith("/api/migration/verify/document") &&
          document.body.dataset.delayTelco === "true") {
        const response = await call(input, { ...init, signal: undefined });
        return await new Promise<Response>((resolve) => {
          window.addEventListener("release-telco", () => {
            document.body.dataset.telcoReleased = "true";
            resolve(response);
          }, { once: true });
          document.body.dataset.telcoHeld = "true";
        });
      }
      return call(input, init);
    };
  });
  await openMigration(page);
  await load(page, "Project", migrations, "ph-telco-project.yaml");
  await load(page, "Evidence", migrations, "ph-telco-evidence.yaml");
  await page.evaluate(() => { document.body.dataset.delayTelco = "true"; });
  await page.getByRole("button", { name: "Verify evidence", exact: true }).click();
  await expect(page.locator("body")).toHaveAttribute("data-telco-held", "true");

  await load(page, "Project", migrations, "manufacturing-erp-project.yaml");
  await load(page, "Evidence", migrations, "manufacturing-erp-evidence.yaml");
  await page.getByLabel("Domain pack").selectOption("$none");
  await page.evaluate(() => {
    document.body.dataset.delayTelco = "false";
    window.dispatchEvent(new Event("release-telco"));
  });
  await expect(page.locator("body")).toHaveAttribute("data-telco-released", "true");
  await expect(page.getByRole("button", { name: "Download evidence", exact: true })).toHaveCount(0);
  const verified = await run(page, "verify");
  expect(verified.ok()).toBe(true);
  const manufacturing = await verified.json();
  expect(manufacturing.assessment.domain_pack).toBeNull();
  expect(manufacturing.assessment.transition.waves).toHaveLength(3);
  expect(manufacturing.evidence_pack).toMatchObject({ closed: true, passed: 3 });
  await expect(page.getByRole("heading", { name: "Ready to close" })).toBeVisible();
  await page.screenshot({ path: info.outputPath("manufacturing-closed.png"), animations: "disabled" });
});

test("import, confirm and plan a dated manufacturing inventory", async ({ page }, info) => {
  await openMigration(page);
  await load(page, "Project", migrations, "manufacturing-erp-project.yaml");
  await page.getByText("Import dated inventory", { exact: true }).click();
  await load(page, "Inventory", inventory, "timed-estate.json");
  await page.getByLabel("Snapshot timestamp").fill("2026-11-01T00:00:00Z");
  const first = await run(page, "inventory");
  expect(first.ok()).toBe(true);
  const unreviewed = await first.json();
  expect(unreviewed.intake.coverage).toBe("complete");
  expect(unreviewed.intake.dependencies).toEqual([expect.objectContaining({ origin: "inferred", decision: null })]);
  await expect(page.getByRole("region", { name: "Inventory findings" })).toContainText("Needs review");
  await expect(page.getByText(/Unmapped assets/)).toBeVisible();

  await load(page, "Inventory review", inventory, "reviewed.yaml");
  const second = await run(page, "inventory");
  expect(second.ok()).toBe(true);
  const reviewed = await second.json();
  expect(reviewed.intake.snapshot_digest).toBe(unreviewed.intake.snapshot_digest);
  expect(reviewed.intake.dependencies).toEqual([expect.objectContaining({ origin: "inferred", decision: "confirmed" })]);
  expect(reviewed.intake.unmapped_assets).toEqual([]);
  await expect(page.getByRole("table", { name: "Inventory dependencies" })).toContainText("confirmed");
  await page.screenshot({ path: info.outputPath("manufacturing-inventory.png"), animations: "disabled" });

  await page.getByRole("button", { name: "Use draft as project", exact: true }).click();
  const planned = await run(page, "plan");
  expect(planned.ok()).toBe(true);
  const plan = (await planned.json()).assessment;
  expect(plan.transition.complete).toBe(true);
  const waveFor = (source: string) => plan.transition.waves.find(
    (wave: { actions: { source_asset_id: string }[] }) => wave.actions.some((action) => action.source_asset_id === source),
  );
  expect(waveFor("db-01").order).toBeLessThan(waveFor("frontend-01").order);
  await load(page, "Evidence", migrations, "manufacturing-erp-evidence.yaml");
  expect((await run(page, "verify")).status()).toBe(422);
  await expect(page.getByText("evidence.assessment_id", { exact: true })).toBeVisible();
});
