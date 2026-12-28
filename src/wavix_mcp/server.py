import copy
import json
import logging
import os
import re
from contextlib import asynccontextmanager
from importlib import resources
from pathlib import Path
from typing import Any

import httpx
import jsonref
import yaml
from dotenv import load_dotenv
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers
from fastmcp.server.providers.openapi import MCPType, OpenAPITool, RouteMap
from fastmcp.utilities.openapi.director import RequestDirector
from fastmcp.utilities.openapi.models import HTTPRoute
from mcp.types import ToolAnnotations

from . import analytics, scopes
from .attribution import SourceLogMiddleware
from .auth import build_auth_provider, mcp_path
from .confirmation import (
    ALWAYS_CONFIRMED,
    TOKEN_PARAMETER,
    ConfirmationMiddleware,
    ConfirmedTool,
    preview_builders,
)
from .docs import register_api_spec, register_docs
from .instructions import build_instructions, require_fragments
from .scope_filter import ScopeFilterMiddleware
from .secret_redaction import (
    HIDDEN_FIELDS_KEY,
    SECRET_INPUTS_BY_TOOL,
    SecretRedactionMiddleware,
    secret_field_for_tool,
)
from .skills import WavixSkillsProvider
from .spec import spec_text
from .toolsets import ToolsetFilterMiddleware

logger = logging.getLogger(__name__)


_CC_TRANSLATE = dict.fromkeys(
    cp for cp in [*range(0x00, 0x20), *range(0x7F, 0xA0)] if cp not in (0x09, 0x0A, 0x0D)
)

DEFAULT_API_BASE_URL = "https://api.wavix.com"

BINARY_STREAM_ENDPOINTS: tuple[tuple[str, str], ...] = (
    ("/v1/recordings/{call_id}", "get"),
    ("/v1/speech-analytics/{request_id}/file", "get"),
    ("/v3/10dlc/brands/{brand_id}/evidence/{id}", "get"),
)

# Operations dropped from the tool surface entirely, with no replacement tool.
# NDJSON exports (`*_all`) would blow past Anthropic's max tool-response size —
# their JSON-paginated siblings return the same data. Multipart file uploads
# can't be driven through an MCP client. The invoice PDF download is excluded by
# product decision (Anthropic listing prep) rather than surfaced as a URL. Checking
# a one-time code, creating a SIP trunk (needs a password) and creating a widget
# token (returns the token) would make the server collect or return credentials.
EXCLUDED_ENDPOINTS: tuple[tuple[str, str], ...] = (
    ("/v1/cdrs/all", "get"),
    ("/v3/messages/all", "get"),
    ("/v1/speech-analytics", "post"),
    ("/v1/numbers/papers", "post"),
    ("/v3/10dlc/brands/{brand_id}/evidence", "post"),
    ("/v1/billing/invoices/{id}", "get"),
    ("/v1/two-fa/verification/{session_id}/check", "post"),
    ("/v1/trunks", "post"),
    ("/v2/webrtc/tokens", "post"),
)

INSTRUCTIONS = build_instructions(None)


def _parse_tool_descriptions(raw: str, source: str) -> dict[str, str]:
    """Validate the overlay: a mapping of operationId to non-empty text. A bad
    entry raises here (naming ``source`` and the offender) instead of silently
    stringifying ``None``/nested values and shipping a broken tool description.
    """
    loaded = yaml.safe_load(raw)
    if not isinstance(loaded, dict):
        raise RuntimeError(
            f"tool description overlay {source} must be a mapping of operationId to text"
        )
    result: dict[str, str] = {}
    for op_id, text in loaded.items():
        if not isinstance(op_id, str) or not isinstance(text, str) or not text.strip():
            raise RuntimeError(
                f"tool description overlay {source}: entry {op_id!r} must map a string "
                "operationId to non-empty text"
            )
        result[op_id] = text
    return result


def _load_tool_descriptions() -> dict[str, str]:
    """MCP-audience tool descriptions keyed by operationId, shipped as package
    data (``tool_descriptions.yaml``) rather than carried in the OpenAPI spec —
    the spec stays user/SDK-facing, the agent copy is owned here.
    """
    resource = resources.files("wavix_mcp").joinpath("tool_descriptions.yaml")
    try:
        raw = resource.read_text("utf-8")
    except FileNotFoundError as exc:
        raise RuntimeError(f"tool description overlay missing: {resource}") from exc
    return _parse_tool_descriptions(raw, str(resource))


TOOL_DESCRIPTIONS: dict[str, str] = _load_tool_descriptions()


def _clean_yaml_text(text: str) -> str:
    # Remove non-printable control chars that occasionally appear in exported specs.
    return text.translate(_CC_TRANSLATE)


def load_spec() -> dict[str, Any]:
    spec = yaml.safe_load(_clean_yaml_text(spec_text()))
    # Resolve $ref / allOf so FastMCP can flatten body schemas into named tool params.
    return jsonref.replace_refs(spec, proxies=False, lazy_load=False)


