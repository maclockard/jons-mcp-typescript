"""Unit tests for tool result normalization."""

import tempfile
from pathlib import Path
from typing import Any

import pytest

from jons_mcp_typescript import server
from jons_mcp_typescript.exceptions import DocumentSyncError
from jons_mcp_typescript.tools import linting, unified
from jons_mcp_typescript.tools.intelligence import restart_server
from jons_mcp_typescript.tools.language import type_info_of_reference


class FakeDaemon:
    async def lint(
        self, filepath: str, content: str, fix: bool = False
    ) -> dict[str, Any]:
        return {
            "messages": [
                {"severity": "error", "message": "bad"},
                {"severity": "warning", "message": "heads up"},
            ],
            "fixed": False,
            "fixedContent": None,
        }

    async def check_formatting(self, filepath: str, content: str) -> dict[str, Any]:
        return {"isFormatted": True}


class Restartable:
    def __init__(self) -> None:
        self.restart_count = 0

    async def restart(self) -> None:
        self.restart_count += 1


class FakeLanguageServerLifecycle:
    instances: list["FakeLanguageServerLifecycle"] = []

    def __init__(self, project_root: Path) -> None:
        self.project_root = project_root
        self.shutdown_called = False
        FakeLanguageServerLifecycle.instances.append(self)

    def on_notification(self, method: str, handler: Any) -> None:
        return None

    async def start(self) -> None:
        return None

    async def shutdown(self) -> None:
        self.shutdown_called = True


class FailingDaemonLifecycle:
    def __init__(self, project_root: Path) -> None:
        self.project_root = project_root

    @classmethod
    def create(cls, project_root: Path) -> "FailingDaemonLifecycle":
        return cls(project_root)

    async def start(self) -> None:
        raise RuntimeError("daemon boom")

    async def shutdown(self) -> None:
        return None


class SuccessfulDaemonLifecycle:
    instances: list["SuccessfulDaemonLifecycle"] = []

    def __init__(self, project_root: Path) -> None:
        self.project_root = project_root
        self.start_called = False
        self.shutdown_called = False
        SuccessfulDaemonLifecycle.instances.append(self)

    @classmethod
    def create(cls, project_root: Path) -> "SuccessfulDaemonLifecycle":
        return cls(project_root)

    async def start(self) -> None:
        self.start_called = True

    async def shutdown(self) -> None:
        self.shutdown_called = True


class FakeTypeInfoClient:
    def __init__(self) -> None:
        self.documents: dict[str, str] = {}
        self.notifications: list[tuple[str, dict[str, Any]]] = []

    def is_initialized(self) -> bool:
        return True

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        self.notifications.append((method, params))
        if method == "textDocument/didOpen":
            text_document = params["textDocument"]
            self.documents[text_document["uri"]] = text_document["text"]
        elif method == "textDocument/didChange":
            uri = params["textDocument"]["uri"]
            self.documents[uri] = params["contentChanges"][0]["text"]

    async def request(self, method: str, params: dict[str, Any]) -> Any:
        if method == "textDocument/hover":
            return {
                "contents": {
                    "kind": "markdown",
                    "value": (
                        "```typescript\n"
                        "const user: { name: string; greet(): void; }\n"
                        "```\n"
                    ),
                }
            }
        if method == "textDocument/typeDefinition":
            return None
        if method == "textDocument/completion":
            return {
                "items": [
                    {"kind": 10, "label": "name", "detail": "string"},
                    {"kind": 2, "label": "greet", "detail": "() => void"},
                ]
            }
        raise AssertionError(f"unexpected request: {method}")


class FakeUnresolvedCompletionClient(FakeTypeInfoClient):
    """Fake server that only supplies member detail via completionItem/resolve.

    This is how tsgo behaves: `textDocument/completion` returns bare items and
    the type or signature arrives from `completionItem/resolve`.
    """

    DETAILS = {
        "name": "(property) name: string",
        "greet": "(method) greet(): void",
    }

    def __init__(self) -> None:
        super().__init__()
        self.resolved: list[str] = []

    async def request(self, method: str, params: dict[str, Any]) -> Any:
        if method == "textDocument/completion":
            return {
                "items": [
                    {"kind": 10, "label": "name", "data": {"position": 1}},
                    {"kind": 2, "label": "greet", "data": {"position": 1}},
                ]
            }
        if method == "completionItem/resolve":
            label = params["label"]
            self.resolved.append(label)
            return {**params, "detail": self.DETAILS[label]}
        return await super().request(method, params)


