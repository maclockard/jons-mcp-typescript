"""FastMCP server for TypeScript development capabilities."""

import asyncio
import hashlib
import logging
import signal
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from fastmcp import FastMCP

from .constants import DIAGNOSTICS_TIMEOUT
from .daemon_client import FormatterLinterDaemon
from .exceptions import DocumentSyncError, ProjectLoadError, VtslsNotInitializedError
from .lsp_client import VtslsClient
from .utils import resolve_project_path
from .workspace import (
    WorkspacePreloadStats,
    discover_workspace_projects,
)

logger = logging.getLogger(__name__)

WorkspacePreloadStatus = Literal[
    "not_started",
    "running",
    "complete",
    "failed",
    "cancelled",
]


@dataclass
class DocumentState:
    """Track state of a document opened in vtsls.

    Used to detect content changes and manage document versions for proper
    LSP synchronization. This enables sending didChange instead of reopening
    when content changes, which is more efficient and LSP-compliant.
    """

    version: int
    content_hash: str
    is_open: bool = False
    open_count: int = 0


@dataclass
class WorkspacePreloadState:
    """Track background workspace project preloading."""

    status: WorkspacePreloadStatus = "not_started"
    generation: int = 0
    task: asyncio.Task[None] | None = None
    stats: WorkspacePreloadStats = field(default_factory=WorkspacePreloadStats)
    error: str | None = None
    reason: str | None = None
    open_file_uris: set[str] = field(default_factory=set)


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
vtsls: VtslsClient | None = None
daemon: FormatterLinterDaemon | None = None
current_diagnostics: dict[str, list] = {}  # uri -> diagnostics
document_states: dict[str, DocumentState] = {}  # uri -> document state for version tracking
pending_diagnostics_events: dict[str, asyncio.Event] = {}  # uri -> event for waiting
_project_root: Path | None = None
loaded_project_configs: set[str] = set()
project_file_configs: dict[str, str] = {}
workspace_preload_stats = WorkspacePreloadStats()
workspace_preload_state = WorkspacePreloadState()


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


def handle_diagnostics(params: dict[str, Any]) -> None:
    """Handle publishDiagnostics notification from vtsls.

    Args:
        params: Notification parameters containing URI and diagnostics.
    """
    uri = params.get("uri", "")
    diags = params.get("diagnostics", [])
    logger.info(f"Received {len(diags)} diagnostics for {uri}")

    # Store diagnostics in global state
    current_diagnostics[uri] = diags

    # Signal any pending waiters for this URI
    if uri in pending_diagnostics_events:
        pending_diagnostics_events[uri].set()


def clear_diagnostics_for_uri(uri: str) -> None:
    """Clear cached diagnostics for a URI before requesting fresh ones.

    Args:
        uri: The file URI to clear diagnostics for.
    """
    if uri in current_diagnostics:
        del current_diagnostics[uri]
        logger.debug(f"Cleared cached diagnostics for {uri}")


def register_diagnostics_event(uri: str) -> asyncio.Event:
    """Register an event to wait for diagnostics for a URI.

    Args:
        uri: The file URI to wait for diagnostics.

    Returns:
        An asyncio.Event that will be set when diagnostics arrive.
    """
    event = asyncio.Event()
    pending_diagnostics_events[uri] = event
    return event


async def wait_for_diagnostics(uri: str, timeout: float = DIAGNOSTICS_TIMEOUT) -> list:
    """Wait for diagnostics to arrive for a URI.

    Args:
        uri: The file URI to wait for diagnostics.
        timeout: Maximum time to wait in seconds.

    Returns:
        List of diagnostics, or empty list if timeout or no diagnostics.
    """
    event = pending_diagnostics_events.get(uri)
    if not event:
        # No event registered - return cached or empty
        return current_diagnostics.get(uri, [])

    try:
        await asyncio.wait_for(event.wait(), timeout=timeout)
        logger.debug(f"Received diagnostics event for {uri}")
    except asyncio.TimeoutError:
        logger.warning(f"Timeout waiting for diagnostics for {uri}")
    finally:
        # Clean up the event
        pending_diagnostics_events.pop(uri, None)

    return current_diagnostics.get(uri, [])


