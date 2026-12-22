import { spawn, spawnSync } from "node:child_process";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { dirname, join } from "node:path";
import { expect, it, vi } from "vitest";

const vitestDir = dirname(createRequire(import.meta.url).resolve("vitest/package.json"));

/** Count unreaped zombies as exited even when the container's PID 1 leaves them behind. */
function workerExited(pid: number): boolean {
  const ps = spawnSync("ps", ["-o", "stat=", "-p", String(pid)], { encoding: "utf8" });
  if (ps.error) throw ps.error;
  expect(ps.stderr.trim()).toBe("");
  expect([0, 1]).toContain(ps.status); // No matching PID can give exit status 1.
  const state = ps.stdout.trim();
  return state === "" || state.startsWith("Z");
}

it.skipIf(process.platform === "win32")(
  "kills a synchronously blocked fork when its Vitest parent dies",
  async () => {
    // Keep the planted test outside normal discovery if this run is interrupted.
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
           // Outlast the 5 s assertion but stop even if the outer run is interrupted.
           const deadline = Date.now() + 15_000;
           while (Date.now() < deadline) {}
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
      expect(workerExited(worker)).toBe(false);
      expect(runner.kill("SIGKILL")).toBe(true);
      await vi.waitFor(() => expect(workerExited(worker)).toBe(true), { timeout: 5_000 });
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