class FakeDiagnosticsClient:
    def __init__(self, response: Any) -> None:
        self.response = response
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def request(self, method: str, params: dict[str, Any]) -> Any:
        self.calls.append((method, params))
        return self.response


@pytest.fixture
def project_file():
    with tempfile.TemporaryDirectory() as project_tmp:
        project_root = Path(project_tmp)
        source_file = project_root / "src" / "main.ts"
        source_file.parent.mkdir()
        source_file.write_text("const value = 1;")
        server._project_root = project_root
        try:
            yield source_file
        finally:
            server._project_root = None


@pytest.mark.asyncio
async def test_lint_code_counts_string_severities(monkeypatch, project_file):
    monkeypatch.setattr(linting, "get_daemon", lambda: FakeDaemon())

    result = await linting.lint_code(str(project_file))

    assert result.errors == 1
    assert result.warnings == 1


@pytest.mark.asyncio
async def test_check_all_fails_on_eslint_error(monkeypatch, project_file):
    monkeypatch.setattr(unified, "get_daemon", lambda: FakeDaemon())

    result = await unified.check_all(str(project_file), include_typescript=False)

    result_dict = result.model_dump(exclude_none=True)
    assert result_dict["checks"]["eslint"]["passed"] is False
    assert result_dict["overallPassed"] is False


@pytest.mark.asyncio
async def test_restart_server_restarts_language_server_and_daemon(monkeypatch):
    fake_server = Restartable()
    fake_daemon = Restartable()
    server.language_server = fake_server  # type: ignore[assignment]
    server.document_states["file:///x.ts"] = server.DocumentState(
        version=1, content_hash="abc", is_open=True, open_count=1
    )
    try:
        monkeypatch.setattr(
            "jons_mcp_typescript.tools.intelligence.get_daemon",
            lambda: fake_daemon,
        )

        result = await restart_server()

        assert fake_server.restart_count == 1
        assert fake_daemon.restart_count == 1
        assert server.document_states == {}
        assert result == "TypeScript server and daemon restarted"
    finally:
        server.language_server = None
        server.document_states.clear()


@pytest.mark.asyncio
async def test_lifespan_shuts_down_language_server_when_daemon_start_fails(monkeypatch):
    with tempfile.TemporaryDirectory() as project_tmp:
        server._project_root = Path(project_tmp)
        FakeLanguageServerLifecycle.instances = []
        monkeypatch.setattr(server, "TsgoClient", FakeLanguageServerLifecycle)
        monkeypatch.setattr(server, "FormatterLinterDaemon", FailingDaemonLifecycle)
        try:
            with pytest.raises(RuntimeError, match="daemon boom"):
                async with server.lifespan(None):  # type: ignore[arg-type]
                    pass

            assert FakeLanguageServerLifecycle.instances[0].shutdown_called is True
        finally:
            server._project_root = None
            server.language_server = None
            server.daemon = None


@pytest.mark.asyncio
async def test_lifespan_starts_daemon_before_readiness(monkeypatch):
    with tempfile.TemporaryDirectory() as project_tmp:
        server._project_root = Path(project_tmp)
        FakeLanguageServerLifecycle.instances = []
        SuccessfulDaemonLifecycle.instances = []

        monkeypatch.setattr(server, "TsgoClient", FakeLanguageServerLifecycle)
        monkeypatch.setattr(server, "FormatterLinterDaemon", SuccessfulDaemonLifecycle)
        try:
            async with server.lifespan(None):  # type: ignore[arg-type]
                assert SuccessfulDaemonLifecycle.instances[0].start_called is True

            assert SuccessfulDaemonLifecycle.instances[0].shutdown_called is True
            assert FakeLanguageServerLifecycle.instances[0].shutdown_called is True
        finally:
            server._project_root = None
            server.language_server = None
            server.daemon = None


@pytest.mark.asyncio
async def test_open_file_raises_when_disk_sync_fails(tmp_path):
    missing_file = tmp_path / "missing.ts"

    with pytest.raises(DocumentSyncError, match="Failed to sync"):
        await server.open_file(
            FakeTypeInfoClient(),
            missing_file,
            missing_file.as_uri(),
        )