async def ensure_vtsls_indexed(file_path: str | None = None) -> VtslsClient:
    """Ensure vtsls is initialized and return the client.

    Args:
        file_path: Optional file path for better error messages.

    Returns:
        The initialized VtslsClient.

    Raises:
        VtslsNotInitializedError: If vtsls is not initialized or still initializing.
    """
    if not vtsls:
        raise VtslsNotInitializedError("vtsls is not initialized")
    if not vtsls.is_initialized():
        raise VtslsNotInitializedError("vtsls is still initializing")
    return vtsls


def clear_project_load_cache() -> None:
    """Clear cached TypeScript project graph readiness state."""
    loaded_project_configs.clear()
    project_file_configs.clear()


def reset_workspace_preload_state() -> None:
    """Reset workspace preload tracking when no preload task is active."""
    global workspace_preload_stats, workspace_preload_state
    workspace_preload_stats = WorkspacePreloadStats()
    workspace_preload_state = WorkspacePreloadState()


def _record_workspace_preload_stats(stats: WorkspacePreloadStats) -> None:
    global workspace_preload_stats
    stats.held_open_uris = sorted(workspace_preload_state.open_file_uris)
    workspace_preload_stats = stats
    workspace_preload_state.stats = stats


async def schedule_workspace_preload(
    client: VtslsClient,
    project_root: Path | None = None,
    *,
    reason: str = "startup",
) -> WorkspacePreloadState:
    """Schedule workspace project preload in the background."""
    await cancel_workspace_preload()
    await close_workspace_preload_files(client)

    root = (project_root or get_project_root()).expanduser().resolve(strict=True)
    workspace_preload_state.generation += 1
    generation = workspace_preload_state.generation
    workspace_preload_state.status = "running"
    workspace_preload_state.stats = WorkspacePreloadStats()
    workspace_preload_state.error = None
    workspace_preload_state.reason = reason
    task = asyncio.create_task(
        _run_workspace_preload(client, root, generation, reason),
        name=f"workspace-preload-{generation}",
    )
    workspace_preload_state.task = task
    logger.info("Scheduled workspace project preload in the background (%s)", reason)
    return workspace_preload_state


async def cancel_workspace_preload() -> None:
    """Cancel and await the active workspace preload task, if present."""
    task = workspace_preload_state.task
    if task and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    workspace_preload_state.task = None
    await close_workspace_preload_files()


async def close_workspace_preload_files(client: VtslsClient | None = None) -> None:
    """Close files held open only to keep preloaded workspace projects active."""
    close_client = client or vtsls
    uris = sorted(workspace_preload_state.open_file_uris)
    workspace_preload_state.open_file_uris.clear()
    workspace_preload_state.stats.held_open_uris = []
    workspace_preload_stats.held_open_uris = []
    if not close_client:
        return
    for uri in uris:
        await close_file(close_client, uri)


def workspace_preload_warning() -> dict[str, Any] | None:
    """Return a warning when cross-package semantic coverage may be incomplete."""
    state = workspace_preload_state
    stats = state.stats
    total = len(stats.discovered_projects)
    loaded = len(stats.loaded_projects)
    failed = len(stats.failures)
    skipped = len(stats.skipped_projects)
    message: str | None = None
    if state.status == "running":
        progress = (
            f" ({loaded}/{total} projects loaded)"
            if total
            else ""
        )
        message = (
            "Workspace project preload is still running"
            f"{progress}; cross-package semantic results may be incomplete."
        )
    elif state.status == "failed":
        detail = f": {state.error}" if state.error else ""
        message = (
            "Workspace project preload failed"
            f"{detail}; cross-package semantic results may be incomplete."
        )
    elif state.status == "cancelled":
        message = (
            "Workspace project preload was cancelled; cross-package semantic "
            "results may be incomplete."
        )
    elif state.status == "complete" and stats.failures:
        message = (
            "Workspace project preload completed with "
            f"{len(stats.failures)} project failure(s); cross-package semantic "
            "results may be incomplete. Call workspace_status for details."
        )
    if message is None:
        return None
    return {
        "code": "WORKSPACE_PRELOAD_INCOMPLETE",
        "message": message,
        "status": state.status,
        "loadedProjects": loaded,
        "totalProjects": total,
        "failedProjects": failed,
        "skippedProjects": skipped,
        "detailsTool": "workspace_status",
    }