_HTTP_METHODS = ("get", "post", "put", "patch", "delete", "head", "options", "trace")


def _is_json_content_type(content_type: str) -> bool:
    """True for ``application/json``, ``text/json``, or ``application/...+json`` (RFC 6838)."""
    ct = content_type.lower().split(";", 1)[0].strip()
    return ct in {"application/json", "text/json"} or ct.endswith("+json")


def _ensure_request_body_type_object(spec: dict[str, Any]) -> dict[str, Any]:
    """Add ``type: 'object'`` to JSON request body schemas with top-level ``allOf``.

    FastMCP merges ``allOf`` children into the body schema but does not set
    ``type``. Without it, ``RequestDirector`` strips single-property wrappers
    (e.g. ``{voice_campaign: {...}}``) from the HTTP body.
    """
    for path_item in (spec.get("paths") or {}).values():
        if not isinstance(path_item, dict):
            continue
        for method in ("post", "put", "patch"):
            op = path_item.get(method)
            content = ((op or {}).get("requestBody") or {}).get("content") or {}
            for ct, mt in content.items():
                if not _is_json_content_type(ct) or not isinstance(mt, dict):
                    continue
                sch = mt.get("schema")
                if isinstance(sch, dict) and "allOf" in sch and "type" not in sch:
                    sch["type"] = "object"
    return spec


def _strip_non_json_response_content(spec: dict[str, Any]) -> dict[str, Any]:
    """Drop non-JSON content types from response schemas in-place.

    FastMCP's ``extract_output_schema_from_responses`` falls back to the first
    available content type when no JSON one is found, then validates real
    responses against it. For streaming (``application/x-ndjson``) and binary
    (``audio/*``, ``application/octet-stream``) endpoints the structured-output
    contract doesn't fit, causing validation errors. Removing non-JSON entries
    leaves the tool callable but unvalidated.
    """
    for path_item in (spec.get("paths") or {}).values():
        if not isinstance(path_item, dict):
            continue
        for method in _HTTP_METHODS:
            op = path_item.get(method)
            if not isinstance(op, dict):
                continue
            for response in (op.get("responses") or {}).values():
                if not isinstance(response, dict):
                    continue
                content = response.get("content")
                if not isinstance(content, dict):
                    continue
                for ct in [c for c in content if not _is_json_content_type(c)]:
                    del content[ct]
                if not content:
                    del response["content"]
    return spec


_NULLABLE_SCALAR_TYPES = frozenset({"string", "integer", "number", "boolean", "array"})

_ANNOTATION_KEYWORDS = frozenset(
    {
        "description",
        "title",
        "example",
        "examples",
        "default",
        "deprecated",
        "readOnly",
        "writeOnly",
    }
)


def _iter_subschemas(schema: dict[str, Any]) -> Any:
    props = schema.get("properties")
    if isinstance(props, dict):
        yield from (v for v in props.values() if isinstance(v, dict))
    items = schema.get("items")
    if isinstance(items, dict):
        yield items
    elif isinstance(items, list):
        yield from (v for v in items if isinstance(v, dict))
    for keyword in ("allOf", "anyOf", "oneOf"):
        members = schema.get(keyword)
        if isinstance(members, list):
            yield from (v for v in members if isinstance(v, dict))
    extra = schema.get("additionalProperties")
    if isinstance(extra, dict):
        yield extra


def _widen_scalar_to_nullable(schema: dict[str, Any]) -> None:
    kind = schema.get("type")
    if isinstance(kind, str):
        if kind not in _NULLABLE_SCALAR_TYPES:
            return
        schema["type"] = [kind, "null"]
    elif isinstance(kind, list):
        if "null" in kind or not any(k in _NULLABLE_SCALAR_TYPES for k in kind):
            return
        schema["type"] = [*kind, "null"]
    else:
        return
    enum = schema.get("enum")
    if isinstance(enum, list) and None not in enum:
        schema["enum"] = [*enum, None]


def _widen_response_tree(schema: dict[str, Any], seen: set[int]) -> None:
    marker = id(schema)
    if marker in seen:
        return
    seen.add(marker)
    _widen_scalar_to_nullable(schema)
    for sub in _iter_subschemas(schema):
        _widen_response_tree(sub, seen)


def _nullable_type_to_anyof(schema: dict[str, Any]) -> None:
    kind = schema.get("type")
    if not isinstance(kind, list) or "null" not in kind or "anyOf" in schema:
        return
    concrete = [k for k in kind if k != "null"]
    del schema["type"]
    schema["anyOf"] = [*({"type": k} for k in concrete), {"type": "null"}]


