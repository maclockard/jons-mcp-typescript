"""LSP client for tsgo, the native TypeScript (7+) language server."""

import asyncio
import json
import logging
import os
import queue
import shlex
import shutil
import subprocess
import threading
from collections.abc import Callable
from inspect import iscoroutinefunction
from pathlib import Path
from typing import Any

from . import __version__
from .constants import MIN_TYPESCRIPT_MAJOR, REQUEST_TIMEOUT, VERSION_PROBE_TIMEOUT
from .exceptions import (
    LanguageServerNotFoundError,
    LSPRequestError,
    ProcessCrashError,
)

logger = logging.getLogger(__name__)

# LSP mode is not part of `tsc --help`; it is how editors drive the native
# server (the TypeScript VS Code extension spawns the same binary this way).
LSP_ARGS = ("--lsp", "--stdio")

# Package directories, relative to a node_modules root, that may contain a
# TypeScript 7+ CLI. `typescript` is the released package; `@typescript/native`
# and `@typescript/native-preview` are the native builds published while TS 7
# was in preview, and are still used as install aliases.
NODE_MODULES_CANDIDATES = (
    ("typescript", "bin/tsc"),
    ("@typescript/native", "bin/tsc"),
    ("@typescript/native-preview", "bin/tsgo"),
)


def _split_command(command: str) -> list[str]:
    """Split a command string, tolerating unquoted paths that contain spaces."""
    if Path(command).exists():
        return [command]
    return shlex.split(command)


