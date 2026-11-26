"""Проверки CLI и MCP-протокола начального сервера."""

import json
import sys
import tomllib
from pathlib import Path

import pytest
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from ozonmcp import __version__
from ozonmcp.__main__ import main
from ozonmcp.server import create_server


def test_version_matches_package(capsys):
    project = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    assert project["project"]["version"] == __version__
    with pytest.raises(SystemExit) as result:
        main(["--version"])
    assert result.value.code == 0
    assert capsys.readouterr().out.strip() == f"ozon-mcp {__version__}"


def test_check_is_local(capsys):
    assert main(["--check"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "name": "ozon-mcp",
        "version": __version__,
        "stage": "seller-api",
        "api_operations": 497,
    }


def test_cli_uses_stdio(monkeypatch):
    called = []

    class Server:
        def run(self, *, transport):
            called.append(transport)

    monkeypatch.setattr("ozonmcp.__main__.create_server", Server)
    assert main([]) == 0
    assert called == ["stdio"]


async def test_diagnostic_tool():
    server = create_server()
    tools = await server.list_tools()
    assert {tool.name for tool in tools} == {
        "ozon_status",
        "ozon_products_list",
        "ozon_products_info",
        "ozon_api_search",
        "ozon_api_describe",
        "ozon_request",
        "ozon_write_status",
    }
    annotations = next(t.annotations for t in tools if t.name == "ozon_status")
    assert annotations.read_only_hint is True
    assert annotations.destructive_hint is False
    assert annotations.open_world_hint is False
    result = await server.call_tool("ozon_status", {})
    assert result.structured_content["stage"] == "seller-api"
    assert result.structured_content["api_operations"] == 497


async def test_stdio_protocol():
    params = StdioServerParameters(command=sys.executable, args=["-m", "ozonmcp"])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as client:
            initialized = await client.initialize()
            assert initialized.server_info.name == "ozon-mcp"
            assert initialized.server_info.version == __version__
            listed = await client.list_tools()
            assert {t.name for t in listed.tools} == {
                "ozon_status",
                "ozon_products_list",
                "ozon_products_info",
                "ozon_api_search",
                "ozon_api_describe",
                "ozon_request",
                "ozon_write_status",
            }
            result = await client.call_tool("ozon_status", {})
            assert result.is_error is False
            assert result.structured_content["api_operations"] == 497
            assert result.structured_content["version"] == __version__


async def test_full_stdio_preview():
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "ozonmcp"], env={"OZON_MCP_TOOLSET": "full"}
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as client:
            await client.initialize()
            listing = await client.list_tools()
            assert len([t for t in listing.tools if t.name.startswith("ozon_op_")]) == 497
            desc = await client.call_tool(
                "ozon_api_describe", {"operation": "POST /v1/product/archive"}
            )
            key = desc.structured_content["operation"]
            args = {"body": {"product_id": [1]}}
            named = await client.call_tool("ozon_op_" + key, args)
            generic = await client.call_tool("ozon_request", {"operation": key, **args})
            assert not named.is_error and not generic.is_error
            assert named.structured_content == generic.structured_content
            assert named.structured_content["dry_run"] is True
