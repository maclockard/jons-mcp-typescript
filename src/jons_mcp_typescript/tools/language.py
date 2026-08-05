"""Navigation and information tools for TypeScript development.

Navigation tools: definition, type_definition, implementation, references
Information tools: symbol_info, type_info_of_reference
"""

import asyncio
from typing import Any

from fastmcp import Context
from pydantic import ValidationError

from ..constants import DEFAULT_LIMIT, DEFAULT_OFFSET
from ..schemas import (
    DocumentSymbolsResult,
    NavigationResult,
    PublicLocation,
    PublicRange,
    ReferencesResult,
    SymbolInfoResult,
    TypeInfoResult,
)
from ..server import (
    close_file,
    ensure_language_server_ready,
    mcp,
    open_file,
    resolve_project_file,
    sync_open_file_content,
)
from ..utils import (
    apply_pagination,
    location_sort_key,
    lsp_result_to_public,
    public_position_to_lsp,
)


def _normalize_navigation_result(result: Any) -> NavigationResult:
    """Normalize LSP Location/LocationLink results for public tool responses."""
    if not result:
        return NavigationResult(items=[], totalItems=0)

    raw_items = result if isinstance(result, list) else [result]
    items: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, str]] = set()

    for raw_item in raw_items:
        item = _normalize_navigation_item(raw_item)
        if item is None:
            continue

        key = _navigation_item_key(item)
        if key in seen:
            continue
        seen.add(key)
        items.append(item)

    return NavigationResult.model_validate({"items": items, "totalItems": len(items)})


def _navigation_item_key(item: dict[str, Any]) -> tuple[str, str, str, str]:
    """Return a stable dedupe key for a normalized navigation item."""
    return (
        str(item.get("uri", "")),
        repr(item.get("range")),
        repr(item.get("fullRange")),
        repr(item.get("originRange")),
    )


def _normalize_navigation_item(raw_item: Any) -> dict[str, Any] | None:
    """Normalize one LSP Location or LocationLink item."""
    if not isinstance(raw_item, dict):
        return None

    target_uri = raw_item.get("targetUri")
    if isinstance(target_uri, str):
        target_range = raw_item.get("targetRange")
        selection_range = raw_item.get("targetSelectionRange") or target_range
        item: dict[str, Any] = {"uri": target_uri}
        if selection_range is not None:
            item["range"] = lsp_result_to_public(selection_range)
        if target_range is not None and target_range != selection_range:
            item["fullRange"] = lsp_result_to_public(target_range)
        origin_range = raw_item.get("originSelectionRange")
        if origin_range is not None:
            item["originRange"] = lsp_result_to_public(origin_range)
        return item

    uri = raw_item.get("uri")
    if isinstance(uri, str):
        item = {"uri": uri}
        range_obj = raw_item.get("range")
        if range_obj is not None:
            item["range"] = lsp_result_to_public(range_obj)
        return item

    return None


def _type_source_location(
    type_location: Any,
) -> PublicLocation | None:
    """Return a normalized public source location."""
    if not isinstance(type_location, dict):
        return None

    target_uri = type_location.get("targetUri") or type_location.get("uri")
    if not isinstance(target_uri, str):
        return None

    target_range = type_location.get("targetRange") or type_location.get("range")
    source_data: dict[str, Any] = {"uri": target_uri}
    if isinstance(target_range, dict):
        try:
            source_data["range"] = PublicRange.model_validate(
                lsp_result_to_public(target_range)
            )
        except ValidationError:
            pass

    return PublicLocation.model_validate(source_data)


@mcp.tool()
async def definition(
    file_path: str,
    line: int,
    character: int,
    ctx: Context | None = None,
) -> NavigationResult:
    """Jump to where a symbol is defined.

    Args:
        file_path: Path to the TypeScript/JavaScript file
        line: One-based line number, matching editor/Read output.
        character: One-based column on that line.

    Returns: NavigationResult with normalized target locations and one-based ranges.
    """
    project_file = resolve_project_file(file_path)
    client = await ensure_language_server_ready(file_path)
    file_uri = project_file.uri
    position = public_position_to_lsp(line, character)
    await open_file(client, project_file.path, file_uri)

    try:
        result = await client.request(
            "textDocument/definition",
            {
                "textDocument": {"uri": file_uri},
                "position": position,
            },
        )

        return _normalize_navigation_result(result)
    finally:
        await close_file(client, file_uri)


