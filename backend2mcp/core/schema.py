"""Schema conversion utilities.

Turns Python type hints, Pydantic models, dataclasses and framework path
parameters into JSON Schema fragments suitable for MCP ``inputSchema``.
"""

from __future__ import annotations

import collections.abc
import inspect
import json
import re
import types
from dataclasses import MISSING as DATACLASS_MISSING
from dataclasses import fields as dataclass_fields
from dataclasses import is_dataclass
from datetime import date, datetime, time
from decimal import Decimal
from enum import Enum
from pathlib import Path, PurePath
from typing import (
    Annotated,
    Any,
    Literal,
    Union,
    cast,
    get_args,
    get_origin,
    get_type_hints,
)
from uuid import UUID

from pydantic import BaseModel
from pydantic_core import PydanticUndefined

from backend2mcp.core.exceptions import SchemaConversionError
from backend2mcp.core.utils import cached_signature, cached_type_hints

# Parameter names that are framework plumbing, not MCP tool arguments.
DEFAULT_EXCLUDED_PARAMS = frozenset(
    {"request", "self", "cls", "headers", "auth_context", "response"}
)

_BRACE_PATTERN = re.compile(r"\{(?P<name>[^{}:/]+)(?::(?P<conv>[^{}]+))?\}")
_ANGLE_PATTERN = re.compile(r"<(?:(?P<conv>[\w.]+(?:\([^>]*\))?):)?(?P<name>\w+)>")
# Bottle/Sanic angle style is name-first: <id:int>, <id:int=5>
_ANGLE_NAME_FIRST_PATTERN = re.compile(
    r"<(?P<name>\w+)(?::(?P<conv>[\w.]+(?:\([^>]*\))?)(?:=[^>]*)?)?>"
)
# Bottle colon style only counts at a segment boundary, so a literal
# segment like ``12:30`` is not mistaken for a parameter.
_COLON_PATTERN = re.compile(r"(?<=/):(?P<name>\w+)")


def converter_token_schema(conv: str | None) -> dict[str, Any]:
    """Map a path-converter token (``int``, ``\\d+``, ``uuid``...) to a schema."""
    if not conv:
        return {"type": "string"}
    token = conv.strip().lower()
    if token in ("int", "integer", "long") or r"\d" in token:
        return {"type": "integer"}
    if token in ("float", "double", "decimal", "number"):
        return {"type": "number"}
    if token in ("uuid", "guid"):
        return {"type": "string", "format": "uuid"}
    return {"type": "string"}


def converter_instance_schema(converter: Any) -> dict[str, Any]:
    """Map a framework converter *instance* to a schema by class name."""
    name = type(converter).__name__.lower()
    if "integer" in name or name.startswith("int"):
        return {"type": "integer"}
    if "float" in name or "decimal" in name:
        return {"type": "number"}
    if "uuid" in name:
        return {"type": "string", "format": "uuid"}
    return {"type": "string"}


def _json_safe(value: Any) -> Any:
    """Make a default value safe to embed in a JSON schema."""
    if isinstance(value, Enum):
        return value.value
    if value is PydanticUndefined or value is inspect.Parameter.empty:
        return None
    try:
        return json.loads(json.dumps(value, default=str))
    except (TypeError, ValueError):
        return str(value)


def _basic_type(typ: Any) -> dict[str, Any] | None:
    """Map scalar Python types to JSON Schema."""
    if typ is str:
        return {"type": "string"}
    if typ is bool:
        return {"type": "boolean"}
    if typ is int:
        return {"type": "integer"}
    if typ is float:
        return {"type": "number"}
    if typ is bytes or typ is bytearray:
        return {"type": "string", "format": "binary"}
    if typ is datetime:
        return {"type": "string", "format": "date-time"}
    if typ is date:
        return {"type": "string", "format": "date"}
    if typ is time:
        return {"type": "string", "format": "time"}
    if typ is UUID:
        return {"type": "string", "format": "uuid"}
    if typ is Decimal:
        return {"type": "number"}
    if typ in (Path, PurePath) or (
        inspect.isclass(typ) and issubclass(typ, PurePath)
    ):
        return {"type": "string", "format": "path"}
    return None


