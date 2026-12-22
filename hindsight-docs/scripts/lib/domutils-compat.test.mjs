import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { test } from "node:test";

const require = createRequire(import.meta.url);
const pluginRequire = createRequire(require.resolve("@easyops-cn/docusaurus-search-local"));
const webpackRequire = createRequire(require.resolve("@docusaurus/core/package.json"));
const prettyErrorRequire = createRequire(
  createRequire(webpackRequire.resolve("html-webpack-plugin")).resolve("pretty-error")
);

test("the search plugin's cheerio selects elements", () => {
  const $ = pluginRequire("cheerio").load("<main><h2>a</h2><p>b</p><p class='x'>c</p></main>");
  assert.equal($("h2 ~ p:not(.x)").text(), "b");
  assert.equal($("main").find("p").length, 2);
});

test("the root cheerio selects elements", () => {
  const $ = require("cheerio").load("<main><h2>a</h2><p>b</p><p class='x'>c</p></main>");
  assert.equal($("h2 ~ p:not(.x)").text(), "b");
});

test("svgo removes elements by selector", () => {
  const svgo = createRequire(webpackRequire.resolve("@svgr/plugin-svgo"))("svgo");
  const plugins = [{ name: "removeAttributesBySelector", params: { selector: "g > path", attributes: "id" } }];
  const { data } = svgo.optimize('<svg><g><path id="a"/></g><path id="b"/></svg>', { plugins });
  assert.ok(!data.includes('id="a"') && data.includes('id="b"'), data);
});

test("renderkid renders styled markup", () => {
  const RenderKid = prettyErrorRequire("renderkid");
  const kid = new RenderKid();
  kid.style({ "div > b": { display: "block", marginLeft: 2 } });
  assert.equal(kid.render("<div>a<b>shown</b></div>", false), "a\n  shown\n");
});

test("text of a deeply nested document does not overflow the stack", () => {
  const cheerioRequire = createRequire(pluginRequire.resolve("cheerio"));
  const { textContent } = cheerioRequire("domutils");
  let node = { type: "text", data: "deep" };
  for (let depth = 0; depth < 100_000; depth++) node = { type: "tag", children: [node] };
  assert.equal(textContent(node), "deep");
});
