// @vitest-environment jsdom
/**
 * The constellation is one component with two callers: the control plane and the
 * docs hero. These tests hold the seams between them: the options only the docs
 * use, both dark-mode markers, and an import list the docs build can resolve.
 */
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { type AbstractIntlMessages, createTranslator, NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ConstellationCanvas } from "@/components/constellation";
import { Constellation } from "@/components/localized-constellation";
import messages from "@/messages/en.json";

const DATA = {
  nodes: [
    { id: "a", label: "Alpha" },
    { id: "b", label: "Beta" },
  ],
  links: [{ source: "a", target: "b", type: "semantic" }],
};
const t = createTranslator({
  locale: "en",
  messages: messages as AbstractIntlMessages,
  namespace: "constellation",
});

let drawn: string[];
let frame: FrameRequestCallback | undefined;

/** Run the next animation frame and return the text it drew. */
function drawFrame(): string[] {
  drawn = [];
  const run = frame;
  frame = undefined;
  act(() => run?.(0));
  return drawn;
}

beforeEach(() => {
  drawn = [];
  frame = undefined;
  // jsdom has no canvas: record the text, answer measurements, ignore the rest.
  const context = new Proxy({} as Record<string | symbol, unknown>, {
    /** Answer any canvas property or method the component reads. */
    get(target, key) {
      if (key === "fillText") return (text: string) => drawn.push(text);
      if (key === "measureText") return (text: string) => ({ width: text.length * 6 });
      if (typeof key === "string" && key.startsWith("create")) {
        return () => ({ addColorStop: () => undefined });
      }
      return key in target ? target[key] : () => undefined;
    },
  });
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(context as never);
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue(
    new DOMRect(0, 0, 600, 400)
  );
  vi.stubGlobal("requestAnimationFrame", (callback: FrameRequestCallback) => {
    frame = callback;
    return 1;
  });
  vi.stubGlobal("cancelAnimationFrame", () => undefined);
  vi.stubGlobal(
    "fetch",
    vi.fn(() => Promise.reject(new Error("no network")))
  );
});

afterEach(() => {
  cleanup();
  document.documentElement.className = "";
  delete document.documentElement.dataset.theme;
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("ConstellationCanvas", () => {
  it("shows the fullscreen toggle unless the caller turns it off", () => {
    const { rerender } = render(<ConstellationCanvas data={DATA} t={t} />);
    expect(screen.queryByTitle(t("enterFullscreenTitle"))).not.toBeNull();
    rerender(<ConstellationCanvas data={DATA} t={t} allowFullscreen={false} />);
    expect(screen.queryByTitle(t("enterFullscreenTitle"))).toBeNull();
  });

  it("draws the stats and instructions lines only when the canvas is wide enough", () => {
    const { rerender } = render(<ConstellationCanvas data={DATA} t={t} />);
    const stats = expect.stringMatching(/^2 memories · 2 visible · /);
    expect(drawFrame()).toEqual(expect.arrayContaining([stats, t("instructions")]));

    rerender(<ConstellationCanvas data={DATA} t={t} minChromeWidth={760} />);
    const narrow = drawFrame();
    expect(narrow).toContain(t("linkTypeSemantic"));
    expect(narrow).not.toContainEqual(stats);
    expect(narrow).not.toContain(t("instructions"));
  });

  it.each([
    ["the control plane's class", () => document.documentElement.classList.add("dark")],
    ["the docs site's data-theme", () => (document.documentElement.dataset.theme = "dark")],
  ])("follows %s when it changes", async (_name, goDark) => {
    render(<ConstellationCanvas data={DATA} t={t} />);
    const button = screen.getByTitle(t("exportSvgTitle"));
    const light = button.style.background;
    await act(async () => {
      goDark();
    });
    expect(button.style.background).not.toBe(light);
  });

  it("loads the logo from the address the caller gives", () => {
    render(<ConstellationCanvas data={DATA} t={t} logoUrl="/img/logo.png" />);
    expect(vi.mocked(fetch).mock.calls.map(([url]) => url)).toEqual(["/img/logo.png"]);
  });

  it("loads the logo again for the shared image when the first load failed", async () => {
    render(<ConstellationCanvas data={DATA} t={t} logoUrl="/img/logo.png" />);
    let shared: Blob | undefined;
    // jsdom has no object URLs.
    vi.stubGlobal(
      "URL",
      class extends URL {
        static createObjectURL = (blob: Blob) => {
          shared = blob;
          return "blob:shared";
        };
        static revokeObjectURL = () => undefined;
      }
    );
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => undefined);
    vi.mocked(fetch).mockResolvedValue({ blob: async () => new Blob(["logo"]) } as Response);

    fireEvent.click(screen.getByTitle(t("exportSvgTitle")));
    await waitFor(() => expect(shared).toBeDefined());
    expect(vi.mocked(fetch).mock.calls.map(([url]) => url)).toEqual([
      "/img/logo.png",
      "/img/logo.png",
    ]);
  });

  it.each(["constellation.tsx", "graph-data.ts"])(
    "%s imports nothing the docs build lacks",
    (name) => {
      const path = resolve(import.meta.dirname, "../../src/components", name);
      const imports = [
        ...readFileSync(path, "utf8")
          // The build erases type imports.
          .replace(/^import type .*$/gm, "")
          .matchAll(/(?:from|import)\s*\(?\s*["']([^"']+)["']/g),
      ];
      const allowed = ["react", "@chenglou/pretext"];
      expect(
        imports.map((match) => match[1]).filter((source) => !allowed.includes(source))
      ).toEqual([]);
    }
  );
});

describe("Constellation", () => {
  it("passes the control plane's translations", () => {
    render(
      <NextIntlClientProvider locale="en" messages={messages}>
        <Constellation data={DATA} />
      </NextIntlClientProvider>
    );
    expect(screen.queryByTitle(messages.constellation.enterFullscreenTitle)).not.toBeNull();
    expect(drawFrame()).toContain(messages.constellation.instructions);
  });

  it("keeps the draw loop running when its parent renders again", () => {
    const cancel = vi.fn();
    vi.stubGlobal("cancelAnimationFrame", cancel);
    const view = () => (
      <NextIntlClientProvider locale="en" messages={messages}>
        <Constellation data={DATA} />
      </NextIntlClientProvider>
    );
    const { rerender } = render(view());
    cancel.mockClear();
    rerender(view());
    expect(cancel).not.toHaveBeenCalled();
  });
});
