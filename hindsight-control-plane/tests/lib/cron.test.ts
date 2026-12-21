import { CronExpressionParser } from "cron-parser";
import { describe, expect, it } from "vitest";

import { nextCronRun } from "@/lib/cron";

describe("nextCronRun", () => {
  it("returns the next run in UTC", () => {
    const next = nextCronRun("0 3 * * *");
    expect(next?.getUTCHours()).toBe(3);
    expect(next?.getUTCMinutes()).toBe(0);
  });

  it.each([null, undefined, "", "  ", "not a cron"])("returns null for %j", (expr) => {
    expect(nextCronRun(expr)).toBeNull();
  });

  // GHSA-r9w7-75q6-r884: before cron-parser 5.10.1 a repeated wildcard list was
  // expanded without a limit and could exhaust the heap. The list stays under
  // the 1024 characters allowed for an expression, so the limit on the number
  // of values in a field is what rejects it.
  it("rejects a repeated wildcard list instead of expanding it", () => {
    const expr = `${Array(300).fill("*").join(",")} * * * *`;
    expect(() => CronExpressionParser.parse(expr)).toThrow("too many values in Minute field");
    expect(nextCronRun(expr)).toBeNull();
  });
});
