"""Unit tests for LSP client functionality."""

import asyncio
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from jons_mcp_typescript import lsp_client
from jons_mcp_typescript.exceptions import (
    LanguageServerNotFoundError,
    LSPRequestError,
)
from jons_mcp_typescript.lsp_client import ProcessWatchdog, TsgoClient


class TestProcessWatchdog:
    """Test suite for ProcessWatchdog class."""

    def test_initialization(self):
        """Test ProcessWatchdog initialization."""
        watchdog = ProcessWatchdog(max_restarts=5, restart_delay=2.0)
        assert watchdog.max_restarts == 5
        assert watchdog.restart_delay == 2.0
        assert watchdog.restart_count == 0
        assert watchdog._stopped is False

    def test_reset(self):
        """Test resetting the restart counter."""
        watchdog = ProcessWatchdog()
        watchdog.restart_count = 3
        watchdog.reset()
        assert watchdog.restart_count == 0

    def test_stop(self):
        """Test stopping the watchdog."""
        watchdog = ProcessWatchdog()
        assert watchdog._stopped is False
        watchdog.stop()
        assert watchdog._stopped is True

    @pytest.mark.asyncio
    async def test_monitor_process_alive(self, mock_server_process: MagicMock):
        """Test monitoring a running process."""
        watchdog = ProcessWatchdog(max_restarts=3, restart_delay=0.1)
        mock_server_process.poll = MagicMock(return_value=None)
        restart_fn = AsyncMock(return_value=mock_server_process)

        # Stop the watchdog after a short time
        async def stop_after_delay():
            await asyncio.sleep(0.05)
            watchdog.stop()

        asyncio.create_task(stop_after_delay())

        result = await watchdog.monitor(mock_server_process, restart_fn)
        assert result == mock_server_process
        assert restart_fn.call_count == 0  # Process was alive

    @pytest.mark.asyncio
    async def test_monitor_process_crash_and_restart(self, mock_server_process: MagicMock):
        """Test watchdog restarts a crashed process and returns the replacement."""
        watchdog = ProcessWatchdog(max_restarts=1, restart_delay=0.01)
        restarted_process = MagicMock()
        mock_server_process.poll = MagicMock(return_value=1)
        mock_server_process.returncode = 1
        restarted_process.poll = MagicMock(return_value=None)

        async def restart() -> MagicMock:
            watchdog.stop()
            return restarted_process

        with patch("asyncio.sleep", new_callable=AsyncMock):
            result = await watchdog.monitor(mock_server_process, restart)

        assert result == restarted_process
        assert watchdog.restart_count == 1

    @pytest.mark.asyncio
    async def test_monitor_max_restarts_exceeded(self, mock_server_process: MagicMock):
        """Test ProcessCrashError when max restarts exceeded."""
        from jons_mcp_typescript.exceptions import ProcessCrashError

        watchdog = ProcessWatchdog(max_restarts=1, restart_delay=0.01)
        mock_server_process.poll = MagicMock(return_value=1)  # Always crashed
        mock_server_process.returncode = 1
        restart_fn = AsyncMock(side_effect=ProcessCrashError("Simulated crash"))

        with pytest.raises(ProcessCrashError):
            await watchdog.monitor(mock_server_process, restart_fn)


