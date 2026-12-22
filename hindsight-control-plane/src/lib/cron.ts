import { CronExpressionParser, CronMonth } from "cron-parser";

/** Parse a refresh schedule in UTC, throwing on invalid expressions. */
export function parseRefreshCron(cron: string) {
  const expr = cron.trim();
  const fields = expr.split(/\s+/, 5);
  const isAlias = fields.length === 1 && expr.startsWith("@");
  // cron-parser fills missing fields and randomizes H. The server requires
  // five or more fields for non-aliases and supplies no hash_id for H.
  if (!isAlias && (fields.length < 5 || /(?:^|[^a-z])H/i.test(expr))) {
    throw new Error("Invalid refresh schedule");
  }
  const parsed = CronExpressionParser.parse(expr, { tz: "UTC" });
  const { dayOfMonth, dayOfWeek, month } = parsed.fields;
  // With an nth weekday (1#2) and a day of the month, cron-parser matches
  // either one. The server never runs on the day of the month alone.
  const mixesNthWeekday = dayOfWeek.nthDay > 0 && !dayOfMonth.isWildcard;
  // For a day that none of the months has (31 February), cron-parser falls back
  // to the weekday. The server never runs such a schedule.
  const firstDay = Math.min(...dayOfMonth.values.map((day) => (day === "L" ? 1 : day)));
  const longestMonth = Math.max(...month.values.map((m) => CronMonth.daysInMonth[m - 1]));
  if (mixesNthWeekday || firstDay > longestMonth) {
    throw new Error("Invalid refresh schedule");
  }
  return parsed;
}

/**
 * Next scheduled run for a cron expression, evaluated in UTC (matching the API,
 * which runs croniter in UTC). Returns null for an empty or invalid expression.
 */
export function nextCronRun(cron: string | null | undefined): Date | null {
  if (!cron) return null;
  try {
    return parseRefreshCron(cron).next().toDate();
  } catch {
    return null;
  }
}
