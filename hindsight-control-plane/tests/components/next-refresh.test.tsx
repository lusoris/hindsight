// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render } from "@testing-library/react";

vi.mock("next-intl", () => ({
  useTranslations: () => (key: string) => key,
}));

import { NextRefresh } from "@/components/next-refresh";

afterEach(cleanup);

describe("NextRefresh", () => {
  it.each([
    ["0 3 * * * 30", /, 03:00:30 UTC$/],
    ["0 3 * * *", /, 03:00 UTC$/],
  ])("shows the time of %s with its second, if any", (cron, time) => {
    const { container } = render(<NextRefresh trigger={{ refresh_cron: cron }} />);
    expect(container.querySelector("span")?.title).toMatch(time);
  });
});
