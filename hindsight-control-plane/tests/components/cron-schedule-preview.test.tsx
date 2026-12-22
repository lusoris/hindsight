// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";

vi.mock("next-intl", () => ({
  useTranslations: () => (key: string) => key,
}));

import { CronSchedulePreview } from "@/components/cron-schedule-preview";

afterEach(cleanup);

describe("CronSchedulePreview", () => {
  // The first is refused by the description, the second only by the schedule parser.
  it.each(["H 0 * * *", "0 0 1 * 1#2"])("shows the invalid message for %s", (cron) => {
    render(<CronSchedulePreview cron={cron} />);
    expect(screen.getByText("invalid")).toBeTruthy();
  });

  it("shows the description for a named weekday", () => {
    render(<CronSchedulePreview cron="0 3 * * THU" />);
    expect(screen.getByText("At 03:00 AM, only on Thursday")).toBeTruthy();
  });

  it("shows the seconds of the upcoming runs", () => {
    render(<CronSchedulePreview cron="0 3 * * * 10,20,30" />);
    const runs = screen.getAllByRole("listitem").map((run) => run.textContent);
    expect(runs).toHaveLength(3);
    expect(runs[0]).toMatch(/03:00:[123]0/);
    expect(new Set(runs).size).toBe(3);
  });
});
