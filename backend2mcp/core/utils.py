"""Runtime helpers shared by all framework adapters."""

from __future__ import annotations

import asyncio
import contextvars
import functools
import inspect
import json
import threading
import types
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from enum import Enum
from pathlib import Path
from typing import (
    Annotated,
    Any,
    Callable,
    Literal,
    Union,
    TypeGuard,
    get_args,
    get_origin,
    get_type_hints,
)
from uuid import UUID

from pydantic import BaseModel

from backend2mcp.core.auth import AuthContext

# ---------------------------------------------------------------------------
# Thread-local persistent loops
#
# ``asyncio.run()`` per call pays for a brand-new event loop on every
# invocation — including its self-pipe socketpair, which dominates the
# cost of async tool execution (measured ~40% of execute time on
# Windows).  Each thread instead keeps ONE long-lived loop in
# thread-local storage and reuses it via ``run_until_complete``.  When
# the caller already has a running loop (MCP dispatch), a shared pool
# thread (with the caller's contextvars copied in) runs the coroutine
# on its own thread-local loop — no per-call thread creation either.
# ---------------------------------------------------------------------------

_thread_state = threading.local()
_pool_lock = threading.Lock()
_shared_pool: ThreadPoolExecutor | None = None


def _thread_loop() -> asyncio.AbstractEventLoop:
    loop = getattr(_thread_state, "loop", None)
    if loop is None or loop.is_closed():
        loop = asyncio.new_event_loop()
        _thread_state.loop = loop
    return loop


async def _cancel_leftover_tasks() -> None:
    """Cancel tasks a handler left pending, matching ``asyncio.run`` cleanup."""
    current = asyncio.current_task()
    pending = [
        task for task in asyncio.all_tasks() if task is not current and not task.done()
    ]
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


def _run_in_thread_loop(coro: Any) -> Any:
    loop = _thread_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        # A persistent loop outlives the call, so reap any tasks the
        # handler left behind (asyncio.run would cancel them at close).
        # The common case has none — checking synchronously avoids a
        # second run_until_complete (and its poll cycle) per call.
        try:
            pending = asyncio.all_tasks(loop)
        except Exception:
            pending = None  # unknown API future: always clean up
        if pending is None or pending:
            try:
                loop.run_until_complete(_cancel_leftover_tasks())
            except Exception:
                pass


def _get_shared_pool() -> ThreadPoolExecutor:
    global _shared_pool
    with _pool_lock:
        if _shared_pool is None:
            _shared_pool = ThreadPoolExecutor(
                max_workers=16, thread_name_prefix="backend2mcp-coroutine"
            )
        return _shared_pool