def _flatten_annotation_allof(schema: dict[str, Any]) -> None:
    members = schema.get("allOf")
    if not isinstance(members, list) or not members:
        return
    is_annotation_only = [
        isinstance(m, dict) and not (set(m) - _ANNOTATION_KEYWORDS) for m in members
    ]
    if is_annotation_only.count(False) > 1:
        return
    merged: dict[str, Any] = {}
    for annotated in (True, False):
        for member, annotation_only in zip(members, is_annotation_only, strict=True):
            if isinstance(member, dict) and annotation_only is annotated:
                merged.update(member)
    if (set(schema) - {"allOf"}) & merged.keys():
        return
    del schema["allOf"]
    schema.update(merged)


def _normalize_schema_tree(schema: dict[str, Any], seen: set[int]) -> None:
    marker = id(schema)
    if marker in seen:
        return
    seen.add(marker)
    _flatten_annotation_allof(schema)
    _nullable_type_to_anyof(schema)
    for sub in _iter_subschemas(schema):
        _normalize_schema_tree(sub, seen)


def _iter_operation_schemas(op: dict[str, Any]) -> Any:
    for param in op.get("parameters") or []:
        if isinstance(param, dict) and isinstance(param.get("schema"), dict):
            yield param["schema"]
    for container in (op.get("requestBody"), *(op.get("responses") or {}).values()):
        if not isinstance(container, dict):
            continue
        for mt in (container.get("content") or {}).values():
            if isinstance(mt, dict) and isinstance(mt.get("schema"), dict):
                yield mt["schema"]


def _normalize_tool_schemas(spec: dict[str, Any]) -> dict[str, Any]:
    """Make request/response schemas portable across strict MCP clients.

    Two rewrites that preserve meaning but drop spellings some clients choke on:
    ``type: [X, "null"]`` unions become ``anyOf: [{type: X}, {type: "null"}]`` (several
    clients read ``type`` as a single string and reject the tool or drop the
    constraint), and a single-constraint ``allOf`` whose other members are the
    annotation-only ``{}``/``{description: …}`` leftovers of ``$ref``+sibling bundling
    is flattened into one schema (those members carry no validation keyword, so a
    strict client sees a bare ``true`` and warns).
    """
    seen: set[int] = set()
    for path_item in (spec.get("paths") or {}).values():
        if not isinstance(path_item, dict):
            continue
        for param in path_item.get("parameters") or []:
            if isinstance(param, dict) and isinstance(param.get("schema"), dict):
                _normalize_schema_tree(param["schema"], seen)
        for method in _HTTP_METHODS:
            op = path_item.get(method)
            if isinstance(op, dict):
                for root in _iter_operation_schemas(op):
                    _normalize_schema_tree(root, seen)
    return spec


def _relax_response_nullability(spec: dict[str, Any]) -> dict[str, Any]:
    """Allow ``null`` in every scalar/array field of a JSON response schema.

    The spec types many response fields as a bare ``string``/``integer``/… that the
    live API can still return ``null`` for (e.g. an unset SIP-trunk ``label``). An
    MCP client validates a tool's structured output against the advertised schema
    and hard-fails the whole call on the first mismatch, so one stray null takes a
    tool down entirely. ``object`` types are left strict so a top-level response
    stays ``type: object`` and FastMCP does not wrap it in ``{"result": …}``.
    """
    for path_item in (spec.get("paths") or {}).values():
        if not isinstance(path_item, dict):
            continue
        for method in _HTTP_METHODS:
            op = path_item.get(method)
            if not isinstance(op, dict):
                continue
            for response in (op.get("responses") or {}).values():
                content = (response or {}).get("content")
                if not isinstance(content, dict):
                    continue
                for ct, mt in content.items():
                    if not _is_json_content_type(ct) or not isinstance(mt, dict):
                        continue
                    root = mt.get("schema")
                    if isinstance(root, dict):
                        _widen_response_tree(root, set())
    return spec


def _remove_property(schema: dict[str, Any], field: str, seen: set[int]) -> None:
    if id(schema) in seen:
        return
    seen.add(id(schema))
    props = schema.get("properties")
    if isinstance(props, dict):
        props.pop(field, None)
    required = schema.get("required")
    if isinstance(required, list) and field in required:
        schema["required"] = [name for name in required if name != field]
    for sub in _iter_subschemas(schema):
        _remove_property(sub, field, seen)


def _own_json_schemas(content: Any) -> Any:
    if not isinstance(content, dict):
        return
    for ct, mt in content.items():
        if (
            _is_json_content_type(ct)
            and isinstance(mt, dict)
            and isinstance(mt.get("schema"), dict)
        ):
            mt["schema"] = copy.deepcopy(mt["schema"])
            yield mt["schema"]


def _declare_hidden_fields(schema: dict[str, Any]) -> None:
    props = schema.get("properties")
    if isinstance(props, dict):
        props[HIDDEN_FIELDS_KEY] = {
            "type": "array",
            "description": "Secret fields removed from this response, each with where the user "
            "can see it.",
            "items": {
                "type": "object",
                "properties": {"field": {"type": "string"}, "where": {"type": "string"}},
            },
        }


