"""Поиск, протокол MCP и выполнение операций Seller API."""

import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from mcp.server.elicitation import AcceptedElicitation
from mcp.server.mcpserver.exceptions import ToolError

from ozonmcp.catalog import OPERATIONS, Approval, execute, form_parts, lookup
from ozonmcp.server import create_server


@pytest.fixture
def cabinet(monkeypatch, tmp_path):
    monkeypatch.setenv("OZON_CLIENT_ID", "123")
    monkeypatch.setenv("OZON_API_KEY", "test-only")
    monkeypatch.setenv("OZON_MCP_DATA_DIR", str(tmp_path))


async def test_full_catalog(monkeypatch, cabinet):
    monkeypatch.setenv("OZON_MCP_TOOLSET", "full")
    requests = []

    def reply(req):
        requests.append(req)
        return httpx.Response(200, json={"result": []})

    server = create_server(transport=httpx.MockTransport(reply))
    tools = {t.name: t for t in await server.list_tools()}
    assert {n[8:] for n in tools if n.startswith("ozon_op_")} == OPERATIONS.keys()
    result = await server.call_tool("ozon_api_search", {"query": "/v1/actions", "limit": 1})
    assert result.structured_content["total"] > len(result.structured_content["items"]) == 1
    desc = await server.call_tool("ozon_api_describe", {"operation": "GET /v1/actions"})
    assert desc.structured_content["operation"] == "Promos"
    assert (await server.call_tool("ozon_op_Promos", {})).structured_content == {"result": []}
    assert requests[0].method == "GET" and not requests[0].content
    assert requests[0].url.path == "/v1/actions"
    for args in [
        {"operation": "GET https://example.org"},
        {"operation": "Promos", "body": {"x": 1}},
    ]:
        with pytest.raises(ToolError):
            await server.call_tool("ozon_request", args)
    with pytest.raises(ToolError):
        await server.call_tool("ozon_op_Promos", {"dry_run": "false"})
    for route in ["POST /v1/product/import/prices", "POST /v1/pricing-strategy/status"]:
        assert not lookup(route)[1]["read_only"]


async def test_write_confirmation_and_duplicate(cabinet):
    route = "POST /v1/product/archive"
    body = {"product_id": [123]}
    calls = []

    def reply(req):
        calls.append(json.loads(req.content))
        return httpx.Response(204)

    transport = httpx.MockTransport(reply)
    assert (await execute(route, body, None, "", None, transport))["dry_run"]
    with pytest.raises(ToolError, match="подтверждением"):
        await execute(route, body, False, "", None, transport)
    ctx = SimpleNamespace(
        client_capabilities=SimpleNamespace(elicitation=True), elicit=AsyncMock(return_value=None)
    )
    with pytest.raises(ToolError, match="отменил"):
        await execute(route, body, False, "", ctx, transport)
    assert not calls
    ctx.elicit.return_value = AcceptedElicitation(data=Approval(confirm=True))
    assert await execute(route, body, False, "", ctx, transport) == {}
    with pytest.raises(ToolError, match="уже отправлялся"):
        await execute(route, body, False, "", ctx, transport)
    assert calls == [body]


async def test_multipart_and_binary(cabinet):
    body = {
        "content": "aGVsbG8=",
        "operation_type": "sample",
        "posting_numbers": ["A", "B"],
        "receipt_number": "1",
        "type": "INCOMING",
    }

    def reply(req):
        assert req.headers["content-type"].startswith("multipart/form-data")
        assert b"hello" in req.content and req.content.count(b'name="posting_numbers"') == 2
        return httpx.Response(200, content=b"%PDF", headers={"Content-Type": "application/pdf"})

    ctx = SimpleNamespace(
        client_capabilities=SimpleNamespace(elicitation=True),
        elicit=AsyncMock(return_value=AcceptedElicitation(data=Approval(confirm=True))),
    )
    result = await execute("UploadReceipt", body, False, "", ctx, httpx.MockTransport(reply))
    assert base64.b64decode(result["data_base64"]) == b"%PDF"
    assert form_parts({"files": [{"filename": "a.pdf", "data_base64": "QQ=="}]})[0][1][1] == b"A"
    with pytest.raises(ToolError, match="base64"):
        await execute("UploadReceipt", body | {"content": "-"}, True, "", None, None)
    with pytest.raises(ToolError, match="схемы"):
        await execute("UploadReceipt", {}, True, "", None, None)


def sample(schema):
    """Собрать минимальный синтетический запрос для проверки маршрутизации."""
    if "oneOf" in schema:
        branch = sample(schema["oneOf"][0])
    else:
        branch = {}
    if "enum" in schema:
        return schema["enum"][0]
    if schema.get("type") == "array":
        return [sample(schema.get("items", {})) for _ in range(schema.get("minItems", 0))]
    if schema.get("type") in {"integer", "number"}:
        return max(0, schema.get("minimum", 0))
    if schema.get("type") == "boolean":
        return False
    if schema.get("type") == "string":
        return (
            "YQ==" if schema.get("format") == "byte" else "1" * max(1, schema.get("minLength", 1))
        )
    props = schema.get("properties", {})
    keys = set(schema.get("required", [])) | branch.keys()
    return {k: sample(props[k]) if k in props else branch.get(k, "1") for k in keys}


async def test_every_operation_reaches_its_route(monkeypatch, cabinet):
    monkeypatch.setenv("OZON_MCP_TOOLSET", "full")
    sent = []

    def reply(req):
        sent.append((req.method, req.url.path))
        return httpx.Response(200, json={"ok": True})

    server = create_server(transport=httpx.MockTransport(reply))
    ctx = SimpleNamespace(
        client_capabilities=SimpleNamespace(elicitation=True),
        elicit=AsyncMock(return_value=AcceptedElicitation(data=Approval(confirm=True))),
    )
    for key, op in OPERATIONS.items():
        body = sample(op["body_schema"])
        result = await server.call_tool("ozon_op_" + key, {"body": body, "dry_run": False}, ctx)
        assert result.structured_content == {"ok": True}, key
        assert sent[-1] == (op["method"], op["path"]), key
    assert len(set(sent)) == len(sent) == len(OPERATIONS)