class TestTsgoClientInitialization:
    """Test suite for TsgoClient initialization."""

    def test_initialization_with_defaults(self, temp_project: Path):
        """Test TsgoClient initialization with default values."""
        with patch.object(TsgoClient, "_find_server_command", return_value="tsgo"):
            client = TsgoClient(temp_project)
            assert client.project_root == temp_project
            assert client.config == {}
            assert client.server_command == "tsgo"
            assert client.process is None
            assert client.request_id == 0
            assert client.pending_requests == {}
            assert client.notification_handlers == {}
            assert client._initialized is False

    def test_initialization_with_custom_config(self, temp_project: Path):
        """Test TsgoClient initialization with custom configuration."""
        custom_config = {"typescript": {"preferences": {"quotePreference": "double"}}}
        with patch.object(TsgoClient, "_find_server_command", return_value="tsgo"):
            client = TsgoClient(temp_project, config=custom_config)
            assert client.config == custom_config

    def test_initialization_with_custom_server_command(self, temp_project: Path):
        """Test TsgoClient initialization with an explicit server command."""
        custom_path = "/custom/path/to/tsgo"
        client = TsgoClient(temp_project, server_command=custom_path)
        assert client.server_command == custom_path

    def test_is_initialized_false_by_default(self, temp_project: Path):
        """Test that is_initialized returns False by default."""
        with patch.object(TsgoClient, "_find_server_command", return_value="tsgo"):
            client = TsgoClient(temp_project)
            assert client.is_initialized() is False

    def test_find_server_command_prefers_tsgo_path_env(self, temp_project: Path):
        """Test TSGO_PATH wins and is used without a version probe."""
        client = TsgoClient.__new__(TsgoClient)
        client.project_root = temp_project

        with (
            patch.dict("os.environ", {"TSGO_PATH": "/custom/tsgo"}, clear=True),
            patch.object(lsp_client, "_probe_typescript_major") as probe,
        ):
            assert client._find_server_command() == "/custom/tsgo"
            probe.assert_not_called()

    def test_find_server_command_skips_pre_ts7_candidates(self, temp_project: Path):
        """Test a TypeScript 6 install is skipped for a TypeScript 7 sibling.

        Monorepos commonly keep an older `typescript` for tooling that needs the
        classic JS compiler API alongside the native TS 7 build.
        """
        legacy = temp_project / "node_modules" / "typescript" / "bin" / "tsc"
        native = temp_project / "node_modules" / "@typescript" / "native" / "bin" / "tsc"
        for wrapper in (legacy, native):
            wrapper.parent.mkdir(parents=True)
            wrapper.write_text("", encoding="utf-8")

        majors = {str(legacy): 6, str(native): 7}

        def probe(command: str) -> int | None:
            return majors[command.split(" ", 1)[1]]

        client = TsgoClient.__new__(TsgoClient)
        client.project_root = temp_project

        with (
            patch.dict("os.environ", {}, clear=True),
            patch("shutil.which", return_value=None),
            patch.object(lsp_client, "_probe_typescript_major", side_effect=probe),
        ):
            assert client._find_server_command() == f"node {native}"

    def test_find_server_command_falls_back_to_path(self, temp_project: Path):
        """Test discovery uses tsgo from PATH when node_modules has none."""
        client = TsgoClient.__new__(TsgoClient)
        client.project_root = temp_project

        with (
            patch.dict("os.environ", {}, clear=True),
            patch("shutil.which", side_effect=lambda name: "/usr/bin/tsgo" if name == "tsgo" else None),
            patch.object(lsp_client, "_probe_typescript_major", return_value=7),
        ):
            assert client._find_server_command() == "/usr/bin/tsgo"

    def test_find_server_command_raises_when_nothing_usable(self, temp_project: Path):
        """Test an actionable error when no TypeScript 7+ CLI can be found."""
        client = TsgoClient.__new__(TsgoClient)
        client.project_root = temp_project

        with (
            patch.dict("os.environ", {}, clear=True),
            patch("shutil.which", return_value=None),
        ):
            with pytest.raises(LanguageServerNotFoundError, match="No TypeScript 7"):
                client._find_server_command()


class TestProbeTypescriptMajor:
    """Test suite for the TypeScript version probe used during discovery."""

    def test_returns_major_from_version_output(self):
        """Test the major version is parsed from `tsc --version` output."""
        with patch("subprocess.run", return_value=MagicMock(stdout="Version 7.0.2\n")):
            assert lsp_client._probe_typescript_major("tsc") == 7

    def test_returns_none_when_probe_fails(self):
        """Test a candidate that cannot be executed is not selected."""
        with patch("subprocess.run", side_effect=OSError("boom")):
            assert lsp_client._probe_typescript_major("tsc") is None

    def test_returns_none_when_output_has_no_version(self):
        """Test unparseable output does not yield a bogus major version."""
        with patch("subprocess.run", return_value=MagicMock(stdout="not a version")):
            assert lsp_client._probe_typescript_major("tsc") is None


