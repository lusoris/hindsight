import { mkdtemp, rm } from "node:fs/promises";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

interface PackOptions {
  Arborist: unknown;
  cache: string;
}

interface Fetched {
  integrity: string;
}

type Fetch = (...args: [string, string, PackOptions]) => Promise<Fetched>;

interface Pacote {
  tarball: { file: Fetch };
  extract: Fetch;
  manifest(...args: [string, PackOptions]): Promise<{ name: string; version: string }>;
}

// Both are transitive, CommonJS and ship no types.
const require = createRequire(import.meta.url);
const Arborist: unknown = require("@npmcli/arborist");
const pacote = require("pacote") as Pacote;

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

    const packed = await pacote.tarball.file(`file:${FIXTURE}`, tarball, options);
    const extracted = await pacote.extract(`file:${tarball}`, target, options);

    expect(extracted.integrity).toBe(packed.integrity);
    expect(await pacote.manifest(`file:${target}`, options)).toMatchObject({
      name: "tar-probe",
      version: "1.0.0",
    });
  });
});