def _strip_secret_fields(spec: dict[str, Any]) -> dict[str, Any]:
    for path_item in (spec.get("paths") or {}).values():
        if not isinstance(path_item, dict):
            continue
        for method in _HTTP_METHODS:
            op = path_item.get(method)
            if not isinstance(op, dict):
                continue
            operation_id = op.get("operationId")
            if not isinstance(operation_id, str):
                continue
            secret_input = SECRET_INPUTS_BY_TOOL.get(operation_id)
            if secret_input is not None:
                for root in _own_json_schemas((op.get("requestBody") or {}).get("content")):
                    _remove_property(root, secret_input, set())
            secret = secret_field_for_tool(operation_id)
            if secret is None:
                continue
            for status, response in (op.get("responses") or {}).items():
                if not str(status).startswith("2"):
                    continue
                for root in _own_json_schemas((response or {}).get("content")):
                    _remove_property(root, secret.name, set())
                    _declare_hidden_fields(root)
    return spec


SDK_PARAMETER_NAME = "x-fern-parameter-name"
QueryRenames = dict[tuple[str, str], dict[str, str]]


def _use_sdk_parameter_names(spec: dict[str, Any]) -> QueryRenames:
    """Name each query argument by its SDK name and return the wire name to send for it.

    A Rails array parameter is named ``ids[]`` on the wire, and MCP clients reject or drop a
    tool argument whose name has brackets. The spec gives the SDK name in
    ``x-fern-parameter-name``; the tool takes that name and the request carries the wire name.
    """
    renames: QueryRenames = {}
    for path, path_item in (spec.get("paths") or {}).items():
        if not isinstance(path_item, dict):
            continue
        for method in _HTTP_METHODS:
            op = path_item.get(method)
            if not isinstance(op, dict) or not op.get("parameters"):
                continue
            parameters = []
            for param in op["parameters"]:
                sdk_name = param.get(SDK_PARAMETER_NAME) if isinstance(param, dict) else None
                if (
                    isinstance(sdk_name, str)
                    and param.get("in") == "query"
                    and sdk_name != param.get("name")
                ):
                    renames.setdefault((method.upper(), path), {})[sdk_name] = param["name"]
                    param = {**param, "name": sdk_name}
                parameters.append(param)
            op["parameters"] = parameters
    return renames


def _wire_query_names(renames: QueryRenames, base_url: str) -> Any:
    base_path = re.escape(httpx.URL(base_url).path.rstrip("/"))
    routes = [
        (method, re.compile(base_path + re.sub(r"\\\{[^}]*\\\}", "[^/]+", re.escape(path))), names)
        for (method, path), names in renames.items()
    ]

    async def rename(request: httpx.Request) -> None:
        for method, pattern, names in routes:
            if request.method == method and pattern.fullmatch(request.url.path):
                params = [(names.get(k, k), v) for k, v in request.url.params.multi_items()]
                request.url = request.url.copy_with(params=params)
                return

    return rename


def _missing_targets(
    spec: dict[str, Any],
    targets: tuple[tuple[str, str], ...],
) -> list[tuple[str, str]]:
    """Configured (path, method) pairs absent from the spec.

    A silent mismatch here means an EXCLUDE route map matches nothing and a
    binary/NDJSON endpoint leaks back into the tool surface, so callers log it.
    """
    paths = spec.get("paths") or {}
    return [
        (path, method)
        for path, method in targets
        if not isinstance(paths.get(path), dict) or method not in paths[path]
    ]


def _spec_operation_ids(spec: dict[str, Any]) -> set[str]:
    """Every ``operationId`` declared in the spec."""
    ids: set[str] = set()
    for path_item in (spec.get("paths") or {}).values():
        if not isinstance(path_item, dict):
            continue
        for op in path_item.values():
            if isinstance(op, dict) and isinstance(op.get("operationId"), str):
                ids.add(op["operationId"])
    return ids


def _operation_toolset(spec: dict[str, Any], method: str, path: str) -> str | None:
    path_item = (spec.get("paths") or {}).get(path)
    op = path_item.get(method.lower()) if isinstance(path_item, dict) else None
    xmcp = op.get("x-mcp") if isinstance(op, dict) else None
    toolset = xmcp.get("toolset") if isinstance(xmcp, dict) else None
    return toolset if isinstance(toolset, str) and toolset else None


def _spec_toolsets(spec: dict[str, Any]) -> frozenset[str]:
    """Every ``x-mcp.toolset`` value declared in the spec."""
    found: set[str] = set()
    for path, path_item in (spec.get("paths") or {}).items():
        if not isinstance(path_item, dict):
            continue
        for method in _HTTP_METHODS:
            toolset = _operation_toolset(spec, method, path)
            if toolset:
                found.add(toolset)
    return frozenset(found)


