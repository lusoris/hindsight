import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { test } from "node:test";

const require = createRequire(import.meta.url);
const coreRequire = createRequire(require.resolve("@docusaurus/core/package.json"));
const bundlerRequire = createRequire(coreRequire.resolve("@docusaurus/bundler"));
const webpackPluginRequire = createRequire(coreRequire.resolve("html-webpack-plugin"));
const compatRequire = createRequire(require.resolve("html-minifier-terser"));

test("both callers load the compatibility package", () => {
  const compat = require("html-minifier-terser");
  assert.equal(bundlerRequire("html-minifier-terser"), compat);
  assert.equal(webpackPluginRequire("html-minifier-terser"), compat);
  assert.match(compatRequire("./package.json").description, /html-minifier/);
});

/** Collects what the minifier reports, such as an option it does not know. */
function collectReports(t) {
  const reports = [];
  for (const method of ["log", "info", "warn", "error"]) {
    t.mock.method(console, method, (...parts) => reports.push(parts.join(" ")));
  }
  return reports;
}

test("Docusaurus minifies a page and keeps what React needs to hydrate", async (t) => {
  const reports = collectReports(t);
  const { getHtmlMinifier } = bundlerRequire("./minifyHtml");
  const minifier = await getHtmlMinifier({ type: "terser" });
  const page =
    '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Strict//EN" "x">\n<html><head>' +
    '<script type="text/javascript">var first = 1;   // note\n window.a = first;</script></head>' +
    '<body><p class="" id="b">a<!-- -->b</p><input type="text"></body></html>';
  const { code } = await minifier.minify(page);
  assert.match(code, /^<!doctype html>/i);
  assert.ok(!code.includes("text/javascript") && !code.includes("// note"), code);
  assert.match(code, /<p class="?"? ?id="?b"?>a<!-- -->b/);
  assert.match(code, /<input type="?text"?/);
  assert.deepEqual(reports, []);
});

test("html-webpack-plugin minifies a page with its default options", async (t) => {
  const reports = collectReports(t);
  const HtmlWebpackPlugin = coreRequire("html-webpack-plugin");
  const plugin = new HtmlWebpackPlugin();
  // The plugin sets `options` when webpack starts; the minify step reads only these.
  plugin.options = { minify: true, inject: false };
  const page =
    "<!DOCTYPE html>\n<html>\n  <head></head>\n  <body>\n    <!-- note -->\n" +
    '    <script type="text/javascript" src="a.js"></script>\n    <br />\n  </body>\n</html>\n';
  const html = await plugin.postProcessHtml({ options: {} }, page);
  assert.equal(
    html,
    '<!doctype html><html><head></head><body><script src="a.js"></script><br/></body></html>'
  );
  assert.deepEqual(reports, []);
});

test("sortClassName sorts class names by frequency", async () => {
  const { minify } = require("html-minifier-terser");
  const page = '<p class="a b"></p><p class="b"></p><p class="b"></p>';
  assert.match(await minify(page, { sortClassName: true }), /class="b a"/);
  assert.match(await minify(page), /class="a b"/);
});