def workspace_preload_blocks_rename() -> str | None:
    """Return an error string when preview_rename should not run."""
    warning = workspace_preload_warning()
    if not warning:
        return None
    return (
        f"{warning['message']} preview_rename is disabled until workspace "
        "preload completes successfully. Call workspace_status for details."
    )


def workspace_status_payload() -> dict[str, Any]:
    """Return the current workspace preload status as a public payload."""
    state = workspace_preload_state
    stats = state.stats
    failures = [
        {
            "project": project,
            "representativeFile": stats.representative_files.get(project),
            "message": message,
        }
        for project, message in sorted(stats.failures.items())
    ]
    return {
        "status": state.status,
        "generation": state.generation,
        "reason": state.reason,
        "error": state.error,
        "totalProjects": len(stats.discovered_projects),
        "loadedProjectCount": len(stats.loaded_projects),
        "skippedProjectCount": len(stats.skipped_projects),
        "failedProjectCount": len(stats.failures),
        "discoveredProjects": stats.discovered_projects,
        "loadedProjects": stats.loaded_projects,
        "skippedProjects": stats.skipped_projects,
        "failures": failures,
        "representativeFiles": stats.representative_files,
        "loadedConfigKeys": stats.loaded_config_keys,
        "heldOpenRepresentativeUris": sorted(
            workspace_preload_state.open_file_uris or set(stats.held_open_uris)
        ),
    }


async def _run_workspace_preload(
    client: VtslsClient,
    project_root: Path,
    generation: int,
    reason: str,
) -> None:
    try:
        stats = await preload_workspace_projects(client, project_root)
    except asyncio.CancelledError:
        if workspace_preload_state.generation == generation:
            workspace_preload_state.status = "cancelled"
            workspace_preload_state.error = None
        logger.info("Workspace project preload cancelled (%s)", reason)
        raise
    except Exception as exc:
        if workspace_preload_state.generation == generation:
            workspace_preload_state.status = "failed"
            workspace_preload_state.error = str(exc)
        logger.exception("Workspace project preload failed (%s): %s", reason, exc)
    else:
        if workspace_preload_state.generation == generation:
            workspace_preload_state.status = "complete"
            workspace_preload_state.error = None
            workspace_preload_state.stats = stats
        logger.info(
            "Workspace project preload complete (%s): %d loaded, %d skipped, %d failed",
            reason,
            len(stats.loaded_projects),
            len(stats.skipped_projects),
            len(stats.failures),
        )
    finally:
        if workspace_preload_state.generation == generation:
            workspace_preload_state.task = None


async def preload_workspace_projects(
    client: VtslsClient,
    project_root: Path | None = None,
) -> WorkspacePreloadStats:
    """Best-effort preload of discovered workspace TypeScript projects."""
    root = (project_root or get_project_root()).expanduser().resolve(strict=True)
    projects = discover_workspace_projects(root)
    stats = WorkspacePreloadStats(
        discovered_projects=[
            project.tsconfig_path.relative_to(root).as_posix()
            for project in projects
        ]
    )
    _record_workspace_preload_stats(stats)

    logger.info("Discovered %d TypeScript workspace projects", len(projects))

    for project in projects:
        project_key = project.tsconfig_path.relative_to(root).as_posix()
        representative = project.representative_file
        stats.representative_files[project_key] = (
            representative.relative_to(root).as_posix()
            if representative is not None
            else None
        )
        if representative is None:
            stats.skipped_projects[project_key] = "No representative source file found"
            logger.info("Skipping workspace project with no source file: %s", project_key)
            _record_workspace_preload_stats(stats)
            continue

        file_uri = representative.as_uri()
        opened = False
        keep_open = False
        try:
            await open_file(client, representative, file_uri)
            opened = True
            config_key = await ensure_project_loaded(client, representative)
            stats.loaded_config_keys[project_key] = config_key
            _validate_preload_config_key(config_key, project.tsconfig_path)
            stats.loaded_projects.append(project_key)
            workspace_preload_state.open_file_uris.add(file_uri)
            keep_open = True
            logger.debug("Preloaded TypeScript workspace project: %s", project_key)
        except Exception as exc:
            stats.failures[project_key] = str(exc)
            logger.warning(
                "Failed to preload TypeScript workspace project %s: %s",
                project_key,
                exc,
            )
        finally:
            if opened and not keep_open:
                await close_file(client, file_uri)
        _record_workspace_preload_stats(stats)

    _record_workspace_preload_stats(stats)
    return stats


