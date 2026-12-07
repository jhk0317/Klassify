import { defineConfig } from "@playwright/test";

// Smoke test of the packaged app, launched from its mounted dmg: KLASS_DMG=<path> npm run e2e:packaged
export default defineConfig({
  testDir: "e2e/packaged",
  timeout: 180_000,
  workers: 1,
  reporter: [["list"]],
});
