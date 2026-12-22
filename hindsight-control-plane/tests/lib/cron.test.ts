import { CronExpressionParser } from "cron-parser";
import cronstrue from "cronstrue";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { describableCron, nextCronRun } from "@/lib/cron";

describe("nextCronRun", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-02-23T12:00:00Z"));
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllEnvs();
  });

  it.each(["UTC", "America/New_York", "Asia/Tokyo"])(
    "returns the next run in UTC when the local time zone is %s",
    (zone) => {
      vi.stubEnv("TZ", zone);
      expect(nextCronRun("0 3 * * *")?.toISOString()).toBe("2026-02-24T03:00:00.000Z");
    }
  );

  it.each([
    ["0 3 * * THU", "2026-02-26T03:00:00.000Z"],
    ["@daily", "2026-02-24T00:00:00.000Z"],
    ["@hourly", "2026-02-23T13:00:00.000Z"],
    ["@Midnight", "2026-02-24T00:00:00.000Z"],
    ["@weekly", "2026-03-01T00:00:00.000Z"],
    ["@monthly", "2026-03-01T00:00:00.000Z"],
    ["@yearly", "2027-01-01T00:00:00.000Z"],
    ["@annually", "2027-01-01T00:00:00.000Z"],
    // The server reads the second from the sixth field, cron-parser from the first.
    ["0 0 12 * * 1", "2026-03-12T00:00:01.000Z"],
    ["0 3 * * * 30,30", "2026-02-24T03:00:30.000Z"],
    ["0 3 * * 1/7 0", "2026-03-02T03:00:00.000Z"],
    ["0 3 * * 1#02", "2026-03-09T03:00:00.000Z"],
    // Every day of the month or a Monday: daily.
    ["0 3 */1 * MON", "2026-02-24T03:00:00.000Z"],
    ["0 3 2-31,L 3 1", "2026-03-02T03:00:00.000Z"],
    ["0 3 * * 7#2", "2026-03-08T03:00:00.000Z"],
    ["0 0 ? * 1", "2026-03-02T00:00:00.000Z"],
    ["0 0 1 MAR *", "2026-03-01T00:00:00.000Z"],
    ["0 0 * * 1#2", "2026-03-09T00:00:00.000Z"],
    ["0 0 ? * 1#2", "2026-03-09T00:00:00.000Z"],
    // A day that can be the second Monday leaves every second Monday.
    ["0 0 8 * 1#2", "2026-03-09T00:00:00.000Z"],
    ["0 0 8-14 * MON#2", "2026-03-09T00:00:00.000Z"],
    ["0 0 1,14 3 1#2", "2026-03-09T00:00:00.000Z"],
    ["0 0 L * MON#5", "2026-03-30T00:00:00.000Z"],
    // The last day of February is the 28th or the 29th.
    ["0 0 L 2 6#4", "2026-02-28T00:00:00.000Z"],
    ["0 0 L 2 2#5", "2028-02-29T00:00:00.000Z"],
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
    // croniter reads 5-5 as the whole cycle.
    ["0 3 5-5 * *", "2026-02-24T03:00:00.000Z"],
    // A step without an end stops at Saturday, and 7 starts it at Sunday.
    ["0 3 * * 6/5", "2026-02-27T03:00:00.000Z"],
    ["0 3 * * 7/3", "2026-02-25T03:00:00.000Z"],
    // Fields restricted by a wildcard list leave the choice to the weekday.
    ["0 3 *,L * 1,1", "2026-03-02T03:00:00.000Z"],
    ["0 3 L,*/1 * 1", "2026-02-24T03:00:00.000Z"],
    ["0 3 L,*/1 * */3", "2026-02-24T03:00:00.000Z"],
    // 30 days and L count as a full list.
    ["0 3 1-30,L * */3", "2026-02-25T03:00:00.000Z"],
    ["0 3 */30 * 0-7", "2026-03-01T03:00:00.000Z"],
    ["0 3 */30 * 0,1-7", "2026-03-01T03:00:00.000Z"],
    // A list with a wildcard, and a full range next to `*`, are wildcards.
    ["*,0 3 * * *", "2026-02-24T03:00:00.000Z"],
    ["0 3 1,* * 5", "2026-02-27T03:00:00.000Z"],
    ["0 3 1-31 * */5", "2026-02-27T03:00:00.000Z"],
    // Without `*` in the other day field, a full range means every day.
    ["0 3 1 * 0-7", "2026-02-24T03:00:00.000Z"],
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
    // The second Monday is never on these days.
    "0 0 7,15 * 1#2",
    "0 0 L * 1#2",
    "0 0 L 1,4 1#4",
    "0 0 29 * 1#4",
    "0 0 30 2 1#5",
    "0 3 * * 1,1#2",
    "0,0,99 3 * * *",
    "0, 3 * * *",
    ",0 3 * * *",
    "0,,5 3 * * *",
    "? 3 * * *",
    "99-99 3 * * *",
    "0 3 32-32 * *",
    "0 3 * XYZ-XYZ *",
    "0 3 * * 8/2",
    "0 3 * * 1/0",
    // The server wraps a backwards range. cron-parser never accepted one.
    "0 3 * * 5-2",
    "0 3 * * 5L",
    "@weekdays",
    "@secondly",
    "0 3 * * *#2",
    "0 3 * * 1#6",
    "0 3 * * 8#1",
    "0 3 * * * 60",
    "0 3 * * * ?",
    // With a second, the server does not take 7 for Sunday.
    "0 3 * * 7 0",
    "0 3 * * H#2",
    "0 3 * * 1,5-7 0",
    // The server accepts a year, cron-parser does not.
    "0 3 * * * 0 2027",
    // Upper case turns the dotless i and the long s into I and S.
    "0 3 * * fr\u0131",
    "0 3 * * \u017fun",
    // JavaScript reads this mark as a space, the server does not.
    "0\uFEFF3 * * *",
    "0 0 31 2 1",
    "0 0 31 4,6 1",
  ])("returns null for %j", (expr) => {
    expect(nextCronRun(expr)).toBeNull();
  });

  // GHSA-r9w7-75q6-r884: before cron-parser 5.10.1 a repeated wildcard list was
  // expanded without a limit and could exhaust the heap. The installed version
  // rejects it. The server accepts it, so the list is merged before parsing.
  it("does not pass a repeated wildcard list on to cron-parser", () => {
    const expr = `${Array(300).fill("*").join(",")} * * * *`;
    expect(() => CronExpressionParser.parse(expr)).toThrow("too many values in Minute field");
    expect(nextCronRun(expr)?.toISOString()).toBe("2026-02-23T12:01:00.000Z");
  });

  it("does not add Sunday when the step of a weekday range misses it", () => {
    vi.setSystemTime(new Date("2026-02-28T12:00:00Z")); // Saturday
    expect(nextCronRun("0 3 * * 5-7/5")?.toISOString()).toBe("2026-03-06T03:00:00.000Z");
    expect(nextCronRun("0 3 * * 1/2")?.toISOString()).toBe("2026-03-02T03:00:00.000Z");
    expect(nextCronRun("0 3 * * MON/2,1")?.toISOString()).toBe("2026-03-02T03:00:00.000Z");
  });

  it.each([
    ["0 3 * * 1-5", "At 03:00 AM, Monday through Friday"],
    ["0 3 5-5 * *", "At 03:00 AM"],
    ["*,0 3 * * *", "Every minute, between 03:00 AM and 03:59 AM"],
    ["0 3 * * 1/2", "At 03:00 AM, only on Monday, Wednesday, and Friday"],
    ["@Midnight", "At 12:00 AM"],
    ["0 3 * * * 30", "At 03:00:30 AM"],
    ["0 3 */1 * MON", "At 03:00 AM"],
    ["0 3 1-30,L * MON", "At 03:00 AM"],
    ["0 3 1,l * *", "At 03:00 AM, on day 1 and the last day of the month"],
    ["0 3 l * *", "At 03:00 AM, on the last day of the month"],
    ["0 3 30,31,1-29 * MON", "At 03:00 AM"],
    ["0 3 5 * 0-6", "At 03:00 AM"],
    [
      "0 3 1,2,3,29,30,31 * MON",
      "At 03:00 AM, on day 1 through 3 and 29 through 31 of the month, and on Monday",
    ],
    ["0 3 * * SUN-0/3", "At 03:00 AM, only on Sunday, Wednesday, and Saturday"],
    ["0 3 * * SUN-sun/3", "At 03:00 AM, only on Sunday, Wednesday, and Saturday"],
    ["0 3 * * */0002 30", "At 03:00:30 AM, only on Sunday, Tuesday, Thursday, and Saturday"],
    ["0 3 * * 0-7/2", "At 03:00 AM, only on Sunday, Tuesday, Thursday, and Saturday"],
    ["0 3,3,4 * * *", "At 03:00 AM and 04:00 AM"],
    ["*/15 * * * *", "Every 15 minutes"],
    ["0 9-17 * * 1-5", "Every hour, between 09:00 AM and 05:00 PM, Monday through Friday"],
    ["0-30/10 3 * * *", "At 0, 10, 20, and 30 minutes past the hour, at 03:00 AM"],
    ["0,25,50 * * * *", "At 0, 25, and 50 minutes past the hour"],
    ["0 */9 * * *", "At 12:00 AM, 09:00 AM and 06:00 PM"],
    ["0 3 * */5 *", "At 03:00 AM, only in January, June, and November"],
    // Steps of two, but not from January on.
    ["0 3 * 2/2 *", "At 03:00 AM, only in February, April, June, August, October, and December"],
    ["0 */6 * * *", "On the hour, every 6 hours"],
    ["0 3 */10 * *", "At 03:00 AM, on day 1, 11, 21, and 31 of the month"],
    ["0 3 * 1,7 *", "At 03:00 AM, only in January and July"],
    ["0 3 * * 1#02", "At 03:00 AM, on the second Monday of the month"],
    ["0 3 8 * 1#2", "At 03:00 AM, on the second Monday of the month"],
  ])("describes %j the way the server runs it", (expr, description) => {
    expect(cronstrue.toString(describableCron(expr))).toBe(description);
  });

  it.each(["0 3 * *", "0 3 * * * 0 2027"])("refuses the field count of %j", (expr) => {
    expect(() => describableCron(expr)).toThrow("Invalid refresh schedule");
  });
});