class TestTsgoClientMessageHandling:
    """Test suite for message handling in TsgoClient."""

    @pytest.mark.asyncio
    async def test_request_response_correlation(self):
        """Test that requests are properly correlated with responses."""
        with tempfile.TemporaryDirectory() as tmpdir:
            project_root = Path(tmpdir)
            (project_root / "package.json").write_text('{"name": "test"}')

            with patch.object(TsgoClient, "_find_server_command", return_value="tsgo"):
                client = TsgoClient(project_root)

                # Create a mock future for a request
                request_id = 1
                future = asyncio.Future()
                client.pending_requests[request_id] = future

                # Simulate receiving a response
                response_message = {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {"success": True},
                }

                await client._handle_message(response_message)

                # Verify the future was resolved
                assert future.done()
                assert future.result() == {"success": True}

    @pytest.mark.asyncio
    async def test_error_response_handling(self):
        """Test handling of error responses."""
        with tempfile.TemporaryDirectory() as tmpdir:
            project_root = Path(tmpdir)
            (project_root / "package.json").write_text('{"name": "test"}')

            with patch.object(TsgoClient, "_find_server_command", return_value="tsgo"):
                client = TsgoClient(project_root)

                request_id = 1
                future = asyncio.Future()
                client.pending_requests[request_id] = future

                error_message = {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32000, "message": "Server error"},
                }

                await client._handle_message(error_message)

                assert future.done()
                with pytest.raises(LSPRequestError):
                    future.result()

    @pytest.mark.asyncio
    async def test_notification_handler_registration(self):
        """Test registering and handling notifications."""
        with tempfile.TemporaryDirectory() as tmpdir:
            project_root = Path(tmpdir)
            (project_root / "package.json").write_text('{"name": "test"}')

            with patch.object(TsgoClient, "_find_server_command", return_value="tsgo"):
                client = TsgoClient(project_root)

                # Register a handler
                handler = AsyncMock()
                client.on_notification("textDocument/publishDiagnostics", handler)

                # Send a notification
                notification_message = {
                    "jsonrpc": "2.0",
                    "method": "textDocument/publishDiagnostics",
                    "params": {"uri": "file:///test.ts", "diagnostics": []},
                }

                await client._handle_message(notification_message)
                handler.assert_called_once()

    @pytest.mark.asyncio
    async def test_sync_notification_handler(self):
        """Test handling sync notification handlers."""
        with tempfile.TemporaryDirectory() as tmpdir:
            project_root = Path(tmpdir)
            (project_root / "package.json").write_text('{"name": "test"}')

            with patch.object(TsgoClient, "_find_server_command", return_value="tsgo"):
                client = TsgoClient(project_root)

                # Register a synchronous handler
                handler = MagicMock()
                client.on_notification("custom/event", handler)

                notification_message = {
                    "jsonrpc": "2.0",
                    "method": "custom/event",
                    "params": {"data": "test"},
                }

                await client._handle_message(notification_message)
                handler.assert_called_once_with({"data": "test"})

    @pytest.mark.asyncio
    async def test_unhandled_notification(self):
        """Test that unhandled notifications don't cause errors."""
        with tempfile.TemporaryDirectory() as tmpdir:
            project_root = Path(tmpdir)
            (project_root / "package.json").write_text('{"name": "test"}')

            with patch.object(TsgoClient, "_find_server_command", return_value="tsgo"):
                client = TsgoClient(project_root)

                notification_message = {
                    "jsonrpc": "2.0",
                    "method": "unknown/method",
                    "params": {},
                }

                # Should not raise
                await client._handle_message(notification_message)


