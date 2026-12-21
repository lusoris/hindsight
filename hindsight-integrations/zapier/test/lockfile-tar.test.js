"use strict";

const assert = require("node:assert/strict");
const { mkdtemp, rm } = require("node:fs/promises");
const { tmpdir } = require("node:os");
const { join } = require("node:path");

const Arborist = require("@npmcli/arborist");
const pacote = require("pacote");

const FIXTURE = join(__dirname, "fixtures", "tar-probe");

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
    const options = { Arborist, cache: join(dir, "cache") };
    const tarball = join(dir, "package.tgz");
    const target = join(dir, "target");

    const packed = await pacote.tarball.file(`file:${FIXTURE}`, tarball, options);
    const extracted = await pacote.extract(`file:${tarball}`, target, options);

    assert.equal(extracted.integrity, packed.integrity);
    const manifest = await pacote.manifest(`file:${target}`, options);
    assert.equal(manifest.name, "tar-probe");
    assert.equal(manifest.version, "1.0.0");
  });
});
