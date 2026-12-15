"""Quart MCP Adapter implementation."""

from __future__ import annotations

import inspect
import re
from typing import Any, Callable
from urllib.parse import quote

from quart import Quart

from backend2mcp.core.auth import AuthContext, AuthProvider
from backend2mcp.core.exceptions import RouteIntrospectionError, ToolExecutionError
from backend2mcp.core.schema import converter_instance_schema, extract_schema_from_signature
from backend2mcp.core.simple import SimpleAdapter
from backend2mcp.core.tool import mcp_tool  # noqa: F401 (re-export)
from backend2mcp.core.tool import normalize_route_path
from backend2mcp.core.utils import normalize_result, prepare_execution_arguments, run_coroutine_sync

__all__ = ["MCPAdapter", "mcp_tool"]

_CONVERTER_ARG = re.compile(r"<(?:(?P<conv>[\w.]+(?:\([^>]*\))?):)?(?P<name>\w+)>")
_PLACEHOLDER = re.compile(r"<(?:[\w.]+(?:\([^>]*\))?:)?(?P<name>\w+)>")


def _fill_path(template: str, arguments: dict[str, Any]) -> str:
    def replace(match: re.Match[str]) -> str:
        name = match.group("name")
        if name in arguments:
            return quote(str(arguments[name]), safe="")
        return match.group(0)

    return _PLACEHOLDER.sub(replace, template)


class MCPAdapter(SimpleAdapter):
    """Expose a Quart application as MCP tools."""

    framework_name = "quart"

    def __init__(
        self,
        app: Quart | None = None,
        auth_provider: AuthProvider | None = None,
        server_name: str | None = None,
    ):
        super().__init__(
            app=app,
            auth_provider=auth_provider,
            server_name=server_name or "backend2mcp-quart",
        )
        self._rule_cache: tuple[int, dict[Any, list[Any]]] | None = None

    def get_app(self) -> Quart:
        app = super().get_app()
        if not isinstance(app, Quart):
            raise RouteIntrospectionError(f"Expected a Quart app, got {type(app)}")
        return app

    def get_routes(self) -> list[tuple[str, str, Callable[..., Any], Any]]:
        app = self.get_app()
        routes: list[tuple[str, str, Callable[..., Any], Any]] = []
        for rule in app.url_map.iter_rules():
            endpoint = getattr(rule, "endpoint", None)
            if endpoint in (None, "static"):
                continue
            view_func = app.view_functions.get(endpoint)
            if view_func is None:
                continue
            methods = set(rule.methods or ())
            methods.difference_update(("HEAD", "OPTIONS"))
            for method in sorted(methods):
                routes.append(
                    (normalize_route_path(_CONVERTER_ARG.sub(r"<\g<name>>", rule.rule)),
                     method.upper(), view_func, rule)
                )
        return routes

    def _extract_input_schema(
        self, handler: Callable[..., Any], path: str = "", config: Any = None
    ) -> dict[str, Any]:
        path_params: dict[str, dict[str, Any]] = {}
        converters = getattr(config, "_converters", None) or {}
        for name, converter in converters.items():
            path_params[name] = converter_instance_schema(converter)
        if not path_params:
            for name in re.findall(r"<(?P<name>\w+)>", path):
                path_params[name] = {"type": "string"}
        return extract_schema_from_signature(handler, path_params=path_params or None)

    def _find_rule(self, handler: Callable[..., Any], arguments: dict[str, Any]) -> Any:
        app = self.get_app()
        cache_key = len(app.view_functions)
        cache = self._rule_cache
        if cache is None or cache[0] != cache_key:
            by_handler: dict[Any, list[Any]] = {}
            for rule in app.url_map.iter_rules():
                endpoint = getattr(rule, "endpoint", None)
                view_func = app.view_functions.get(endpoint) if isinstance(endpoint, str) else None
                if view_func is not None:
                    by_handler.setdefault(view_func, []).append(rule)
            cache = (cache_key, by_handler)
            self._rule_cache = cache
        for rule in cache[1].get(handler, ()):
            if set(getattr(rule, "arguments", ()) or ()) <= set(arguments):
                return rule
        return None

    def execute_tool(
        self,
        handler: Callable[..., Any],
        arguments: dict[str, Any],
        auth_context: AuthContext | None = None,
        http_method: str | None = None,
        route_path: str | None = None,
    ) -> Any:
        try:
            app = self.get_app()
            exec_args = prepare_execution_arguments(handler, arguments, auth_context)
            method = (http_method or "GET").upper()
            template = route_path
            if template is None:
                rule = self._find_rule(handler, arguments)
                if rule is not None:
                    template = _CONVERTER_ARG.sub(r"<\g<name>>", rule.rule)
                    methods = (getattr(rule, "methods", None) or set()) - {"HEAD", "OPTIONS"}
                    if method not in methods and methods:
                        method = sorted(methods)[0]
            path = _fill_path(template, arguments) if template else "/"
            headers = {
                str(key): str(value)
                for key, value in (auth_context.headers if auth_context else {}).items()
            }
            body = dict(arguments) if method not in ("GET", "HEAD", "DELETE") else None

            async def _run() -> Any:
                async with app.app_context():
                    async with app.test_request_context(
                        path, method=method, json=body, headers=headers
                    ):
                        result = handler(**exec_args)
                        if inspect.isawaitable(result):
                            result = await result
                        return result

            return normalize_result(run_coroutine_sync(_run()))
        except Exception as exc:
            raise ToolExecutionError(f"Failed to execute tool: {exc}") from exc
