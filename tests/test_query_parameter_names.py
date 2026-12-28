import re

import httpx
import pytest
from fastmcp import Client, FastMCP

from wavix_mcp import server

ARGUMENT_NAME = re.compile(r"[a-zA-Z0-9_.-]{1,64}")


def _spec():
    return {
        "openapi": "3.1.0",
        "info": {"title": "t", "version": "1"},
        "paths": {
            "/v1/numbers": {
                "delete": {
                    "operationId": "my_numbers_delete",
                    "parameters": [
                        {
                            "name": "ids[]",
                            "in": "query",
                            "x-fern-parameter-name": "ids",
                            "schema": {"type": "array", "items": {"type": "integer"}},
                        },
                        {"name": "dids", "in": "query", "schema": {"type": "string"}},
                    ],
                    "responses": {"200": {"description": "ok"}},
                },
                "get": {
                    "operationId": "my_numbers_list",
                    "parameters": [
                        {
                            "name": "ids[]",
                            "in": "query",
                            "schema": {"type": "array", "items": {"type": "integer"}},
                        }
                    ],
                    "responses": {"200": {"description": "ok"}},
                },
            }
        },
    }


def _recording_client(spec, seen, base_url="https://api.test"):
    def handler(request):
        seen.append(request.url)
        return httpx.Response(200, json={})

    renames = server._use_sdk_parameter_names(spec)
    return httpx.AsyncClient(
        base_url=base_url,
        transport=httpx.MockTransport(handler),
        event_hooks={"request": [server._wire_query_names(renames, base_url)]},
    )


def _invalid_argument_names(tools):
    return [
        (tool.name, name)
        for tool in tools
        for name in (tool.inputSchema.get("properties") or {})
        if not ARGUMENT_NAME.fullmatch(name)
    ]


@pytest.mark.anyio
async def test_tool_takes_sdk_name_and_request_sends_wire_name():
    seen: list[httpx.URL] = []
    spec = _spec()
    mcp = FastMCP.from_openapi(openapi_spec=spec, client=_recording_client(spec, seen))

    async with Client(mcp) as mcp_client:
        tools = {tool.name: tool for tool in await mcp_client.list_tools()}
        assert set(tools["my_numbers_delete"].inputSchema["properties"]) == {"ids", "dids"}
        await mcp_client.call_tool("my_numbers_delete", {"ids": [1, 2]})

    assert seen[0].params.get_list("ids[]") == ["1", "2"]
    assert "ids" not in seen[0].params


@pytest.mark.anyio
async def test_renamed_route_sends_an_unrenamed_parameter_under_its_own_name():
    seen: list[httpx.URL] = []
    spec = _spec()
    mcp = FastMCP.from_openapi(openapi_spec=spec, client=_recording_client(spec, seen))

    async with Client(mcp) as mcp_client:
        await mcp_client.call_tool("my_numbers_delete", {"dids": "15551234567"})

    assert list(seen[0].params.multi_items()) == [("dids", "15551234567")]


@pytest.mark.anyio
async def test_request_on_a_route_without_renames_keeps_its_query():
    seen: list[httpx.URL] = []
    client = _recording_client(_spec(), seen)

    await client.get("/v1/numbers", params={"ids": "1"})
    await client.delete("/v1/numbers/extra", params={"ids": "1"})

    assert [list(url.params.multi_items()) for url in seen] == [[("ids", "1")], [("ids", "1")]]


@pytest.mark.anyio
async def test_request_outside_the_api_base_path_keeps_its_query():
    seen: list[httpx.URL] = []
    client = _recording_client(_spec(), seen, base_url="https://api.test/api")

    await client.delete("https://api.test/other/api/v1/numbers", params={"ids": "1"})
    await client.delete("/v1/numbers", params={"ids": "1"})

    assert [url.path for url in seen] == ["/other/api/v1/numbers", "/api/v1/numbers"]
    assert list(seen[0].params.multi_items()) == [("ids", "1")]
    assert list(seen[1].params.multi_items()) == [("ids[]", "1")]


def test_parameter_without_sdk_name_keeps_its_name():
    spec = _spec()
    server._use_sdk_parameter_names(spec)
    assert spec["paths"]["/v1/numbers"]["get"]["parameters"][0]["name"] == "ids[]"


@pytest.mark.anyio
async def test_argument_name_check_flags_a_bracketed_name_without_an_sdk_name():
    spec = _spec()
    mcp = FastMCP.from_openapi(openapi_spec=spec, client=_recording_client(spec, []))
    async with Client(mcp) as client:
        tools = await client.list_tools()
    assert _invalid_argument_names(tools) == [("my_numbers_list", "ids[]")]


@pytest.mark.anyio
async def test_every_tool_argument_name_is_accepted_by_mcp_clients():
    async with Client(server.build_server()) as client:
        tools = await client.list_tools()
    invalid = _invalid_argument_names(tools)
    assert not invalid, (
        "(incident: MCP clients reject or drop a tool argument named ids[]) "
        f"argument names outside {ARGUMENT_NAME.pattern}: {invalid}"
    )
