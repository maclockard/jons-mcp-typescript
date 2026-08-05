"""Public diagnostics and rename-preview tool behavior tests."""

import inspect
from pathlib import Path
from typing import Any, get_type_hints

import pytest

from jons_mcp_typescript.schemas import (
    DiagnosticsResult,
    RenamePreviewError,
    RenamePreviewResult,
)
from jons_mcp_typescript.tools import intelligence


class FakeIntelligenceClient:
    """Fake language server client for diagnostics and rename-preview tests."""

    def __init__(self) -> None:
        self.responses: list[Any] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def request(self, method: str, params: dict[str, Any]) -> Any:
        self.calls.append((method, params))
        response = self.responses.pop(0)
        if callable(response):
            response = response(method, params)
        if isinstance(response, Exception):
            raise response
        return response


def test_preview_rename_return_annotation_uses_public_models():
    rename_hints = get_type_hints(intelligence.preview_rename)
    diagnostics_hints = get_type_hints(intelligence.diagnostics)

    assert rename_hints["return"] == RenamePreviewResult | RenamePreviewError
    assert diagnostics_hints["return"] == DiagnosticsResult
    assert "scope" not in inspect.signature(intelligence.diagnostics).parameters


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch):
    fake = FakeIntelligenceClient()
    opened: list[str] = []
    closed: list[str] = []
    ensure_calls: list[str | None] = []

    async def ensure(file_path: str | None = None) -> FakeIntelligenceClient:
        ensure_calls.append(file_path)
        return fake

    async def open_file(client: FakeIntelligenceClient, path: Path, uri: str) -> None:
        opened.append(uri)

    async def close_file(client: FakeIntelligenceClient, uri: str) -> None:
        closed.append(uri)

    monkeypatch.setattr(intelligence, "ensure_language_server_ready", ensure)
    monkeypatch.setattr(intelligence, "open_file", open_file)
    monkeypatch.setattr(intelligence, "close_file", close_file)
    return fake, opened, closed, ensure_calls


@pytest.mark.asyncio
async def test_diagnostics_sorts_paginates_and_closes(
    tool_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    harness: tuple[FakeIntelligenceClient, list[str], list[str], list[str | None]],
):
    _fake, opened, closed, ensure_calls = harness

    async def fetch(client: FakeIntelligenceClient, uri: str) -> list[dict[str, Any]]:
        return [
            {
                "severity": 2,
                "range": {"start": {"line": 3, "character": 0}},
                "message": "warn",
            },
            {
                "severity": 1,
                "range": {"start": {"line": 1, "character": 0}},
                "message": "err",
            },
        ]

    monkeypatch.setattr(intelligence, "fetch_diagnostics", fetch)

    result = await intelligence.diagnostics("src/main.ts", limit=1, offset=0)

    result_dict = result.model_dump(exclude_none=True)
    assert result_dict["totalItems"] == 2
    assert result_dict["items"] == [
        {
            "severity": 1,
            "range": {"start": {"line": 2, "character": 1}},
            "message": "err",
            "offset": 0,
        }
    ]
    assert result_dict["hasMore"] is True
    assert ensure_calls == ["src/main.ts"]
    assert sorted(opened) == sorted(closed)


@pytest.mark.asyncio
async def test_diagnostics_closes_file_when_fetch_fails(
    tool_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    harness: tuple[FakeIntelligenceClient, list[str], list[str], list[str | None]],
):
    _fake, opened, closed, _ensure_calls = harness

    async def fetch(client: FakeIntelligenceClient, uri: str) -> list[dict[str, Any]]:
        raise RuntimeError("diagnostics failed")

    monkeypatch.setattr(intelligence, "fetch_diagnostics", fetch)

    with pytest.raises(RuntimeError, match="diagnostics failed"):
        await intelligence.diagnostics("src/main.ts")

    assert sorted(opened) == sorted(closed)


@pytest.mark.asyncio
async def test_preview_rename_returns_error_when_prepare_rename_rejects(
    tool_project: Path,
    harness: tuple[FakeIntelligenceClient, list[str], list[str], list[str | None]],
):
    fake, opened, closed, _ensure_calls = harness
    fake.responses = [None]

    result = await intelligence.preview_rename(
        "src/main.ts",
        line=1,
        character=7,
        new_name="renamed",
    )

    assert result == RenamePreviewError(error="Symbol cannot be renamed")
    assert [call[0] for call in fake.calls] == ["textDocument/prepareRename"]
    assert sorted(opened) == sorted(closed)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "edit",
    [
        {
            "changes": {
                "file:///project/src/main.ts": [
                    {
                        "range": {
                            "start": {"line": 0, "character": 6},
                            "end": {"line": 0, "character": 12},
                        },
                        "newText": "renamed",
                    }
                ]
            }
        },
        {
            "documentChanges": [
                {
                    "textDocument": {"uri": "file:///project/src/main.ts"},
                    "edits": [
                        {
                            "range": {
                                "start": {"line": 0, "character": 6},
                                "end": {"line": 0, "character": 12},
                            },
                            "newText": "renamed",
                        }
                    ],
                }
            ]
        },
    ],
)
async def test_preview_rename_normalizes_edit_shapes(
    tool_project: Path,
    harness: tuple[FakeIntelligenceClient, list[str], list[str], list[str | None]],
    edit: dict[str, Any],
):
    fake, opened, closed, _ensure_calls = harness
    fake.responses = [RuntimeError("unsupported"), edit]

    result = await intelligence.preview_rename(
        "src/main.ts",
        line=1,
        character=7,
        new_name="renamed",
    )

    assert isinstance(result, RenamePreviewResult)
    assert result.model_dump() == {
        "edits": [
            {
                "uri": "file:///project/src/main.ts",
                "range": {
                    "start": {"line": 1, "character": 7},
                    "end": {"line": 1, "character": 13},
                },
                "newText": "renamed",
            }
        ],
        "totalEdits": 1,
    }
    assert [call[0] for call in fake.calls] == [
        "textDocument/prepareRename",
        "textDocument/rename",
    ]
    assert sorted(opened) == sorted(closed)


@pytest.mark.parametrize(
    ("rename_result", "expected"),
    [
        (None, {"error": "Rename failed"}),
        ([], {"error": "Rename failed"}),
        ("bad", {"error": "Rename failed"}),
        ({"unexpected": []}, {"error": "Rename returned unsupported edit shape"}),
    ],
)
@pytest.mark.asyncio
async def test_preview_rename_normalizes_failed_results(
    tool_project: Path,
    harness: tuple[FakeIntelligenceClient, list[str], list[str], list[str | None]],
    rename_result: Any,
    expected: dict[str, Any],
):
    fake, opened, closed, _ensure_calls = harness
    fake.responses = [{"range": {}}, rename_result]

    result = await intelligence.preview_rename(
        "src/main.ts",
        line=1,
        character=7,
        new_name="renamed",
    )

    assert isinstance(result, RenamePreviewError)
    assert result.model_dump() == expected
    assert sorted(opened) == sorted(closed)
