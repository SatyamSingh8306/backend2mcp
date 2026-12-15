"""backend2mcp CLI using typer."""

from __future__ import annotations

import importlib
from typing import Any, cast

import typer

from backend2mcp.core.adapter import BaseAdapter
from backend2mcp.core.exceptions import AdapterConfigurationError

app = typer.Typer(
    name="backend2mcp",
    help="Convert Python web backends into MCP servers",
    add_completion=False,
)

FRAMEWORKS = (
    "fastapi",
    "flask",
    "django",
    "starlette",
    "aiohttp",
    "sanic",
    "bottle",
    "quart",
)


# Typer's registration decorators are bound through ``Any`` aliases so
# type checking behaves identically with or without typer installed
# (the CI typecheck job runs without project dependencies).
_callback: Any = app.callback
_command: Any = app.command


@_callback()  # type: ignore[untyped-decorator]
def _cli_root() -> None:
    """Convert Python web backends into MCP servers."""


def _load_object(module_path: str) -> Any:
    """Import ``module:object`` and return the object."""
    if ":" not in module_path:
        raise AdapterConfigurationError(
            f"Invalid module path format. Use 'module:object' format. Got: {module_path}"
        )
    module_name, obj_name = module_path.rsplit(":", 1)
    try:
        module = importlib.import_module(module_name)
    except ImportError as exc:
        raise AdapterConfigurationError(f"Failed to import module '{module_name}': {exc}") from exc
    try:
        obj: Any = module
        for part in obj_name.split("."):
            obj = getattr(obj, part)
        return obj
    except AttributeError as exc:
        raise AdapterConfigurationError(
            f"Failed to get '{obj_name}' from module '{module_name}': {exc}"
        ) from exc


def _detect_and_create_adapter(obj: object, framework: str | None) -> BaseAdapter | None:
    """Detect the framework of ``obj`` and build the matching adapter.

    Framework packages are imported lazily so only the frameworks the user
    actually installed need to be present.
    """
    if framework is not None and framework.lower() not in FRAMEWORKS:
        raise AdapterConfigurationError(
            f"Unknown framework '{framework}'. Choose from: {', '.join(FRAMEWORKS)}"
        )
    framework = framework.lower() if framework else None

    checks = (
        ("fastapi", "fastapi", "FastAPI", "backend2mcp.fastapi"),
        ("flask", "flask", "Flask", "backend2mcp.flask"),
        ("starlette", "starlette.applications", "Starlette", "backend2mcp.starlette"),
        ("aiohttp", "aiohttp", "Application", "backend2mcp.aiohttp"),
        ("sanic", "sanic", "Sanic", "backend2mcp.sanic"),
        ("bottle", "bottle", "Bottle", "backend2mcp.bottle"),
        ("quart", "quart", "Quart", "backend2mcp.quart"),
    )

    for name, module_name, class_name, adapter_module in checks:
        if framework not in (None, name):
            continue
        try:
            framework_cls = getattr(importlib.import_module(module_name), class_name)
            adapter_cls = cast(
                type[BaseAdapter],
                getattr(importlib.import_module(adapter_module), "MCPAdapter"),
            )
        except ImportError:
            continue
        if name == "starlette" and framework == "starlette":
            # FastAPI subclasses Starlette; an explicit --framework
            # starlette on a FastAPI app should not silently match.
            try:
                from fastapi import FastAPI as _FastAPI

                if isinstance(obj, _FastAPI):
                    continue
            except ImportError:
                pass
        if isinstance(obj, framework_cls):
            return adapter_cls(obj)

    if framework in (None, "django"):
        try:
            from backend2mcp.django import MCPAdapter as DjangoMCPAdapter
            from django.urls import URLPattern, URLResolver
        except ImportError:
            return None

        if hasattr(obj, "__iter__") and not isinstance(obj, (str, bytes, dict)):
            items = list(obj)
            if items and all(isinstance(item, (URLPattern, URLResolver)) for item in items):
                return DjangoMCPAdapter(urls=items)

    return None


def _create_adapter(module_path: str, framework: str | None, name: str | None) -> BaseAdapter:
    """Load an app and create its adapter, with actionable errors."""
    # Diagnostics go to stderr: ``run`` starts an MCP stdio server whose
    # stdout is reserved for JSON-RPC messages.
    typer.echo(f"Loading module from: {module_path}", err=True)
    obj = _load_object(module_path)
    adapter = _detect_and_create_adapter(obj, framework)
    if adapter is None:
        raise AdapterConfigurationError(
            f"Could not detect framework for object type: {type(obj).__name__}"
        )
    if name:
        adapter.server_name = name
    return adapter


@_command()  # type: ignore[untyped-decorator]
def run(
    module_path: str = typer.Argument(..., help="Module path to app object (e.g. 'app:app')"),
    framework: str | None = typer.Option(
        None, "--framework", "-f", help=f"Framework ({', '.join(FRAMEWORKS)}). Auto-detected"
    ),
    name: str | None = typer.Option(None, "--name", "-n", help="MCP server name"),
) -> None:
    """Run an MCP server from a Python web backend module."""
    adapter = _create_adapter(module_path, framework, name)
    typer.echo(f"Starting MCP server with {adapter.server_name}...", err=True)
    adapter.run()


@_command("list-tools")  # type: ignore[untyped-decorator]
def list_tools(
    module_path: str = typer.Argument(..., help="Module path to app object (e.g. 'app:app')"),
    framework: str | None = typer.Option(
        None, "--framework", "-f", help=f"Framework ({', '.join(FRAMEWORKS)}). Auto-detected"
    ),
) -> None:
    """List the MCP tools a backend would expose, without starting a server."""
    adapter = _create_adapter(module_path, framework, None)
    tools = []
    seen: set[str] = set()
    for path, method, handler, config in adapter.get_routes():
        try:
            tool = adapter.introspect_route(path, method, handler, config)
        except Exception as exc:
            # One bad route must not abort the whole listing (the server
            # skips it the same way).
            typer.echo(f"Warning: skipping {method} {path}: {exc}", err=True)
            continue
        if tool.hidden:
            continue
        if tool.name in seen:
            base_name = tool.name
            counter = 2
            while tool.name in seen:
                tool.name = f"{base_name}_{counter}"
                counter += 1
            typer.echo(
                f"Warning: tool name collision for {method} {path}; exposed as {tool.name}",
                err=True,
            )
        seen.add(tool.name)
        props = ", ".join(tool.input_schema.get("properties", {})) or "-"
        tools.append((tool.name, tool.http_method, tool.route_path, props, tool.description))

    if not tools:
        typer.echo("No tools found.")
        return

    typer.echo(f"{len(tools)} tool(s) found:\n")
    for tool_name, method, path, props, description in tools:
        typer.echo(f"  {tool_name}")
        typer.echo(f"    {description}")
        typer.echo(f"    arguments: {props}")


def main() -> None:
    """Entry point for the CLI."""
    app()


if __name__ == "__main__":
    main()