@pytest.mark.asyncio
async def test_open_file_reference_counts_overlapping_handles(tmp_path):
    source = tmp_path / "main.ts"
    source.write_text("const value = 1;\n", encoding="utf-8")
    uri = source.as_uri()
    client = FakeTypeInfoClient()
    server.document_states.clear()

    await server.open_file(client, source, uri)
    await server.open_file(client, source, uri)

    assert [method for method, _params in client.notifications] == [
        "textDocument/didOpen"
    ]
    assert server.document_states[uri].open_count == 2

    await server.close_file(client, uri)

    assert [method for method, _params in client.notifications] == [
        "textDocument/didOpen"
    ]
    assert server.document_states[uri].is_open is True
    assert server.document_states[uri].open_count == 1

    await server.close_file(client, uri)

    assert [method for method, _params in client.notifications] == [
        "textDocument/didOpen",
        "textDocument/didClose",
    ]
    assert server.document_states[uri].is_open is False
    assert server.document_states[uri].open_count == 0


@pytest.mark.asyncio
async def test_fetch_diagnostics_returns_items_from_full_report():
    client = FakeDiagnosticsClient(
        {
            "kind": "full",
            "items": [{"message": "boom", "severity": 1}],
        }
    )

    diagnostics = await server.fetch_diagnostics(
        client, "file:///project/src/main.ts"  # type: ignore[arg-type]
    )

    assert diagnostics == [{"message": "boom", "severity": 1}]
    assert client.calls == [
        (
            "textDocument/diagnostic",
            {"textDocument": {"uri": "file:///project/src/main.ts"}},
        )
    ]


@pytest.mark.asyncio
async def test_fetch_diagnostics_tolerates_reports_without_items():
    for response in ({"kind": "unchanged", "resultId": "1"}, None, []):
        client = FakeDiagnosticsClient(response)

        diagnostics = await server.fetch_diagnostics(
            client, "file:///project/src/main.ts"  # type: ignore[arg-type]
        )

        assert diagnostics == []


@pytest.mark.asyncio
async def test_type_info_uses_temporary_dot_completion():
    with tempfile.TemporaryDirectory() as project_tmp:
        project_root = Path(project_tmp)
        source_file = project_root / "src" / "main.ts"
        source_file.parent.mkdir()
        source_file.write_text(
            'const user = { name: "Ada", greet() {} };\nuser;\n',
            encoding="utf-8",
        )
        fake_client = FakeTypeInfoClient()
        server._project_root = project_root
        server.language_server = fake_client  # type: ignore[assignment]
        try:
            result = await type_info_of_reference("src/main.ts", line=2, character=2)

            result_dict = result.model_dump(exclude_none=True)
            assert result_dict["displayString"] == (
                "const user: { name: string; greet(): void; }"
            )
            assert result_dict["kind"] == "const"
            assert result_dict["fields"] == [{"name": "name", "type": "string"}]
            assert result_dict["methods"]["items"] == [
                {"name": "greet", "signature": "() => void"}
            ]
        finally:
            server._project_root = None
            server.language_server = None


@pytest.mark.asyncio
async def test_type_info_resolves_completion_items_missing_detail():
    with tempfile.TemporaryDirectory() as project_tmp:
        project_root = Path(project_tmp)
        source_file = project_root / "src" / "main.ts"
        source_file.parent.mkdir()
        source_file.write_text(
            'const user = { name: "Ada", greet() {} };\nuser;\n',
            encoding="utf-8",
        )
        fake_client = FakeUnresolvedCompletionClient()
        server._project_root = project_root
        server.language_server = fake_client  # type: ignore[assignment]
        try:
            result = await type_info_of_reference("src/main.ts", line=2, character=2)

            result_dict = result.model_dump(exclude_none=True)
            assert sorted(fake_client.resolved) == ["greet", "name"]
            assert result_dict["fields"] == [
                {"name": "name", "type": "(property) name: string"}
            ]
            assert result_dict["methods"]["items"] == [
                {"name": "greet", "signature": "(method) greet(): void"}
            ]
            # Resolution happens while the dotted content is still synced, so
            # the document is restored only after the resolves complete.
            changed_texts = [
                params["contentChanges"][0]["text"]
                for method, params in fake_client.notifications
                if method == "textDocument/didChange"
            ]
            assert changed_texts == [
                'const user = { name: "Ada", greet() {} };\nuser.;\n',
                'const user = { name: "Ada", greet() {} };\nuser;\n',
            ]
        finally:
            server._project_root = None
            server.language_server = None
