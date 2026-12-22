import { spawn } from "node:child_process";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { dirname, join } from "node:path";
import { expect, it, vi } from "vitest";

const vitestDir = dirname(createRequire(import.meta.url).resolve("vitest/package.json"));

it.skipIf(process.platform === "win32")(
  "kills a synchronously blocked fork when its Vitest parent dies",
  async () => {
    // Keep the endless loop outside normal test discovery, even if this run is interrupted.
    const dir = mkdtempSync(join(process.cwd(), ".vitest-orphan-"));
    const ready = join(dir, "ready");
    let group: number | undefined;
    try {
      mkdirSync(join(dir, "tests"));
      writeFileSync(
        join(dir, "tests/blocked.test.ts"),
        `import { writeFileSync } from "node:fs";
         import { it } from "vitest";
         it("blocks", () => {
           writeFileSync(${JSON.stringify(ready)}, JSON.stringify([process.pid, process.ppid]));
           while (true) {}
         });`
      );

      // Start the CLI directly so SIGKILL targets Vitest itself, without an npm wrapper.
      const runner = spawn(process.execPath, [join(vitestDir, "vitest.mjs"), "run", "--dir", dir], {
        detached: true,
        stdio: "ignore",
      });
      group = runner.pid;
      const [worker, parent] = await vi.waitFor(
        () => JSON.parse(readFileSync(ready, "utf8")) as [number, number],
        { timeout: 10_000 }
      );
      expect(parent).toBe(runner.pid);
      expect(process.kill(worker, 0)).toBe(true);
      expect(runner.kill("SIGKILL")).toBe(true);
      await vi.waitFor(
        () =>
          expect(() => process.kill(worker, 0)).toThrow(expect.objectContaining({ code: "ESRCH" })),
        { timeout: 5_000 }
      );
    } finally {
      // The private process group also covers a worker that never wrote its PID.
      try {
        if (group) process.kill(-group, "SIGKILL");
      } catch (error) {
        // On success the last member has already exited.
        expect(error).toMatchObject({ code: "ESRCH" });
      } finally {
        rmSync(dir, { recursive: true, force: true });
      }
    }
  },
  20_000
);
