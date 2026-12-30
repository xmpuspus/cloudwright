import { expect, test } from "@playwright/test";
import { readFile } from "node:fs/promises";
import { resolve } from "node:path";

const examples = resolve("../../../examples/inference");
const benchmark = resolve("../../../packages/core/tests/fixtures/inference/h200-server.json");

for (const width of [1440, 375]) {
  test(`show a feasible synthetic and blocked reference crossing at ${width}px`, async ({ page }, testInfo) => {
    await page.setViewportSize({ width, height: width === 375 ? 812 : 900 });
    await page.context().setExtraHTTPHeaders({ "X-Forwarded-For": `192.0.2.${width === 375 ? 217 : 218}` });
    await page.goto("/");
    const costTab = page.getByRole("tab", { name: "cost", exact: true });
    if (!await costTab.isVisible()) {
      await page.getByRole("complementary").first().getByRole("button", { name: "Workspace", exact: true }).click();
    }
    await costTab.click();

    const section = page.getByRole("region", { name: "Inference costs" });
    const quote = section.getByLabel("Workload and rates JSON");
    await quote.setInputFiles(resolve(examples, "synthetic.json"));
    await section.getByRole("button", { name: "Compare inference costs" }).click();
    const crossing = section.getByRole("region", { name: "Price crossing" });
    await expect(crossing).toContainText("100,000 successes in the period");
    await expect(section.getByRole("region", { name: "Hosted comparison" })).toContainText("420 USD");
    await crossing.scrollIntoViewIfNeeded();
    await page.screenshot({ path: testInfo.outputPath("synthetic-crossing.png"), animations: "disabled" });

    await quote.setInputFiles(resolve(examples, "h200-reference.json"));
    await expect(crossing).toHaveCount(0);
    await section.getByLabel("MLPerf result JSON (optional)").setInputFiles(benchmark);
    await section.getByLabel("Measurement source").fill("MLPerf v6.1 H200 Llama 3.1-8B Server");
    await section.getByLabel("Maximum in-flight requests per GPU (optional)").fill("500");
    await section.getByRole("button", { name: "Compare inference costs" }).click();
    await expect(crossing).toContainText("95.67 successes/s");
    await expect(crossing).toContainText("Crossing above GPU capacity");
    await expect(section.getByRole("region", { name: "Hosted comparison" })).toContainText("Unknown");
    await expect(section.getByRole("region", { name: "Hosted comparison" })).toContainText("1,009.152 USD");
    await expect(section.getByRole("region", { name: "GPU comparison" })).toContainText("3,861.7 USD");

    await section.getByText("Workload assumptions and GPU operating point", { exact: true }).click();
    await expect(section.getByText("Early", { exact: false }).first()).toBeVisible();
    await expect(section.getByRole("heading", { name: "GPU operating point" })).toBeVisible();
    await expect(section.getByText("40,104", { exact: true })).toBeVisible();
    await expect(section.getByText("Raw latency", { exact: true })).toBeVisible();
    await crossing.scrollIntoViewIfNeeded();
    await page.screenshot({ path: testInfo.outputPath("reference-crossing.png"), animations: "disabled" });

    const requested = page.waitForEvent("download");
    await section.getByRole("button", { name: "Download inference comparison" }).click();
    const file = await requested;
    expect(file.suggestedFilename()).toBe("cloudwright-inference-comparison.json");
    const data = JSON.parse(await readFile((await file.path())!, "utf8"));
    expect(data.feasible_crossing_successes).toBeNull();
    expect(data.inputs.gpu.operating_point.latency.ttft_p99_ms).not.toBe(
      data.inputs.gpu.operating_point.raw_latency.ttft_p99_ms,
    );
  });
}
