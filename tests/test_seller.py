"""Проверка запросов Seller API через инструменты MCP."""

import json

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from ozonmcp.server import create_server


@pytest.fixture(autouse=True)
def credentials(monkeypatch):
    monkeypatch.setenv("OZON_CLIENT_ID", "123")
    monkeypatch.setenv("OZON_API_KEY", "test-only")


async def test_product_pages_and_lookup():
    bodies = []
    replies = [
        {"result": {"items": [{"offer_id": "abc"}], "last_id": "cursor/1="}},
        {"result": {"items": [], "last_id": ""}},
        {"items": [{"offer_id": "abc", "barcodes": ["001"]}]},
    ]

    def reply(request):
        assert request.method == "POST"
        assert request.url.host == "api-seller.ozon.ru"
        assert request.headers["Client-Id"] == "123"
        assert request.headers["Api-Key"] == "test-only"
        bodies.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json=replies[len(bodies) - 1])

    server = create_server(transport=httpx.MockTransport(reply))
    page = await server.call_tool("ozon_products_list", {"limit": 1})
    cursor = page.structured_content["result"]["last_id"]
    end = await server.call_tool("ozon_products_list", {"limit": 1, "last_id": cursor})
    assert end.structured_content == replies[1]
    info = await server.call_tool(
        "ozon_products_info", {"identifier": "offer_id", "values": ["abc"]}
    )
    assert info.structured_content == replies[2]
    assert bodies == [
        ("/v3/product/list", {"filter": {"visibility": "ALL"}, "limit": 1, "last_id": ""}),
        ("/v3/product/list", {"filter": {"visibility": "ALL"}, "limit": 1, "last_id": cursor}),
        ("/v3/product/info/list", {"offer_id": ["abc"]}),
    ]


@pytest.mark.parametrize(
    "response,message",
    [
        (httpx.Response(401, text="test-only"), "HTTP 401"),
        (httpx.Response(403), "права"),
        (httpx.Response(429), "лимит"),
        (httpx.Response(502), "HTTP 502"),
        (httpx.Response(307, headers={"Location": "https://example.org"}), "HTTP 307"),
        (httpx.Response(200, text="test-only"), "JSON"),
        (httpx.Response(200, json=[]), "формат"),
        (httpx.Response(200, json={"result": {}}), "формат"),
        (httpx.ConnectError("test-only"), "соединиться"),
        (httpx.ReadTimeout("test-only"), "ожидания"),
    ],
)
async def test_remote_failures(response, message):
    def reply(request):
        assert request.url.host == "api-seller.ozon.ru"
        if isinstance(response, Exception):
            raise response
        return response

    server = create_server(transport=httpx.MockTransport(reply))
    with pytest.raises(ToolError, match=message) as error:
        await server.call_tool("ozon_products_list", {})
    assert "test-only" not in str(error.value)


async def test_missing_credentials(monkeypatch):
    monkeypatch.delenv("OZON_API_KEY")
    with pytest.raises(ToolError, match="OZON_API_KEY"):
        await create_server().call_tool("ozon_products_list", {})


@pytest.mark.parametrize(
    "name,args",
    [
        ("ozon_products_list", {"limit": 1001}),
        ("ozon_products_list", {"limit": 0}),
        ("ozon_products_info", {"identifier": "offer_id", "values": []}),
        ("ozon_products_info", {"identifier": "sku", "values": [""]}),
        ("ozon_products_info", {"identifier": "sku", "values": ["1"] * 1001}),
        ("ozon_products_info", {"identifier": "other", "values": ["a"]}),
    ],
)
async def test_rejects_invalid_input(name, args):
    transport = httpx.MockTransport(lambda request: pytest.fail("Лишний запрос к Seller API"))
    with pytest.raises((ToolError, ValueError)):
        await create_server(transport=transport).call_tool(name, args)