def type_to_json_schema(
    typ: Any, field_name: str | None = None, _seen: frozenset[Any] | None = None
) -> dict[str, Any]:
    """Convert a Python type to a JSON Schema dictionary.

    Supports scalars, ``Optional``/unions (including PEP 604 ``|``),
    ``Literal``, Enums, Pydantic models, dataclasses, sequences, mappings,
    ``Annotated`` metadata and recursive model definitions.
    """
    if typ is None or typ is type(None) or typ is getattr(types, "NoneType", type(None)):
        return {"type": "null"}
    if typ is Any or typ is inspect.Parameter.empty:
        return {}

    seen = _seen or frozenset()
    origin = get_origin(typ)
    args = get_args(typ)

    # Annotated[T, ...] — unwrap and pull out descriptions.
    if origin is Annotated:
        if not args:
            return {}
        schema = type_to_json_schema(args[0], field_name, seen)
        for meta in args[1:]:
            description = getattr(meta, "description", None)
            if description:
                schema["description"] = description
        return schema

    # Literal["a", "b"] -> enum.  Only claim a scalar ``type`` when every
    # value shares it; a mixed Literal[1, "a"] must not say "integer".
    if origin is Literal:
        values = list(args)

        def _literal_kind(value: Any) -> str | None:
            if isinstance(value, bool):
                return "boolean"
            if isinstance(value, int):
                return "integer"
            if isinstance(value, float):
                return "number"
            if isinstance(value, str):
                return "string"
            return None

        literal_schema: dict[str, Any] = {"enum": values}
        kinds = {_literal_kind(value) for value in values}
        if len(kinds) == 1 and None not in kinds:
            literal_schema["type"] = kinds.pop()
        return literal_schema

    # Optional[T], Union[A, B], A | B.  ``None`` is preserved as an
    # explicit null branch instead of being silently dropped.
    if origin in (Union, types.UnionType):
        non_none = [arg for arg in args if arg is not type(None)]
        if not non_none:
            return {"type": "null"}
        branches = [type_to_json_schema(arg, field_name, seen) for arg in non_none]
        if len(non_none) != len(args):
            branches.append({"type": "null"})
        if len(branches) == 1:
            return branches[0]
        return {"anyOf": branches}

    # Enums (checked before scalars because str-Enums subclass str).
    if inspect.isclass(typ) and issubclass(typ, Enum):
        values = [member.value for member in typ]
        sample = values[0] if values else None
        enum_type = "string"
        if isinstance(sample, bool):
            enum_type = "boolean"
        elif isinstance(sample, int):
            enum_type = "integer"
        elif isinstance(sample, float):
            enum_type = "number"
        return {"type": enum_type, "enum": values}

    # Pydantic models.
    if inspect.isclass(typ) and issubclass(typ, BaseModel):
        if typ in seen:
            return {"type": "object"}  # Recursive model — stop the cycle.
        nested = seen | {typ}
        model_type = cast(type[BaseModel], typ)
        properties: dict[str, Any] = {}
        required: list[str] = []
        for name, field_info in model_type.model_fields.items():
            field_schema = type_to_json_schema(field_info.annotation, name, nested)
            description = getattr(field_info, "description", None)
            if description:
                field_schema["description"] = description
            if not field_info.is_required():
                default = field_info.default
                if default is not PydanticUndefined:
                    field_schema["default"] = _json_safe(default)
            properties[name] = field_schema
            if field_info.is_required():
                required.append(name)
        result: dict[str, Any] = {"type": "object", "properties": properties}
        if required:
            result["required"] = required
        return result

    # Dataclasses.
    if inspect.isclass(typ) and is_dataclass(typ):
        if typ in seen:
            return {"type": "object"}
        nested = seen | {typ}
        try:
            hints = get_type_hints(typ, include_extras=True)
        except Exception:
            hints = getattr(typ, "__annotations__", {})
        properties = {}
        required = []
        for field in dataclass_fields(typ):
            annotation = hints.get(field.name, field.type)
            field_schema = type_to_json_schema(annotation, field.name, nested)
            has_default = (
                field.default is not DATACLASS_MISSING or field.default_factory is not DATACLASS_MISSING
            )
            if field.default is not DATACLASS_MISSING and field.default_factory is DATACLASS_MISSING:
                field_schema["default"] = _json_safe(field.default)
            properties[field.name] = field_schema
            if not has_default:
                required.append(field.name)
        result = {"type": "object", "properties": properties}
        if required:
            result["required"] = required
        return result

    # Sequences and mappings.
    if origin in (
        list,
        set,
        frozenset,
        collections.abc.Sequence,
        collections.abc.MutableSequence,
        collections.abc.Set,
        collections.abc.MutableSet,
        collections.abc.Iterable,
    ):
        item_schema = type_to_json_schema(args[0], field_name, seen) if args else {}
        return {"type": "array", "items": item_schema}

    if origin in (
        dict,
        collections.abc.Mapping,
        collections.abc.MutableMapping,
    ):
        if len(args) > 1:
            return {
                "type": "object",
                "additionalProperties": type_to_json_schema(args[1], field_name, seen),
            }
        return {"type": "object", "additionalProperties": True}

    if origin is tuple:
        if args and args[-1] is Ellipsis:
            return {
                "type": "array",
                "items": type_to_json_schema(args[0], field_name, seen) if args[0] is not Ellipsis else {},
            }
        return {"type": "array", "items": {}}

    # Bare builtin containers without parameters.
    if typ in (list, set, frozenset):
        return {"type": "array", "items": {}}
    if typ is dict:
        return {"type": "object", "additionalProperties": True}
    if typ is tuple:
        return {"type": "array", "items": {}}

    # Scalars and typed aliases like `list[str]` are handled above.
    basic = _basic_type(typ)
    if basic is not None:
        return basic

    # Unknown types default to string (matches the original behaviour).
    return {"type": "string"}


