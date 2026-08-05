"""FastMCP server for TypeScript development capabilities."""

import hashlib
import logging
import signal
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastmcp import FastMCP

from .daemon_client import FormatterLinterDaemon
from .exceptions import DocumentSyncError, LanguageServerNotInitializedError
from .lsp_client import TsgoClient
from .utils import resolve_project_path

logger = logging.getLogger(__name__)


@dataclass
class DocumentState:
    """Track state of a document opened in the language server.

    Used to detect content changes and manage document versions for proper
    LSP synchronization. This enables sending didChange instead of reopening
    when content changes, which is more efficient and LSP-compliant.
    """

    version: int
    content_hash: str
    is_open: bool = False
    open_count: int = 0


@dataclass(frozen=True)
class ProjectFile:
    """A validated project file path and its canonical URI."""

    path: Path
    uri: str


def compute_content_hash(content: str) -> str:
    """Compute a hash of file content for change detection.

    Uses SHA256 truncated to 16 chars (64 bits) - sufficient for
    detecting changes with negligible collision risk.

    Args:
        content: The file content to hash.

    Returns:
        A 16-character hex digest.
    """
    return hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]


# Global state
language_server: TsgoClient | None = None
daemon: FormatterLinterDaemon | None = None
document_states: dict[str, DocumentState] = {}  # uri -> document state for version tracking
_project_root: Path | None = None


def get_project_root() -> Path:
    """Return the configured project root as a resolved path."""
    return (_project_root or Path.cwd()).expanduser().resolve(strict=True)


def resolve_project_file(file_path: str, *, must_exist: bool = True) -> ProjectFile:
    """Resolve a user-supplied file path within the configured project root."""
    path = resolve_project_path(file_path, get_project_root(), must_exist=must_exist)
    return ProjectFile(path=path, uri=path.as_uri())


def is_project_file_uri(file_uri: str) -> bool:
    """Return whether a file URI resolves inside the configured project root."""
    try:
        resolve_project_path(file_uri, get_project_root(), must_exist=False)
    except (OSError, ValueError):
        return False
    return True


async def fetch_diagnostics(client: TsgoClient, file_uri: str) -> list:
    """Pull fresh TypeScript diagnostics for an open document.

    tsgo does not push `textDocument/publishDiagnostics` for source files, so
    diagnostics are requested on demand. The request also blocks until the
    project containing the document has loaded, which is why no separate
    project-readiness step is needed.

    Args:
        client: The initialized TsgoClient.
        file_uri: URI of a document that is currently open.

    Returns:
        List of LSP diagnostics for the document.
    """
    result = await client.request(
        "textDocument/diagnostic",
        {"textDocument": {"uri": file_uri}},
    )

    if not isinstance(result, dict):
        return []

    # Only "full" reports carry items; "unchanged" is a no-op here because this
    # client never sends a previousResultId.
    items = result.get("items")
    if not isinstance(items, list):
        return []

    logger.info(f"Received {len(items)} diagnostics for {file_uri}")
    return items


async def ensure_language_server_ready(file_path: str | None = None) -> TsgoClient:
    """Ensure the language server is initialized and return the client.

    Args:
        file_path: Optional file path for better error messages.

    Returns:
        The initialized TsgoClient.

    Raises:
        LanguageServerNotInitializedError: If the server is not initialized or
            is still initializing.
    """
    if not language_server:
        raise LanguageServerNotInitializedError(
            "TypeScript language server is not initialized"
        )
    if not language_server.is_initialized():
        raise LanguageServerNotInitializedError(
            "TypeScript language server is still initializing"
        )
    return language_server


def get_daemon() -> FormatterLinterDaemon:
    """Get the daemon instance for formatting/linting tools.

    Returns:
        The initialized FormatterLinterDaemon instance.

    Raises:
        RuntimeError: If daemon is not initialized.
    """
    if not daemon:
        raise RuntimeError("Daemon not initialized")
    return daemon


