"""FastAPI MCP Adapter implementation."""

from __future__ import annotations

import inspect
from typing import Any, Callable

from fastapi import APIRouter, FastAPI
from fastapi.params import Body, Cookie, Depends, File, Form, Header, Path, Query
from fastapi.routing import APIRoute
from pydantic import BaseModel
from pydantic_core import PydanticUndefined

from backend2mcp.core.adapter import BaseAdapter, ToolInfo
from backend2mcp.core.auth import AuthContext, AuthProvider
from backend2mcp.core.exceptions import RouteIntrospectionError, ToolExecutionError
from backend2mcp.core.schema import (
    _json_safe,
    extract_schema_from_signature,
    route_to_description,
    schema_from_path,
    type_to_json_schema,
)
from backend2mcp.core.tool import build_tool_name, mcp_tool  # noqa: F401 (re-export)

__all__ = ["MCPAdapter", "mcp_tool"]
from backend2mcp.core.utils import (
    cached_signature,
    cached_type_hints,
    coerce_arguments,
    coerce_value,
    is_basemodel_class,
    is_coroutine_handler,
    normalize_result,
    prepare_execution_arguments,
    run_coroutine_sync,
)

_HTTP_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})


def _field_annotation(field: Any) -> Any:
    """Get the annotation of a FastAPI dependant field across versions."""
    field_info = getattr(field, "field_info", None)
    annotation = getattr(field_info, "annotation", None)
    if annotation is None or annotation is inspect.Parameter.empty:
        annotation = getattr(field, "type_", None)
    if annotation is None or annotation is inspect.Parameter.empty:
        annotation = str
    return annotation


def _field_default(field: Any) -> tuple[bool, Any]:
    """Return ``(has_default, value)`` for a FastAPI dependant field."""
    field_info = getattr(field, "field_info", None)
    if field_info is None:
        return False, None
    try:
        if field_info.is_required():
            return False, None
    except AttributeError:
        pass
    default = getattr(field_info, "default", PydanticUndefined)
    if default is not PydanticUndefined:
        return True, default
    factory = getattr(field_info, "default_factory", None)
    if factory is not None and factory is not PydanticUndefined:
        try:
            return True, factory()
        except Exception:
            return True, None
    return False, None


_PARAM_FIELD_ATTRS = ("path_params", "query_params", "header_params", "cookie_params", "body_params")

_SENTINEL_PARAM_TYPES = (Query, Path, Header, Cookie, Body, File, Form)


def _iter_dependants(dependant: Any) -> list[Any]:
    """All sub-dependants of a dependant, recursively (dependencies first)."""
    result: list[Any] = []
    for sub in getattr(dependant, "dependencies", ()) or ():
        result.append(sub)
        result.extend(_iter_dependants(sub))
    return result


def _metadata_of(annotation: Any) -> list[Any]:
    from typing import Annotated, get_args, get_origin

    if annotation is not None and get_origin(annotation) is Annotated:
        return list(get_args(annotation)[1:])
    return []


def _depends_instance(default: Any, annotation: Any) -> Depends | None:
    """Return the ``Depends(...)`` for a parameter, from default or Annotated."""
    if isinstance(default, Depends):
        return default
    for meta in _metadata_of(annotation):
        if isinstance(meta, Depends):
            return meta
    return None


def _sentinel_instance(default: Any, annotation: Any) -> Any:
    """Return a FastAPI param sentinel (Query/Header/...), if present."""
    if isinstance(default, _SENTINEL_PARAM_TYPES):
        return default
    for meta in _metadata_of(annotation):
        if isinstance(meta, _SENTINEL_PARAM_TYPES):
            return meta
    return None


def _sentinel_default(sentinel: Any) -> tuple[bool, Any]:
    """Concrete default carried by a FastAPI param sentinel, if any."""
    if sentinel is None:
        return False, None
    default = getattr(sentinel, "default", PydanticUndefined)
    if default is not PydanticUndefined:
        return True, default
    factory = getattr(sentinel, "default_factory", None)
    if factory is not None and factory is not PydanticUndefined:
        try:
            return True, factory()
        except Exception:
            return True, None
    return False, None