@mcp.tool()
async def type_definition(
    file_path: str,
    line: int,
    character: int,
    ctx: Context | None = None,
) -> NavigationResult:
    """Jump to the type definition of a symbol.

    Args:
        file_path: Path to the TypeScript/JavaScript file
        line: One-based line number, matching editor/Read output.
        character: One-based column on that line.

    Returns: NavigationResult with normalized target locations and one-based ranges.
    """
    project_file = resolve_project_file(file_path)
    client = await ensure_language_server_ready(file_path)
    file_uri = project_file.uri
    position = public_position_to_lsp(line, character)
    await open_file(client, project_file.path, file_uri)

    try:
        result = await client.request(
            "textDocument/typeDefinition",
            {
                "textDocument": {"uri": file_uri},
                "position": position,
            },
        )

        return _normalize_navigation_result(result)
    finally:
        await close_file(client, file_uri)


@mcp.tool()
async def implementation(
    file_path: str,
    line: int,
    character: int,
    ctx: Context | None = None,
) -> NavigationResult:
    """Find implementations of interfaces or abstract classes.

    Results come from the TypeScript project scope the language server has
    loaded for the probe file. In monorepos without a root solution tsconfig,
    this may not include implementations in sibling or downstream packages.

    Args:
        file_path: Path to the TypeScript/JavaScript file
        line: One-based line number, matching editor/Read output.
        character: One-based column on that line.

    Returns: NavigationResult with normalized target locations and one-based ranges.
    """
    project_file = resolve_project_file(file_path)
    client = await ensure_language_server_ready(file_path)
    file_uri = project_file.uri
    position = public_position_to_lsp(line, character)
    await open_file(client, project_file.path, file_uri)

    try:
        result = await client.request(
            "textDocument/implementation",
            {
                "textDocument": {"uri": file_uri},
                "position": position,
            },
        )

        return _normalize_navigation_result(result)
    finally:
        await close_file(client, file_uri)


@mcp.tool()
async def references(
    file_path: str,
    line: int,
    character: int,
    include_declaration: bool = True,
    limit: int = DEFAULT_LIMIT,
    offset: int = DEFAULT_OFFSET,
    ctx: Context | None = None,
) -> ReferencesResult:
    """Find all usages of a symbol.

    Results come from the TypeScript project scope the language server has
    loaded for the probe file. In monorepos without a root solution tsconfig,
    this may not include usages in sibling or downstream packages.

    Args:
        file_path: Path to the TypeScript/JavaScript file
        line: One-based line number, matching editor/Read output.
        character: One-based column on that line.
        include_declaration: Whether to include the symbol declaration in results
        limit: Maximum results to return
        offset: Number of results to skip

    Returns: ReferencesResult. Each item includes a file URI and one-based range.
        Results are limited to the TypeScript project scope the server can see.
    """
    project_file = resolve_project_file(file_path)
    client = await ensure_language_server_ready(file_path)
    file_uri = project_file.uri
    position = public_position_to_lsp(line, character)
    await open_file(client, project_file.path, file_uri)

    try:
        result = await client.request(
            "textDocument/references",
            {
                "textDocument": {"uri": file_uri},
                "position": position,
                "context": {"includeDeclaration": include_declaration},
            },
        )

        if not result:
            return ReferencesResult.model_validate(
                {
                    "items": [],
                    "totalItems": 0,
                    "offset": offset,
                    "limit": limit,
                    "hasMore": False,
                }
            )

        # Sort by location
        sorted_items = sorted(result, key=location_sort_key)

        # Apply pagination
        paginated, metadata = apply_pagination(sorted_items, offset, limit)
        return ReferencesResult.model_validate(
            {"items": lsp_result_to_public(paginated), **metadata}
        )
    finally:
        await close_file(client, file_uri)


# =============================================================================
# Symbol Tools
# =============================================================================