async def open_file(client: TsgoClient, file_path: str | Path, file_uri: str) -> None:
    """Open or sync a file in the language server with current disk content.

    Uses version tracking to properly notify the language server of changes:
    - If file is new: sends textDocument/didOpen with version 1
    - If file is open and content changed: sends textDocument/didChange with incremented version
    - If file is open and content unchanged: no notification needed
    - If file was closed but we have state: sends didOpen with incremented version

    Args:
        client: The TsgoClient instance.
        file_path: Absolute path to the file.
        file_uri: URI of the file (file://<path>).

    Raises:
        DocumentSyncError: If the file cannot be read or synced with the server.
    """
    try:
        path = Path(file_path)
        content = path.read_text(encoding="utf-8")

        content_hash = compute_content_hash(content)
        state = document_states.get(file_uri)

        # Determine language ID
        lang_id = "typescript"
        if path.suffix == ".tsx":
            lang_id = "typescriptreact"
        elif path.suffix == ".js":
            lang_id = "javascript"
        elif path.suffix == ".jsx":
            lang_id = "javascriptreact"

        if state is None:
            # New file - send didOpen with version 1
            version = 1
            await client.notify(
                "textDocument/didOpen",
                {
                    "textDocument": {
                        "uri": file_uri,
                        "languageId": lang_id,
                        "version": version,
                        "text": content,
                    }
                },
            )
            document_states[file_uri] = DocumentState(
                version=version,
                content_hash=content_hash,
                is_open=True,
                open_count=1,
            )
            logger.debug(f"Opened new file: {file_path} (v{version})")

        elif state.is_open:
            # File is already open - check if content changed
            if state.content_hash != content_hash:
                # Content changed - send didChange with incremented version
                version = state.version + 1
                await client.notify(
                    "textDocument/didChange",
                    {
                        "textDocument": {"uri": file_uri, "version": version},
                        "contentChanges": [{"text": content}],
                    },
                )
                document_states[file_uri] = DocumentState(
                    version=version,
                    content_hash=content_hash,
                    is_open=True,
                    open_count=state.open_count + 1,
                )
                logger.debug(f"Synced changed file: {file_path} (v{version})")
            else:
                # Content unchanged - no notification needed
                document_states[file_uri] = DocumentState(
                    version=state.version,
                    content_hash=state.content_hash,
                    is_open=True,
                    open_count=state.open_count + 1,
                )
                logger.debug(f"File unchanged, skipping sync: {file_path}")

        else:
            # File was closed but we have previous state
            # Check if content changed since last time
            if state.content_hash != content_hash:
                version = state.version + 1
            else:
                version = state.version

            await client.notify(
                "textDocument/didOpen",
                {
                    "textDocument": {
                        "uri": file_uri,
                        "languageId": lang_id,
                        "version": version,
                        "text": content,
                    }
                },
            )
            document_states[file_uri] = DocumentState(
                version=version,
                content_hash=content_hash,
                is_open=True,
                open_count=1,
            )
            logger.debug(f"Reopened file: {file_path} (v{version})")

    except Exception as e:
        logger.error(f"Failed to open file {file_path}: {e}")
        raise DocumentSyncError(
            f"Failed to sync {file_path} with TypeScript language server: {e}"
        ) from e


async def sync_open_file_content(
    client: TsgoClient, file_uri: str, content: str
) -> int:
    """Sync replacement content for an open document and return its version."""
    state = document_states.get(file_uri)
    version = (state.version + 1) if state else 1
    await client.notify(
        "textDocument/didChange",
        {
            "textDocument": {"uri": file_uri, "version": version},
            "contentChanges": [{"text": content}],
        },
    )
    document_states[file_uri] = DocumentState(
        version=version,
        content_hash=compute_content_hash(content),
        is_open=True,
        open_count=state.open_count if state and state.is_open else 1,
    )
    return version


async def close_file(client: TsgoClient, file_uri: str) -> None:
    """Close a file in the language server.

    Sends textDocument/didClose and updates document state tracking.
    Keeps version and content_hash for detecting changes on next open.

    Args:
        client: The TsgoClient instance.
        file_uri: URI of the file (file://<path>).
    """
    try:
        state = document_states.get(file_uri)
        if not state or not state.is_open:
            logger.debug(f"File already closed: {file_uri}")
            return

        next_open_count = max(state.open_count - 1, 0)
        if next_open_count > 0:
            document_states[file_uri] = DocumentState(
                version=state.version,
                content_hash=state.content_hash,
                is_open=True,
                open_count=next_open_count,
            )
            logger.debug(
                "Deferred close for %s; %d remaining open handles",
                file_uri,
                next_open_count,
            )
            return

        await client.notify(
            "textDocument/didClose",
            {"textDocument": {"uri": file_uri}},
        )
        # Update state to mark as closed, but keep version/hash for next open
        document_states[file_uri] = DocumentState(
            version=state.version,
            content_hash=state.content_hash,
            is_open=False,
            open_count=0,
        )
        logger.debug(f"Closed file: {file_uri}")
    except Exception as e:
        logger.warning(f"Failed to close file {file_uri}: {e}")