class MCPAdapter(BaseAdapter):
    """Expose a FastAPI app (or router) as MCP tools.

    Example:
        from fastapi import FastAPI
        from backend2mcp.fastapi import MCPAdapter

        app = FastAPI()

        @app.get("/users/{id}")
        async def get_user(id: int):
            return {"id": id, "name": "Satyam"}

        MCPAdapter(app).run()
    """

    def __init__(
        self,
        app: FastAPI | APIRouter | None = None,
        auth_provider: AuthProvider | None = None,
        server_name: str | None = None,
    ):
        super().__init__(
            auth_provider=auth_provider,
            server_name=server_name or "backend2mcp-fastapi",
        )
        self._app = app
        # Per-handler caches (populated lazily; see _find_route,
        # _regroup_body_arguments, execute_tool).
        self._route_cache: tuple[int, dict[Any, Any]] | None = None
        self._body_plans: dict[Callable[..., Any], list[tuple[str, tuple[str, ...]]]] = {}
        self._route_meta_cache: dict[int, tuple[dict[str, Any], dict[str, Any]]] = {}

    def get_app(self) -> FastAPI | APIRouter:
        if self._app is None:
            raise RouteIntrospectionError("No FastAPI app provided")
        return self._app

    def get_routes(self) -> list[tuple[str, str, Callable[..., Any], Any]]:
        app = self.get_app()
        routes: list[tuple[str, str, Callable[..., Any], Any]] = []

        def walk(route_list: Any, prefix: str = "") -> None:
            for route in route_list or ():
                # Starlette Mount (mounted sub-application): recurse with
                # the mount prefix instead of dropping its routes.
                if type(route).__name__ == "Mount" and hasattr(route, "routes"):
                    walk(route.routes, prefix + str(getattr(route, "path", "")).rstrip("/"))
                    continue
                if not isinstance(route, APIRoute):
                    continue
                endpoint = getattr(route, "endpoint", None)
                if endpoint is None:
                    continue
                for method in sorted(getattr(route, "methods", ()) or ()):
                    if method.upper() in _HTTP_METHODS:
                        routes.append((prefix + route.path, method.upper(), endpoint, route))

        walk(getattr(app, "routes", []))
        return routes

    def introspect_route(
        self, path: str, method: str, handler: Callable[..., Any], config: Any
    ) -> ToolInfo:
        if not isinstance(config, APIRoute):
            raise RouteIntrospectionError(f"Invalid route config type: {type(config)}")

        decorator = getattr(handler, "__mcp_tool__", None) or {}
        schema = decorator.get("input_schema")
        if not schema:
            schema = self._extract_input_schema(path, handler, config)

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
        self, path: str, handler: Callable[..., Any], route: APIRoute
    ) -> dict[str, Any]:
        """Extract an MCP input schema from a FastAPI route."""
        properties: dict[str, Any] = {}
        required: list[str] = []
        dependant = getattr(route, "dependant", None)

        if dependant is not None:
            # Path parameters.
            for field in getattr(dependant, "path_params", ()):
                name = getattr(field, "name", None)
                if not name:
                    continue
                properties[name] = type_to_json_schema(_field_annotation(field), name)
                required.append(name)

            # Query parameters.
            for field in getattr(dependant, "query_params", ()):
                name = getattr(field, "name", None)
                if not name or name in properties:
                    continue
                if name in ("request", "self", "headers", "auth_context"):
                    continue
                field_schema = type_to_json_schema(_field_annotation(field), name)
                has_default, default = _field_default(field)
                if has_default:
                    field_schema["default"] = _json_safe(default)
                else:
                    required.append(name)
                properties[name] = field_schema

            # Request bodies (Pydantic models are flattened).
            for field in getattr(dependant, "body_params", ()):
                body_type = _field_annotation(field)
                name = getattr(field, "name", None) or "body"
                if inspect.isclass(body_type) and issubclass(body_type, BaseModel):
                    model_schema = type_to_json_schema(body_type)
                    for field_name, field_schema in model_schema.get("properties", {}).items():
                        properties[field_name] = field_schema
                    required.extend(model_schema.get("required", []))
                else:
                    properties[name] = type_to_json_schema(body_type, name)
                    has_default, default = _field_default(field)
                    if has_default:
                        properties[name]["default"] = _json_safe(default)
                    elif body_type is not type(None):
                        required.append(name)
        else:
            # Very old FastAPI versions / APIRouter fallback.
            properties = extract_schema_from_signature(
                handler, path_params=schema_from_path(path)
            )["properties"]
            required = extract_schema_from_signature(
                handler, path_params=schema_from_path(path)
            ).get("required", [])

        if dependant is not None:
            # Header/cookie parameters and parameters consumed by
            # ``Depends(...)`` dependencies (recursively) are ordinary
            # tool arguments from the client's point of view.
            field_sources = [dependant, *_iter_dependants(dependant)]
            for source in field_sources:
                for attr in ("header_params", "cookie_params", "query_params", "path_params"):
                    for field in getattr(source, attr, ()) or ():
                        name = getattr(field, "name", None)
                        if not name or name in properties:
                            continue
                        if name in ("request", "self", "headers", "auth_context"):
                            continue
                        field_schema = type_to_json_schema(_field_annotation(field), name)
                        has_default, default = _field_default(field)
                        if has_default:
                            field_schema["default"] = _json_safe(default)
                        else:
                            required.append(name)
                        properties[name] = field_schema

        # De-duplicate the required list while preserving order.
        required = list(dict.fromkeys(required))
        result: dict[str, Any] = {"type": "object", "properties": properties}
        if required:
            result["required"] = required
        return result

    def build_tool_name(self, http_method: str, path: str) -> str:
        return build_tool_name(http_method, path)

    def _find_route(self, handler: Callable[..., Any]) -> Any:
        # Cache endpoint -> route; rebuilt only when the app's route
        # count changes (routes added after adapter creation).
        try:
            app = self.get_app()
            route_count = len(getattr(app, "routes", ()) or ())
        except Exception:
            return None
        cache = self._route_cache
        if cache is None or cache[0] != route_count:
            try:
                routes = self.get_routes()
            except Exception:
                return None
            by_endpoint: dict[Any, Any] = {}
            for _path, _method, endpoint, config in routes:
                by_endpoint.setdefault(endpoint, config)
            cache = (route_count, by_endpoint)
            self._route_cache = cache
        return cache[1].get(handler)

    def _regroup_body_arguments(
        self,
        handler: Callable[..., Any],
        arguments: dict[str, Any],
        body_annotations: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Re-nest flattened Pydantic body fields into their model parameter.

        The schema exposes a body model's fields at the top level, so an
        MCP client sends ``{"name": ..., "price": ...}``; the handler
        expects ``item: Item``.  Group the model's fields back together
        (coercion in ``prepare_execution_arguments`` then validates them).
        """
        # Plan (model params + their field names) is computed once per
        # handler and cached; most handlers have no body model at all.
        plans = self._body_plans
        try:
            plan: list[tuple[str, tuple[str, ...]]] | None = plans.get(handler)
        except TypeError:  # unhashable handler
            plan = None
        if plan is None:
            from typing import Annotated, get_args, get_origin

            hints = self._type_hints(handler)
            signature = cached_signature(handler)
            plan = []
            if signature is not None:
                for name, param in signature.parameters.items():
                    annotation = hints.get(name, param.annotation)
                    if (
                        isinstance(annotation, str)
                        and body_annotations
                        and name in body_annotations
                    ):
                        # Locally-defined models are invisible to
                        # get_type_hints under ``from __future__ import
                        # annotations``; FastAPI's dependant carries the
                        # resolved class.
                        annotation = body_annotations[name]
                    if get_origin(annotation) is Annotated:
                        annotation = get_args(annotation)[0]
                    elif get_origin(annotation) is not None:
                        continue  # e.g. list[Item] — sent under its own name
                    if is_basemodel_class(annotation):
                        plan.append((name, tuple(annotation.model_fields)))
            try:
                plans[handler] = plan
            except TypeError:  # unhashable handler — plan not cached
                pass

        if not plan:
            return dict(arguments)
        grouped = dict(arguments)
        for name, field_names in plan:
            if name in grouped:
                continue
            fields = {
                field_name: grouped.pop(field_name)
                for field_name in field_names
                if field_name in grouped
            }
            if fields:
                grouped[name] = fields
        return grouped

    @staticmethod
    def _type_hints(handler: Callable[..., Any]) -> dict[str, Any]:
        return cached_type_hints(handler)

    def _resolve_dependency_call(
        self,
        call: Callable[..., Any],
        arguments: dict[str, Any],
        field_defaults: dict[str, tuple[bool, Any]],
        cache: dict[int, Any],
    ) -> Any:
        if id(call) in cache:
            return cache[id(call)]
        hints = self._type_hints(call)
        signature = cached_signature(call)
        kwargs: dict[str, Any] = {}
        if signature is not None:
            for param_name, param in signature.parameters.items():
                if param_name in ("self", "cls", "request", "response", "background_tasks"):
                    continue
                annotation = hints.get(param_name, param.annotation)
                depends = _depends_instance(param.default, annotation)
                if depends is not None and depends.dependency is not None:
                    kwargs[param_name] = self._resolve_dependency_call(
                        depends.dependency, arguments, field_defaults, cache
                    )
                    continue
                if param_name in arguments:
                    kwargs[param_name] = coerce_value(arguments[param_name], annotation)
                    continue
                has_default, default = _sentinel_default(
                    _sentinel_instance(param.default, annotation)
                )
                if has_default:
                    kwargs[param_name] = coerce_value(default, annotation)
                    continue
                if param_name in field_defaults and field_defaults[param_name][0]:
                    kwargs[param_name] = coerce_value(field_defaults[param_name][1], annotation)
                    continue
                # Otherwise leave unset so the callable's own default applies.
        elif arguments:
            kwargs.update(coerce_arguments(call, arguments))
        result = call(**kwargs)
        if inspect.isawaitable(result):
            result = run_coroutine_sync(result)
        cache[id(call)] = result
        return result

    def execute_tool(
        self,
        handler: Callable[..., Any],
        arguments: dict[str, Any],
        auth_context: AuthContext | None = None,
        http_method: str | None = None,
        route_path: str | None = None,
    ) -> Any:
        try:
            route = self._find_route(handler)
            dependant = getattr(route, "dependant", None) if route is not None else None
            # Body annotations and the field map are route-stable; cache
            # them per route instead of re-walking every dependant field
            # on each call.  Defaults are still computed per call (so
            # default_factory values stay fresh).
            body_annotations: dict[str, Any] = {}
            field_defaults: dict[str, tuple[bool, Any]] = {}
            if dependant is not None:
                meta_cache = self._route_meta_cache
                meta = meta_cache.get(id(route))
                if meta is None:
                    fields_by_name: dict[str, Any] = {}
                    for source in [dependant, *_iter_dependants(dependant)]:
                        for attr in _PARAM_FIELD_ATTRS:
                            for field in getattr(source, attr, ()) or ():
                                fname = getattr(field, "name", None)
                                if fname and fname not in fields_by_name:
                                    fields_by_name[fname] = field
                    body_map: dict[str, Any] = {}
                    for field in getattr(dependant, "body_params", ()) or ():
                        fname = getattr(field, "name", None)
                        if fname:
                            body_map[fname] = _field_annotation(field)
                    meta = (body_map, fields_by_name)
                    meta_cache[id(route)] = meta
                body_annotations, fields_by_name = meta
                field_defaults = {
                    fname: _field_default(field) for fname, field in fields_by_name.items()
                }

            grouped = self._regroup_body_arguments(handler, arguments, body_annotations)
            exec_args = prepare_execution_arguments(handler, grouped, auth_context)
            # Coercion by annotation cannot resolve locally-defined models;
            # convert body values using the dependant's resolved types.
            for param_name, annotation in body_annotations.items():
                if param_name in exec_args:
                    exec_args[param_name] = coerce_value(exec_args[param_name], annotation)

            hints = self._type_hints(handler)
            signature = cached_signature(handler)
            if signature is not None:
                dep_cache: dict[int, Any] = {}
                for param_name, param in signature.parameters.items():
                    if param_name in exec_args or param.kind in (
                        inspect.Parameter.VAR_POSITIONAL,
                        inspect.Parameter.VAR_KEYWORD,
                    ):
                        continue
                    annotation = hints.get(param_name, param.annotation)
                    depends = _depends_instance(param.default, annotation)
                    if depends is not None:
                        if depends.dependency is not None:
                            exec_args[param_name] = self._resolve_dependency_call(
                                depends.dependency, grouped, field_defaults, dep_cache
                            )
                        continue
                    sentinel = _sentinel_instance(param.default, annotation)
                    if sentinel is not None:
                        has_default, default = _sentinel_default(sentinel)
                        if not has_default and param_name in field_defaults:
                            has_default, default = field_defaults[param_name]
                        if has_default:
                            exec_args[param_name] = coerce_value(default, annotation)
                        else:
                            raise ToolExecutionError(
                                f"Missing required argument: {param_name}"
                            )
                    # Plain defaults are left to Python; no sentinel leaks.

            if is_coroutine_handler(handler):
                result = run_coroutine_sync(handler(**exec_args))
            else:
                result = handler(**exec_args)
                if inspect.isawaitable(result):
                    result = run_coroutine_sync(result)
            return normalize_result(result)
        except ToolExecutionError:
            raise
        except Exception as exc:
            raise ToolExecutionError(f"Failed to execute tool: {exc}") from exc
