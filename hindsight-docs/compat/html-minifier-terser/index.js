// @docusaurus/bundler and html-webpack-plugin load html-minifier-terser with
// require(). No release of it fixes the advisories of 30 December 2026.
// html-minifier is its maintained relative with the same minify(), but it exports
// only an import condition, which require() cannot resolve, and it renamed or
// merged three options that the callers set. Remove this package once both
// callers use a maintained minifier.
//
// Keep the version in package.json at 8.0.1. Upstream has no such release: it is
// above 8.0.0, the last version the advisories cover, and the overrides in the
// root package.json ask for >=8.0.1, so npm takes this package and never the
// registry's.
import { minify as minifyPage } from "html-minifier";

/** html-minifier's minify(), taking the option names of html-minifier-terser. */
export function minify(page, options = {}) {
  const { removeScriptTypeAttributes, removeStyleLinkTypeAttributes, sortClassName, ...rest } =
    options;
  const removeDefaultTypeAttributes = Boolean(
    removeScriptTypeAttributes || removeStyleLinkTypeAttributes
  );
  const sortClassNames = Boolean(sortClassName);
  return minifyPage(page, { removeDefaultTypeAttributes, sortClassNames, ...rest });
}
