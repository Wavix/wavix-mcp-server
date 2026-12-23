import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from fastmcp import Client, FastMCP
from fastmcp.server.middleware import MiddlewareContext
from fastmcp.tools.tool import ToolResult
from mcp.types import TextContent

from wavix_mcp import server
from wavix_mcp.secret_redaction import SecretRedactionMiddleware, strip_field
from wavix_mcp.server import TOOL_DESCRIPTIONS, _strip_secret_fields

from . import test_toolsets

FULL_KEY = "abc123def456ghi789jkl012mno345pqr678stu901vwx234yz0123456789WXYZ"


def _call(tool_name: str, payload: dict) -> ToolResult:
    async def call_next(_ctx):
        return ToolResult(structured_content=payload)

    ctx = MiddlewareContext(message=SimpleNamespace(name=tool_name))
    return asyncio.run(SecretRedactionMiddleware().on_call_tool(ctx, call_next))


def _everything(result: ToolResult) -> str:
    return json.dumps(result.structured_content) + "".join(b.text for b in result.content)


def _spec(operation_id: str, schema: dict) -> dict:
    return {
        "paths": {
            "/x": {
                "get": {
                    "operationId": operation_id,
                    "responses": {"200": {"content": {"application/json": {"schema": schema}}}},
                }
            }
        }
    }


def _schema(spec: dict) -> dict:
    return spec["paths"]["/x"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]


def test_strip_field_removes_the_key_at_any_depth():
    payload = {"sub_organizations": [{"id": 1, "api_key": FULL_KEY, "redacted_api_key": "...WXYZ"}]}

    result = strip_field(payload, "api_key")

    assert result == {"sub_organizations": [{"id": 1, "redacted_api_key": "...WXYZ"}]}
    assert "api_key" in payload["sub_organizations"][0]


@pytest.mark.parametrize(
    "tool", ["sub_accounts_list", "sub_accounts_get", "sub_accounts_create", "sub_accounts_update"]
)
def test_sub_account_replies_hold_no_full_key(tool):
    result = _call(
        tool,
        {
            "sub_organizations": [
                {"id": 1, "api_key": FULL_KEY, "redacted_api_key": "...WXYZ"},
            ]
        },
    )

    assert FULL_KEY not in _everything(result)
    assert result.structured_content["sub_organizations"][0]["redacted_api_key"] == "...WXYZ"
    assert json.loads(result.content[0].text)["sub_organizations"][0]["redacted_api_key"] == (
        "...WXYZ"
    )


@pytest.mark.parametrize("tool", ["api_keys_list", "api_keys_create", "api_keys_update"])
def test_api_key_replies_hold_no_full_value(tool):
    result = _call(
        tool,
        {"api_keys": [{"id": 7, "label": "prod", "value": FULL_KEY, "redacted_value": "...WXYZ"}]},
    )

    assert FULL_KEY not in _everything(result)
    item = result.structured_content["api_keys"][0]
    assert "value" not in item
    assert item["redacted_value"] == "...WXYZ"


def test_other_tools_are_untouched():
    payload = {"numbers": [{"id": 1, "api_key": FULL_KEY, "value": FULL_KEY}]}

    result = _call("my_numbers_list", payload)

    assert result.structured_content == payload


def test_stripping_applies_through_a_real_server():
    mcp = FastMCP("t")

    @mcp.tool
    def sub_accounts_list() -> dict:
        return {"sub_organizations": [{"id": 1, "api_key": FULL_KEY}]}

    mcp.add_middleware(SecretRedactionMiddleware())

    async def run():
        async with Client(mcp) as client:
            return await client.call_tool("sub_accounts_list", {})

    result = asyncio.run(run())

    assert FULL_KEY not in json.dumps(result.structured_content)
    assert FULL_KEY not in "".join(b.text for b in result.content)


def _fields(*names: str) -> dict:
    return {
        "type": "object",
        "required": list(names),
        "properties": {name: {"type": "string"} for name in names},
    }


def test_schema_of_sub_account_tool_loses_api_key():
    names = ("id", "api_key", "redacted_api_key")
    spec = _spec("sub_accounts_get", _fields(*names))
    other = _spec("my_numbers_get", _fields(*names))

    _strip_secret_fields(spec)
    _strip_secret_fields(other)

    assert "api_key" not in _schema(spec)["properties"]
    assert "hidden_fields" in _schema(spec)["properties"]
    assert _schema(spec)["required"] == ["id", "redacted_api_key"]
    assert _schema(other) == _fields(*names)


def test_schema_of_api_keys_list_items_loses_value():
    schema = {
        "type": "object",
        "properties": {
            "api_keys": {"type": "array", "items": _fields("id", "value", "redacted_value")}
        },
    }
    spec = _spec("api_keys_list", schema)

    _strip_secret_fields(spec)

    items = _schema(spec)["properties"]["api_keys"]["items"]
    assert "value" not in items["properties"]
    assert items["required"] == ["id", "redacted_value"]


@pytest.mark.parametrize(
    ("tool", "field"),
    [("sub_accounts_create", "redacted_api_key"), ("api_keys_create", "redacted_value")],
)
def test_create_descriptions_name_the_last_four_rule(tool, field):
    text = TOOL_DESCRIPTIONS[tool]

    assert "last 4 characters" in text
    assert field in text


