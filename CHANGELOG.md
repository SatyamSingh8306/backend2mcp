# Changelog

All notable changes to backend2mcp are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/); versions follow [Semantic Versioning](https://semver.org/).

## [0.3.0] - 2026-12-15

A full audit, hardening, and performance pass. 108 tests passing (25+ new regression tests).

### Performance

- Async tool execution no longer creates a new event loop (and thread) per call: persistent thread-local loops in `run_coroutine_sync`, with contextvar propagation to pool threads when called from a running loop. Leftover handler tasks are reaped to match `asyncio.run` semantics.
- Handler signatures and type hints are cached (`functools.lru_cache`), eliminating repeated `inspect.signature`/`get_type_hints` work per call.
- FastAPI/Flask/Quart route lookups and dependant field metadata are cached per route instead of re-walking all routes on every execution.
- Server dispatch resolves tools by name via a dict and detects adapter capabilities once at startup.
- Local benchmarks (Windows, best of 3): async FastAPI execution ~1.1 ms → ~27 µs/call; end-to-end MCP dispatch ~1.5 ms → ~155 µs/call.

### Added

- **Authentication over MCP**: clients can present credentials via reserved tool-call arguments (`_auth_token`, `_api_key`, `_auth_headers`, stripped before handler execution) or SDK 2.x `_meta` headers, making `required_permissions` checks reachable over stdio.
- Mounted sub-application routes are exposed for Starlette and FastAPI (previously silently dropped).
- Argument coercion to annotated types (int/float/bool/datetime/UUID/Decimal/Enum/Pydantic models/typed containers) so JSON-decoded MCP arguments match handler expectations.
- Docs site split into multiple pages (Home, Getting Started, Frameworks, What's New, Roadmap) under `docs/`.

### Fixed

- CLI: diagnostics (`run` command) now go to stderr instead of corrupting the MCP stdio JSON-RPC stream; `--framework starlette` no longer silently matches FastAPI apps; dotted `module:obj.attr` paths supported; `list-tools` no longer aborts on the first bad route.
- FastAPI: Pydantic request bodies round-trip from the flattened tool schema into the model parameter; `Depends`/`Header`/`Cookie` parameters appear in schemas and resolve to real values (previously empty schemas and leaked `Depends(...)`/`Query(...)` sentinel objects); `default_factory` defaults honored.
- Path parameters: `{id:int}`, `{id:\d+}`, Bottle/Sanic `<id:int>`, and Bottle `:id` all resolve to correct parameter names and JSON Schema types (previously e.g. a parameter literally named `int`, phantom params from `12:30`, or corrupted paths like `<id<int>>`).
- Django: `include()` prefixes and parent converters preserved; `re_path` named groups produce clean tool names with regex-inferred types; class-based views keep `as_view()` initkwargs; `MockRequest` gained `POST`/`FILES`/`session`/`user`.
- Flask: handlers execute in a request context with the real path/method (`request.method`, `request.view_args` correct); Quart executes inside app/request contexts with converter-accurate schemas.
- Schema: `Optional[T]` keeps an explicit `null` branch; mixed-type `Literal` no longer claims a scalar type; concrete handler annotations win over generic path-param string defaults; unresolvable string annotations fall back gracefully.
- Results: Flask/Django `(body, status)` tuples unwrap to the body; text responses, bytes, sets, and datetimes serialize cleanly instead of `str()` reprs; DRF `data` unwrapping requires `status_code` so unrelated objects aren't mangled.
- Tool-name collisions are disambiguated (`get_by_id`, `get_by_id_2`) with a logged warning instead of silently dropping tools; introspection failures log the skipped route.
- `combine_providers` prefers providers that actually authenticated (token/user) over ambient-permission providers; Bearer scheme matching is case-insensitive.
- Version metadata aligned (`__version__` now matches `pyproject.toml`).

### Changed

- `backend2mcp.__version__` bumped to 0.3.0; three pre-existing test assertions that encoded the old buggy schema behavior (Optional unwrapping, converter types) were corrected.

## [0.2.2]

- MCP Python SDK 2.x compatibility in the low-level server (constructor-based `on_list_tools`/`on_call_tool` handlers), while retaining SDK 1.x decorator support.

## [0.2.0]

- Initial multi-framework release: FastAPI, Flask, Django, Starlette, aiohttp, Sanic, Bottle, and Quart adapters.