def _validate_preload_config_key(config_key: str, expected_tsconfig: Path) -> None:
    expected = expected_tsconfig.expanduser().resolve(strict=True)
    if config_key.startswith("inferred:"):
        raise ProjectLoadError(
            "Representative file loaded as an inferred TypeScript project "
            f"instead of expected config {expected}"
        )
    try:
        actual = Path(config_key).expanduser().resolve(strict=False)
    except OSError as exc:
        raise ProjectLoadError(
            f"Loaded TypeScript config {config_key!r} could not be resolved"
        ) from exc
    if actual != expected:
        raise ProjectLoadError(
            f"Loaded TypeScript config {actual} but expected {expected}"
        )


async def ensure_project_loaded(client: VtslsClient, file_path: str | Path) -> str:
    """Ask tsserver to load the configured project containing file_path.

    vtsls can answer project-wide requests before tsserver has fully loaded the
    relevant configured project. A raw projectInfo request with file names forces
    tsserver to build the project graph, which makes references, implementations,
    rename edits, and hover/definition results complete enough to trust.

    Args:
        client: The initialized VtslsClient.
        file_path: Absolute path to an already opened/synced source file.

    Returns:
        The TypeScript config key for the project containing file_path.

    Raises:
        ProjectLoadError: If tsserver cannot report a usable project graph.
    """
    path = Path(file_path).expanduser().resolve(strict=True)
    path_key = str(path)
    cached_config = project_file_configs.get(path_key)
    if cached_config and cached_config in loaded_project_configs:
        return cached_config

    try:
        response = await client.request(
            "workspace/executeCommand",
            {
                "command": "typescript.tsserverRequest",
                "arguments": [
                    "projectInfo",
                    {"file": path_key, "needFileNameList": True},
                ],
            },
        )
    except Exception as exc:
        raise ProjectLoadError(
            f"Failed to load TypeScript project for {path_key}: {exc}"
        ) from exc

    if not isinstance(response, dict) or response.get("success") is not True:
        raise ProjectLoadError(
            f"Failed to load TypeScript project for {path_key}: invalid projectInfo response"
        )

    body = response.get("body")
    if not isinstance(body, dict):
        raise ProjectLoadError(
            f"Failed to load TypeScript project for {path_key}: missing projectInfo body"
        )

    if body.get("languageServiceDisabled"):
        raise ProjectLoadError(
            f"Failed to load TypeScript project for {path_key}: language service disabled"
        )

    config_file = body.get("configFileName")
    config_key = str(config_file) if config_file else f"inferred:{path_key}"
    loaded_project_configs.add(config_key)
    project_file_configs[path_key] = config_key

    file_names = body.get("fileNames", [])
    if isinstance(file_names, list):
        for file_name in file_names:
            if isinstance(file_name, str):
                project_file_configs.setdefault(
                    str(Path(file_name).resolve(strict=False)),
                    config_key,
                )

    return config_key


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


