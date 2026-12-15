"""Regression tests for the audit fixes (each test names the bug it guards)."""

import asyncio
from typing import Literal, Optional

import pytest

from fastapi import Depends, FastAPI, Header, Query
from pydantic import BaseModel

from backend2mcp.core.auth import BearerAuthProvider, combine_providers
from backend2mcp.core.schema import schema_from_path, type_to_json_schema
from backend2mcp.core.server import MCPServer
from backend2mcp.core.simple import SimpleAdapter
from backend2mcp.core.tool import mcp_tool, normalize_name_first_path, normalize_route_path
from backend2mcp.core.utils import normalize_result
from backend2mcp.fastapi import MCPAdapter as FastAPIAdapter


async def _call(server: MCPServer, name: str, arguments: dict | None = None):
    class Params:
        pass

    params = Params()
    params.name = name
    params.arguments = arguments or {}
    params.meta = None
    return await server._call_tool_v2(None, params)


def _is_error(result) -> bool:
    return bool(getattr(result, "is_error", None) or getattr(result, "isError", False))


class TestFastAPIBugs:
    def test_pydantic_body_round_trips(self):
        """Flattened body schema must execute against the model parameter."""

        class Item(BaseModel):
            name: str
            price: float

        app = FastAPI()

        @app.post("/items")
        async def create(item: Item):
            return {"name": item.name, "price": item.price, "kind": type(item).__name__}

        adapter = FastAPIAdapter(app)
        handler = adapter.get_routes()[0][2]
        result = adapter.execute_tool(handler, {"name": "pen", "price": "1.5"})
        assert result == {"name": "pen", "price": 1.5, "kind": "Item"}

    def test_depends_and_header_params(self):
        """Depends/Header params appear in the schema and get real values."""

        def get_token():
            return "secret-token"

        app = FastAPI()

        @app.get("/me")
        async def me(token: str = Depends(get_token), x_key: str = Header("no-key")):
            return {"token": token, "x_key": x_key}

        adapter = FastAPIAdapter(app)
        _path, _method, handler, config = adapter.get_routes()[0]
        info = adapter.introspect_route(_path, _method, handler, config)
        assert info.input_schema["properties"]["x_key"]["default"] == "no-key"
        result = adapter.execute_tool(handler, {})
        assert result == {"token": "secret-token", "x_key": "no-key"}

    def test_query_default_not_leaked_when_omitted(self):
        app = FastAPI()

        @app.get("/search")
        async def search(q: str = Query("default-q")):
            return {"q": q}

        adapter = FastAPIAdapter(app)
        handler = adapter.get_routes()[0][2]
        assert adapter.execute_tool(handler, {}) == {"q": "default-q"}

    def test_string_argument_coerced_to_int(self):
        app = FastAPI()

        @app.get("/users/{id}")
        async def get_user(id: int):
            return {"id": id, "type": type(id).__name__}

        adapter = FastAPIAdapter(app)
        handler = adapter.get_routes()[0][2]
        assert adapter.execute_tool(handler, {"id": "5"}) == {"id": 5, "type": "int"}


class TestPathParsing:
    def test_brace_converter_name(self):
        assert schema_from_path("/users/{id:int}") == {"id": {"type": "integer"}}
        assert schema_from_path("/users/{id:\\d+}") == {"id": {"type": "integer"}}

    def test_no_phantom_colon_param(self):
        assert schema_from_path("/time/12:30") == {}

    def test_name_first_normalisation(self):
        # Bottle/Sanic <id:int> must become <id>, not <int>.
        assert normalize_name_first_path("/users/<id:int>") == "/users/<id>"
        assert normalize_name_first_path("/users/<id:int=5>") == "/users/<id>"
        assert normalize_name_first_path("/users/:id") == "/users/<id>"
        assert normalize_route_path("/users/{id:int}") == "/users/<id>"

    def test_starlette_typed_param(self):
        from starlette.applications import Starlette
        from starlette.routing import Route

        from backend2mcp.starlette import MCPAdapter as StarletteAdapter

        async def get_user(id: int):
            return {"id": id}

        adapter = StarletteAdapter(Starlette(routes=[Route("/users/{id:int}", get_user)]))
        path, method, handler, config = adapter.get_routes()[0]
        info = adapter.introspect_route(path, method, handler, config)
        assert info.name == "get_by_id"
        assert info.input_schema["properties"] == {"id": {"type": "integer"}}


class TestSchemaBugs:
    def test_optional_keeps_null(self):
        assert type_to_json_schema(Optional[int]) == {
            "anyOf": [{"type": "integer"}, {"type": "null"}]
        }

    def test_mixed_literal_has_no_scalar_type(self):
        schema = type_to_json_schema(Literal[1, "a"])
        assert schema == {"enum": [1, "a"]}


class TestResultNormalisation:
    def test_tuple_status_unwrapped(self):
        assert normalize_result(({"a": 1}, 201)) == {"a": 1}

    def test_bytes_decoded(self):
        assert normalize_result(b"abc") == "abc"

    def test_flask_text_response(self):
        from flask import Flask

        app = Flask(__name__)
        with app.app_context():
            response = app.response_class("hello", mimetype="text/plain")
        assert normalize_result(response) == "hello"


class TestFlaskExecution:
    def test_post_method_and_tuple_result(self):
        from flask import Flask, request

        from backend2mcp.flask import MCPAdapter as FlaskAdapter

        app = Flask(__name__)

        @app.route("/thing", methods=["POST"])
        def make_thing():
            return {"method": request.method}, 201

        adapter = FlaskAdapter(app)
        _path, _method, handler, _config = adapter.get_routes()[0]
        result = adapter.execute_tool(handler, {"name": "x"}, http_method="POST", route_path="/thing")
        assert result == {"method": "POST"}