@asynccontextmanager
async def lifespan(mcp: FastMCP) -> AsyncIterator[None]:
    """Lifespan context manager for the MCP server.

    Handles:
    - Starting TsgoClient and FormatterLinterDaemon
    - Starting watchdog monitoring tasks
    - Yielding for server operation
    - Graceful shutdown on exit

    Args:
        mcp: The FastMCP instance.

    Yields:
        None during server operation.
    """
    global language_server, daemon

    # Get project root from global state or use current directory
    project_root = get_project_root()
    logger.info(f"Starting MCP server for project: {project_root}")

    try:
        language_server = TsgoClient(project_root)
        await language_server.start()

        # Start daemon for formatting and linting
        daemon = FormatterLinterDaemon.create(project_root)
        await daemon.start()
        logger.info("Formatter/Linter daemon started")

        logger.info("MCP server initialization complete")

        # Yield control to the server
        yield

    finally:
        # Shutdown
        logger.info("Shutting down MCP server...")

        # Shutdown daemon first
        if daemon:
            await daemon.shutdown()
            daemon = None

        # Then shutdown the language server
        if language_server:
            await language_server.shutdown()
            language_server = None

        logger.info("MCP server shutdown complete")


# Server instructions for MCP clients
SERVER_INSTRUCTIONS = """
MCP server providing TypeScript development capabilities via tsgo (the native
TypeScript language server), Prettier, ESLint, and oxlint. Type information and
diagnostics come from the project's own TypeScript 7+ install, so they match
what `tsc` reports.

## Recommended Workflow
Use `check_all` as the default single-file quality check: it combines
TypeScript diagnostics, Prettier, and the configured lint runner into one
response. The lint step uses ESLint when an ESLint config is nearest, uses
oxlint when an oxlint config is nearest and no ESLint config applies, and skips
cleanly when no linter config exists. Use `fix_all` for automatic linter fixes
followed by Prettier formatting. Reach for `format_code`, `check_formatting`,
or `lint_code` only when a single formatter or linter operation is specifically
needed. Use `diagnostics` when you only need fresh TypeScript diagnostics for
one file.

`preview_rename` returns `edits`, a flat list of file URI, one-based replacement
range, and `newText` values, plus `totalEdits`. It does not write files, so it
is safe to call before deciding whether to apply edits. In monorepos, semantic
tools such as `references`, `implementation`, and `preview_rename` are limited
to the TypeScript project scope the language server can see for the probe file.
They may under-report sibling or downstream packages unless the repository has a
root solution tsconfig or another setup that makes those files visible.

Use `symbol_info` for quick hover-style signature/type text and docs at a
position. Use `type_info_of_reference` when you need a TypeScript display
string plus the fields and methods available on a value reference at that
position.

## Position Inputs And Results
Tools that accept or return `line` and `character` use one-based positions to
match editor, terminal listing, and Read output. If Read shows line 28, pass
`line=28`; returned ranges also use line 28 for that same source line.
Use `document_symbols` to get one-based ranges before calling position-based
tools when helpful.

## Discovery Notes
For project-wide symbol-name discovery, start with text search to find candidate
files, then use the semantic position-based tools.
"""

# Create FastMCP instance
mcp = FastMCP(
    name="jons-mcp-typescript",
    lifespan=lifespan,
    instructions=SERVER_INSTRUCTIONS.strip(),
)


def signal_handler(signum: int, _frame: Any) -> None:
    """Handle SIGINT and SIGTERM signals.

    Args:
        signum: Signal number.
        frame: Current stack frame.
    """
    logger.info(f"Received signal {signum}, shutting down...")
    sys.exit(0)


def run_server() -> None:
    """Main entry point for the MCP server.

    Sets up signal handlers and runs the FastMCP server.
    """
    import argparse

    global _project_root

    # Set up logging
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )

    # Parse command-line arguments
    parser = argparse.ArgumentParser(
        description="MCP server for TypeScript development via tsgo, Prettier, ESLint, and oxlint"
    )
    parser.add_argument(
        "project_path",
        nargs="?",
        type=str,
        default=None,
        help="Path to the TypeScript project root (defaults to current directory)",
    )

    args = parser.parse_args()

    # Determine project root
    if args.project_path:
        _project_root = Path(args.project_path).absolute()
        logger.info(f"Using project root: {_project_root}")
    else:
        _project_root = Path.cwd()
        logger.info(f"Using current directory as project root: {_project_root}")

    # Validate project root exists
    if not _project_root.exists():
        logger.error(f"Project root does not exist: {_project_root}")
        sys.exit(1)

    if not _project_root.is_dir():
        logger.error(f"Project root is not a directory: {_project_root}")
        sys.exit(1)

    # Register signal handlers
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    # Run the server
    logger.info("Starting jons-mcp-typescript server...")
    mcp.run()