@mcp.tool()
async def document_symbols(
    file_path: str,
    limit: int = DEFAULT_LIMIT,
    offset: int = DEFAULT_OFFSET,
    ctx: Context | None = None,
) -> DocumentSymbolsResult:
    """List all symbols defined in a file.

    Args:
        file_path: Path to the TypeScript/JavaScript file
        limit: Maximum results to return
        offset: Number of results to skip

    Returns: DocumentSymbolsResult with symbol names, kinds, and one-based ranges.
    """
    project_file = resolve_project_file(file_path)
    client = await ensure_language_server_ready(file_path)
    file_uri = project_file.uri
    await open_file(client, project_file.path, file_uri)

    try:
        result = await client.request(
            "textDocument/documentSymbol",
            {"textDocument": {"uri": file_uri}},
        )

        if not result:
            return DocumentSymbolsResult(
                items=[],
                totalItems=0,
                offset=offset,
                limit=limit,
                hasMore=False,
            )

        # Flatten nested symbols if DocumentSymbol format (has children)
        def flatten_symbols(symbols: list, parent_name: str = "") -> list:
            flattened = []
            for symbol in symbols:
                flat_symbol = {
                    "name": symbol.get("name", ""),
                    "kind": symbol.get("kind", 0),
                    "range": symbol.get("range") or symbol.get("location", {}).get("range"),
                    "selectionRange": symbol.get("selectionRange"),
                }
                if parent_name:
                    flat_symbol["containerName"] = parent_name
                flattened.append(flat_symbol)

                # Recurse into children
                children = symbol.get("children", [])
                if children:
                    flattened.extend(flatten_symbols(children, symbol.get("name", "")))
            return flattened

        # Check if result contains DocumentSymbol (has children field)
        if result and isinstance(result, list) and "children" in result[0]:
            flat_result = flatten_symbols(result)
        else:
            flat_result = result

        # Sort by line, then character, then name
        def symbol_sort_key(symbol: dict) -> tuple:
            range_obj = symbol.get("range") or symbol.get("location", {}).get("range", {})
            start = range_obj.get("start", {})
            line = start.get("line", 0)
            char = start.get("character", 0)
            name = symbol.get("name", "")
            return (line, char, name.lower())

        sorted_items = sorted(flat_result, key=symbol_sort_key)

        # Apply pagination
        paginated, metadata = apply_pagination(sorted_items, offset, limit)
        return DocumentSymbolsResult.model_validate(
            {"items": lsp_result_to_public(paginated), **metadata}
        )
    finally:
        await close_file(client, file_uri)


# =============================================================================
# Information Tools
# =============================================================================


@mcp.tool()
async def symbol_info(
    file_path: str,
    line: int,
    character: int,
    ctx: Context | None = None,
) -> SymbolInfoResult:
    """Get type signature and docs for any symbol.

    Args:
        file_path: Path to the TypeScript/JavaScript file
        line: One-based line number, matching editor/Read output.
        character: One-based column on that line.

    Returns:
        SymbolInfoResult with content (type signature and docs) and one-based source range.
    """
    project_file = resolve_project_file(file_path)
    client = await ensure_language_server_ready(file_path)
    file_uri = project_file.uri
    position = public_position_to_lsp(line, character)
    await open_file(client, project_file.path, file_uri)

    try:
        result = await client.request(
            "textDocument/hover",
            {
                "textDocument": {"uri": file_uri},
                "position": position,
            },
        )

        if not result:
            return SymbolInfoResult(content=None, range=None)

        content = _hover_contents_to_text(result.get("contents", {}))

        return SymbolInfoResult.model_validate(
            {"content": content, "range": lsp_result_to_public(result.get("range"))}
        )
    finally:
        await close_file(client, file_uri)