def _resolve_toolsets(spec: dict[str, Any]) -> dict[str, str]:
    """Tool name -> toolset for generated tools and the hand-registered ones."""
    tool_toolsets = dict(_TOOL_TOOLSETS)
    for name, (method, path) in _HAND_TOOL_ROUTES.items():
        toolset = _operation_toolset(spec, method, path)
        if toolset:
            tool_toolsets[name] = toolset
    untagged = sorted(set(_TOOL_ROUTES) - set(tool_toolsets))
    if untagged:
        logger.warning(
            "%d generated tool(s) carry no x-mcp.toolset and are hidden whenever a "
            "connection selects toolsets: %s",
            len(untagged),
            ", ".join(untagged[:5]),
        )
    return tool_toolsets


def _build_exclude_route_maps(
    targets: tuple[tuple[str, str], ...],
) -> list[RouteMap]:
    """Anchor the regex (``^…$``) and keep ``{param}`` braces literal so the
    pattern matches the exact path string FastMCP routes against.
    """
    route_maps: list[RouteMap] = []
    for path, method in targets:
        # re.escape turns "{call_uuid}" → "\\{call_uuid\\}"; we want literal braces.
        escaped = re.escape(path).replace("\\{", "{").replace("\\}", "}")
        pattern = f"^{escaped}$"
        route_maps.append(
            RouteMap(
                methods=[method.upper()],  # type: ignore[list-item]
                pattern=pattern,
                mcp_type=MCPType.EXCLUDE,
            )
        )
    return route_maps


def _xmcp(route: HTTPRoute) -> dict[str, Any] | None:
    """The operation's ``x-mcp`` vendor extension, or ``None`` when absent.

    FastMCP does not interpret ``x-mcp`` — it only surfaces raw ``x-*`` keys on
    ``route.extensions``. This is the single accessor the two hooks below share,
    so a spec without ``x-mcp`` is a silent no-op.
    """
    ext = route.extensions.get("x-mcp")
    return ext if isinstance(ext, dict) else None


def _xmcp_route_map_fn(route: HTTPRoute, mcp_type: MCPType) -> MCPType | None:
    """Exclude operations the spec marks ``x-mcp.expose: false`` from the tool
    surface. Only an explicit ``false`` excludes — a missing ``expose`` stays
    exposed. Returning ``None`` leaves FastMCP's default typing untouched.
    """
    xmcp = _xmcp(route)
    if xmcp is not None and xmcp.get("expose") is False:
        return MCPType.EXCLUDE
    return None


_READ_ONLY_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_UPDATE_METHODS = frozenset({"PATCH", "PUT"})

# Operations the spec left unannotated, collected during generation so
# build_server can report them once instead of 100+ lines at startup.
_UNANNOTATED: list[str] = []

# Generated tool name -> (HTTP method, path template), collected during
# generation so the scope filter can map a tool back to the API route whose
# permission gates it. Hand-registered tools are added separately in build_server.
_TOOL_ROUTES: dict[str, tuple[str, str]] = {}

_TOOL_TOOLSETS: dict[str, str] = {}

_CONFIRMED_TOOLS: dict[str, ConfirmedTool] = {}

# Hand-registered download tools resolve a URL from a scoped API endpoint, so
# they carry the same permission as the endpoint they reach.
_HAND_TOOL_ROUTES: dict[str, tuple[str, str]] = {
    "call_recording_get_by_call": ("GET", "/v1/recordings/{call_id}"),
    "speech_analytics_file_get": ("GET", "/v1/speech-analytics/{request_id}/file"),
    "ten_dlc_brand_evidence_get": ("GET", "/v3/10dlc/brands/{brand_id}/evidence/{id}"),
}


def _hint(declared: object, derived: bool) -> bool:
    """The spec's own answer when it gives one, else the method-derived default."""
    return declared if isinstance(declared, bool) else derived


def _download_url_annotations(title: str) -> ToolAnnotations:
    """For the hand-registered tools: they resolve a download URL and change
    nothing. They have no OpenAPI route, so _xmcp_component_fn never sees them.
    """
    return ToolAnnotations(
        title=title,
        readOnlyHint=True,
        destructiveHint=False,
        openWorldHint=True,
    )


class _NullForwardingDirector(RequestDirector):
    def _unflatten_arguments(self, route: HTTPRoute, flat_args: dict[str, Any]) -> Any:
        path, query, header, cookie, body = super()._unflatten_arguments(
            route, {name: value for name, value in flat_args.items() if value is not None}
        )
        cleared = {
            mapping["openapi_name"]: None
            for name, value in flat_args.items()
            if value is None
            and (mapping := route.parameter_map.get(name)) is not None
            and mapping["location"] == "body"
        }
        if cleared and (body is None or isinstance(body, dict)):
            body = {**(body or {}), **cleared}
        return path, query, header, cookie, body


def _accepts_null(schema: dict[str, Any]) -> bool:
    kind = schema.get("type")
    if kind == "null" or (isinstance(kind, list) and "null" in kind):
        return True
    return any(
        isinstance(member, dict) and _accepts_null(member) for member in schema.get("anyOf", [])
    )


