"""Bottle MCP Adapter implementation."""

from __future__ import annotations

from typing import Any, Callable

from bottle import Bottle

from backend2mcp.core.auth import AuthProvider
from backend2mcp.core.exceptions import RouteIntrospectionError
from backend2mcp.core.schema import extract_schema_from_signature, schema_from_path
from backend2mcp.core.simple import SimpleAdapter
from backend2mcp.core.tool import mcp_tool  # noqa: F401 (re-export)
from backend2mcp.core.tool import normalize_name_first_path

__all__ = ["MCPAdapter", "mcp_tool"]


class MCPAdapter(SimpleAdapter):
    """Expose a Bottle application as MCP tools."""

    framework_name = "bottle"

    def __init__(
        self,
        app: Bottle | None = None,
        auth_provider: AuthProvider | None = None,
        server_name: str | None = None,
    ):
        super().__init__(
            app=app,
            auth_provider=auth_provider,
            server_name=server_name or "backend2mcp-bottle",
        )

    def get_app(self) -> Bottle:
        app = super().get_app()
        if not isinstance(app, Bottle):
            raise RouteIntrospectionError(f"Expected a Bottle app, got {type(app)}")
        return app

    def get_routes(self) -> list[tuple[str, str, Callable[..., Any], Any]]:
        routes: list[tuple[str, str, Callable[..., Any], Any]] = []
        for route in self.get_app().routes:
            callback = getattr(route, "callback", None)
            if callback is None:
                continue
            # Bottle supports ``/:id``, ``/<id>`` and typed ``/<id:int>``
            # (name-first) syntaxes; normalise segment-wise so the colon
            # in ``<id:int>`` is not mistaken for the ``:id`` style.
            path = normalize_name_first_path(route.rule)
            methods = route.method
            if isinstance(methods, str):
                methods = [methods]
            for method in methods or ():
                if method.upper() in ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
                    routes.append((path, method.upper(), callback, route))
        return routes

    def _extract_input_schema(
        self, handler: Callable[..., Any], path: str = "", config: Any = None
    ) -> dict[str, Any]:
        original = getattr(config, "rule", None) or path
        path_params = schema_from_path(original, angle_style="name_first")
        return extract_schema_from_signature(handler, path_params=path_params or None)
