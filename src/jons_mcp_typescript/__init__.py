"""MCP server for TypeScript development via vtsls, Prettier, ESLint, and oxlint."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("jons-mcp-typescript")
except PackageNotFoundError:
    __version__ = "0+unknown"

from . import tools  # noqa: E402,F401 - Register tools with MCP


def main() -> None:
    """Entry point for the MCP server."""
    from .server import run_server

    run_server()


__all__ = ["main", "__version__"]