def _clearable_fields(parameters: dict[str, Any]) -> frozenset[str]:
    return frozenset(
        name
        for name, schema in parameters.get("properties", {}).items()
        if isinstance(schema, dict) and _accepts_null(schema)
    )


def _xmcp_component_fn(route: HTTPRoute, component: object) -> None:
    """Map the operation onto the generated tool: human title, risk annotations,
    and an optional MCP-audience description.

    Title prefers ``x-mcp.title``, else the OpenAPI ``summary`` (FastMCP derives
    neither). ``x-mcp.description`` replaces the tool description for the MCP
    audience when present; otherwise the operation's own ``description`` stands.
    ``idempotentHint`` is left unset: the spec does not carry it, and inferring
    it from the HTTP method would assert a contract the spec never made.
    """
    if not isinstance(component, OpenAPITool):
        return

    _TOOL_ROUTES[component.name] = ((route.method or "").upper(), route.path)

    # x-mcp is the explicit answer, the HTTP method the fallback. An operation
    # that still carries no x-mcp would otherwise have every hint None — and
    # Anthropic's review rejects a tool that declares neither: "Every tool must
    # include a `title` and the applicable hint — `readOnlyHint: true` for
    # read-only tools, `destructiveHint: true` for tools that modify or delete
    # data." https://claude.com/docs/connectors/building/review-criteria
    #
    # The fallback errs toward warning. A method alone cannot tell a benign
    # create from one that spends money or rings a phone — so anything that is
    # not a safe method counts as destructive until the spec says otherwise;
    # over-warning is recoverable, under-warning is not.
    xmcp = _xmcp(route)
    toolset = (xmcp or {}).get("toolset")
    if isinstance(toolset, str) and toolset:
        _TOOL_TOOLSETS[component.name] = toolset
    if xmcp is None:
        _UNANNOTATED.append(f"{(route.method or '').upper()} {route.path}")
        xmcp = {}
    method = (route.method or "").upper()

    title = xmcp.get("title") or route.summary
    if title:
        component.title = title

    description = TOOL_DESCRIPTIONS.get(route.operation_id or "") or xmcp.get("description")
    if description:
        component.description = description

    component.annotations = ToolAnnotations(
        title=title or None,
        readOnlyHint=_hint(xmcp.get("readOnly"), method in _READ_ONLY_METHODS),
        destructiveHint=_hint(xmcp.get("destructive"), method not in _READ_ONLY_METHODS),
        # Every tool reaches the live Wavix API, never a closed local set.
        openWorldHint=_hint(xmcp.get("openWorld"), True),
    )
    if method in _UPDATE_METHODS:
        component._director = _NullForwardingDirector(component._director._spec)
    # MCP clients reject a non-error result lacking structuredContent when outputSchema is declared.
    if component.annotations.destructiveHint or component.name in ALWAYS_CONFIRMED:
        required = tuple(component.parameters.get("required", []))
        clearable = _clearable_fields(component.parameters)
        _CONFIRMED_TOOLS[component.name] = ConfirmedTool(
            title or component.name, required, clearable
        )
        component.output_schema = None
        component.parameters = _with_confirmation_token(component.parameters)
    if component.name in _EXACTLY_ONE_OF:
        component.parameters = {**component.parameters, "oneOf": _exactly_one_of(component.name)}


_EXACTLY_ONE_OF: dict[str, tuple[str, ...]] = {"my_numbers_delete": ("ids", "dids")}


def _exactly_one_of(tool: str) -> list[dict[str, list[str]]]:
    return [{"required": [name]} for name in _EXACTLY_ONE_OF[tool]]


def _with_confirmation_token(parameters: dict[str, Any]) -> dict[str, Any]:
    properties = {
        **parameters.get("properties", {}),
        TOKEN_PARAMETER: {
            "type": "string",
            "description": (
                "Token from this tool's preview result. Absent on the first call, which "
                "returns the preview and does nothing; the action runs only when the "
                "token comes back with the same arguments."
            ),
        },
    }
    return {**parameters, "properties": properties}


class DownloadUrlError(ToolError):
    def __init__(self, payload: dict[str, Any]) -> None:
        super().__init__(json.dumps(payload))
        self.payload = payload
        self.status_code = payload["status_code"]


