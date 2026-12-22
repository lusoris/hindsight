// cheerio-select, css-select 4 to 6, and htmlparser2 6 still read the node checks
// that domutils 4 no longer re-exports. The search and position fixes for deeply
// nested documents exist only in domutils 4.1, so this package serves that
// release with the checks added back. Remove it once those packages accept domutils 4.
export * from "domutils-upstream";
export { hasChildren, isCDATA, isComment, isDocument, isTag, isText } from "domhandler";