class TestTsgoClientMessageShape:
    """Test suite for the JSON-RPC shape of outgoing messages."""

    @pytest.mark.asyncio
    async def test_omits_params_when_none(self):
        """Test methods that take no params send no params member.

        tsgo rejects `shutdown` with `InvalidParams` when handed an empty
        object, so the key has to be absent rather than `{}`.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            project_root = Path(tmpdir)
            (project_root / "package.json").write_text('{"name": "test"}')

            with patch.object(TsgoClient, "_find_server_command", return_value="tsgo"):
                client = TsgoClient(project_root)
                client.process = MagicMock()
                sent: list[dict] = []

                async def capture(message: dict) -> None:
                    sent.append(message)

                with patch.object(client, "_send_message", side_effect=capture):
                    request = asyncio.create_task(client.request("shutdown"))
                    await asyncio.sleep(0)
                    await client.notify("exit")
                    await client.notify("initialized", {})
                    request.cancel()
                    try:
                        await request
                    except asyncio.CancelledError:
                        pass

                assert "params" not in sent[0]
                assert sent[0]["method"] == "shutdown"
                assert "params" not in sent[1]
                assert sent[1]["method"] == "exit"
                assert sent[2] == {
                    "jsonrpc": "2.0",
                    "method": "initialized",
                    "params": {},
                }


class TestTsgoClientTimeout:
    """Test suite for timeout handling in TsgoClient."""

    @pytest.mark.asyncio
    async def test_request_timeout(self):
        """Test that requests timeout properly."""
        with tempfile.TemporaryDirectory() as tmpdir:
            project_root = Path(tmpdir)
            (project_root / "package.json").write_text('{"name": "test"}')

            with patch.object(TsgoClient, "_find_server_command", return_value="tsgo"):
                client = TsgoClient(project_root)
                client.request_timeout = 0.01

                # Mock the process
                client.process = MagicMock()
                client.process.stdin = MagicMock()
                client._loop = asyncio.get_running_loop()

                with patch.object(client, "_send_message", new_callable=AsyncMock):
                    with pytest.raises(LSPRequestError) as exc_info:
                        await client.request("test/method", {})

                    assert exc_info.value.is_retryable is True
                    assert "timed out" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_request_timeout_cleans_up_pending(self):
        """Test that timed out requests are cleaned from pending."""
        with tempfile.TemporaryDirectory() as tmpdir:
            project_root = Path(tmpdir)
            (project_root / "package.json").write_text('{"name": "test"}')

            with patch.object(TsgoClient, "_find_server_command", return_value="tsgo"):
                client = TsgoClient(project_root)
                client.request_timeout = 0.01
                client.process = MagicMock()
                client.process.stdin = MagicMock()
                client._loop = asyncio.get_running_loop()

                with patch.object(client, "_send_message", new_callable=AsyncMock):
                    try:
                        await client.request("test/method", {})
                    except LSPRequestError:
                        pass

                    # Verify the pending request was cleaned up
                    assert 0 not in client.pending_requests

    @pytest.mark.asyncio
    async def test_request_cancellation_cleans_up_pending(self):
        """Test that cancelled requests are cleaned from pending."""
        with tempfile.TemporaryDirectory() as tmpdir:
            project_root = Path(tmpdir)
            (project_root / "package.json").write_text('{"name": "test"}')

            with patch.object(TsgoClient, "_find_server_command", return_value="tsgo"):
                client = TsgoClient(project_root)
                client.request_timeout = 60
                client.process = MagicMock()
                client.process.stdin = MagicMock()
                client._loop = asyncio.get_running_loop()

                with patch.object(client, "_send_message", new_callable=AsyncMock):
                    task = asyncio.create_task(client.request("test/method", {}))
                    await asyncio.sleep(0)

                    assert 0 in client.pending_requests

                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task

                    assert 0 not in client.pending_requests


class TestTsgoClientRestart:
    """Test suite for language server restart cleanup behavior."""

    @pytest.mark.asyncio
    async def test_restart_terminates_old_process_before_starting_new_process(self):
        """Test restart does not leave the previous server process alive."""
        with tempfile.TemporaryDirectory() as tmpdir:
            project_root = Path(tmpdir)
            (project_root / "package.json").write_text('{"name": "test"}')

            with patch.object(TsgoClient, "_find_server_command", return_value="tsgo"):
                client = TsgoClient(project_root)
                old_process = MagicMock()
                old_process.poll.return_value = None
                new_process = MagicMock()
                new_process.poll.return_value = None
                client.process = old_process
                client._initialized = True

                async def start_replacement() -> None:
                    assert old_process.terminate.called
                    client.process = new_process
                    client._shutting_down = False

                async def initialize_replacement() -> None:
                    client._initialized = True

                with (
                    patch.object(
                        client,
                        "_start_process",
                        side_effect=start_replacement,
                    ),
                    patch.object(
                        client,
                        "_initialize",
                        side_effect=initialize_replacement,
                    ),
                ):
                    restarted_process = await client.restart()

                assert restarted_process is new_process
                old_process.terminate.assert_called_once()
                old_process.wait.assert_called_once_with(timeout=5)
                assert client.is_initialized()
                await client._stop_watchdog_task()


class TestTsgoClientWorkspaceConfiguration:
    """Test suite for workspace configuration handling."""

    @pytest.mark.asyncio
    async def test_handle_workspace_configuration(self):
        """Test handling workspace/configuration requests."""
        with tempfile.TemporaryDirectory() as tmpdir:
            project_root = Path(tmpdir)
            (project_root / "package.json").write_text('{"name": "test"}')

            with patch.object(TsgoClient, "_find_server_command", return_value="tsgo"):
                client = TsgoClient(project_root)

                params = {
                    "items": [
                        {"section": "typescript"},
                        {"section": "javascript"},
                    ]
                }

                result = await client._handle_workspace_configuration(params)

                assert len(result) == 2
                assert "preferences" in result[0]  # TypeScript config
                assert "preferences" in result[1]  # JavaScript config

    @pytest.mark.asyncio
    async def test_workspace_configuration_with_custom_config(self):
        """Test workspace configuration with user overrides."""
        with tempfile.TemporaryDirectory() as tmpdir:
            project_root = Path(tmpdir)
            (project_root / "package.json").write_text('{"name": "test"}')

            custom_config = {
                "typescript": {"customKey": "customValue"}
            }

            with patch.object(TsgoClient, "_find_server_command", return_value="tsgo"):
                client = TsgoClient(project_root, config=custom_config)

                params = {"items": [{"section": "typescript"}]}

                result = await client._handle_workspace_configuration(params)

                # The config is merged (updated) with the base config
                assert result[0]["customKey"] == "customValue"
                assert "preferences" in result[0]  # Base preferences still there
