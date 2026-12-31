// @docusaurus/bundler and html-webpack-plugin load html-minifier-terser with
// require(). No release of it fixes the advisories of 30 December 2026.
// html-minifier is its maintained relative with the same minify(), but it exports
// only an import condition, which require() cannot resolve, and it merged the two
// type attribute options that both callers set. Remove this package once both
// callers use a maintained minifier.
import { minify as minifyPage } from "html-minifier";

/** html-minifier's minify(), taking the option names of html-minifier-terser. */
export function minify(page, options = {}) {
  const { removeScriptTypeAttributes, removeStyleLinkTypeAttributes, ...rest } = options;
  const removeDefaultTypeAttributes = Boolean(removeScriptTypeAttributes || removeStyleLinkTypeAttributes);
  return minifyPage(page, { removeDefaultTypeAttributes, ...rest });
}
