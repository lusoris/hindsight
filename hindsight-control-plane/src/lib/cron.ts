import { CronExpressionParser, CronMonth } from "cron-parser";

const FIELD_NAMES = ["minute", "hour", "dayOfMonth", "month", "dayOfWeek"] as const;
/** Where croniter ends a step without an end, such as `1/2`. Saturday for weekdays. */
const FIELD_ENDS = [59, 23, 31, 12, 6];
const MAX_EXPRESSION_LENGTH = 1024;

/**
 * Rewrite each field to the values the server's croniter reads from it, because
 * cron-parser differs for repeated values (`0,0`, or `0,7` for Sunday twice),
 * for `5-5` (the whole cycle), for steps without an end and for full ranges of
 * days. Fields with `L` or `#` are left as they are.
 */
function normalizeFields(expr: string): string {
  // Over this length cron-parser refuses the whole expression, so expand nothing.
  if (expr.length > MAX_EXPRESSION_LENGTH) return expr;
  const fields = expr.split(/\s+/);
  if (fields.length !== FIELD_NAMES.length) return expr;
  return fields
    .map((field, index) => {
      const name = FIELD_NAMES[index];
      const isWeekday = name === "dayOfWeek";
      const isDay = isWeekday || name === "dayOfMonth";
      if (isDay && field === "?") return "*";
      // croniter allows `?` only for days.
      if (field.includes("?")) {
        throw new Error("Invalid refresh schedule");
      }
      if (/#|(?:^|,)L(?:,|$)/i.test(field)) return field;

      const parts = field.split(",");
      const values = parts.flatMap((part) => {
        // cron-parser would read a missing field as a wildcard.
        if (!part) throw new Error("Invalid refresh schedule");
        const range = part
          .replace(/^(\d+)\//, (_, start) =>
            isWeekday && start === "7" ? "*/" : `${start}-${FIELD_ENDS[index]}/`
          )
          .replace(/^(\w+)-\1(?=\/|$)/, "*");
        const single = FIELD_NAMES.map((n) => (n === name ? range : "*")).join(" ");
        // A last weekday such as `5L` becomes NaN, which is rejected below.
        return CronExpressionParser.parse(single).fields[name].values.map(Number);
      });
      const unique = new Set(isWeekday ? values.map((day) => day % 7) : values);
      // A wildcard day leaves the choice to the other day field, a list of all
      // days does not. croniter reads all days as a wildcard only in this case.
      const otherDay = fields[isWeekday ? 2 : 4];
      const isEveryDay = isDay && unique.size === (isWeekday ? 7 : 31);
      if (isDay && (parts.includes("*") || (isEveryDay && otherDay.includes("*")))) return "*";
      return [...unique].sort((a, b) => a - b).join(",");
    })
    .join(" ");
}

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
  const parsed = CronExpressionParser.parse(normalizeFields(expr), { tz: "UTC" });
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
