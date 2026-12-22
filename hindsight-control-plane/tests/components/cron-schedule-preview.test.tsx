// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";

vi.mock("next-intl", () => ({
  useTranslations: () => (key: string) => key,
}));

// Keep the formatter from rejecting H before the schedule parser sees it.
vi.mock("cronstrue", () => ({
  default: { toString: () => "Schedule description" },
}));

import { CronSchedulePreview } from "@/components/cron-schedule-preview";

afterEach(cleanup);

describe("CronSchedulePreview", () => {
  it("shows the invalid message for a hashed field", () => {
    render(<CronSchedulePreview cron="H 0 * * *" />);
    expect(screen.getByText("invalid")).toBeTruthy();
  });

  it("shows the description for a named weekday", () => {
    render(<CronSchedulePreview cron="0 3 * * THU" />);
    expect(screen.getByText("Schedule description")).toBeTruthy();
  });
});
