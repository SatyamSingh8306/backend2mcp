"""Django MCP Adapter implementation."""

from __future__ import annotations

import importlib
import inspect
import re
from typing import Any, Callable

from django.conf import settings
from django.urls import URLPattern, URLResolver, get_resolver

from backend2mcp.core.adapter import BaseAdapter, ToolInfo
from backend2mcp.core.auth import AuthContext, AuthProvider
from backend2mcp.core.exceptions import RouteIntrospectionError, ToolExecutionError
from backend2mcp.core.schema import (
    converter_instance_schema,
    extract_schema_from_signature,
    route_to_description,
    schema_from_path,
)
from backend2mcp.core.tool import build_tool_name, mcp_tool  # noqa: F401 (re-export)

__all__ = ["MCPAdapter", "mcp_tool"]
from backend2mcp.core.utils import (
    is_coroutine_handler,
    normalize_result,
    prepare_execution_arguments,
    run_coroutine_sync,
)

_HTTP_METHODS = ("get", "post", "put", "patch", "delete")
_CONVERTER = re.compile(r"<(?:(?P<conv>\w+):)?(?P<name>\w+)>")
_NAMED_GROUP = re.compile(r"\(\?P<(?P<name>\w+)>(?P<regex>[^()]*(?:\([^()]*\)[^()]*)*)\)")
_UNNAMED_GROUP = re.compile(r"\((?:[^()]*|\([^()]*\))*\)")


def _regex_converter_schema(regex: str) -> dict[str, Any]:
    """Infer a schema from a ``re_path`` named-group regex."""
    if r"\d" in regex or "[0-9]" in regex:
        return {"type": "integer"}
    if "0-9a-fA-F" in regex or "uuid" in regex.lower():
        return {"type": "string", "format": "uuid"}
    if r"[\w-]" in regex or r"[\w]" in regex or "slug" in regex.lower():
        return {"type": "string"}
    return {"type": "string"}


def _normalize_django_path(pattern: Any) -> str:
    """Normalise a Django route pattern to ``/users/<id>/`` style.

    Handles both ``path()`` converter patterns and ``re_path()`` regex
    patterns (named groups become ``<name>``; unnamed groups — which
    Django passes positionally and cannot be addressed by name — are
    dropped from the path rather than mangled into the tool name).
    """
    text = str(pattern)
    if "(?P<" in text or text.startswith("^") or text.endswith("$"):
        text = _NAMED_GROUP.sub(r"<\g<name>>", text)
        text = _UNNAMED_GROUP.sub("", text)
        text = text.replace("^", "").replace("$", "")
        text = re.sub(r"/{2,}", "/", text)
    else:
        text = _CONVERTER.sub(r"<\g<name>>", text)
    return "/" + text.strip("/") + ("/" if text.endswith("/") else "")


def _pattern_converters(pattern: Any) -> dict[str, dict[str, Any]]:
    """Converter schemas declared by a single Django pattern fragment."""
    converters: dict[str, dict[str, Any]] = {}
    raw = getattr(pattern, "converters", {}) or {}
    for name, converter in raw.items():
        converters[name] = converter_instance_schema(converter)
    text = str(pattern)
    for match in _NAMED_GROUP.finditer(text):
        converters.setdefault(match.group("name"), _regex_converter_schema(match.group("regex")))
    return converters


