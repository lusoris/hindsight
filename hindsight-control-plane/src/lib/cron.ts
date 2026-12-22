import { CronExpressionParser, CronMonth } from "cron-parser";

const MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"];
const WEEKDAYS = ["sun", "mon", "tue", "wed", "thu", "fri", "sat"];
// Minute, hour, day of month, month, weekday, and an optional second.
const FIELDS: { min: number; max: number; names?: string[] }[] = [
  { min: 0, max: 59 },
  { min: 0, max: 23 },
  { min: 1, max: 31 },
  { min: 1, max: 12, names: MONTHS },
  { min: 0, max: 6, names: WEEKDAYS },
  { min: 0, max: 59 },
];
const DAY_OF_MONTH = 2;
const MONTH = 3;
const DAY_OF_WEEK = 4;
const SECOND = 5;

/** The aliases that the server's croniter knows. cron-parser has others. */
const ALIASES = new Map([
  ["@midnight", "0 0 * * *"],
  ["@hourly", "0 * * * *"],
  ["@daily", "0 0 * * *"],
  ["@weekly", "0 0 * * 0"],
  ["@monthly", "0 0 1 * *"],
  ["@yearly", "0 0 1 1 *"],
  ["@annually", "0 0 1 1 *"],
]);

function invalid(): never {
  throw new Error("Invalid refresh schedule");
}

/** The number for a value such as `5` or `MON`. Sunday may be 7. */
function toNumber(value: string, index: number): number {
  const { min, max, names } = FIELDS[index];
  const named = names?.indexOf(value.toLowerCase()) ?? -1;
  const number = named >= 0 ? named + min : /^\d+$/.exec(value) ? Number(value) : NaN;
  const inRange = number >= min && number <= (index === DAY_OF_WEEK ? 7 : max);
  return inRange ? number : invalid();
}

/** Add the values of one list element, such as `5`, `1-5`, `*\/2` or `MON/2`. */
function addValues(part: string, index: number, values: Set<number>): void {
  const { min, max } = FIELDS[index];
  const match = /^(?:(\*)|(\w+)(?:-(\w+))?)(?:\/(\d+))?$/.exec(part);
  if (!match) return invalid();
  const [, wildcard, from, to, stepText] = match;
  const step = Number(stepText ?? 1);
  if (step === 0) return invalid();

  let start = wildcard ? min : toNumber(from, index);
  if (index === DAY_OF_WEEK && start === 7) start = 0;
  let end = wildcard ? max : to ? toNumber(to, index) : stepText ? max : start;
  // croniter reads a range or step that starts at its end (`5-5`, `59/5`) as
  // the whole cycle.
  if ((to || stepText) && start === end) {
    start = min;
    end = max;
  }
  if (start > end) return invalid();
  for (let value = start; value <= end; value += step) {
    values.add(index === DAY_OF_WEEK ? value % 7 : value);
  }
}

/** Split into five or six fields, minute first, in upper case: cronstrue does not read `l`. */
function splitFields(cron: string): string[] {
  const expr = cron.trim();
  // Upper case turns letters such as `ı` into the ASCII ones of a name.
  if (/[^\p{ASCII}\s]|\uFEFF/u.test(expr)) return invalid();
  const fields = (ALIASES.get(expr.toLowerCase()) ?? expr).toUpperCase().split(/\s+/);
  // croniter also takes a year as a seventh field. cron-parser has none.
  return fields.length === 5 || fields.length === 6 ? fields : invalid();
}

/** Join fields for cron-parser and cronstrue, which read the second first. */
function joinFields(fields: string[]): string {
  return [...fields.slice(SECOND), ...fields.slice(0, SECOND)].join(" ");
}

/** Whether a day of the month can be the nth weekday: the second one is always on day 8 to 14. */
function canMeetNthWeekday(expanded: string[]): boolean {
  const nth = Number(expanded[DAY_OF_WEEK].split("#")[1]);
  const days = expanded[DAY_OF_MONTH].split(",");
  const months = expanded[MONTH] === "*" ? MONTHS.map((_, i) => i + 1) : expanded[MONTH].split(",");
  return months.some((month) => {
    const longest = CronMonth.daysInMonth[Number(month) - 1];
    // The last day of February is the 28th or the 29th.
    const lastDays = longest === 29 ? [28, 29] : [longest];
    return days
      .flatMap((day) => (day === "L" ? lastDays : Number(day)))
      .some((day) => day <= longest && Math.ceil(day / 7) === nth);
  });
}

/**
 * Rewrite the fields to the values the server's croniter reads from them.
 * cron-parser reads several forms differently: repeated values, `5-5`, weekday
 * steps without an end, and lists with a wildcard. `L` and a single `#` are left to it.
 */