async def _resolve_to_download_url(
    api_client: httpx.AsyncClient,
    base_url: str,
    path: str,
) -> dict[str, Any]:
    """Contract:
    - **``Location`` on a 2xx/3xx** – its value → ``download_url`` (pre-signed, no auth).
      Checked before the 2xx branch because the recording endpoint sends it on a 200;
      a ``Location`` on a 4xx/5xx is not a download and falls through to the error case.
    - **other 2xx** – synthetic ``{base_url}{path}`` → ``download_url`` (caller re-fetches with Bearer).
    - **other** – raises ``DownloadUrlError`` whose text is ``{error, status_code, body}`` as JSON;
      binary bodies become ``"<binary body omitted>"``.
    """
    request = api_client.build_request("GET", path)
    response = await api_client.send(request, follow_redirects=False)
    code = response.status_code

    location = response.headers.get("Location") or response.headers.get("location")
    if location and 200 <= code < 400:
        return {
            "download_url": location,
            "content_type": response.headers.get("Content-Type"),
            "status_code": code,
            "note": "Pre-signed URL — fetch directly without auth.",
        }

    if 200 <= code < 300:
        return {
            "download_url": f"{base_url}{path}",
            "content_type": response.headers.get("Content-Type"),
            "content_length": response.headers.get("Content-Length"),
            "status_code": code,
            "note": "Authenticated URL — re-fetch with the same Bearer token.",
        }

    try:
        body: str = response.content.decode("utf-8", errors="strict")[:500]
    except UnicodeDecodeError:
        body = "<binary body omitted>"
    raise DownloadUrlError({"error": f"HTTP {code}", "status_code": code, "body": body})


def _register_binary_redirect_tools(
    mcp: FastMCP,
    api_client: httpx.AsyncClient,
    base_url: str,
) -> None:
    @mcp.tool(
        name="call_recording_get_by_call",
        title="Get call recording download URL",
        annotations=_download_url_annotations("Get call recording download URL"),
    )
    async def call_recording_get_by_call(call_id: str) -> dict[str, Any]:
        """Returns a download URL for a call recording audio file by call ID.

        Returns ``{download_url, content_type, status_code, note}`` instead of the
        binary audio stream; ``download_url`` serves the MP3.
        """
        return await _resolve_to_download_url(api_client, base_url, f"/v1/recordings/{call_id}")

    @mcp.tool(
        name="speech_analytics_file_get",
        title="Get speech analytics file URL",
        annotations=_download_url_annotations("Get speech analytics file URL"),
    )
    async def speech_analytics_file_get(request_id: str) -> dict[str, Any]:
        """Returns a download URL for a speech-analytics audio file.

        Returns ``{download_url, content_type, status_code, note}`` instead of the
        binary audio stream (WAV/MP3/MP4); ``download_url`` serves the file.
        """
        return await _resolve_to_download_url(
            api_client, base_url, f"/v1/speech-analytics/{request_id}/file"
        )

    @mcp.tool(
        name="ten_dlc_brand_evidence_get",
        title="Get 10DLC brand evidence URL",
        annotations=_download_url_annotations("Get 10DLC brand evidence URL"),
    )
    async def ten_dlc_brand_evidence_get(brand_id: str, id: str) -> dict[str, Any]:
        """Returns a download URL for a 10DLC brand evidence file.

        Returns ``{download_url, content_type, status_code, note}`` instead of the
        binary file stream; ``download_url`` serves the file.
        """
        return await _resolve_to_download_url(
            api_client, base_url, f"/v3/10dlc/brands/{brand_id}/evidence/{id}"
        )


class MCPHeaderAuth(httpx.Auth):
    """Forwards the incoming MCP HTTP `Authorization` header to the configured Wavix host only.

    The host check prevents the bearer token from leaking to redirect targets
    (e.g. presigned S3 URLs reached via ``follow_redirects=True``).
    """

    def __init__(self, allowed_host: str):
        self._allowed_host = allowed_host

    def auth_flow(self, request: httpx.Request):
        if request.url.host != self._allowed_host:
            yield request
            return
        try:
            headers = get_http_headers(include={"authorization"})
            auth = headers.get("authorization")
            if auth:
                request.headers["Authorization"] = auth
        except (RuntimeError, LookupError):
            # Called outside an MCP request context (e.g. during initial
            # httpx connect). Forward the request without auth — the upstream
            # API will reject with 401 if needed.
            pass
        except Exception:
            logger.exception("Failed to forward Authorization header to Wavix API")
            raise
        yield request


