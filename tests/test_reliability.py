"""Поведение при исчерпании квот, потере ответа и повторном запуске."""

import hashlib
import json
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import httpx
import pytest
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ElicitResult

from ozonmcp import state
from ozonmcp.seller import retry_after, send_request
from ozonmcp.state import admit, fingerprint, write_status

HEADERS = {"Client-Id": "seller-one", "Api-Key": "test-secret"}


def test_concurrent_windows_and_expiry(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(state, "time", type("Clock", (), {"time": lambda: now[0]}))
    with ThreadPoolExecutor(8) as pool:
        waits = list(pool.map(lambda _: admit("s", "/test", {}, None), range(52)))
    assert waits.count(0) == 50 and waits.count(1) == 2
    assert admit("other", "/test", {}, None) == 0
    now[0] += 1
    assert admit("s", "/test", {}, None) == 0
    prices = {"prices": [{"offer_id": "one"}]}
    for _ in range(10):
        assert admit("s", "/v1/product/import/prices", prices, None) == 0
    assert admit("s", "/v1/product/import/prices", prices, "unsent") == 3600
    assert write_status("unsent") == {"state": "absent"}
    stocks = {"stocks": [{"product_id": 4, "warehouse_id": 1}]}
    assert admit("s", "/v2/products/stocks", stocks, None) == 0
    assert admit("s", "/v2/products/stocks", stocks, None) == 30
    stocks["stocks"][0]["warehouse_id"] = 2
    assert admit("s", "/v2/products/stocks", stocks, None) == 0
    for i in range(50):
        now[0] += 60
        assert admit("s", "/v1/analytics/data", {}, None) == 0
    now[0] += 60
    assert admit("s", "/v1/analytics/data", {}, None) == 86400 - 50 * 60
    monkeypatch.setenv("OZON_ANALYTICS_PREMIUM", "1")
    assert admit("s", "/v1/analytics/data", {}, None) == 0


def test_old_write_survives_upgrade(tmp_path):
    key = hashlib.sha256(
        json.dumps(["a", "archive", {"id": 1}, ""], sort_keys=True).encode()
    ).hexdigest()
    db = sqlite3.connect(tmp_path / "writes.sqlite3")
    with db:
        db.execute("CREATE TABLE attempts(digest TEXT PRIMARY KEY)")
        db.execute("INSERT INTO attempts VALUES (?)", (key,))
    db.close()
    assert fingerprint("a", "archive", {"id": 1}, "") == key
    assert write_status(key) == {"state": "unknown", "http_status": None}
    with pytest.raises(ToolError, match="unknown"):
        admit("a", "/write", {}, key)


async def test_read_retry_and_error_redaction():
    calls = []

    def reply(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(503, headers={"Retry-After": "0"})
        if len(calls) == 2:
            raise httpx.ReadTimeout("sensitive")
        return httpx.Response(400, json={"code": 3, "message": "Invalid argument test-secret"})

    with pytest.raises(ToolError, match="Код Ozon: 3") as exc:
        await send_request("POST", "/read", HEADERS, httpx.MockTransport(reply), read_only=True)
    assert (
        len(calls) == 3 and "параметра" in str(exc.value) and "test-secret" not in str(exc.value)
    )


@pytest.mark.parametrize(
    "status,outcome",
    [(403, "rejected"), (502, "unknown"), (408, "unknown"), (None, "unknown"), (202, "accepted")],
)
async def test_writes_never_retry(status, outcome):
    calls = []

    def reply(request):
        calls.append(request)
        if status is None:
            raise httpx.ReadTimeout("private")
        return httpx.Response(status, json={"task_id": 1})

    async def run():
        return await send_request(
            "POST", "/write", HEADERS, httpx.MockTransport(reply), read_only=False, digest="digest"
        )

    if status == 202:
        assert await run() == {"task_id": 1}
    else:
        with pytest.raises(ToolError):
            await run()
    assert write_status("digest") == {"state": outcome, "http_status": status}
    with pytest.raises(ToolError, match=outcome):
        await run()
    assert len(calls) == 1


async def test_item_pause_persists_without_blocking_other_routes():
    def reply(request):
        return httpx.Response(
            429, headers={"Item-Retry-After": "2", "Item-Rate-Limit-Remaining": "0"}
        )

    with pytest.raises(ToolError, match="120 с") as exc:
        await send_request("POST", "/product", HEADERS, httpx.MockTransport(reply), read_only=True)
    assert "Остаток товарных операций: 0" in str(exc.value)
    with pytest.raises(ToolError, match="лимит"):
        await send_request(
            "POST",
            "/product",
            HEADERS,
            httpx.MockTransport(lambda _: pytest.fail("Лишняя отправка")),
            read_only=False,
            digest="unsent",
        )
    assert write_status("unsent")["state"] == "absent"
    assert admit("seller-one", "/other", {}, None) == 0


def test_http_date_and_invalid_header():
    future = format_datetime(datetime.now(timezone.utc) + timedelta(minutes=2), usegmt=True)
    assert 118 <= retry_after(httpx.Response(503, headers={"Retry-After": future})) <= 120
    assert retry_after(httpx.Response(429, headers={"Retry-After": "oops"})) is None


async def test_stdio_confirmation_and_journal(tmp_path):
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-c",
            """
import httpx
from ozonmcp.server import create_server
transport = httpx.MockTransport(lambda r: httpx.Response(202, json={"ok": True}))
create_server(transport=transport).run()
""",
        ],
        env={
            "OZON_CLIENT_ID": "fake",
            "OZON_API_KEY": "fake-key",
            "OZON_MCP_DATA_DIR": str(tmp_path),
        },
    )
    args = {"operation": "POST /v1/product/archive", "body": {"product_id": [7]}}
    decisions = iter([False, True])

    async def approve(ctx, request):
        assert "/v1/product/archive" in request.message
        return ElicitResult(action="accept", content={"confirm": next(decisions)})

    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write, elicitation_callback=approve) as client:
            await client.initialize()
            denied = await client.call_tool("ozon_request", args | {"dry_run": False})
            assert denied.is_error
            status = await client.call_tool("ozon_write_status", args)
            assert status.structured_content == {"state": "absent"}
            sent = await client.call_tool("ozon_request", args | {"dry_run": False})
            assert not sent.is_error
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as client:
            await client.initialize()
            status = await client.call_tool("ozon_write_status", args)
            assert status.structured_content == {"state": "accepted", "http_status": 202}


async def test_stock_batch_rejected_in_preview():
    from ozonmcp.catalog import execute

    pair = {"warehouse_id": 123, "product_id": 456, "stock": 7}
    args = ("POST /v2/products/stocks", {"stocks": [pair] * 101}, True, "", None, None)
    with pytest.raises(ToolError, match="maxItems"):
        await execute(*args)


async def test_server_cooldown_applies_to_other_methods_and_survives_caller():
    calls = []

    def reply(request):
        calls.append(request)
        return httpx.Response(429, headers={"Retry-After": "90", "Ratelimit-Remaining": "0"})

    transport = httpx.MockTransport(reply)
    with pytest.raises(ToolError, match="90 с"):
        await send_request("POST", "/read", HEADERS, transport, read_only=True)
    with pytest.raises(ToolError, match="лимит"):
        await send_request("GET", "/another", HEADERS, transport, read_only=True)
    assert len(calls) == 1
    assert admit("other", "/another", {}, None) == 0
