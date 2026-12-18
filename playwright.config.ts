import { defineConfig } from "@playwright/test";

// Electron e2e: the app is built first (npm run e2e), then launched per test with its own data dir.
export default defineConfig({
  testDir: "e2e",
  timeout: 120_000,
  testIgnore: ["packaged/**", "**/*.unit.test.ts"], // *.unit.test.ts are vitest's (npm test)
  workers: 1,
  reporter: [["list"]],
});
