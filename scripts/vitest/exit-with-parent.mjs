import { isMainThread, Worker, workerData } from "node:worker_threads";

// A synchronous loop can starve both the IPC disconnect handler and JS signal handlers.
// Capture the parent before starting the thread, in case Vitest dies during thread startup.
if (!isMainThread && workerData?.vitestParentPid) {
  setInterval(() => {
    if (process.ppid !== workerData.vitestParentPid) process.kill(process.pid, "SIGKILL");
  }, 1000);
} else if (isMainThread && process.send && process.platform !== "win32") {
  // With isolation off, Vitest re-evaluates setup files for each file in the same fork.
  const started = Symbol.for("hindsight.vitest.exit-with-parent");
  if (!process[started]) {
    const watcher = new Worker(new URL(import.meta.url), {
      workerData: { vitestParentPid: process.ppid },
    });
    watcher.unref();
    process[started] = true;
  }
}
