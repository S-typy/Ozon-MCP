"""MCP-сервер для работы с товарами Ozon."""

from typing import Annotated, Any, Literal

import httpx
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from ozonmcp import __version__
from ozonmcp.catalog import OPERATIONS, CatalogServer, annotations, execute, lookup
from ozonmcp.seller import credentials, read_products
from ozonmcp.state import fingerprint, write_status


class ServerStatus(BaseModel):
    """Состояние реализации, не проверка доступности Ozon."""

    name: str = "ozon-mcp"
    version: str = __version__
    stage: Literal["seller-api"] = "seller-api"
    api_operations: int = len(OPERATIONS)


def server_status() -> dict[str, str | int]:
    """Вернуть локальное состояние без чтения ключей и сетевых запросов."""
    return ServerStatus().model_dump()


def create_server(*, transport: httpx.AsyncBaseTransport | None = None) -> MCPServer:
    """Создать сервер с диагностическим инструментом."""
    server = CatalogServer(
        transport, name="ozon-mcp",
        version=__version__,
        instructions="Для просмотра ассортимента вызовите ozon_products_list, затем "
        "передайте артикулы в ozon_products_info. "
        "Все методы Seller API доступны через ozon_api_search, ozon_api_describe и ozon_request.",
    )

    @server.tool(
        name="ozon_status",
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
    )
    def status() -> ServerStatus:
        """Показать версию и стадию разработки сервера без обращения к Ozon."""
        return ServerStatus()

    reading = ToolAnnotations(read_only_hint=True, destructive_hint=False,
                              idempotent_hint=True, open_world_hint=True)

    @server.tool(name="ozon_products_list", annotations=reading)
    async def products_list(
        limit: Annotated[int, Field(ge=1, le=1000)] = 100,
        last_id: str = "",
    ) -> dict[str, Any]:
        """Получить страницу товаров. Для следующей передайте result.last_id из ответа."""
        return await read_products("/v3/product/list", {
            "filter": {"visibility": "ALL"}, "limit": limit, "last_id": last_id,
        }, transport)

    @server.tool(name="ozon_products_info", annotations=reading)
    async def products_info(
        identifier: Literal["offer_id", "product_id", "sku"],
        values: Annotated[list[Annotated[str, Field(min_length=1)]], Field(
            min_length=1, max_length=1000,
        )],
    ) -> dict[str, Any]:
        """Получить карточки по 1–1000 идентификаторам одного типа, переданным строками."""
        return await read_products("/v3/product/info/list", {identifier: values}, transport)

    @server.tool(name="ozon_api_search", annotations=annotations(True))
    def search(query: str = "", offset: Annotated[int, Field(ge=0)] = 0,
               limit: Annotated[int, Field(ge=1, le=100)] = 25) -> dict[str, Any]:
        """Искать по пути, разделу, operationId или названию, постранично."""
        matches = [{k: op[k] for k in ("path", "method", "summary", "tags", "deprecated")}
                   | {"operation": key} for key, op in OPERATIONS.items()
                   if query.casefold() in " ".join([key, op["path"], op["summary"],
                                                    *op["tags"]]).casefold()]
        return {"total": len(matches), "items": matches[offset:offset + limit]}

    @server.tool(name="ozon_api_describe", annotations=annotations(True))
    def describe(operation: str) -> dict[str, Any]:
        """Получить схемы и свойства операции по operationId или строке «POST /путь»."""
        key, op = lookup(operation)
        return {"operation": key, **op}

    @server.tool(name="ozon_request", annotations=annotations(False))
    async def request(operation: str, ctx: Context, body: dict | None = None,
                      dry_run: bool | None = None, repeat_key: str = "") -> dict[str, Any]:
        """Вызвать операцию. Для записи dry_run=false запрашивает подтверждение у пользователя."""
        data = await execute(operation, body or {}, dry_run, repeat_key, ctx, transport)
        return data if isinstance(data, dict) else {"result": data}

    @server.tool(name="ozon_write_status", annotations=ToolAnnotations(
        read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False,
    ))
    def journal(operation: str, body: dict | None = None, repeat_key: str = "") -> dict[str, Any]:
        """Проверить локальный исход записи по исходным аргументам и текущему кабинету."""
        key, _ = lookup(operation)
        return write_status(fingerprint(credentials()["Client-Id"], key, body or {}, repeat_key))

    return server