def schema_from_path(
    path: str,
    overrides: dict[str, str] | None = None,
    angle_style: str = "converter_first",
) -> dict[str, dict[str, Any]]:
    """Extract path parameter schemas from a framework route pattern.

    Recognises ``{id}`` / ``{id:int}`` / ``{id:\\d+}`` (FastAPI, Starlette,
    aiohttp), ``<id>`` / ``<int:id>`` (Flask, Django, Quart) and ``:id``
    (Bottle) styles, mapping converter tokens to JSON Schema types
    (``int`` → ``integer``, ``float`` → ``number``, ``uuid`` → ``string``
    with ``format: uuid``).  ``overrides`` maps a parameter name to a
    JSON Schema type and wins over the converter-derived type.

    ``angle_style="name_first"`` parses Bottle/Sanic's ``<id:int>``
    convention instead of Flask/Django's ``<int:id>``.
    """
    overrides = overrides or {}
    angle_pattern = _ANGLE_NAME_FIRST_PATTERN if angle_style == "name_first" else _ANGLE_PATTERN
    params: dict[str, dict[str, Any]] = {}
    for pattern in (_BRACE_PATTERN, angle_pattern, _COLON_PATTERN):
        for match in pattern.finditer(path):
            groups = match.groupdict()
            name = groups["name"]
            if name in params:
                continue
            schema = converter_token_schema(groups.get("conv"))
            if name in overrides:
                schema = {"type": overrides[name]}
            params[name] = schema
    return params


_STRING_ANNOTATION_NAMES: dict[str, Any] = {
    "str": str,
    "int": int,
    "float": float,
    "bool": bool,
    "bytes": bytes,
    "bytearray": bytearray,
    "dict": dict,
    "list": list,
    "set": set,
    "frozenset": frozenset,
    "tuple": tuple,
    "Any": Any,
    "datetime": datetime,
    "date": date,
    "time": time,
    "UUID": UUID,
    "Decimal": Decimal,
    "Path": Path,
}


