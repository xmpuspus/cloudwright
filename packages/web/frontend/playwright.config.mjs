import { defineConfig } from "@playwright/test";
import { resolve } from "node:path";

export default defineConfig({
  testDir: "./tests",
  outputDir: process.env.CLOUDWRIGHT_BROWSER_OUTPUT || resolve("../../../tmp/browser-evidence"),
  timeout: 120_000,
  expect: { timeout: 30_000 },
  workers: 1,
  use: {
    baseURL: process.env.CLOUDWRIGHT_TEST_URL || "http://127.0.0.1:18765",
    browserName: "chromium",
    channel: process.env.CLOUDWRIGHT_BROWSER_CHANNEL || undefined,
    trace: "retain-on-failure",
  },
});
