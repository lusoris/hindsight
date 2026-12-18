"use strict";

const assert = require("node:assert/strict");
const { mkdtemp, mkdir, readFile, rm, writeFile } = require("node:fs/promises");
const { tmpdir } = require("node:os");
const { join } = require("node:path");

const Arborist = require("@npmcli/arborist");
const pacote = require("pacote");

// The "tar" override in package.json decides which tar pacote gets, whatever
// range pacote itself declares. pacote 21 pipes a Node.js stream into tar.x()
// and packs with tar.c(); tar 8 answers both with web streams and throws.
describe("locked tar", () => {
  let dir;

  beforeEach(async () => {
    dir = await mkdtemp(join(tmpdir(), "hindsight-zapier-tar-"));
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

    assert.equal(await readFile(join(target, "index.js"), "utf8"), "module.exports = 1;\n");
  });
});
