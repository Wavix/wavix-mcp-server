import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport

from wavix_mcp import scope_filter, server
from wavix_mcp.attribution import parse_source, request_source

SPEC = Path(__file__).parent / "fixtures" / "wavix-api.yaml"
LOGGER = "wavix_mcp.attribution"


@pytest.fixture
def upstream(monkeypatch):
    original = FastMCP.from_openapi.__func__

    def from_openapi(cls, *args, **kwargs):
        kwargs["client"]._transport = httpx.MockTransport(lambda r: httpx.Response(200, json={}))
        return original(cls, *args, **kwargs)

    monkeypatch.setattr(server, "spec_text", lambda: SPEC.read_text(encoding="utf-8"))
    monkeypatch.setattr(FastMCP, "from_openapi", classmethod(from_openapi))


def _initialize(caplog, headers):
    mcp = server.build_server()
    app = mcp.http_app(path="/mcp")

    def factory(headers=None, timeout=None, auth=None, **_):
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), headers=headers, timeout=timeout, auth=auth
        )

    transport = StreamableHttpTransport(
        "http://test/mcp", headers=headers, httpx_client_factory=factory
    )

    async def run():
        async with app.router.lifespan_context(app), Client(transport) as client:
            return await client.list_tools()

    with caplog.at_level(logging.INFO, logger=LOGGER):
        tools = asyncio.run(run())
    return tools, [r.getMessage() for r in caplog.records if r.name == LOGGER]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("cursor-plugin", "cursor-plugin"),
        (" Cursor-Plugin ", "cursor-plugin"),
        ("a" * 64, "a" * 64),
        ("invalid", "invalid"),
        ("none", "none"),
        (None, None),
        ("   ", None),
        ("bad value", "<invalid>"),
        ("-x", "<invalid>"),
        ("cursor_plugin", "<invalid>"),
        ("a" * 65, "<invalid>"),
    ],
)
def test_parse_source(raw, expected):
    assert parse_source(raw) == expected


def test_request_source_outside_http():
    assert request_source() is None


@pytest.mark.parametrize(
    ("headers", "logged"),
    [
        ({"x-wavix-mcp-source": "cursor-plugin"}, "source=cursor-plugin account=-"),
        (None, "source=<none> account=-"),
        ({"x-wavix-mcp-source": "none"}, "source=none account=-"),
        ({"x-wavix-mcp-source": "<script>"}, "source=<invalid> account=-"),
    ],
)
def test_initialize_logs_the_source_and_keeps_the_tools(upstream, caplog, headers, logged):
    tools, records = _initialize(caplog, headers)

    assert tools
    assert records == [f"MCP session initialized: {logged}"]


def test_initialize_logs_the_account(upstream, caplog, monkeypatch):
    token = SimpleNamespace(scopes=["numbers:read"], claims={"sub": "4242"}, client_id="oauth")
    monkeypatch.setattr(scope_filter, "get_access_token", lambda: token)

    _, records = _initialize(caplog, {"x-wavix-mcp-source": "cursor-plugin"})

    assert records == ["MCP session initialized: source=cursor-plugin account=4242"]
