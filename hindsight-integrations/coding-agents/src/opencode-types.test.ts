/// <reference types="vite/client" />
import { describe, expect, it } from "vitest";

// compat/opencode-util stands in for @opencode/util and has no types. With
// skipLibCheck, a type file that reads it would turn into `any` without an error.
describe("@opencode types", () => {
  it("do not read the replaced @opencode/util", () => {
    const files = import.meta.glob<string>("../node_modules/@opencode/**/*.d.{ts,mts,cts}", {
      query: "?raw",
      import: "default",
      eager: true,
      // Without it, vite skips the node_modules folder inside @opencode/plugin.
      exhaustive: true,
    });
    const names = Object.keys(files);
    expect(names).toContain("../node_modules/@opencode/plugin/dist/promise/index.d.ts");
    expect(names.some((name) => name.includes("/@opencode/client/"))).toBe(true);
    const readers = Object.entries(files)
      .filter(([, text]) => text.includes("@opencode/util"))
      .map(([file]) => file);
    expect(readers).toEqual([]);
  });
});
