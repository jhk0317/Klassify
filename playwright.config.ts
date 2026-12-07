import { defineConfig } from "@playwright/test";

// Electron e2e: the app is built first (npm run e2e), then launched per test with its own data dir.
export default defineConfig({
  testDir: "e2e",
  timeout: 120_000,
  testIgnore: "packaged/**",
  workers: 1,
  reporter: [["list"]],
});
