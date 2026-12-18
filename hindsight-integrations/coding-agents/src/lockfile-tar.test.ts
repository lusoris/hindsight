import { mkdtemp, rm } from "node:fs/promises";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

interface Fetched {
  integrity: string;
}

// Both are transitive, CommonJS and ship no types; require() hands them back
// untyped, and the test annotates only the values it checks.
const require = createRequire(import.meta.url);
const Arborist: unknown = require("@npmcli/arborist");
const pacote = require("pacote");

const FIXTURE = fileURLToPath(new URL("./__fixtures__/tar-probe", import.meta.url));

// The "tar" override in package.json decides which tar pacote gets, whatever
// range pacote itself declares. pacote 21 pipes a Node.js stream into tar.x()
// and packs with tar.c(); tar 8 answers both with web streams and throws.
describe("locked tar", () => {
  let dir: string;

  beforeEach(async () => {
    dir = await mkdtemp(join(tmpdir(), "hindsight-coding-agents-tar-"));
  });

  afterEach(() => rm(dir, { recursive: true, force: true }));

  it("lets pacote pack a directory and extract the tarball", async () => {
    const options = { Arborist, cache: join(dir, "cache") };
    const tarball = join(dir, "package.tgz");
    const target = join(dir, "target");

    const packed: Fetched = await pacote.tarball.file(`file:${FIXTURE}`, tarball, options);
    const extracted: Fetched = await pacote.extract(`file:${tarball}`, target, options);

    expect(extracted.integrity).toBe(packed.integrity);
    const manifest: unknown = await pacote.manifest(`file:${target}`, options);
    expect(manifest).toMatchObject({
      name: "tar-probe",
      version: "1.0.0",
    });
  });
});