@mcp.tool()
async def type_info_of_reference(
    file_path: str,
    line: int,
    character: int,
    limit: int = DEFAULT_LIMIT,
    offset: int = DEFAULT_OFFSET,
    include_documentation: bool = False,
    ctx: Context | None = None,
) -> TypeInfoResult:
    """Get TypeScript display info and accessible members for a value reference.

    For best results, call this on a reference/use of a value at the probe
    location, such as `user` in `user.name` or a standalone `user;`, not on the
    declaration name in `const user = ...`. Returned fields and methods are the
    members available on that reference at the probe location.

    Args:
        file_path: Path to the TypeScript/JavaScript file
        line: One-based line number, matching editor/Read output.
        character: One-based column on that line.
        limit: Maximum methods to return (fields always returned in full)
        offset: Offset for method pagination
        include_documentation: Include JSDoc for each member

    Returns:
        TypeInfoResult with:
        - displayString: TypeScript display string for the reference, such as
          `const user: User` or `(method) Foo.bar(a: string): void`
        - kind: Declaration kind derived from displayString, such as const,
          function, class, method, or property; null when it cannot be derived
        - fields: List of field definitions with name and type
        - methods: Paginated list of methods with signatures
        - sourceLocation: File URI and normalized one-based range for the type
          definition (if available)
    """
    project_file = resolve_project_file(file_path)
    client = await ensure_language_server_ready(file_path)
    file_uri = project_file.uri
    position = public_position_to_lsp(line, character)
    await open_file(client, project_file.path, file_uri)

    try:
        quickinfo = await _get_quickinfo(client, file_uri, position)

        type_def_result = await client.request(
            "textDocument/typeDefinition",
            {
                "textDocument": {"uri": file_uri},
                "position": position,
            },
        )

        source_location: PublicLocation | None = None
        fields: list[dict[str, Any]] = []
        methods: list[dict[str, Any]] = []

        if type_def_result:
            type_loc = (
                type_def_result[0]
                if isinstance(type_def_result, list)
                else type_def_result
            )
            source_location = _type_source_location(type_loc)

        # Get completions after temporarily inserting a dot after the identifier
        # at the requested position.
        completion_items = await _get_member_completion_items(
            client,
            file_uri,
            project_file.path.read_text(encoding="utf-8"),
            position["line"],
            position["character"],
        )

        if completion_items:
            for item in completion_items:
                kind = item.get("kind", 0)
                name = item.get("label", "")
                detail = item.get("detail", "")
                documentation = ""

                if include_documentation:
                    doc = item.get("documentation")
                    if doc:
                        if isinstance(doc, dict):
                            documentation = doc.get("value", "")
                        else:
                            documentation = str(doc)

                # LSP CompletionItemKind: 2 = Method, 3 = Function, 5 = Field, 6 = Variable
                # 10 = Property
                if kind in (2, 3):  # Method or Function
                    method_entry: dict[str, Any] = {"name": name, "signature": detail}
                    if include_documentation and documentation:
                        method_entry["documentation"] = documentation
                    # Avoid duplicates
                    if not any(m["name"] == name for m in methods):
                        methods.append(method_entry)
                elif kind in (5, 6, 10):  # Field, Variable, or Property
                    field_entry: dict[str, Any] = {"name": name, "type": detail}
                    if include_documentation and documentation:
                        field_entry["documentation"] = documentation
                    # Avoid duplicates
                    if not any(f["name"] == name for f in fields):
                        fields.append(field_entry)

        # Sort fields by name for consistent output
        fields.sort(key=lambda f: f.get("name", ""))

        # Sort methods by name before pagination
        methods.sort(key=lambda m: m.get("name", ""))

        # Paginate methods (fields are always returned in full)
        paginated_methods, method_metadata = apply_pagination(
            methods, offset, limit, add_offset_field=False
        )

        return TypeInfoResult.model_validate(
            {
                **quickinfo,
                "fields": fields,
                "methods": {"items": paginated_methods, **method_metadata},
                "sourceLocation": source_location,
            }
        )
    finally:
        await close_file(client, file_uri)


# Leading keywords in a hover display string that name the declaration kind.
# tsserver reports namespaces as "module", so that one is mapped rather than
# passed through.
_DECLARATION_KEYWORD_KINDS = {
    "const": "const",
    "let": "let",
    "var": "var",
    "function": "function",
    "class": "class",
    "interface": "interface",
    "type": "type",
    "enum": "enum",
    "namespace": "module",
    "module": "module",
    "import": "alias",
}


async def _get_quickinfo(
    client: Any,
    file_uri: str,
    position: dict[str, int],
) -> dict[str, str | None]:
    """Return TypeScript display fields for an LSP position.

    The native server has no raw tsserver tunnel, so the display string is the
    fenced code block of `textDocument/hover`, which carries the same text
    tsserver's quickinfo `displayString` does.
    """
    response = await client.request(
        "textDocument/hover",
        {"textDocument": {"uri": file_uri}, "position": position},
    )

    if not isinstance(response, dict):
        return {"displayString": "", "kind": None}

    display_string = _hover_display_string(response.get("contents"))
    return {
        "displayString": display_string,
        "kind": _display_string_kind(display_string),
    }