class MCPAdapter(BaseAdapter):
    """Expose Django URL patterns as MCP tools."""

    def __init__(
        self,
        urls: list[URLPattern] | None = None,
        app_name: str = "app",
        auth_provider: AuthProvider | None = None,
        server_name: str | None = None,
    ):
        super().__init__(
            auth_provider=auth_provider,
            server_name=server_name or "backend2mcp-django",
        )
        self._urls = urls
        self._app_name = app_name
        # Full (prefix-accumulated) path + converter schemas per pattern,
        # populated by _flatten_patterns.
        self._pattern_paths: dict[int, str] = {}
        self._pattern_converters: dict[int, dict[str, dict[str, Any]]] = {}

    def get_app(self) -> Any:
        """Django has no single app object; return the URL resolver."""
        return get_resolver()

    def get_url_patterns(self) -> list[URLPattern]:
        urls = self._urls
        if urls is None:
            try:
                if settings.configured and hasattr(settings, "ROOT_URLCONF"):
                    root_urls = importlib.import_module(settings.ROOT_URLCONF)
                    urls = getattr(root_urls, "urlpatterns", [])
            except Exception:
                urls = []
        if urls is None:
            return []
        return self._flatten_patterns(urls)

    def _flatten_patterns(
        self,
        patterns: list[Any],
        prefix: str = "",
        prefix_converters: dict[str, dict[str, Any]] | None = None,
    ) -> list[URLPattern]:
        """Flatten nested ``include()`` resolvers, accumulating prefixes.

        A resolver's own pattern (e.g. ``api/v1/`` from ``include``) and
        its converters (e.g. ``<int:version>/``) are prepended to every
        child pattern instead of being discarded.
        """
        result: list[URLPattern] = []
        inherited = dict(prefix_converters or {})
        for pattern in patterns:
            if isinstance(pattern, URLResolver):
                child_prefix = prefix + str(pattern.pattern)
                child_converters = {**inherited, **_pattern_converters(pattern.pattern)}
                result.extend(
                    self._flatten_patterns(pattern.url_patterns, child_prefix, child_converters)
                )
            elif isinstance(pattern, URLPattern):
                self._pattern_paths[id(pattern)] = _normalize_django_path(
                    prefix + str(pattern.pattern)
                )
                self._pattern_converters[id(pattern)] = {
                    **inherited,
                    **_pattern_converters(pattern.pattern),
                }
                result.append(pattern)
        return result

    def get_routes(self) -> list[tuple[str, str, Callable[..., Any], Any]]:
        routes: list[tuple[str, str, Callable[..., Any], Any]] = []
        for pattern in self.get_url_patterns():
            try:
                view = pattern.callback
                if view is None:
                    continue
                path = self._pattern_paths.get(id(pattern)) or _normalize_django_path(
                    pattern.pattern
                )

                view_class = getattr(view, "view_class", None)
                if view_class is not None and inspect.isclass(view_class):
                    # Class-based views: one tool per implemented HTTP method.
                    # Honour ``as_view(**initkwargs)`` — a bare
                    # ``view_class()`` would silently drop them (DRF's
                    # queryset/serializer_class, generic-view attrs, ...).
                    initkwargs = (
                        getattr(view, "view_initkwargs", None)
                        or getattr(view, "initkwargs", None)
                        or {}
                    )
                    try:
                        instance = view_class(**initkwargs)
                    except TypeError:
                        instance = view_class()
                        for key, value in initkwargs.items():
                            try:
                                setattr(instance, key, value)
                            except Exception:
                                pass
                    for method_name in _HTTP_METHODS:
                        method_func = getattr(instance, method_name, None)
                        if callable(method_func):
                            routes.append(
                                (path, method_name.upper(), method_func, pattern)
                            )
                    continue

                if inspect.isclass(view):
                    for method_name in _HTTP_METHODS:
                        method_func = getattr(view, method_name, None)
                        if callable(method_func):
                            routes.append((path, method_name.upper(), method_func, pattern))
                    continue

                method = getattr(pattern, "method", None) or "GET"
                routes.append((path, method.upper(), view, pattern))
            except Exception:
                continue
        return routes

    def introspect_route(
        self, path: str, method: str, handler: Callable[..., Any], config: Any
    ) -> ToolInfo:
        if not isinstance(config, URLPattern):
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
        self, handler: Callable[..., Any], route: URLPattern
    ) -> dict[str, Any]:
        # Converter schemas accumulated across include() prefixes, then
        # any names only visible in the full path (re_path groups).
        path_params: dict[str, dict[str, Any]] = dict(
            self._pattern_converters.get(id(route), {})
        )
        full_path = self._pattern_paths.get(id(route), "")
        for name, schema in schema_from_path(full_path).items():
            path_params.setdefault(name, schema)
        if not path_params:
            for name, converter in (getattr(route.pattern, "converters", {}) or {}).items():
                path_params[name] = converter_instance_schema(converter)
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
            exec_args = prepare_execution_arguments(handler, arguments, auth_context)
            if is_coroutine_handler(handler):
                result = run_coroutine_sync(handler(**exec_args))
            else:
                result = handler(**exec_args)
                if inspect.isawaitable(result):
                    result = run_coroutine_sync(result)
            return normalize_result(result)
        except Exception as exc:
            raise ToolExecutionError(f"Failed to execute tool: {exc}") from exc
