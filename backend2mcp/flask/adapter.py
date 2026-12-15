"""Flask MCP Adapter implementation."""

from __future__ import annotations

import inspect
import re
from typing import Any, Callable
from urllib.parse import quote

from flask import Flask
from werkzeug.routing import Rule

from backend2mcp.core.adapter import BaseAdapter, ToolInfo
from backend2mcp.core.auth import AuthContext, AuthProvider
from backend2mcp.core.exceptions import RouteIntrospectionError, ToolExecutionError
from backend2mcp.core.schema import (
    converter_instance_schema,
    extract_schema_from_signature,
    route_to_description,
)
from backend2mcp.core.tool import build_tool_name, mcp_tool  # noqa: F401 (re-export)

__all__ = ["MCPAdapter", "mcp_tool"]
from backend2mcp.core.utils import (
    is_coroutine_handler,
    normalize_result,
    prepare_execution_arguments,
    run_coroutine_sync,
)

_CONVERTER_ARG = re.compile(r"<(?:(?P<conv>[\w.]+(?:\([^>]*\))?):)?(?P<name>\w+)>")


def _normalize_flask_path(rule: str) -> str:
    """Strip Werkzeug converter names: ``/users/<int:id>`` -> ``/users/<id>``."""
    return _CONVERTER_ARG.sub(r"<\g<name>>", rule)


def _converter_json_type(converter: Any) -> str:
    return str(converter_instance_schema(converter)["type"])


_PLACEHOLDER = re.compile(r"<(?:[\w.]+(?:\([^>]*\))?:)?(?P<name>\w+)>")


def _fill_path(template: str, arguments: dict[str, Any]) -> str:
    def replace(match: re.Match[str]) -> str:
        name = match.group("name")
        if name in arguments:
            return quote(str(arguments[name]), safe="")
        return match.group(0)

    return _PLACEHOLDER.sub(replace, template)


class MCPAdapter(BaseAdapter):
    """Expose a Flask application as MCP tools."""

    def __init__(
        self,
        app: Flask | None = None,
        auth_provider: AuthProvider | None = None,
        server_name: str | None = None,
    ):
        super().__init__(
            auth_provider=auth_provider,
            server_name=server_name or "backend2mcp-flask",
        )
        self._app = app
        self._rule_cache: tuple[int, dict[Any, list[Any]]] | None = None

    def get_app(self) -> Flask:
        if self._app is None:
            raise RouteIntrospectionError("No Flask app provided")
        return self._app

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
                    (_normalize_flask_path(rule.rule), method.upper(), view_func, rule)
                )
        return routes

    def introspect_route(
        self, path: str, method: str, handler: Callable[..., Any], config: Any
    ) -> ToolInfo:
        if not isinstance(config, Rule):
            raise RouteIntrospectionError(f"Invalid route config type: {type(config)}")

        decorator = getattr(handler, "__mcp_tool__", None) or {}
        schema = decorator.get("input_schema")
        if not schema:
            schema = self._extract_input_schema(handler, config)

        return ToolInfo(
            name=decorator.get("name") or self.build_tool_name(method, path),
            description=decorator.get("description") or route_to_description(method, path),
            route_path=path,
            http_method=method,
            handler=handler,
            input_schema=schema,
            hidden=bool(decorator.get("hidden", False)),
            required_permissions=list(decorator.get("required_permissions") or []),
            tags=list(decorator.get("tags") or []),
        )

    def _extract_input_schema(
        self, handler: Callable[..., Any], route: Rule
    ) -> dict[str, Any]:
        path_params: dict[str, dict[str, Any]] = {}
        converters = getattr(route, "_converters", {}) or {}
        for name in getattr(route, "arguments", ()) or converters.keys():
            converter = converters.get(name)
            path_params[name] = {
                "type": _converter_json_type(converter) if converter is not None else "string"
            }
        return extract_schema_from_signature(handler, path_params=path_params)

    def build_tool_name(self, http_method: str, path: str) -> str:
        return build_tool_name(http_method, path)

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
            headers = {
                str(key): str(value)
                for key, value in (auth_context.headers if auth_context else {}).items()
            }
            method = (http_method or "GET").upper()
            template = route_path
            if template is None:
                # Cache endpoint -> candidate rules; rebuilt when the
                # app's view-function count changes.
                cache_key = len(app.view_functions)
                cache = self._rule_cache
                if cache is None or cache[0] != cache_key:
                    by_handler: dict[Any, list[Any]] = {}
                    for rule in app.url_map.iter_rules():
                        endpoint = getattr(rule, "endpoint", None)
                        view_func = (
                            app.view_functions.get(endpoint) if isinstance(endpoint, str) else None
                        )
                        if view_func is not None:
                            by_handler.setdefault(view_func, []).append(rule)
                    cache = (cache_key, by_handler)
                    self._rule_cache = cache
                for rule in cache[1].get(handler, ()):
                    if set(getattr(rule, "arguments", ()) or ()) <= set(arguments):
                        template = _normalize_flask_path(rule.rule)
                        methods = (getattr(rule, "methods", None) or set()) - {
                            "HEAD",
                            "OPTIONS",
                        }
                        if method not in methods and methods:
                            method = sorted(methods)[0]
                        break
            path = _fill_path(template, arguments) if template else "/"
            is_body_method = method not in ("GET", "HEAD", "DELETE")
            scalar_args = {
                key: value
                for key, value in arguments.items()
                if isinstance(value, (str, int, float, bool)) or value is None
            }
            with app.app_context():
                with app.test_request_context(
                    path,
                    method=method,
                    json=dict(arguments) if is_body_method else None,
                    query_string=dict(scalar_args) if not is_body_method else None,
                    headers=headers,
                ):
                    if is_coroutine_handler(handler):
                        result = run_coroutine_sync(handler(**exec_args))
                    else:
                        result = handler(**exec_args)
                        if inspect.isawaitable(result):
                            result = run_coroutine_sync(result)
            return normalize_result(result)
        except Exception as exc:
            raise ToolExecutionError(f"Failed to execute tool: {exc}") from exc
