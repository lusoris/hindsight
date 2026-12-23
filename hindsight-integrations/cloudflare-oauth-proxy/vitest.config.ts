import { defineConfig } from "vitest/config";

export default defineConfig({
  test: {
    setupFiles: ["../../scripts/vitest/exit-with-parent.mjs"],
    globals: false,
    environment: "node",
    include: ["src/**/*.test.ts"],
  },
});
