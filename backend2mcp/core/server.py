"""MCP Server implementation using the official SDK.

The low-level ``Server`` API changed in MCP Python SDK 2.0: the
``@server.list_tools()`` / ``@server.call_tool()`` decorators were replaced by
``on_list_tools=`` / ``on_call_tool=`` constructor parameters whose handlers
take ``(ctx, params)`` and return fully-built result objects.  Both shapes are
supported here so backend2mcp runs with mcp 1.x and 2.x without a hard pin.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from typing import Any

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool as MCPTool

from backend2mcp.core.adapter import BaseAdapter, ToolInfo
from backend2mcp.core.utils import serialize_result

# v2 removed the decorator methods from the low-level Server class.
_MCP_SDK_V2 = not hasattr(Server, "list_tools")

logger = logging.getLogger(__name__)

# Reserved argument keys an MCP client may use to present credentials.
# They are stripped before the handler is invoked and never appear in
# any tool's input schema.
AUTH_TOKEN_ARG = "_auth_token"
AUTH_API_KEY_ARG = "_api_key"
AUTH_HEADERS_ARG = "_auth_headers"


class MCPServer:
    """Coordinate a framework adapter with the MCP stdio transport."""

    def __init__(
        self,
        adapter: BaseAdapter,
        name: str = "backend2mcp",
        cache_tools: bool = True,
    ):
        self.adapter = adapter
        self.name = name
        self.cache_tools = cache_tools
        self._tool_cache: list[ToolInfo] | None = None
        self._tool_by_name: dict[str, ToolInfo] = {}
        # Whether the adapter's execute_tool accepts route-context kwargs;
        # computed once instead of inspect.signature() on every call.
        try:
            _params = inspect.signature(adapter.execute_tool).parameters
            self._adapter_accepts_context = "http_method" in _params or any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in _params.values()
            )
        except (TypeError, ValueError):
            self._adapter_accepts_context = False
        if _MCP_SDK_V2:
            # SDK >= 2.0: handlers are constructor parameters.  The
            # constructor is routed through an ``Any`` alias because the
            # 1.x ``Server.__init__`` does not declare these keywords
            # (and vice versa) — the installed SDK is selected above.
            server_factory: Any = Server
            self._server = server_factory(
                name,
                on_list_tools=self._list_tools_v2,
                on_call_tool=self._call_tool_v2,
            )
        else:
            # SDK 1.x: handlers are registered through decorators.
            self._server = Server(name)
            self._setup_handlers_v1()

    def refresh_tools(self) -> None:
        """Discard cached tool metadata so routes are re-introspected."""
        self._tool_cache = None
        self._tool_by_name = {}

    def _get_tool_infos(self) -> list[ToolInfo]:
        """Introspect all routes, de-duplicating tool names."""
        if self.cache_tools and self._tool_cache is not None:
            return self._tool_cache

        infos: list[ToolInfo] = []
        seen: dict[str, ToolInfo] = {}
        for path, method, handler, config in self.adapter.get_routes():
            try:
                info = self.adapter.introspect_route(path, method, handler, config)
            except Exception as exc:
                # A single malformed route must not take down the whole server.
                logger.warning(
                    "Skipping route %s %s: introspection failed: %s", method, path, exc
                )
                continue
            if info.name in seen:
                # Distinct routes can map to the same tool name (e.g.
                # GET /users/{id} and GET /admin/users/{id} both become
                # ``get_by_id``).  Keep both, disambiguated, instead of
                # silently dropping one of them.
                base_name = info.name
                counter = 2
                while info.name in seen:
                    info.name = f"{base_name}_{counter}"
                    counter += 1
                logger.warning(
                    "Tool name collision: %s %s also maps to %r; exposed as %r",
                    method,
                    path,
                    base_name,
                    info.name,
                )
            seen[info.name] = info
            infos.append(info)

        self._tool_by_name = {info.name: info for info in infos if not info.hidden}
        if self.cache_tools:
            self._tool_cache = infos
        return infos

    def _build_tools(self) -> list[MCPTool]:
        """Build the MCP tool definitions for all visible routes."""
        return [MCPTool(**info.to_mcp_tool()) for info in self._get_tool_infos() if not info.hidden]

    @staticmethod
    def _error_result(message: str) -> CallToolResult:
        # ``isError`` is the wire key in both SDK majors; validate from a dict
        # so the constructor keyword rename in v2 does not matter here.
        return CallToolResult.model_validate(
            {"content": [TextContent(type="text", text=message)], "isError": True}
        )

    @staticmethod
    def _split_auth_arguments(
        arguments: dict[str, Any] | None,
    ) -> tuple[dict[str, Any], dict[str, str]]:
        """Split reserved credential arguments out of the tool arguments.

        MCP has no HTTP request to carry headers, so clients present
        credentials as reserved arguments: ``_auth_token`` (sent as a
        Bearer token), ``_api_key``, or ``_auth_headers`` (a raw header
        mapping).  Returns ``(handler_arguments, headers)``.
        """
        args = dict(arguments or {})
        headers: dict[str, str] = {}
        token = args.pop(AUTH_TOKEN_ARG, None)
        if isinstance(token, str) and token:
            headers["Authorization"] = token if " " in token else f"Bearer {token}"
        api_key = args.pop(AUTH_API_KEY_ARG, None)
        if isinstance(api_key, str) and api_key:
            headers["X-API-Key"] = api_key
        raw_headers = args.pop(AUTH_HEADERS_ARG, None)
        if isinstance(raw_headers, dict):
            for key, value in raw_headers.items():
                headers[str(key)] = str(value)
        return args, headers

    def _execute_tool(self, info: ToolInfo, arguments: dict[str, Any], auth_context: Any) -> Any:
        """Call the adapter, passing route context only if it accepts it."""
        execute = self.adapter.execute_tool
        if self._adapter_accepts_context:
            return execute(
                info.handler,
                arguments,
                auth_context,
                http_method=info.http_method,
                route_path=info.route_path,
            )
        return execute(info.handler, arguments, auth_context)

    async def _dispatch_call(
        self,
        name: str,
        arguments: dict[str, Any] | None,
        auth_headers: dict[str, Any] | None = None,
    ) -> CallToolResult:
        """Resolve, authorize and execute a tool call (shared by both SDKs)."""
        self._get_tool_infos()  # populates _tool_by_name (cached when enabled)
        info = self._tool_by_name.get(name)
        if info is None:
            return self._error_result(f"Tool not found: {name}")

        handler_arguments, argument_headers = self._split_auth_arguments(arguments)
        headers: dict[str, str] = {}
        for source in (auth_headers or {}, argument_headers):
            for key, value in source.items():
                headers[str(key)] = str(value)
        auth_context = self.adapter.get_auth_context({"headers": headers} if headers else None)
        if info.required_permissions and not self.adapter.auth_provider.validate_request(
            auth_context, info.required_permissions
        ):
            return self._error_result(
                f"Permission denied for tool '{name}'. "
                f"Required: {', '.join(info.required_permissions)}"
            )

        try:
            # Off-load synchronous/blocking handlers so the MCP event loop
            # stays responsive; async handlers still work because
            # adapters use ``run_coroutine_sync`` internally.
            result = await asyncio.to_thread(
                self._execute_tool,
                info,
                handler_arguments,
                auth_context,
            )
            return CallToolResult(content=[TextContent(type="text", text=serialize_result(result))])
        except Exception as exc:
            return self._error_result(f"Error executing tool '{name}': {exc}")

    # -- MCP SDK 1.x: decorator-based handlers -------------------------------

    def _setup_handlers_v1(self) -> None:
        # SDK 1.x decorator registration, accessed via Any because the
        # decorators do not exist on the SDK 2.x Server type.
        list_tools_decorator: Any = self._server.list_tools
        call_tool_decorator: Any = self._server.call_tool

        @list_tools_decorator()  # type: ignore[untyped-decorator]
        async def list_tools() -> list[MCPTool]:
            """Return all visible tools derived from the adapter's routes."""
            return self._build_tools()

        @call_tool_decorator()  # type: ignore[untyped-decorator]
        async def call_tool(name: str, arguments: dict[str, Any]) -> Any:
            """Execute a tool by name and return MCP content blocks.

            Return bare content blocks rather than a CallToolResult: early mcp
            1.x decorators wrap the return value unconditionally, while later
            ones pass a CallToolResult through. Raise on errors so every v1
            decorator builds the isError result itself.
            """
            result = await self._dispatch_call(name, arguments)
            if result.model_dump(by_alias=True).get("isError"):
                first = result.content[0] if result.content else None
                text_obj = getattr(first, "text", None)
                text = text_obj if isinstance(text_obj, str) else "tool execution failed"
                raise RuntimeError(text)
            return result.content

    # -- MCP SDK 2.x: constructor-based handlers -----------------------------

    async def _list_tools_v2(self, ctx: Any, params: Any) -> ListToolsResult:
        """Return all visible tools derived from the adapter's routes."""
        return ListToolsResult(tools=self._build_tools())

    async def _call_tool_v2(self, ctx: Any, params: Any) -> CallToolResult:
        """Execute a tool by name and return MCP content blocks."""
        # SDK 2.x carries request metadata (``_meta``/``meta``); clients may
        # present credentials there as ``authorization``/``x-api-key``.
        meta = getattr(params, "meta", None)
        if meta is None:
            meta = getattr(params, "_meta", None)
        auth_headers = dict(meta) if isinstance(meta, dict) else None
        return await self._dispatch_call(params.name, params.arguments or {}, auth_headers)

    async def run(self) -> None:
        """Run the MCP server using stdio transport."""
        async with stdio_server() as (read_stream, write_stream):
            await self._server.run(
                read_stream,
                write_stream,
                self._server.create_initialization_options(),
            )

    def run_sync(self) -> None:
        """Run the server synchronously (blocking)."""
        asyncio.run(self.run())
