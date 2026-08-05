"""Constants for the TypeScript MCP server."""

# Timeout Constants (in seconds)
REQUEST_TIMEOUT = 60
FORMAT_TIMEOUT = 30
LINT_TIMEOUT = 60
VERSION_PROBE_TIMEOUT = 20  # Timeout for `tsc --version` during server discovery

# LSP mode was added in the native TypeScript compiler; 6 and earlier cannot
# serve LSP at all.
MIN_TYPESCRIPT_MAJOR = 7

# Pagination Defaults
DEFAULT_LIMIT = 20
DEFAULT_OFFSET = 0
