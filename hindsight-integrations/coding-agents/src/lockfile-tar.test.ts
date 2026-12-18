import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

interface PackOptions {
  Arborist: unknown;
  cache: string;
}

interface Pacote {
  tarball: { file(spec: string, dest: string, options: PackOptions): Promise<unknown> };
  extract(spec: string, dest: string, options: PackOptions): Promise<unknown>;
}

// Both are transitive, CommonJS and ship no types.
const require = createRequire(import.meta.url);
const Arborist: unknown = require("@npmcli/arborist");
const pacote = require("pacote") as Pacote;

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
    const source = join(dir, "source");
    const tarball = join(dir, "package.tgz");
    const target = join(dir, "target");
    await mkdir(source);
    await writeFile(join(source, "package.json"), '{"name":"probe","version":"1.0.0"}');
    await writeFile(join(source, "index.js"), "module.exports = 1;\n");

    const options = { Arborist, cache: join(dir, "cache") };
    await pacote.tarball.file(`file:${source}`, tarball, options);
    await pacote.extract(`file:${tarball}`, target, options);

    expect(await readFile(join(target, "index.js"), "utf8")).toBe("module.exports = 1;\n");
  });
});
