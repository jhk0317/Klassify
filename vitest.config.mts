import { resolve } from "path";
import { defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";

// Renderer tests run in jsdom; main-process tests opt into node with a `// @vitest-environment node` docblock.
export default defineConfig({
  plugins: [react()],
  resolve: { alias: { "@renderer": resolve("src/renderer/src") } },
  test: {
    globals: true,
    environment: "jsdom",
    include: ["src/**/*.test.{ts,tsx}", "e2e/**/*.unit.test.ts"], // e2e/*.unit.test.ts: the e2e helpers' own tests
    setupFiles: ["src/renderer/src/test-setup.ts"],
  },
});
