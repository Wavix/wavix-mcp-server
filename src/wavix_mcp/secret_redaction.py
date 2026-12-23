import json
from dataclasses import dataclass
from typing import Any

from fastmcp.server.middleware import Middleware, MiddlewareContext
from fastmcp.tools.tool import ToolResult
from mcp.types import TextContent

HIDDEN_FIELDS_KEY = "hidden_fields"
WRAPPED_RESULT_KEY = "result"


@dataclass(frozen=True)
class SecretField:
    name: str
    where: str


SECRET_FIELDS_BY_TOOL_PREFIX: dict[str, SecretField] = {
    "sub_accounts_": SecretField(
        "api_key",
        "The full API key is returned in the response to the Wavix API request that creates "
        "the sub-account: POST /v1/sub-organizations. A sub-account created through this "
        "server keeps a key that no tool returns.",
    ),
    "api_keys_": SecretField(
        "value",
        "The Wavix portal copies the full API key under Profile > API keys; the Wavix API "
        "returns it in the response to the request that creates it: POST /v1/api-keys.",
    ),
    "sip_trunks_": SecretField(
        "access_token",
        "The SIP trunk's static token is returned by the Wavix API: GET /v1/trunks/{id}.",
    ),
    "whatsapp_webhooks_": SecretField(
        "secret",
        "The signing secret is returned only once, in the response to the Wavix API request "
        "that creates the webhook: POST /v1/whatsapp/webhooks. A webhook created through this "
        "server keeps a secret that no tool returns.",
    ),
}

SECRET_INPUTS_BY_TOOL: dict[str, str] = {
    "sip_trunks_update": "password",
}

TRUNK_PASSWORD_WHERE = "the Wavix portal (Trunks), or the Wavix API, PUT /v1/trunks/{id}"


def strip_field(node: Any, field: str) -> Any:
    if isinstance(node, dict):
        return {key: strip_field(item, field) for key, item in node.items() if key != field}
    if isinstance(node, list):
        return [strip_field(item, field) for item in node]
    return node


def contains_field(node: Any, field: str) -> bool:
    if isinstance(node, dict):
        return field in node or any(contains_field(item, field) for item in node.values())
    if isinstance(node, list):
        return any(contains_field(item, field) for item in node)
    return False


def secret_field_for_tool(tool_name: str) -> SecretField | None:
    for prefix, field in SECRET_FIELDS_BY_TOOL_PREFIX.items():
        if tool_name.startswith(prefix):
            return field
    return None


def has_value(node: Any, field: str) -> bool:
    if isinstance(node, dict):
        return node.get(field) is not None or any(has_value(item, field) for item in node.values())
    if isinstance(node, list):
        return any(has_value(item, field) for item in node)
    return False


def redact(node: Any, secret: SecretField) -> Any:
    if not contains_field(node, secret.name):
        return node
    stripped = strip_field(node, secret.name)
    if not has_value(node, secret.name):
        return stripped
    if not isinstance(stripped, dict):
        stripped = {WRAPPED_RESULT_KEY: stripped}
    stripped[HIDDEN_FIELDS_KEY] = [{"field": secret.name, "where": secret.where}]
    return stripped


def _redact_text_block(block: Any, secret: SecretField) -> Any:
    if not isinstance(block, TextContent):
        return block
    try:
        parsed = json.loads(block.text)
    except ValueError:
        return block
    return block.model_copy(update={"text": json.dumps(redact(parsed, secret))})


class SecretRedactionMiddleware(Middleware):
    async def on_call_tool(self, context: MiddlewareContext, call_next):
        result = await call_next(context)
        secret = secret_field_for_tool(context.message.name)
        if secret is None or not isinstance(result, ToolResult):
            return result
        return ToolResult(
            content=[_redact_text_block(block, secret) for block in result.content],
            structured_content=redact(result.structured_content, secret),
            meta=result.meta,
        )