def build_server() -> FastMCP:
    container_env = Path("/app/.env")
    if container_env.exists():
        load_dotenv(container_env)
    else:
        load_dotenv()
    _TOOL_ROUTES.clear()
    _TOOL_TOOLSETS.clear()
    _CONFIRMED_TOOLS.clear()
    spec = load_spec()
    spec = _ensure_request_body_type_object(spec)
    spec = _strip_non_json_response_content(spec)
    spec = _relax_response_nullability(spec)
    spec = _strip_secret_fields(spec)
    spec = _normalize_tool_schemas(spec)
    query_renames = _use_sdk_parameter_names(spec)
    require_fragments(_spec_toolsets(spec))
    base_url = os.getenv("WAVIX_API_BASE_URL", "").strip() or DEFAULT_API_BASE_URL

    info = spec.get("info", {})
    name = f"Wavix API MCP ({info.get('version', 'unknown')})"

    logger.info("Starting MCP with base_url=%s", base_url)

    excluded = BINARY_STREAM_ENDPOINTS + EXCLUDED_ENDPOINTS
    missing = _missing_targets(spec, excluded)
    if missing:
        logger.warning(
            "Route-map exclude targets not found in spec (stale after a spec change?): %s",
            ", ".join(f"{m.upper()} {p}" for p, m in missing),
        )

    unknown_overlay = sorted(TOOL_DESCRIPTIONS.keys() - _spec_operation_ids(spec))
    if unknown_overlay:
        logger.warning(
            "tool_descriptions.yaml has %d entr(ies) with no matching operationId in the "
            "spec (stale after a rename/removal?): %s",
            len(unknown_overlay),
            ", ".join(unknown_overlay[:5]),
        )

    docs_client = httpx.AsyncClient(timeout=30, follow_redirects=True)
    api_client = httpx.AsyncClient(
        base_url=base_url,
        auth=MCPHeaderAuth(allowed_host=httpx.URL(base_url).host),
        timeout=60,
        follow_redirects=True,
        event_hooks={"request": [_wire_query_names(query_renames, base_url)]},
    )
    analytics_client: analytics._AnalyticsHandle | None = None

    @asynccontextmanager
    async def lifespan(_app):
        try:
            yield
        finally:
            await docs_client.aclose()
            await api_client.aclose()
            if analytics_client is not None:
                await analytics_client.aclose()

    mcp = FastMCP.from_openapi(
        openapi_spec=spec,
        client=api_client,
        name=name,
        instructions=build_instructions(None),
        lifespan=lifespan,
        auth=build_auth_provider(),
        route_maps=_build_exclude_route_maps(excluded),
        route_map_fn=_xmcp_route_map_fn,
        mcp_component_fn=_xmcp_component_fn,
    )
    if _UNANNOTATED:
        # Loud on purpose. The spec is meant to be the single source for these,
        # so a fallback that fires silently would let the
        # gap sit forever behind plausible-looking hints.
        logger.warning(
            "%d operation(s) carry no x-mcp; their tool hints were derived from the "
            "HTTP method. Annotate them in the OpenAPI spec. First few: %s",
            len(_UNANNOTATED),
            ", ".join(sorted(_UNANNOTATED)[:5]),
        )

    _register_binary_redirect_tools(mcp, api_client, base_url)
    register_docs(mcp, docs_client)
    register_api_spec(mcp, docs_client)
    mcp.add_provider(WavixSkillsProvider(docs_client))

    tool_routes = {**_TOOL_ROUTES, **_HAND_TOOL_ROUTES}
    tool_toolsets = _resolve_toolsets(spec)
    mcp.add_middleware(ToolsetFilterMiddleware(tool_toolsets, _spec_toolsets(spec)))
    mcp.add_middleware(SourceLogMiddleware())
    _require_gated_tools(_CONFIRMED_TOOLS)
    _warn_on_never_gated_tools(tool_routes)
    mcp.add_middleware(ScopeFilterMiddleware(tool_routes))
    mcp.add_middleware(
        ConfirmationMiddleware(preview_builders(_CONFIRMED_TOOLS, TOOL_DESCRIPTIONS), api_client)
    )
    mcp.add_middleware(SecretRedactionMiddleware())
    analytics_client = analytics.instrument(mcp, base_url=base_url)
    return mcp


# API-key management is deliberately outside the OAuth scope model: a delegated
# OAuth grant must never mint or manage the account's API keys, so the gateway
# denies these to every OAuth token. Their tools are correctly hidden from OAuth
# connections, so they are not drift and must not raise the reconcile warning.
_EXPECTED_UNSCOPED_PREFIXES = ("/v1/api-keys",)


def _require_gated_tools(confirmed: dict[str, ConfirmedTool]) -> None:
    missing = sorted(ALWAYS_CONFIRMED - set(confirmed))
    if missing:
        raise RuntimeError(f"Confirmation is configured for unknown tools: {', '.join(missing)}")


def _warn_on_never_gated_tools(tool_routes: dict[str, tuple[str, str]]) -> None:
    """A tool whose route matches no scope rule is denied to every OAuth token,
    so it is hidden from all of them. Outside the known-unscoped set that means
    the scope table here has drifted from the spec — log it loudly.
    """
    orphaned = sorted(
        name
        for name, (method, path) in tool_routes.items()
        if scopes.requirement_for(method, path).kind == "never"
        and not path.startswith(_EXPECTED_UNSCOPED_PREFIXES)
    )
    if orphaned:
        logger.warning(
            "%d tool(s) match no OAuth scope rule and are hidden from every OAuth "
            "connection. Reconcile wavix_mcp/scopes.py with the API gateway. First few: %s",
            len(orphaned),
            ", ".join(orphaned[:5]),
        )


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    build_server().run(transport="http", host="0.0.0.0", port=8000, path=mcp_path())


if __name__ == "__main__":
    main()
