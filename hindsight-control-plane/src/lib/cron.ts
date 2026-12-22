import { CronExpressionParser } from "cron-parser";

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
  return CronExpressionParser.parse(expr, { tz: "UTC" });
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