async def open_file(client: VtslsClient, file_path: str | Path, file_uri: str) -> None:
    """Open or sync a file in vtsls with current disk content.

    Uses version tracking to properly notify vtsls of changes:
    - If file is new: sends textDocument/didOpen with version 1
    - If file is open and content changed: sends textDocument/didChange with incremented version
    - If file is open and content unchanged: no notification needed
    - If file was closed but we have state: sends didOpen with incremented version

    Args:
        client: The VtslsClient instance.
        file_path: Absolute path to the file.
        file_uri: URI of the file (file://<path>).

    Raises:
        DocumentSyncError: If the file cannot be read or synced with vtsls.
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
            logger.debug(f"Opened new file in vtsls: {file_path} (v{version})")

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
                logger.debug(f"Synced changed file in vtsls: {file_path} (v{version})")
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
            logger.debug(f"Reopened file in vtsls: {file_path} (v{version})")

    except Exception as e:
        logger.error(f"Failed to open file {file_path}: {e}")
        raise DocumentSyncError(
            f"Failed to sync {file_path} with TypeScript language server: {e}"
        ) from e


async def sync_open_file_content(
    client: VtslsClient, file_uri: str, content: str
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


async def close_file(client: VtslsClient, file_uri: str) -> None:
    """Close a file in vtsls.

    Sends textDocument/didClose and updates document state tracking.
    Keeps version and content_hash for detecting changes on next open.

    Args:
        client: The VtslsClient instance.
        file_uri: URI of the file (file://<path>).
    """
    try:
        state = document_states.get(file_uri)
        if not state or not state.is_open:
            logger.debug(f"File already closed in vtsls: {file_uri}")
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
        logger.debug(f"Closed file in vtsls: {file_uri}")
    except Exception as e:
        logger.warning(f"Failed to close file {file_uri}: {e}")


@asynccontextmanager
async def lifespan(mcp: FastMCP) -> AsyncIterator[None]:
    """Lifespan context manager for the MCP server.

    Handles:
    - Starting VtslsClient and FormatterLinterDaemon
    - Registering publishDiagnostics notification handler
    - Starting watchdog monitoring tasks
    - Yielding for server operation
    - Graceful shutdown on exit

    Args:
        mcp: The FastMCP instance.

    Yields:
        None during server operation.
    """
    global vtsls, daemon

    # Get project root from global state or use current directory
    project_root = get_project_root()
    logger.info(f"Starting MCP server for project: {project_root}")
    clear_project_load_cache()

    try:
        # Initialize vtsls client
        vtsls = VtslsClient(project_root)

        # Register diagnostics notification handler
        vtsls.on_notification("textDocument/publishDiagnostics", handle_diagnostics)

        # Start the vtsls client
        await vtsls.start()

        # Start daemon for formatting and linting
        daemon = FormatterLinterDaemon.create(project_root)
        await daemon.start()
        logger.info("Formatter/Linter daemon started")

        await schedule_workspace_preload(vtsls, project_root, reason="startup")

        logger.info("MCP server initialization complete")

        # Yield control to the server
        yield

    finally:
        # Shutdown
        logger.info("Shutting down MCP server...")

        await cancel_workspace_preload()

        # Shutdown daemon first
        if daemon:
            await daemon.shutdown()
            daemon = None

        # Then shutdown vtsls
        if vtsls:
            await vtsls.shutdown()
            vtsls = None

        clear_project_load_cache()
        logger.info("MCP server shutdown complete")


# Server instructions for MCP clients
SERVER_INSTRUCTIONS = """
MCP server providing TypeScript development capabilities via vtsls, Prettier, and ESLint.

## Recommended Workflow
Use `check_all` as the default single-file quality check: it combines
TypeScript diagnostics, Prettier, and ESLint into one response. Use `fix_all`
for automatic ESLint fixes followed by Prettier formatting. Reach for
`format_code`, `check_formatting`, or `lint_code` only when a single formatter
or linter operation is specifically needed. Use `diagnostics` when you only need
fresh TypeScript diagnostics for one file.

`preview_rename` returns `edits`, a flat list of file URI, one-based replacement
range, and `newText` values, plus `totalEdits`. It does not write files, so it
is safe to call before deciding whether to apply edits. In monorepos,
`implementation` and `preview_rename` aggregate semantic results across packages
inside the configured project root after vtsls has loaded those package projects.
This server auto-discovers `pnpm-workspace.yaml` and `package.json` workspaces
and preloads package `tsconfig.json` projects in the background. Start it at the
monorepo root for cross-package results; if started inside one package, sibling
packages stay outside the security boundary. While preload is incomplete,
`references` and `implementation` may include a structured
`WORKSPACE_PRELOAD_INCOMPLETE` warning that cross-package results are
incomplete, and `preview_rename` refuses to run until preload finishes
successfully. Use `workspace_status` to inspect loaded projects, selected
representative files, held-open files, and preload failures. After fixing
tsconfig or workspace manifest issues, call `restart_server` to rerun preload in
the background. Representative files are intentionally kept open so vtsls
retains the loaded package projects.

Use `symbol_info` for quick hover-style signature/type text and docs at a
position. Use `type_info_of_reference` when you need structured TypeScript
quickinfo plus the fields and methods available on a value reference at that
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
        description="MCP server for TypeScript development via vtsls, Prettier, and ESLint"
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
