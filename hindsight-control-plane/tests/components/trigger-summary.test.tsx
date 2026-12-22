// @vitest-environment jsdom
/** The summary must describe a schedule the way the server runs it. */
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";

vi.mock("next-intl", () => ({
  useTranslations: () => (key: string, values?: { schedule?: string }) =>
    values?.schedule ? `${key}: ${values.schedule}` : key,
}));

import { TriggerSummary, triggerFormFromTrigger } from "@/components/mental-model-trigger-fields";

afterEach(cleanup);

describe("TriggerSummary schedules", () => {
  it("describes both schedules the way the server runs them", () => {
    const form = triggerFormFromTrigger({
      mode: "delta",
      refresh_cron: "0 3 5-5 * *",
      full_refresh_cron: "0 4 * * * 30",
    });
    render(<TriggerSummary form={form} />);
    expect(screen.getByText("At 03:00 AM")).toBeTruthy();
    expect(screen.getByText("triggerFullRefreshChip: At 04:00:30 AM")).toBeTruthy();
  });

  it("shows a schedule that the server rejects as typed", () => {
    render(<TriggerSummary form={triggerFormFromTrigger({ refresh_cron: "@weekdays" })} />);
    expect(screen.getByText("@weekdays")).toBeTruthy();
  });
});