class TestDjangoBugs:
    def _adapter(self, urls):
        import django
        from django.conf import settings

        if not settings.configured:
            settings.configure(DEBUG=True, SECRET_KEY="x", ROOT_URLCONF="")
            django.setup()
        from backend2mcp.django import MCPAdapter as DjangoAdapter

        return DjangoAdapter(urls=urls)

    def test_include_prefix_preserved(self):
        from django.http import JsonResponse
        from django.urls import include, path

        def view(request, id):
            return JsonResponse({"id": id})

        adapter = self._adapter([path("api/v1/", include([path("users/<int:id>/", view)]))])
        routes = adapter.get_routes()
        assert routes[0][0] == "/api/v1/users/<id>/"

    def test_re_path_named_group(self):
        from django.http import JsonResponse
        from django.urls import re_path

        def view(request, id):
            return JsonResponse({"id": id})

        adapter = self._adapter([re_path(r"^legacy/(?P<id>[0-9]+)/$", view)])
        path, method, handler, config = adapter.get_routes()[0]
        info = adapter.introspect_route(path, method, handler, config)
        assert path == "/legacy/<id>/"
        assert info.input_schema["properties"]["id"]["type"] == "integer"

    def test_cbv_initkwargs_preserved(self):
        from django.urls import path
        from django.views.generic import ListView

        class MyList(ListView):
            marker = None

            def get(self, request, *args, **kwargs):
                return {"marker": self.marker}

        adapter = self._adapter([path("things/", MyList.as_view(marker="from-as-view"))])
        _path, _method, handler, _config = adapter.get_routes()[0]
        assert adapter.execute_tool(handler, {}) == {"marker": "from-as-view"}


class TestServerBugs:
    def test_duplicate_tool_names_disambiguated_not_dropped(self):
        async def handler_a(**kwargs):
            return {"route": "a"}

        async def handler_b(**kwargs):
            return {"route": "b"}

        class DupAdapter(SimpleAdapter):
            def get_routes(self):
                return [
                    ("/users/{id}", "GET", handler_a, None),
                    ("/admin/users/{id}", "GET", handler_b, None),
                ]

        server = MCPServer(DupAdapter(app=object()), "test")
        names = [info.name for info in server._get_tool_infos()]
        assert names == ["get_by_id", "get_by_id_2"]
        result = asyncio.run(_call(server, "get_by_id_2", {"id": 1}))
        assert _is_error(result) is False
        assert '"b"' in result.content[0].text

    def test_auth_via_reserved_argument(self):
        @mcp_tool(required_permissions=["default"])
        def protected():
            return "ok"

        class GuardedAdapter(SimpleAdapter):
            def get_routes(self):
                return [("/protected", "GET", protected, None)]

        provider = BearerAuthProvider(validate_tokens=["s3cret"])
        server = MCPServer(GuardedAdapter(app=object(), auth_provider=provider), "test")

        denied = asyncio.run(_call(server, "get_protected"))
        assert _is_error(denied) is True

        allowed = asyncio.run(_call(server, "get_protected", {"_auth_token": "s3cret"}))
        assert _is_error(allowed) is False
        assert "ok" in allowed.content[0].text

    def test_combined_providers_prefer_authenticated(self):
        from backend2mcp.core.auth import HeaderInjectionAuthProvider

        combined = combine_providers(
            HeaderInjectionAuthProvider({"X-Static": "1"}),
            BearerAuthProvider(validate_tokens=["tok12345"]),
        )
        ctx = combined.get_auth_context({"headers": {"Authorization": "Bearer tok12345"}})
        assert ctx.token == "tok12345"


class TestCoroutineRunner:
    """run_coroutine_sync: persistent thread-local loops keep semantics."""

    def test_result_and_exception_passthrough(self):
        from backend2mcp.core.utils import run_coroutine_sync

        async def ok():
            return 42

        async def boom():
            raise ValueError("nope")

        assert run_coroutine_sync(ok()) == 42
        with pytest.raises(ValueError, match="nope"):
            run_coroutine_sync(boom())

    def test_leftover_tasks_are_reaped(self):
        from backend2mcp.core.utils import run_coroutine_sync

        async def spawner():
            asyncio.create_task(asyncio.sleep(60))
            return "spawned"

        async def counter():
            return len(asyncio.all_tasks())

        assert run_coroutine_sync(spawner()) == "spawned"
        # The fire-and-forget sleep must have been cancelled, not leaked
        # into the persistent loop's next call.
        assert run_coroutine_sync(counter()) == 1

    def test_contextvar_propagation_from_running_loop(self):
        import contextvars

        from backend2mcp.core.utils import run_coroutine_sync

        var: contextvars.ContextVar[str] = contextvars.ContextVar("v", default="unset")

        async def read():
            return var.get()

        async def outer():
            var.set("from-loop")
            return run_coroutine_sync(read())

        assert asyncio.run(outer()) == "from-loop"


class TestMisc:
    def test_version_matches_pyproject(self):
        import tomllib
        from pathlib import Path

        import backend2mcp

        pyproject = Path(__file__).parent.parent / "pyproject.toml"
        with pyproject.open("rb") as fh:
            version = tomllib.load(fh)["project"]["version"]
        assert backend2mcp.__version__ == version

    def test_cli_run_diagnostics_go_to_stderr(self):
        from typer.testing import CliRunner

        from backend2mcp.cli import app

        result = CliRunner().invoke(app, ["run", "nonexistent_module_xyz:app"])
        assert result.exit_code != 0
        assert "Loading module from" in result.stderr
        assert "Loading module from" not in result.stdout