function expandFields(fields: string[]): string[] {
  // croniter takes 7 for Sunday only in an expression without a second.
  if (fields.length > SECOND && /(?:^|[,-])0*7(?!\d)/.test(fields[DAY_OF_WEEK])) return invalid();
  const expanded = fields.map((field, index) => {
    const isDay = index === DAY_OF_MONTH || index === DAY_OF_WEEK;
    if (isDay && field === "?") return "*";
    if (index === DAY_OF_WEEK && field.includes("#")) {
      // cron-parser also takes `*#2` and `H#2`. The server does not.
      const nth = /^(\w+)#0*([1-5])$/.exec(field);
      return nth ? `${toNumber(nth[1], index) % 7}#${nth[2]}` : invalid();
    }
    const parts = field.split(",");
    const isLast = (part: string) => index === DAY_OF_MONTH && part === "L";
    const values = new Set<number>();
    for (const part of parts) {
      if (!isLast(part)) addValues(part, index, values);
    }
    if (parts.includes("*")) return "*";

    const { min, max } = FIELDS[index];
    const last = parts.some(isLast) ? ["L"] : [];
    // croniter counts L as one more value here.
    const isFull = values.size + last.length === max - min + 1;
    // croniter reads a full list of days as a wildcard only when the other day
    // field has one. Otherwise the two day fields are combined.
    const otherDay = fields[index === DAY_OF_WEEK ? DAY_OF_MONTH : DAY_OF_WEEK];
    if (isFull && (!isDay || otherDay.includes("*"))) return "*";
    const list = [...values].sort((a, b) => a - b).map(String);
    return [...list, ...last].join(",");
  });

  // With a day of the month and an nth weekday (1#2), croniter runs on every
  // such weekday if the two can fall on the same date, and never otherwise.
  if (expanded[DAY_OF_WEEK].includes("#") && expanded[DAY_OF_MONTH] !== "*") {
    if (!canMeetNthWeekday(expanded)) return invalid();
    expanded[DAY_OF_MONTH] = "*";
  }
  return expanded;
}

const EVERY_WEEKDAY = "0,1,2,3,4,5,6";
const DAYS_1_TO_30 = Array.from({ length: 30 }, (_, i) => `${i + 1},`).join("");

/** Shorten an expanded field for its description: `*\/15`, or `1-5,10` for runs of values. */
function shorten(field: string, index: number): string {
  const parts = field.split(",");
  const { min, max } = FIELDS[index];
  const values = parts.map(Number);
  const step = values[1] - values[0];
  // "Every 25 minutes" would be wrong for 0,25,50: the hour ends 10 minutes later.
  const isStep =
    values.length > 2 &&
    (max - min + 1) % step === 0 &&
    values[values.length - 1] + step > max &&
    values.every((value, i) => value === min + i * step);
  if (isStep) return `*/${step}`;

  const runs: string[][] = [];
  for (const part of parts) {
    const run = runs[runs.length - 1];
    if (run && Number(part) === Number(run[run.length - 1]) + 1) run.push(part);
    else runs.push([part]);
  }
  return runs.map((run) => (run.length > 2 ? `${run[0]}-${run[run.length - 1]}` : run)).join(",");
}

/**
 * The expression to describe in words, written from the values the server runs
 * and never from the text as typed, which cronstrue reads differently in places.
 * Throws for every schedule that parseRefreshCron refuses.
 */
export function describableCron(cron: string): string {
  parseRefreshCron(cron);
  const expanded = expandFields(splitFields(cron));
  // A schedule runs on the days of either day field, so one full field means daily.
  if (expanded[DAY_OF_WEEK] === EVERY_WEEKDAY || expanded[DAY_OF_MONTH].startsWith(DAYS_1_TO_30)) {
    expanded[DAY_OF_MONTH] = expanded[DAY_OF_WEEK] = "*";
  }
  return joinFields(expanded.map(shorten));
}

/** Parse a refresh schedule in UTC, throwing on invalid expressions. */
export function parseRefreshCron(cron: string) {
  const parsed = CronExpressionParser.parse(joinFields(expandFields(splitFields(cron))), {
    tz: "UTC",
  });
  const { dayOfMonth, month } = parsed.fields;
  // For a day that none of the months has (31 February), cron-parser falls back
  // to the weekday. The server never runs such a schedule.
  const firstDay = Math.min(...dayOfMonth.values.map((day) => (day === "L" ? 1 : day)));
  const longestMonth = Math.max(...month.values.map((m) => CronMonth.daysInMonth[m - 1]));
  if (firstDay > longestMonth) invalid();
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
