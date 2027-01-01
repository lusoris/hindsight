// This package imports only a type from @opencode/plugin, and no type file of
// that package reads @opencode/util. The real @opencode/util installs pacote and
// @npmcli/arborist, which need tar 7; some tar advisories are fixed in tar 8 only.
// Remove this stand-in once pacote accepts tar 8, or if a test starts to run the
// plugin.
throw new Error(
  "@opencode/util is replaced by hindsight-integrations/coding-agents/compat/opencode-util"
);
