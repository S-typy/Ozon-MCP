"""Каталог операций Seller API и выполнение подготовленных запросов."""

import base64
import binascii
import json
import os
from pathlib import Path
from typing import Any

import httpx
from jsonschema import Draft7Validator
from mcp.server import MCPServer
from mcp.server.elicitation import AcceptedElicitation
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent, Tool, ToolAnnotations
from pydantic import BaseModel

from ozonmcp.seller import credentials, send_request
from ozonmcp.state import fingerprint

SNAPSHOT = "2026-11-25"
OPERATIONS = json.loads(
    (Path(__file__).parent / "specs" / SNAPSHOT / "catalog.json").read_bytes()
)["operations"]
ROUTES = {f"{op['method']} {op['path']}": key for key, op in OPERATIONS.items()}
PREFIX = "ozon_op_"


def lookup(operation: str) -> tuple[str, dict]:
    """Найти операцию по operationId или паре метода и пути."""
    key = ROUTES.get(operation, operation)
    if key not in OPERATIONS:
        raise ToolError("Операция отсутствует в каталоге Seller API.")
    return key, OPERATIONS[key]


class Approval(BaseModel):
    """Решение пользователя об отправке запроса."""

    confirm: bool


def form_parts(body: dict) -> list:
    """Преобразовать поля и файлы base64 в части multipart."""
    parts = []
    for name, value in body.items():
        for item in value if isinstance(value, list) else [value]:
            if name in {"files", "content"}:
                filename = item["filename"] if name == "files" else "receipt"
                encoded = item["data_base64"] if name == "files" else item
                try:
                    blob = base64.b64decode(encoded, validate=True)
                except (binascii.Error, ValueError):
                    raise ToolError("Некорректное содержимое файла base64.") from None
                parts.append((name, (filename, blob, "application/octet-stream")))
            else:
                parts.append((name, (None, str(item))))
    return parts


async def execute(operation: str, body: dict, dry_run: bool | None, repeat_key: str,
                  context: Context | None, transport: httpx.AsyncBaseTransport | None) -> Any:
    """Проверить тело, показать предпросмотр или выполнить операцию каталога."""
    key, op = lookup(operation)
    if not op["media_type"] and body:
        raise ToolError("В схеме операции отсутствует тело запроса.")
    error = next(Draft7Validator(op["body_schema"]).iter_errors(body), None)
    if error:
        raise ToolError(f"Ошибка схемы в {error.json_path}: {error.validator}")
    kwargs = {}
    if op["media_type"] == "multipart/form-data":
        kwargs["files"] = form_parts(body)
    elif op["media_type"]:
        kwargs["json"] = body
    writing = not op["read_only"]
    if dry_run is True or (dry_run is None and writing):
        return {"dry_run": True, "method": op["method"], "path": op["path"], "body": body}
    headers = credentials()
    digest = None
    if writing:
        if not context or not getattr(context.client_capabilities, "elicitation", None):
            raise ToolError("Для записи требуется клиент MCP с подтверждением (elicitation).")
        summary = json.dumps(body, ensure_ascii=False, sort_keys=True)
        approval = await context.elicit(
            f"Отправить {op['method']} {op['path']}? {op['summary']}\n{summary}", Approval,
        )
        if not isinstance(approval, AcceptedElicitation) or not approval.data.confirm:
            raise ToolError("Пользователь отменил операцию.")
        digest = fingerprint(headers["Client-Id"], key, body, repeat_key)
    return await send_request(op["method"], op["path"], headers, transport,
                              read_only=not writing, digest=digest, **kwargs)


def annotations(read_only: bool) -> ToolAnnotations:
    """Описать последствия вызова для MCP-клиента."""
    return ToolAnnotations(read_only_hint=read_only, destructive_hint=not read_only,
                           idempotent_hint=read_only, open_world_hint=True)


class CatalogServer(MCPServer):
    """Сервер с инструментами, сгенерированными из снимка Seller API."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None, **kwargs: Any):
        """Подключить каталог к серверу и выбрать вид списка инструментов."""
        super().__init__(**kwargs)
        self.transport = transport
        self.full = os.getenv("OZON_MCP_TOOLSET", "compact") == "full"

    async def list_tools(self) -> list[Tool]:
        """Перечислить базовые инструменты и, в полном режиме, все операции."""
        tools = await super().list_tools()
        if self.full:
            for key, op in OPERATIONS.items():
                tools.append(Tool(
                    name=PREFIX + key,
                    description=f"{op['summary']} ({op['method']} {op['path']})",
                    annotations=annotations(op["read_only"]), input_schema={
                        "type": "object", "additionalProperties": False, "properties": {
                            "body": op["body_schema"] or {"type": "object", "maxProperties": 0},
                            "dry_run": {"type": "boolean"}, "repeat_key": {"type": "string"},
                        },
                    },
                ))
        return tools

    async def call_tool(self, name: str, arguments: dict, context: Context | None = None):
        """Выполнить именованный или базовый инструмент."""
        if self.full and name.startswith(PREFIX):
            if (arguments.keys() - {"body", "dry_run", "repeat_key"}
                    or not isinstance(arguments.get("body", {}), dict)
                    or not isinstance(arguments.get("dry_run", False), bool)
                    or not isinstance(arguments.get("repeat_key", ""), str)):
                raise ToolError("Некорректные аргументы инструмента.")
            data = await execute(name[len(PREFIX):], arguments.get("body", {}),
                                 arguments.get("dry_run"), arguments.get("repeat_key", ""),
                                 context, self.transport)
            return CallToolResult(content=[TextContent(type="text", text=json.dumps(
                data, ensure_ascii=False))], structured_content=data if isinstance(data, dict)
                                  else {"result": data})
        return await super().call_tool(name, arguments, context)