def _hover_display_string(contents: Any) -> str:
    """Return the fenced code block of hover contents, or the plain text."""
    text = _hover_contents_to_text(contents)
    if "```" not in text:
        return text.strip()

    lines = text.split("\n")
    block: list[str] = []
    in_block = False
    for line in lines:
        if line.startswith("```"):
            if in_block:
                break
            in_block = True
            continue
        if in_block:
            block.append(line)

    return "\n".join(block).strip()


def _display_string_kind(display_string: str) -> str | None:
    """Derive a tsserver-style kind from a TypeScript display string.

    Members are prefixed parenthetically by TypeScript itself, as in
    `(method) Foo.bar(): void`; declarations lead with their keyword.
    """
    stripped = display_string.lstrip()
    if stripped.startswith("("):
        parenthetical, _, _ = stripped[1:].partition(")")
        if parenthetical and "\n" not in parenthetical:
            return parenthetical
        return None

    first_word, _, _ = stripped.partition(" ")
    return _DECLARATION_KEYWORD_KINDS.get(first_word)


def _hover_contents_to_text(contents: Any) -> str:
    if isinstance(contents, dict):
        return str(contents.get("value", ""))
    if isinstance(contents, list):
        parts = []
        for item in contents:
            if isinstance(item, dict):
                value = item.get("value")
                if value:
                    parts.append(str(value))
            elif item is not None:
                parts.append(str(item))
        return "\n".join(parts)
    if contents is None:
        return ""
    return str(contents)


def _is_identifier_char(value: str) -> bool:
    return value.isalnum() or value in "_$"


def _member_completion_insertion(
    content: str, line: int, character: int
) -> tuple[int, int] | None:
    """Return (absolute insertion offset, completion character) for dot completion."""
    line_offsets = [0]
    for index, char in enumerate(content):
        if char == "\n":
            line_offsets.append(index + 1)

    if line < 0 or line >= len(line_offsets):
        return None

    line_start = line_offsets[line]
    newline_index = content.find("\n", line_start)
    line_end = len(content) if newline_index == -1 else newline_index
    line_text = content[line_start:line_end]
    char_index = min(max(character, 0), len(line_text))

    if char_index >= len(line_text) or not _is_identifier_char(line_text[char_index]):
        if char_index > 0 and _is_identifier_char(line_text[char_index - 1]):
            char_index -= 1
        else:
            return None

    identifier_end = char_index
    while (
        identifier_end < len(line_text)
        and _is_identifier_char(line_text[identifier_end])
    ):
        identifier_end += 1

    return line_start + identifier_end, identifier_end + 1


async def _get_member_completion_items(
    client: Any,
    file_uri: str,
    original_content: str,
    line: int,
    character: int,
) -> list[dict[str, Any]]:
    insertion = _member_completion_insertion(original_content, line, character)
    if insertion is None:
        return []

    insert_offset, completion_character = insertion
    temporary_content = (
        original_content[:insert_offset] + "." + original_content[insert_offset:]
    )

    try:
        await sync_open_file_content(client, file_uri, temporary_content)
        completions = await client.request(
            "textDocument/completion",
            {
                "textDocument": {"uri": file_uri},
                "position": {"line": line, "character": completion_character},
                "context": {"triggerKind": 2, "triggerCharacter": "."},
            },
        )

        if not completions:
            return []
        if isinstance(completions, dict):
            items = completions.get("items", [])
        else:
            items = completions
        items = [item for item in items if isinstance(item, dict)]

        # Resolution must happen while the dotted content is still synced,
        # because each item's resolve data refers to offsets in that content.
        return await _resolve_completion_items(client, items)
    finally:
        await sync_open_file_content(client, file_uri, original_content)


async def _resolve_completion_items(
    client: Any, items: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Fill in `detail`/`documentation` for completion items that lack them.

    The native server returns bare completion items and supplies member types
    and signatures only via completionItem/resolve.
    """
    unresolved = [index for index, item in enumerate(items) if not item.get("detail")]
    if not unresolved:
        return items

    resolved = await asyncio.gather(
        *(client.request("completionItem/resolve", items[index]) for index in unresolved),
        return_exceptions=True,
    )

    for index, result in zip(unresolved, resolved, strict=True):
        if isinstance(result, dict):
            items[index] = {**items[index], **result}

    return items