def _probe_typescript_major(command: str) -> int | None:
    """Return the major TypeScript version a candidate CLI reports.

    TypeScript 6 and earlier ship a `tsc` that looks identical on PATH but has
    no LSP mode, so candidates are version-gated before being accepted.

    Args:
        command: Command string for the candidate CLI.

    Returns:
        The major version, or None if the candidate could not be probed.
    """
    try:
        result = subprocess.run(
            [*_split_command(command), "--version"],
            capture_output=True,
            text=True,
            timeout=VERSION_PROBE_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as e:
        logger.debug(f"Could not probe version of {command}: {e}")
        return None

    for token in result.stdout.split():
        major, _, _ = token.partition(".")
        if major.isdigit():
            return int(major)

    logger.debug(f"No version found in output of {command} --version")
    return None


class ProcessWatchdog:
    """Monitor subprocess health, auto-restart on crash."""

    def __init__(self, max_restarts: int = 3, restart_delay: float = 1.0):
        """Initialize the watchdog.

        Args:
            max_restarts: Maximum number of restart attempts before giving up.
            restart_delay: Initial delay between restarts (exponential backoff).
        """
        self.max_restarts = max_restarts
        self.restart_delay = restart_delay
        self.restart_count = 0
        self._stopped = False

    def reset(self) -> None:
        """Reset the restart counter (call after successful operations)."""
        self.restart_count = 0

    def stop(self) -> None:
        """Stop monitoring."""
        self._stopped = True

    async def monitor(
        self, process: subprocess.Popen, restart_fn: Callable[[], Any]
    ) -> subprocess.Popen:
        """Monitor process, restart on unexpected exit.

        Args:
            process: The subprocess to monitor.
            restart_fn: Async function to call for restart, returns new process.

        Returns:
            The current or restarted process.

        Raises:
            ProcessCrashError: When max restarts exceeded.
        """
        while not self._stopped:
            if process.poll() is not None:  # Process died
                exit_code = process.returncode
                logger.warning(f"tsgo process died with exit code {exit_code}")

                if self.restart_count < self.max_restarts:
                    delay = self.restart_delay * (2**self.restart_count)
                    logger.info(
                        f"Restarting tsgo in {delay}s "
                        f"(attempt {self.restart_count + 1}/{self.max_restarts})"
                    )
                    await asyncio.sleep(delay)
                    process = await restart_fn()
                    self.restart_count += 1
                else:
                    raise ProcessCrashError(
                        f"tsgo crashed {self.max_restarts} times, giving up. "
                        f"Last exit code: {exit_code}"
                    )
            await asyncio.sleep(1.0)
        return process


class TsgoClient:
    """Thread-based LSP client for tsgo, the native TypeScript language server."""

    def __init__(
        self,
        project_root: Path,
        config: dict[str, Any] | None = None,
        server_command: str | None = None,
    ):
        """Initialize the tsgo client.

        Args:
            project_root: Root directory of the TypeScript project.
            config: Optional configuration overrides.
            server_command: Optional explicit command for the TypeScript CLI.
        """
        self.project_root = project_root
        self.config = config or {}
        self.server_command = server_command or self._find_server_command()
        self.process: subprocess.Popen | None = None
        self.request_id = 0
        self.pending_requests: dict[int, asyncio.Future] = {}
        self.notification_handlers: dict[str, Callable] = {}
        self._initialized = False
        self._shutting_down = False
        self.request_timeout = REQUEST_TIMEOUT

        # Thread-based I/O
        self._reader_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._message_task: asyncio.Task | None = None
        self._writer_lock = threading.Lock()
        self._message_queue: queue.Queue = queue.Queue()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._restart_lock = asyncio.Lock()

        # Process watchdog
        self._watchdog: ProcessWatchdog | None = None
        self._watchdog_task: asyncio.Task | None = None

    def _find_server_command(self) -> str:
        """Find a TypeScript CLI that can serve LSP.

        Discovery order:
        1. TSGO_PATH environment variable (used verbatim, no version check)
        2. Project-local node_modules TypeScript packages
        3. tsgo, then tsc, on PATH

        Candidates other than TSGO_PATH must report TypeScript
        MIN_TYPESCRIPT_MAJOR or newer, because earlier `tsc` builds look
        identical on PATH but have no LSP mode.

        Returns:
            Command string for the TypeScript CLI.

        Raises:
            LanguageServerNotFoundError: If no suitable CLI can be found.
        """
        if env_command := os.environ.get("TSGO_PATH", "").strip():
            logger.info(f"Using TypeScript language server from TSGO_PATH: {env_command}")
            return env_command

        node_modules = self.project_root / "node_modules"
        candidates = [
            f"node {shlex.quote(str(node_modules / package / relative_bin))}"
            for package, relative_bin in NODE_MODULES_CANDIDATES
            if (node_modules / package / relative_bin).exists()
        ]
        candidates.extend(
            shlex.quote(path)
            for binary in ("tsgo", "tsc")
            if (path := shutil.which(binary))
        )

        for candidate in candidates:
            major = _probe_typescript_major(candidate)
            if major is None:
                continue
            if major < MIN_TYPESCRIPT_MAJOR:
                logger.debug(
                    f"Skipping {candidate}: TypeScript {major} has no LSP mode "
                    f"(need {MIN_TYPESCRIPT_MAJOR}+)"
                )
                continue
            logger.info(f"Using TypeScript {major} language server: {candidate}")
            return candidate

        raise LanguageServerNotFoundError(
            f"No TypeScript {MIN_TYPESCRIPT_MAJOR}+ CLI found. Install it in the "
            "project with `npm install --save-dev typescript@latest`, or set "
            "TSGO_PATH to a tsgo/tsc executable."
        )

    def is_initialized(self) -> bool:
        """Check if the client is initialized."""
        return self._initialized

    async def start(self) -> None:
        """Start the tsgo process and initialize communication."""
        if self.process:
            raise RuntimeError("Already started")

        # Store event loop for thread-to-async communication
        self._loop = asyncio.get_running_loop()

        logger.info(f"Starting tsgo for project: {self.project_root}")
        logger.info(f"Using command: {self.server_command}")

        await self._start_process()

        # Initialize LSP connection
        await self._initialize()

        # Start watchdog
        self._watchdog = ProcessWatchdog(max_restarts=3, restart_delay=1.0)
        self._watchdog_task = asyncio.create_task(self._run_watchdog())

    async def _start_process(self) -> None:
        """Start the tsgo subprocess and reader threads."""
        # Start process with unbuffered output
        env = os.environ.copy()
        env["NODE_NO_WARNINGS"] = "1"  # Suppress Node.js warnings

        try:
            cmd_parts = _split_command(self.server_command)
            cmd_parts.extend(arg for arg in LSP_ARGS if arg not in cmd_parts)

            self.process = subprocess.Popen(
                cmd_parts,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(self.project_root),
                env=env,
                bufsize=0,  # Unbuffered
            )
        except Exception as e:
            raise RuntimeError(f"Failed to start tsgo: {e}") from e

        # Reset shutdown flag
        self._shutting_down = False

        # Start reader threads
        process = self.process
        self._reader_thread = threading.Thread(
            target=self._reader_loop, args=(process,), daemon=True
        )
        self._stderr_thread = threading.Thread(
            target=self._stderr_loop, args=(process,), daemon=True
        )
        self._reader_thread.start()
        self._stderr_thread.start()

        # Process messages from queue
        self._message_task = asyncio.create_task(self._process_messages())

    def _reader_loop(self, process: subprocess.Popen) -> None:
        """Read messages from stdout in a thread."""
        buffer = b""
        logger.debug("Reader thread started")

        while not self._shutting_down:
            try:
                stdout = process.stdout
                if stdout is None:
                    break
                # Read one byte at a time to avoid blocking
                byte = stdout.read(1)
                if not byte:
                    logger.debug("Reader thread: EOF")
                    break

                buffer += byte

                # Check for complete message (LSP header ends with \r\n\r\n)
                header_end = buffer.find(b"\r\n\r\n")
                if header_end == -1:
                    continue

                # Parse header
                header = buffer[:header_end].decode("utf-8")
                content_length = None
                for line in header.split("\r\n"):
                    if line.startswith("Content-Length: "):
                        content_length = int(line[16:])
                        break

                if content_length is None:
                    logger.warning("No Content-Length in header, skipping")
                    buffer = buffer[header_end + 4 :]
                    continue

                # Read content body
                content_start = header_end + 4
                while len(buffer) < content_start + content_length:
                    chunk = stdout.read(
                        min(4096, content_start + content_length - len(buffer))
                    )
                    if not chunk:
                        logger.debug("Reader thread: EOF while reading content")
                        return
                    buffer += chunk

                # Extract message
                content = buffer[content_start : content_start + content_length]
                buffer = buffer[content_start + content_length :]

                try:
                    message = json.loads(content.decode("utf-8"))
                    # Put message in queue for async processing
                    method_or_id = message.get(
                        "method", f"response id={message.get('id')}"
                    )
                    logger.debug(f"Reader thread: queuing message {method_or_id}")
                    self._message_queue.put(message)
                except json.JSONDecodeError as e:
                    logger.error(f"Failed to parse JSON: {e}")

            except Exception as e:
                if not self._shutting_down:
                    logger.error(f"Error in reader thread: {e}")
                break

    def _stderr_loop(self, process: subprocess.Popen) -> None:
        """Read stderr in a thread to prevent deadlock."""
        while process.stderr and not self._shutting_down:
            try:
                line = process.stderr.readline()
                if line:
                    decoded = line.decode().strip()
                    if decoded:
                        if "error" in decoded.lower() or "panic" in decoded.lower():
                            logger.error(f"tsgo stderr: {decoded}")
                        else:
                            logger.debug(f"tsgo stderr: {decoded}")
                else:
                    break
            except Exception:
                break

    async def _process_messages(self) -> None:
        """Process messages from the queue."""
        logger.debug("Message processor started")
        while not self._shutting_down:
            try:
                # Check if queue has items
                if not self._message_queue.empty():
                    message = self._message_queue.get_nowait()
                    logger.debug(
                        f"Processing message from queue: {message.get('method', 'response')}"
                    )
                    await self._handle_message(message)
                else:
                    # Small sleep to avoid busy waiting
                    await asyncio.sleep(0.01)
            except queue.Empty:
                continue
            except Exception as e:
                logger.error(f"Error processing message: {e}")

    async def _handle_message(self, message: dict[str, Any]) -> None:
        """Handle incoming LSP message."""
        logger.debug(f"Received: {json.dumps(message)[:500]}")

        if "id" in message and "method" in message:
            # Request from server to client
            request_id = message["id"]
            method = message["method"]
            params = message.get("params", {})

            logger.debug(f"Server request: {method} (id={request_id})")

            # Handle workspace/configuration request
            if method == "workspace/configuration":
                result = await self._handle_workspace_configuration(params)
                await self._send_message(
                    {"jsonrpc": "2.0", "id": request_id, "result": result}
                )
            elif method == "client/registerCapability":
                # Accept dynamic capability registration
                await self._send_message(
                    {"jsonrpc": "2.0", "id": request_id, "result": None}
                )
            elif method == "window/workDoneProgress/create":
                # Accept progress creation
                await self._send_message(
                    {"jsonrpc": "2.0", "id": request_id, "result": None}
                )
            else:
                # Send error response for unsupported methods
                logger.debug(f"Unsupported server request: {method}")
                await self._send_message(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {
                            "code": -32601,
                            "message": f"Method not supported: {method}",
                        },
                    }
                )
        elif "id" in message:
            # Response to our request
            request_id = message["id"]
            future = self.pending_requests.pop(request_id, None)

            if future and not future.done():
                if "error" in message:
                    error = message["error"]
                    future.set_exception(
                        LSPRequestError(
                            f"{error.get('message', 'Unknown error')}",
                            code=error.get("code", -32000),
                        )
                    )
                else:
                    future.set_result(message.get("result"))
        else:
            # Server notification
            method = message.get("method", "")
            params = message.get("params", {})

            handler = self.notification_handlers.get(method)
            if handler:
                try:
                    # Check if handler is async
                    if iscoroutinefunction(handler):
                        await handler(params)
                    else:
                        handler(params)
                except Exception as e:
                    logger.error(f"Error in notification handler for {method}: {e}")
            else:
                logger.debug(f"Unhandled notification: {method}")

    async def _handle_workspace_configuration(
        self, params: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """Handle workspace/configuration request from server."""
        result = []
        items = params.get("items", [])

        for item in items:
            section = item.get("section", "")
            config_response: dict[str, Any] = {}

            if section == "typescript":
                # TypeScript configuration
                config_response = {
                    "preferences": {
                        "includeInlayParameterNameHints": "none",
                        "includeInlayPropertyDeclarationTypeHints": False,
                        "includeInlayVariableTypeHints": False,
                    },
                    "suggest": {
                        "completeFunctionCalls": True,
                    },
                }
            elif section == "javascript":
                # JavaScript configuration (similar to TypeScript)
                config_response = {
                    "preferences": {
                        "includeInlayParameterNameHints": "none",
                    },
                    "suggest": {
                        "completeFunctionCalls": True,
                    },
                }

            # Merge with any user-provided config
            if section in self.config:
                config_response.update(self.config[section])

            result.append(config_response)

        return result

    async def _initialize(self) -> None:
        """Send LSP initialize request."""
        logger.debug("Sending initialize request...")

        result = await self.request(
            "initialize",
            {
                "processId": os.getpid(),
                "clientInfo": {"name": "typescript-mcp", "version": __version__},
                "rootUri": self.project_root.absolute().as_uri(),
                "rootPath": str(self.project_root.absolute()),
                "workspaceFolders": [
                    {
                        "uri": self.project_root.absolute().as_uri(),
                        "name": self.project_root.name,
                    }
                ],
                "capabilities": {
                    "textDocument": {
                        "hover": {"contentFormat": ["plaintext", "markdown"]},
                        "completion": {
                            "completionItem": {
                                "snippetSupport": True,
                                "resolveSupport": {
                                    "properties": [
                                        "documentation",
                                        "detail",
                                        "additionalTextEdits",
                                    ]
                                },
                            }
                        },
                        "signatureHelp": {
                            "signatureInformation": {
                                "documentationFormat": ["plaintext", "markdown"],
                                "parameterInformation": {"labelOffsetSupport": True},
                            }
                        },
                        "definition": {"linkSupport": True},
                        "typeDefinition": {"linkSupport": True},
                        "implementation": {"linkSupport": True},
                        "references": {},
                        "documentHighlight": {},
                        "documentSymbol": {
                            "hierarchicalDocumentSymbolSupport": True,
                            "symbolKind": {
                                "valueSet": list(range(1, 27))  # All symbol kinds
                            },
                        },
                        "formatting": {},
                        "rangeFormatting": {},
                        "rename": {"prepareSupport": True},
                        "codeAction": {
                            "codeActionLiteralSupport": {
                                "codeActionKind": {
                                    "valueSet": [
                                        "quickfix",
                                        "refactor",
                                        "refactor.extract",
                                        "refactor.inline",
                                        "refactor.rewrite",
                                        "source",
                                        "source.organizeImports",
                                    ]
                                }
                            },
                            "resolveSupport": {"properties": ["edit"]},
                        },
                        "publishDiagnostics": {
                            "relatedInformation": True,
                            "tagSupport": {"valueSet": [1, 2]},  # Unnecessary, Deprecated
                        },
                        # tsgo reports TypeScript diagnostics on demand rather
                        # than pushing them, so pull diagnostics are required.
                        "diagnostic": {
                            "dynamicRegistration": False,
                            "relatedDocumentSupport": False,
                        },
                        "callHierarchy": {},
                        "semanticTokens": {
                            "requests": {"full": True, "range": True},
                            "tokenTypes": [
                                "namespace",
                                "type",
                                "class",
                                "enum",
                                "interface",
                                "struct",
                                "typeParameter",
                                "parameter",
                                "variable",
                                "property",
                                "enumMember",
                                "event",
                                "function",
                                "method",
                                "macro",
                                "keyword",
                                "modifier",
                                "comment",
                                "string",
                                "number",
                                "regexp",
                                "operator",
                            ],
                            "tokenModifiers": [
                                "declaration",
                                "definition",
                                "readonly",
                                "static",
                                "deprecated",
                                "abstract",
                                "async",
                                "modification",
                                "documentation",
                                "defaultLibrary",
                            ],
                            "formats": ["relative"],
                        },
                    },
                    "workspace": {
                        "applyEdit": True,
                        "symbol": {
                            "symbolKind": {
                                "valueSet": list(range(1, 27))  # All symbol kinds
                            }
                        },
                        "executeCommand": {},
                        "workspaceFolders": True,
                        "configuration": True,
                        "didChangeConfiguration": {
                            "dynamicRegistration": True,
                        },
                    },
                    "window": {
                        "workDoneProgress": True,
                    },
                },
            },
        )

        logger.info(f"tsgo initialized successfully: {result.get('serverInfo', {})}")

        # Send initialized notification
        await self.notify("initialized", {})

        self._initialized = True

        # Reset watchdog on successful initialization
        if self._watchdog:
            self._watchdog.reset()

    async def request(self, method: str, params: Any = None) -> Any:
        """Send request and wait for response.

        Args:
            method: LSP method name.
            params: Request parameters, omitted from the message when None.
                `shutdown` takes no params and tsgo rejects an empty object.

        Returns:
            The result from the server.

        Raises:
            RuntimeError: If not started.
            LSPRequestError: If request fails or times out.
        """
        if not self.process:
            raise RuntimeError("Not started")

        request_id = self.request_id
        self.request_id += 1

        logger.debug(f"Creating request {method} with id {request_id}")

        # Create future for response
        future: asyncio.Future = asyncio.Future()
        self.pending_requests[request_id] = future

        # Send request
        message: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
        }
        if params is not None:
            message["params"] = params
        await self._send_message(message)

        # Wait for response with timeout
        try:
            logger.debug(f"Waiting for response to {method} (id={request_id})")
            result = await asyncio.wait_for(future, timeout=self.request_timeout)
            logger.debug(f"Got response for {method} (id={request_id})")
            return result
        except asyncio.CancelledError:
            self.pending_requests.pop(request_id, None)
            raise
        except asyncio.TimeoutError:
            self.pending_requests.pop(request_id, None)
            logger.error(
                f"Request {method} (id={request_id}) timed out. "
                f"Pending requests: {list(self.pending_requests.keys())}"
            )
            raise LSPRequestError(
                f"Request {method} timed out after {self.request_timeout}s",
                code=-32004,
                is_retryable=True,
            ) from None

    async def notify(self, method: str, params: Any = None) -> None:
        """Send notification (no response expected).

        Args:
            method: LSP method name.
            params: Notification parameters, omitted from the message when None.
        """
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        await self._send_message(message)

    async def _send_message(self, message: dict[str, Any]) -> None:
        """Send message to tsgo.

        Args:
            message: The JSON-RPC message to send.

        Raises:
            RuntimeError: If process not running.
        """
        if not self.process or not self.process.stdin:
            raise RuntimeError("Process not running")

        content = json.dumps(message).encode("utf-8")
        header = f"Content-Length: {len(content)}\r\n\r\n".encode()

        # Thread-safe write
        with self._writer_lock:
            self.process.stdin.write(header + content)
            self.process.stdin.flush()

        description = message.get("method", f"response to {message.get('id')}")
        logger.debug(f"Sent: {description}")

    def on_notification(self, method: str, handler: Callable[..., Any]) -> None:
        """Register notification handler.

        Args:
            method: LSP notification method name.
            handler: Callback function (sync or async).
        """
        self.notification_handlers[method] = handler

    async def _run_watchdog(self) -> None:
        """Run the process watchdog."""
        if not self._watchdog or not self.process:
            return

        try:
            await self._watchdog.monitor(self.process, self.restart)
        except ProcessCrashError as e:
            logger.error(f"Watchdog detected fatal crash: {e}")
            # Mark as not initialized so callers know to handle the error
            self._initialized = False
        except asyncio.CancelledError:
            logger.debug("Watchdog task cancelled")
        except Exception as e:
            logger.error(f"Watchdog error: {e}")

    async def restart(self) -> subprocess.Popen:
        """Restart the tsgo process.

        Called by the watchdog when the process crashes.

        Returns:
            The new process.
        """
        logger.info("Restarting tsgo...")

        async with self._restart_lock:
            called_from_watchdog = asyncio.current_task() is self._watchdog_task
            if not called_from_watchdog:
                await self._stop_watchdog_task()

            await self._terminate_current_process("Server restarted")

            # Start new process
            await self._start_process()

            # Re-initialize
            await self._initialize()

            if not called_from_watchdog:
                self._watchdog = ProcessWatchdog(max_restarts=3, restart_delay=1.0)
                self._watchdog_task = asyncio.create_task(self._run_watchdog())

            logger.info("tsgo restarted successfully")
            if self.process is None:
                raise RuntimeError("tsgo restart did not create a process")
            return self.process

    async def _stop_watchdog_task(self) -> None:
        """Stop and await the watchdog task when it is not the current task."""
        if self._watchdog:
            self._watchdog.stop()
        if self._watchdog_task and self._watchdog_task is not asyncio.current_task():
            self._watchdog_task.cancel()
            try:
                await self._watchdog_task
            except asyncio.CancelledError:
                pass
            self._watchdog_task = None
            self._watchdog = None

    def _fail_pending_requests(self, message: str) -> None:
        """Resolve pending LSP requests with a restart/shutdown error."""
        for _request_id, future in list(self.pending_requests.items()):
            if not future.done():
                future.set_exception(
                    LSPRequestError(
                        message,
                        code=-32000,
                        is_retryable=True,
                    )
                )
        self.pending_requests.clear()

    def _clear_message_queue(self) -> None:
        """Discard queued messages from a previous tsgo process."""
        while not self._message_queue.empty():
            try:
                self._message_queue.get_nowait()
            except queue.Empty:
                break

    async def _stop_message_processor(self) -> None:
        """Cancel the async queue processor for the current process."""
        if self._message_task:
            self._message_task.cancel()
            try:
                await self._message_task
            except asyncio.CancelledError:
                pass
            self._message_task = None

    def _join_io_threads(self) -> None:
        """Let reader threads from the previous process exit before restart."""
        for thread in (self._reader_thread, self._stderr_thread):
            if thread and thread.is_alive():
                thread.join(timeout=1.0)
        self._reader_thread = None
        self._stderr_thread = None

    async def _terminate_current_process(self, pending_message: str) -> None:
        """Forcefully stop the current tsgo process and clear its I/O state."""
        process = self.process
        self._shutting_down = True
        self._initialized = False
        self._fail_pending_requests(pending_message)
        self._clear_message_queue()
        await self._stop_message_processor()

        if process and process.poll() is None:
            logger.debug("Terminating tsgo process before restart...")
            process.terminate()
            try:
                await asyncio.to_thread(process.wait, timeout=5)
            except subprocess.TimeoutExpired:
                logger.debug("tsgo did not terminate, killing...")
                process.kill()
                await asyncio.to_thread(process.wait)

        self._join_io_threads()
        if self.process is process:
            self.process = None

    async def shutdown(self) -> None:
        """Shutdown the language server gracefully."""
        if not self.process:
            return

        logger.debug("Starting shutdown...")

        # Stop watchdog first
        await self._stop_watchdog_task()

        try:
            # Send shutdown request first
            shutdown_result = await self.request("shutdown")
            logger.debug(f"Shutdown response: {shutdown_result}")

            # Then mark as shutting down to stop message processing
            self._shutting_down = True

            # Send exit notification
            await self.notify("exit")

            # Give it a moment to exit cleanly
            await asyncio.sleep(0.5)
        except Exception as e:
            logger.error(f"Error during shutdown: {e}")
            self._shutting_down = True
        finally:
            await self._stop_message_processor()

        # Terminate process if still running
        if self.process.poll() is None:
            logger.debug("Process still running, terminating...")
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                logger.debug("Process didn't terminate, killing...")
                self.process.kill()
                self.process.wait()

        self._join_io_threads()
        self.process = None
        self._initialized = False
        logger.debug("Shutdown complete")