@pytest.mark.parametrize(
    ("tool", "field", "place", "payload"),
    [
        (
            "sip_trunks_list",
            "access_token",
            "GET /v1/trunks/{id}",
            {"sip_trunks": [{"id": 1, "access_token": FULL_KEY}]},
        ),
        (
            "sip_trunks_get",
            "access_token",
            "GET /v1/trunks/{id}",
            {"id": 1, "access_token": FULL_KEY},
        ),
        (
            "sip_trunks_update",
            "access_token",
            "GET /v1/trunks/{id}",
            {"id": 1, "access_token": FULL_KEY},
        ),
        (
            "whatsapp_webhooks_create",
            "secret",
            "POST /v1/whatsapp/webhooks",
            {"webhook": {"uuid": "u", "secret": FULL_KEY}},
        ),
        (
            "whatsapp_webhooks_get",
            "secret",
            "POST /v1/whatsapp/webhooks",
            {"webhook": {"uuid": "u", "secret": FULL_KEY}},
        ),
        (
            "whatsapp_webhooks_list",
            "secret",
            "POST /v1/whatsapp/webhooks",
            {"webhooks": [{"uuid": "u", "secret": FULL_KEY}]},
        ),
        (
            "whatsapp_webhooks_update",
            "secret",
            "POST /v1/whatsapp/webhooks",
            {"webhook": {"uuid": "u", "secret": FULL_KEY}},
        ),
        (
            "sub_accounts_get",
            "api_key",
            "POST /v1/sub-organizations",
            {"id": 1, "api_key": FULL_KEY},
        ),
        (
            "api_keys_list",
            "value",
            "Profile > API keys",
            {"api_keys": [{"id": 7, "value": FULL_KEY}]},
        ),
    ],
)
def test_a_stripped_secret_is_named_in_hidden_fields(tool, field, place, payload):
    result = _call(tool, payload)

    assert FULL_KEY not in _everything(result)
    for body in (result.structured_content, json.loads(result.content[0].text)):
        [hidden] = body["hidden_fields"]
        assert hidden["field"] == field
        assert place in hidden["where"]


def test_hidden_fields_is_not_keyed_by_the_secret_name():
    result = _call("sip_trunks_get", {"id": 1, "access_token": FULL_KEY})

    assert '"access_token":' not in _everything(result)


def test_a_null_secret_is_stripped_without_hidden_fields():
    result = _call("sip_trunks_get", {"id": 1, "access_token": None})

    assert result.structured_content == {"id": 1}


def test_a_response_without_the_secret_gets_no_hidden_fields():
    payload = {"id": 1, "label": "main"}

    result = _call("sip_trunks_get", payload)

    assert result.structured_content == payload


def test_schema_of_sip_trunk_update_input_loses_password():
    body = _fields("label", "password")
    spec = {
        "paths": {
            "/v1/trunks/{id}": {
                "put": {
                    "operationId": "sip_trunks_update",
                    "requestBody": {"content": {"application/json": {"schema": body}}},
                    "responses": {},
                }
            }
        }
    }

    _strip_secret_fields(spec)

    stripped = spec["paths"]["/v1/trunks/{id}"]["put"]["requestBody"]["content"][
        "application/json"
    ]["schema"]
    assert "password" not in stripped["properties"]
    assert stripped["required"] == ["label"]


def test_a_schema_shared_with_another_tool_keeps_its_fields():
    shared = _fields("id", "access_token")
    spec = _spec("sip_trunks_get", shared)
    spec["paths"]["/y"] = {
        "get": {
            "operationId": "my_numbers_get",
            "responses": {"200": {"content": {"application/json": {"schema": shared}}}},
        }
    }

    _strip_secret_fields(spec)

    assert shared == _fields("id", "access_token")


def test_an_error_response_gets_no_hidden_fields():
    spec = _spec("sip_trunks_get", _fields("id"))
    error = _fields("message")
    spec["paths"]["/x"]["get"]["responses"]["404"] = {
        "content": {"application/json": {"schema": error}}
    }

    _strip_secret_fields(spec)

    response = spec["paths"]["/x"]["get"]["responses"]["404"]
    assert response["content"]["application/json"]["schema"] == _fields("message")


TRUNK = {
    "id": 1,
    "name": "main",
    "label": "main",
    "callerid": "15550100",
    "allowed_ips": [],
    "created_at": "2026-12-21T00:00:00Z",
    "access_token": FULL_KEY,
}


def _built_server(monkeypatch, act):
    original = FastMCP.from_openapi.__func__

    def from_openapi(cls, *args, **kwargs):
        kwargs["client"]._transport = httpx.MockTransport(
            lambda request: httpx.Response(200, json=TRUNK)
        )
        return original(cls, *args, **kwargs)

    monkeypatch.setattr(FastMCP, "from_openapi", classmethod(from_openapi))

    async def run():
        return await test_toolsets._with_client(server.build_server(), None, act)

    return asyncio.run(run())


def test_a_built_server_hides_the_trunk_token(monkeypatch):
    async def get_trunk(client):
        return await client.call_tool("sip_trunks_get", {"id": 1})

    reply = _built_server(monkeypatch, get_trunk)

    assert FULL_KEY not in json.dumps(reply.structured_content) + reply.content[0].text
    assert reply.structured_content["hidden_fields"][0]["field"] == "access_token"


def test_a_list_reply_keeps_its_items_under_result_beside_hidden_fields():
    async def call_next(_ctx):
        items = [{"id": 7, "value": FULL_KEY}]
        return ToolResult(
            content=[TextContent(type="text", text=json.dumps(items))],
            structured_content={"result": items},
        )

    ctx = MiddlewareContext(message=SimpleNamespace(name="api_keys_list"))
    result = asyncio.run(SecretRedactionMiddleware().on_call_tool(ctx, call_next))

    for body in (result.structured_content, json.loads(result.content[0].text)):
        assert body["result"] == [{"id": 7}]
        assert body["hidden_fields"][0]["field"] == "value"