def run_coroutine_sync(coro: Any) -> Any:
    """Run a coroutine to completion from synchronous code.

    ``asyncio.run()`` raises ``RuntimeError`` inside a running loop, which
    is exactly the situation when MCP tool handlers are awaited by the
    SDK.  In that case the coroutine runs on a shared pool thread with
    the caller's contextvars propagated (Flask/Quart contexts); otherwise
    it runs on the calling thread's persistent loop.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return _run_in_thread_loop(coro)

    ctx = contextvars.copy_context()
    return _get_shared_pool().submit(ctx.run, _run_in_thread_loop, coro).result()


# ---------------------------------------------------------------------------
# Cached handler introspection
#
# ``inspect.signature`` and ``typing.get_type_hints`` are comparatively
# expensive and were re-run per tool call (up to 3x get_type_hints per
# FastAPI execution).  Handler signatures don't change at runtime, so
# cache them per callable.  Unhashable callables fall back to computing
# fresh results.
# ---------------------------------------------------------------------------


@functools.lru_cache(maxsize=1024)
def _cached_signature(handler: Callable[..., Any]) -> inspect.Signature | None:
    try:
        return inspect.signature(handler)
    except (TypeError, ValueError):
        return None


def cached_signature(handler: Callable[..., Any]) -> inspect.Signature | None:
    """``inspect.signature`` with caching; ``None`` when not inspectable."""
    try:
        return _cached_signature(handler)
    except TypeError:  # unhashable callable
        try:
            return inspect.signature(handler)
        except (TypeError, ValueError):
            return None


@functools.lru_cache(maxsize=1024)
def _cached_type_hints(handler: Callable[..., Any]) -> tuple[tuple[str, Any], ...]:
    try:
        hints = get_type_hints(handler, include_extras=True)
    except Exception:
        try:
            hints = get_type_hints(handler)
        except Exception:
            hints = {}
    return tuple(hints.items())


def cached_type_hints(handler: Callable[..., Any]) -> dict[str, Any]:
    """``get_type_hints(include_extras=True)`` with caching (copy returned)."""
    try:
        return dict(_cached_type_hints(handler))
    except TypeError:  # unhashable callable
        try:
            return dict(get_type_hints(handler, include_extras=True))
        except Exception:
            return {}


class MockRequest:
    """A minimal request object for handlers that expect framework requests."""

    def __init__(self, arguments: dict[str, Any] | None = None, auth_context: AuthContext | None = None):
        headers = dict(auth_context.headers) if auth_context else {}
        args = dict(arguments or {})
        self.headers = headers
        self.query_params = args
        self.args = args
        self.GET = args
        self.params = args
        self.path_params = args
        self.match_info = args
        self.cookies: dict[str, str] = {}
        self.POST = dict(args)
        self.FILES: dict[str, Any] = {}
        self.session: dict[str, Any] = {}
        self.user: Any = None
        self.META = {
            f"HTTP_{key.upper().replace('-', '_')}": value for key, value in headers.items()
        }
        self.environ = dict(self.META)
        self.method = "GET"


def _handler_type_hints(handler: Callable[..., Any]) -> dict[str, Any]:
    hints = cached_type_hints(handler)
    if hints:
        return hints
    signature = cached_signature(handler)
    if signature is None:
        return {}
    hints = {}
    for name, param in signature.parameters.items():
        if param.annotation is not inspect.Parameter.empty and not isinstance(
            param.annotation, str
        ):
            hints[name] = param.annotation
    return hints


@functools.lru_cache(maxsize=4096)
def _cached_origin_args(annotation: Any) -> tuple[Any, tuple[Any, ...]]:
    return get_origin(annotation), get_args(annotation)


def _origin_args(annotation: Any) -> tuple[Any, tuple[Any, ...]]:
    try:
        return _cached_origin_args(annotation)
    except TypeError:  # unhashable annotation
        return get_origin(annotation), get_args(annotation)


@functools.lru_cache(maxsize=1024)
def _cached_is_coroutine(handler: Callable[..., Any]) -> bool:
    return inspect.iscoroutinefunction(handler)


def is_coroutine_handler(handler: Callable[..., Any]) -> bool:
    """Cached ``inspect.iscoroutinefunction(handler)``."""
    try:
        return _cached_is_coroutine(handler)
    except TypeError:  # unhashable handler
        return inspect.iscoroutinefunction(handler)


@functools.lru_cache(maxsize=1024)
def _cached_signature_info(
    handler: Callable[..., Any],
) -> tuple[frozenset[str], bool]:
    signature = _cached_signature(handler)
    if signature is None:
        return frozenset(), True
    return frozenset(signature.parameters), any(
        param.kind is inspect.Parameter.VAR_KEYWORD
        for param in signature.parameters.values()
    )


def _signature_info(handler: Callable[..., Any]) -> tuple[frozenset[str], bool]:
    try:
        return _cached_signature_info(handler)
    except TypeError:  # unhashable handler
        signature = cached_signature(handler)
        if signature is None:
            return frozenset(), True
        return frozenset(signature.parameters), any(
            param.kind is inspect.Parameter.VAR_KEYWORD
            for param in signature.parameters.values()
        )


def is_basemodel_class(annotation: Any) -> TypeGuard[type[BaseModel]]:
    """True if ``annotation`` is a Pydantic model class.

    A ``TypeGuard`` (rather than ``cast``) so narrowing works whether or
    not pydantic is installed in the type-checking environment: with
    pydantic present it narrows to ``type[BaseModel]``; without it
    ``BaseModel`` is ``Any`` and the guard narrows to ``Any``.
    """
    return inspect.isclass(annotation) and issubclass(annotation, BaseModel)


def coerce_value(value: Any, annotation: Any) -> Any:
    """Coerce a JSON-decoded MCP argument to the handler's annotated type.

    MCP arguments arrive as JSON types (strings, numbers, objects), but a
    handler annotated ``id: int`` or ``item: Item`` expects real Python
    objects.  Anything that cannot be coerced is returned unchanged so the
    handler surfaces its own error.
    """
    if annotation is None or annotation is Any or annotation is inspect.Parameter.empty:
        return value
    if isinstance(annotation, str):
        return value

    # Scalar fast paths: exact-type matches are by far the common case
    # and avoid get_origin/get_args entirely.  (Annotated/Union scalars
    # are not identity-equal to the bare types and fall through below.)
    if annotation is str:
        return value
    if type(value) is annotation and annotation in (bool, int, float):
        return value

    origin, args = _origin_args(annotation)

    if origin is Annotated:
        return coerce_value(value, args[0]) if args else value

    if origin is Literal:
        return value

    if origin in (Union, types.UnionType):
        if value is None:
            return None
        last_error: Exception | None = None
        non_none = [arg for arg in args if arg is not type(None)]
        for branch in non_none:
            try:
                return coerce_value(value, branch)
            except Exception as exc:  # try the next union branch
                last_error = exc
                continue
        if last_error is not None and len(non_none) == 1:
            raise last_error
        return value

    # bool must be checked before int (bool is a subclass of int).
    if annotation is bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in ("true", "1", "yes", "on"):
                return True
            if lowered in ("false", "0", "no", "off", ""):
                return False
        if isinstance(value, (int, float)):
            return bool(value)
        return value

    if annotation is int:
        if isinstance(value, bool):
            return value
        if isinstance(value, int):
            return value
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, str):
            try:
                return int(value.strip())
            except ValueError:
                return value
        return value

    if annotation is float:
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str):
            try:
                return float(value.strip())
            except ValueError:
                return value
        return value

    if annotation is str:
        return value

    if is_basemodel_class(annotation):
        if isinstance(value, annotation):
            return value
        if isinstance(value, dict):
            return annotation.model_validate(value)
        return value

    if inspect.isclass(annotation) and issubclass(annotation, Enum):
        if isinstance(value, annotation):
            return value
        try:
            return annotation(value)
        except Exception:
            try:
                return annotation[str(value)]
            except Exception:
                return value

    if annotation is datetime or annotation is date or annotation is time:
        if isinstance(value, annotation):
            return value
        if isinstance(value, str):
            try:
                if annotation is datetime:
                    return datetime.fromisoformat(value.replace("Z", "+00:00"))
                if annotation is date:
                    return date.fromisoformat(value[:10])
                return time.fromisoformat(value)
            except ValueError:
                return value
        return value

    if annotation is UUID:
        if isinstance(value, UUID):
            return value
        try:
            return UUID(str(value))
        except Exception:
            return value

    if annotation is Decimal:
        if isinstance(value, Decimal):
            return value
        try:
            return Decimal(str(value))
        except (InvalidOperation, ValueError):
            return value

    if inspect.isclass(annotation) and issubclass(annotation, Path):
        return value if isinstance(value, annotation) else annotation(str(value))

    if origin in (list, set, frozenset) or annotation in (list, set, frozenset):
        item_type = args[0] if args else Any
        if isinstance(value, (list, tuple, set, frozenset)):
            coerced = [coerce_value(item, item_type) for item in value]
            if origin is set or annotation is set:
                return set(coerced)
            if origin is frozenset or annotation is frozenset:
                return frozenset(coerced)
            return coerced
        return value

    if origin is dict or annotation is dict:
        value_type = args[1] if len(args) > 1 else Any
        if isinstance(value, dict) and value_type is not Any:
            return {key: coerce_value(item, value_type) for key, item in value.items()}
        return value

    if origin is tuple:
        if isinstance(value, (list, tuple)):
            if args and args[-1] is Ellipsis:
                return tuple(coerce_value(item, args[0]) for item in value)
            if len(args) == len(value):
                return tuple(coerce_value(item, arg) for item, arg in zip(value, args))
        return value

    return value


def coerce_arguments(handler: Callable[..., Any], arguments: dict[str, Any]) -> dict[str, Any]:
    """Apply :func:`coerce_value` to each supplied argument by annotation."""
    hints = _handler_type_hints(handler)
    if not hints:
        return dict(arguments)
    return {
        name: coerce_value(value, hints[name]) if name in hints else value
        for name, value in arguments.items()
    }


def prepare_execution_arguments(
    handler: Callable[..., Any],
    arguments: dict[str, Any],
    auth_context: AuthContext | None = None,
) -> dict[str, Any]:
    """Filter MCP arguments and inject framework/auth plumbing when needed.

    Parameters such as ``request``, ``headers`` and ``auth_context`` are not
    exposed as MCP tool arguments (they are excluded from the input schema),
    but handlers may still expect them.  We inject lightweight equivalents so
    direct invocation behaves like a real request.
    """
    parameter_names, accepts_kwargs = _signature_info(handler)

    coerced = coerce_arguments(handler, arguments)
    exec_args = dict(coerced) if accepts_kwargs else {
        key: value for key, value in coerced.items() if key in parameter_names
    }

    if auth_context is not None:
        if "auth_context" in parameter_names:
            exec_args["auth_context"] = auth_context
        if "headers" in parameter_names:
            exec_args["headers"] = auth_context.headers

    # Framework handlers routinely expect a request object even when no auth
    # provider is configured.  Supply a lightweight stand-in so direct calls
    # behave like HTTP requests.
    if "request" in parameter_names:
        exec_args.setdefault("request", MockRequest(arguments, auth_context))

    return exec_args


def _decode_content(content: Any) -> Any:
    if isinstance(content, (bytes, bytearray)):
        text = bytes(content).decode(errors="replace")
        try:
            return json.loads(text)
        except (TypeError, ValueError):
            return text
    if isinstance(content, str):
        try:
            return json.loads(content)
        except (TypeError, ValueError):
            return content
    return content


def normalize_result(result: Any) -> Any:
    """Convert framework return values into JSON-serialisable data."""
    if result is None:
        return None
    # Fast path for the overwhelmingly common JSON-native results:
    # exact builtin types skip the hasattr duck-typing chain below.
    if type(result) in (dict, list, str, int, float, bool):
        return result

    # Flask/Django-style ``(body, status[, headers])`` tuples: the payload
    # is the first element; the numeric status is transport metadata.
    if isinstance(result, tuple) and 2 <= len(result) <= 3:
        second = result[1]
        if isinstance(second, int) and not isinstance(second, bool) and 100 <= second <= 599:
            return normalize_result(result[0])
        if isinstance(second, dict) and len(result) == 2:
            return normalize_result(result[0])

    # Scalars that JSON cannot represent natively but ``str``/value handles.
    if isinstance(result, Enum):
        return normalize_result(result.value)
    if isinstance(result, (datetime, date, time, Decimal, UUID, Path)):
        return str(result)
    if isinstance(result, (bytes, bytearray)):
        return _decode_content(bytes(result))
    if isinstance(result, (set, frozenset)):
        return [normalize_result(item) for item in result]

    # Pydantic models / arbitrary objects with model_dump.
    if hasattr(result, "model_dump") and callable(result.model_dump):
        try:
            return normalize_result(result.model_dump())
        except TypeError:
            pass

    # Flask responses.
    if hasattr(result, "get_json") and callable(result.get_json):
        try:
            payload = result.get_json()
            if payload is not None:
                return payload
        except Exception:
            pass

    # Django REST Framework responses carry ``data`` + ``status_code``.
    # Requiring the status attribute avoids unwrapping unrelated objects
    # that merely happen to have a ``data`` attribute.
    if hasattr(result, "data") and hasattr(result, "status_code"):
        try:
            return normalize_result(result.data)
        except Exception:
            pass

    # Werkzeug/Flask responses expose their body via ``get_data``.
    if callable(getattr(result, "get_data", None)):
        try:
            return _decode_content(result.get_data(as_text=True))
        except Exception:
            pass

    # Raw HTTP responses (Django HttpResponse, Starlette/aiohttp Response, ...).
    content: Any = None
    if hasattr(result, "content"):
        content = result.content
    elif hasattr(result, "body"):
        content = result.body
    if content is not None:
        return _decode_content(content)

    if hasattr(result, "text") and callable(result.text):
        try:
            text = result.text()
        except Exception:
            text = None
        # aiohttp's ``ClientResponse.text`` is a coroutine function; its
        # return value is a coroutine, not text — never leak it (or its
        # repr) into a tool result.
        if isinstance(text, str):
            try:
                return json.loads(text)
            except (TypeError, ValueError):
                return text

    if isinstance(result, (dict, list, tuple, str, int, float, bool)):
        if isinstance(result, tuple):
            return [normalize_result(item) for item in result]
        return result

    return str(result)


def serialize_result(result: Any) -> str:
    """Serialise a tool result into the text payload of a MCP content block."""
    normalized = normalize_result(result)
    if isinstance(normalized, str):
        return normalized
    return json.dumps(normalized, default=str, ensure_ascii=False, indent=2)