def _resolve_string_annotation(annotation: str, func: Any) -> Any:
    """Best-effort resolution of a string annotation (forward reference).

    ``get_type_hints`` already failed (e.g. the referenced type is local
    to the defining function), so try evaluating against the function's
    globals plus common typing names, then fall back to a bare-name map.
    """
    text = annotation.strip().strip("'\"")
    namespace: dict[str, Any] = dict(_STRING_ANNOTATION_NAMES)
    namespace.update(vars(__import__("typing")))
    globals_ns = dict(getattr(func, "__globals__", {}) or {})
    namespace.update(globals_ns)
    try:
        return eval(text, namespace, {})  # noqa: S307 - annotations are code we introspect, not user input
    except Exception:
        pass
    return _STRING_ANNOTATION_NAMES.get(text, str)


def _concrete_base_annotation(annotation: Any, func: Any) -> Any:
    """Resolve string annotations and unwrap ``Annotated`` to its base type."""
    if isinstance(annotation, str):
        annotation = _resolve_string_annotation(annotation, func)
    if get_origin(annotation) is Annotated:
        args = get_args(annotation)
        if args:
            return _concrete_base_annotation(args[0], func)
    return annotation


def _is_strong_annotation(annotation: Any, func: Any) -> bool:
    """True when a handler annotation says more than the path converter did.

    ``str``/``Any`` annotations are weak (they are the default guess), so a
    path converter such as ``<int:id>`` still wins over ``id: str``.  Any
    other annotation (``int``, a model, ``list[...]``...) wins over the
    generic string schema derived from the path.
    """
    base = _concrete_base_annotation(annotation, func)
    return base not in (str, Any, object, inspect.Parameter.empty)


def extract_schema_from_signature(
    func: Any,
    additional_params: dict[str, Any] | None = None,
    path_params: dict[str, Any] | None = None,
    exclude: set[str] | frozenset[str] | None = None,
) -> dict[str, Any]:
    """Extract a JSON input schema from a callable's signature.

    Args:
        func: Callable to introspect.
        additional_params: Extra properties to merge in (e.g. body fields).
        path_params: Path parameter schemas that take precedence.
        exclude: Parameter names to ignore entirely.
    """
    excluded = DEFAULT_EXCLUDED_PARAMS | set(exclude or ())
    sig = cached_signature(func)
    if sig is None:
        try:
            sig = inspect.signature(func)
        except (TypeError, ValueError) as exc:
            raise SchemaConversionError(f"Failed to inspect function signature: {exc}") from exc

    hints = cached_type_hints(func)

    properties: dict[str, Any] = {}
    required: list[str] = []

    for name, param in sig.parameters.items():
        if name in excluded:
            continue
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue

        annotation = hints.get(name, param.annotation)
        if annotation is inspect.Parameter.empty:
            annotation = str
        if isinstance(annotation, str):
            annotation = _resolve_string_annotation(annotation, func)
        if path_params and name in path_params and not _is_strong_annotation(annotation, func):
            # Converter-derived schema wins over weak (str/Any) annotations,
            # but a concrete annotation such as ``id: int`` wins over the
            # generic string default for a bare ``{id}`` path parameter.
            field_schema = dict(path_params[name])
        else:
            field_schema = type_to_json_schema(annotation, name)

        if param.default is not inspect.Parameter.empty:
            field_schema["default"] = _json_safe(param.default)
        else:
            required.append(name)
        properties[name] = field_schema

    if path_params:
        for name, field_schema in path_params.items():
            if name not in properties:
                properties[name] = dict(field_schema)
                required.append(name)

    if additional_params:
        for name, field_schema in additional_params.items():
            properties[name] = field_schema
            if name not in required:
                required.append(name)

    result: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        result["required"] = required
    return result


def route_to_description(method: str, path: str) -> str:
    """Generate a human-readable description for a route."""
    return f"{method.upper()} {path}"
