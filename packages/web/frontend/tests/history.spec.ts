import { expect, test } from "@playwright/test";
import { readFile } from "node:fs/promises";

type HistoryFixture = {
  project: string;
  scope: string;
  source: string;
  record: string;
  architecture: string;
  policy: string;
  evidence: string[];
};

test("opens a saved review and reads back its original evidence", async ({ page }) => {
  const fixturePath = process.env.CLOUDWRIGHT_BROWSER_HISTORY_FIXTURE;
  if (!fixturePath) {
    test.skip(true, "Set CLOUDWRIGHT_BROWSER_HISTORY_FIXTURE to the output of seed_history.py");
    return;
  }
  const fixture: HistoryFixture = JSON.parse(await readFile(fixturePath, "utf8"));
  const project = encodeURIComponent(fixture.project);
  const historyPath = "/api/history/" + project;
  const detailPath = historyPath + "/" + fixture.record;
  const deepLink = "?project=" + project + "&history=" + fixture.record;
  const isGet = (path: string) => (response: import("@playwright/test").Response) =>
    response.request().method() === "GET" && new URL(response.url()).pathname === path;

  await page.goto("/");
  await page.getByRole("tab", { name: "history", exact: true }).click();
  const panel = page.getByRole("region", { name: "Project history" });
  await panel.getByLabel("Project", { exact: true }).fill(fixture.project);
  const [listing] = await Promise.all([
    page.waitForResponse(isGet(historyPath)),
    panel.getByRole("button", { name: "Load history" }).click(),
  ]);
  expect(listing.status()).toBe(200);
  expect((await listing.json()).records).toContainEqual(
    expect.objectContaining({ digest: fixture.record, kind: "review", scope: fixture.scope }),
  );

  const link = panel.getByRole("link", { name: /^review ·/ });
  await expect(link).toHaveAttribute("href", deepLink);
  const [readback] = await Promise.all([page.waitForResponse(isGet(detailPath)), link.click()]);
  expect(readback.status()).toBe(200);
  const record = await readback.json();
  expect(record.digest).toBe(fixture.record);
  expect(record.status).toBe("historical");
  expect(record.event.inputs).toMatchObject({ architecture: fixture.architecture, policy: fixture.policy });
  expect(record.event.evidence).toEqual(fixture.evidence);
  expect(record.event).not.toHaveProperty("design");

  const detail = page.getByRole("article", { name: "Selected history record" });
  await expect(detail.getByRole("heading", { name: "review · " + fixture.scope })).toBeVisible();
  await expect(detail.getByText("Review status: historical")).toBeVisible();
  for (const value of [fixture.source, fixture.record, fixture.architecture, fixture.policy, ...fixture.evidence]) {
    await expect(detail.getByText(value, { exact: true })).toBeVisible();
  }
});
