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

  it.each(["@weekdays", "0 3 */1 * MON#2", "0 0 31 2 1"])(
    "shows the invalid schedule %s as typed",
    (cron) => {
      const form = triggerFormFromTrigger({
        mode: "delta",
        refresh_cron: cron,
        full_refresh_cron: cron,
      });
      render(<TriggerSummary form={form} />);
      expect(screen.getByText(cron)).toBeTruthy();
      expect(screen.getByText(`triggerFullRefreshChip: ${cron}`)).toBeTruthy();
    }
  );
});
