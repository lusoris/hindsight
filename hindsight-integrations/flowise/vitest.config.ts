import { defineConfig } from "vitest/config";

export default defineConfig({
  test: {
    setupFiles: ["../../scripts/vitest/exit-with-parent.mjs"],
    include: ["tests/**/*.test.ts"],
    environment: "node",
    globals: false,
  },
});
