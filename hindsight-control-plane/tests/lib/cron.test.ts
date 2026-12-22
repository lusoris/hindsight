import { CronExpressionParser } from "cron-parser";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { nextCronRun } from "@/lib/cron";

describe("nextCronRun", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-02-23T12:00:00Z"));
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("returns the next run in UTC", () => {
    expect(nextCronRun("0 3 * * *")?.toISOString()).toBe("2026-02-24T03:00:00.000Z");
  });

  it.each([
    ["0 3 * * THU", "2026-02-26T03:00:00.000Z"],
    ["@daily", "2026-02-24T00:00:00.000Z"],
    ["@hourly", "2026-02-23T13:00:00.000Z"],
    ["0 0 ? * 1", "2026-03-02T00:00:00.000Z"],
    ["0 0 1 MAR *", "2026-03-01T00:00:00.000Z"],
    ["0 0 * * 1#2", "2026-03-09T00:00:00.000Z"],
    ["0 0 ? * 1#2", "2026-03-09T00:00:00.000Z"],
    ["0 0 1 * 1", "2026-03-01T00:00:00.000Z"],
    ["0 0 31 2,3 1", "2026-03-02T00:00:00.000Z"],
    ["0 0 L 2 1", "2026-02-28T00:00:00.000Z"],
    // The server merges repeated values, cron-parser rejects them.
    ["0,0 3 * * *", "2026-02-24T03:00:00.000Z"],
    ["*/5,0 * * * *", "2026-02-23T12:05:00.000Z"],
    ["0 3 5,5 * *", "2026-03-05T03:00:00.000Z"],
    ["0 3 * * 0,7", "2026-03-01T03:00:00.000Z"],
    ["0 3 * * SUN,7", "2026-03-01T03:00:00.000Z"],
    ["0 3 * JAN-MAR,3 6,5-7", "2026-02-27T03:00:00.000Z"],
    // Friday only: the step from 5 does not reach Sunday.
    ["0 3 * * 5-7/5", "2026-02-27T03:00:00.000Z"],
  ])("returns the next run for %s", (expr, expected) => {
    expect(nextCronRun(expr)?.toISOString()).toBe(expected);
  });

  it.each([
    null,
    undefined,
    "",
    "  ",
    "not a cron",
    "*",
    "0",
    "5 4",
    "* * *",
    "  *  * * *  ",
    "H 0 * * *",
    "H/5 * * * *",
    "H(0-5) * * * *",
    "0 H * * *",
    "0,H(1-5) * * * *",
    "0 0 * * HL",
    "0 0 1 * 1#2",
    "0 0 8-14 * MON#2",
    "0 0 L * 1#2",
    // The server runs this one on second Mondays, cron-parser also on the 8th.
    "0 0 8 * 1#2",
    "0 3 * * 1,1#2",
    "0,0,99 3 * * *",
    "0 0 31 2 1",
    "0 0 31 4,6 1",
  ])("returns null for %j", (expr) => {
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

  it("does not expand the parts of an expression that is too long", () => {
    const parse = vi.spyOn(CronExpressionParser, "parse");
    try {
      expect(nextCronRun(`${Array(600).fill("*/1").join(",")} * * * *`)).toBeNull();
      expect(parse).toHaveBeenCalledTimes(1);
    } finally {
      parse.mockRestore();
    }
  });
});
