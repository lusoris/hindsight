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

/** A successful answer whose body is the given text. */
function logoResponse(content: string): Response {
  return { blob: async () => new Blob([content]) } as Response;
}

/** Click the SVG export and return the SVG text it offers for download. */
async function shareImage(): Promise<string> {
  let shared: Blob | undefined;
  // jsdom has no object URLs.
  vi.stubGlobal(
    "URL",
    class extends URL {
      /** Keep the blob the component offers for download. */
      static createObjectURL = (blob: Blob) => {
        shared = blob;
        return "blob:shared";
      };
      static revokeObjectURL = () => undefined;
    }
  );
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => undefined);
  fireEvent.click(screen.getByTitle(t("exportSvgTitle")));
  await waitFor(() => expect(shared).toBeDefined());
  const reader = new FileReader();
  return new Promise((done) => {
    reader.onload = () => done(reader.result as string);
    reader.readAsText(shared as Blob);
  });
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

  it("loads the control plane's logo by default", () => {
    render(<ConstellationCanvas data={DATA} t={t} />);
    expect(vi.mocked(fetch).mock.calls.map(([url]) => url)).toEqual(["/logo.png"]);
  });

  it("loads the logo again for the shared image when the first load failed", async () => {
    render(<ConstellationCanvas data={DATA} t={t} logoUrl="/img/logo.png" />);
    vi.mocked(fetch).mockResolvedValue(logoResponse("logo"));

    expect(await shareImage()).toContain(btoa("logo"));
    expect(vi.mocked(fetch).mock.calls.map(([url]) => url)).toEqual([
      "/img/logo.png",
      "/img/logo.png",
    ]);
  });

  it("does not share a logo that was loaded from an earlier address", async () => {
    vi.mocked(fetch).mockResolvedValue(logoResponse("first"));
    const { rerender } = render(<ConstellationCanvas data={DATA} t={t} logoUrl="/first.png" />);
    await waitFor(async () => expect(await shareImage()).toContain(btoa("first")));

    vi.mocked(fetch).mockRejectedValue(new Error("no network"));
    rerender(<ConstellationCanvas data={DATA} t={t} logoUrl="/second.png" />);
    expect(await shareImage()).not.toContain(btoa("first"));
  });

  it.each(["constellation.tsx", "graph-data.ts"])(
    "%s imports nothing the docs build lacks",
    (name) => {
      const path = resolve(import.meta.dirname, "../../src/components", name);
      // Type imports count too: the docs type check has to resolve them.
      const imports = [
        ...readFileSync(path, "utf8").matchAll(/(?:from|import|require)\s*\(?\s*["']([^"']+)["']/g),
      ];
      const allowed = ["react", "@chenglou/pretext", "use-intl", "./graph-data"];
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
