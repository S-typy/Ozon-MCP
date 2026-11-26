"""HTTP-клиент Seller API с контролем квот и повторов."""

import asyncio
import base64
import math
import os
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Literal

import httpx
from mcp.server.mcpserver.exceptions import ToolError

from ozonmcp.state import admit, finish_write, pause, wait_error


def credentials() -> dict[str, str]:
    """Прочитать заголовки кабинета из окружения."""
    headers = {
        "Client-Id": os.getenv("OZON_CLIENT_ID", "").strip(),
        "Api-Key": os.getenv("OZON_API_KEY", "").strip(),
    }
    if not all(v.isascii() and v.isprintable() and v for v in headers.values()):
        raise ToolError("Задайте OZON_CLIENT_ID и OZON_API_KEY в окружении MCP-сервера.")
    return headers


MAX_WAIT = 5.0
TRANSIENT = {429, 500, 502, 503, 504}


def header_number(response: httpx.Response, name: str) -> int | None:
    """Прочитать неотрицательное число из заголовка Ozon."""
    value = response.headers.get(name, "")
    return int(value) if re.fullmatch(r"[0-9]{1,12}", value) else None


def retry_after(response: httpx.Response) -> int | None:
    """Принять Retry-After в секундах или как HTTP-дату."""
    value = header_number(response, "Retry-After")
    raw = response.headers.get("Retry-After")
    if value is not None or not raw:
        return value
    try:
        delta = parsedate_to_datetime(raw) - datetime.now(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None
    return max(0, math.ceil(delta.total_seconds()))


def error_message(response: httpx.Response, headers: dict) -> str:
    """Вернуть код и распознанную причину без произвольных данных из ответа."""
    hints = {
        400: "Проверьте параметры запроса.",
        401: "Проверьте Client-Id и Api-Key.",
        403: "Проверьте права ключа для этого метода.",
        404: "Объект или метод не найден.",
        429: "Достигнут лимит запросов.",
    }
    pieces = [
        f"Ozon Seller API: HTTP {response.status_code}.",
        hints.get(response.status_code, "Проверьте состояние операции."),
    ]
    try:
        detail = response.json()
    except ValueError:
        detail = {}
    if isinstance(detail, dict):
        code = detail.get("code")
        if type(code) is int and abs(code) < 100000 and str(code) not in headers.values():
            pieces.append(f"Код Ozon: {code}.")
        message = detail.get("message")
        if isinstance(message, str):
            for token, explanation in (
                ("old price is less than price", "Старая цена ниже новой."),
                ("action_price_enabled_min_price_missing", "Для акции нужна минимальная цена."),
                ("resourceexhausted", "Исчерпана квота операции."),
                ("invalid argument", "Недопустимое значение параметра."),
                ("permission denied", "Доступ к операции запрещён."),
            ):
                if token in message.lower():
                    pieces.append(explanation)
                    break
    for name, label in (
        ("ratelimit-remaining", "Остаток запросов"),
        ("item-rate-limit-remaining", "Остаток товарных операций"),
    ):
        value = header_number(response, name)
        if value is not None and str(value) not in headers.values():
            pieces.append(f"{label}: {value}.")
    return " ".join(pieces)


async def send_request(
    method: str,
    path: str,
    headers: dict[str, str],
    transport: httpx.AsyncBaseTransport | None,
    *,
    read_only: bool,
    digest: str | None = None,
    **kwargs: Any,
) -> Any:
    """Ограничить частоту отправки и повторять только подтверждённые чтения."""
    seller = headers["Client-Id"]
    body = kwargs.get("json") or {}
    wait_budget = MAX_WAIT
    tries = 3 if read_only else 1
    async with httpx.AsyncClient(
        base_url="https://api-seller.ozon.ru",
        headers=headers,
        transport=transport,
        timeout=20,
        follow_redirects=False,
    ) as client:
        for attempt in range(tries):
            while delay := await asyncio.to_thread(admit, seller, path, body, digest):
                if delay > wait_budget:
                    raise wait_error(delay)
                wait_budget -= delay
                await asyncio.sleep(delay)
            delay = 0.25 * 2**attempt
            try:
                response = await client.request(method, path, **kwargs)
            except httpx.RequestError as exc:
                if attempt + 1 < tries and delay <= wait_budget:
                    wait_budget -= delay
                    await asyncio.sleep(delay)
                    continue
                if isinstance(exc, httpx.TimeoutException):
                    raise ToolError("Истекло время ожидания Seller API.") from None
                raise ToolError("Не удалось соединиться с Seller API.") from None
            if response.is_success:
                if digest:
                    finish_write(digest, "accepted", response.status_code)
                return decode_response(response)
            status = response.status_code
            message = error_message(response, headers)
            if status == 429:
                retry = retry_after(response)
                item = header_number(response, "Item-Retry-After")
                # Товарная квота относится к методу; обычный 429 может быть общим.
                if retry is not None or item is None:
                    pause(seller, "", retry if retry is not None else delay)
                if item is not None:
                    pause(seller, path, item * 60)
                delay = max(delay, retry or 0, (item or 0) * 60)
                message += f" Повторите через {math.ceil(delay)} с."
            elif status == 503 and (retry := retry_after(response)) is not None:
                pause(seller, "", retry)
                delay = max(delay, retry)
                message += f" Повторите через {math.ceil(delay)} с."
            if digest:
                state = (
                    "rejected"
                    if status in {400, 401, 403, 404, 405, 413, 415, 422, 429}
                    else "unknown"
                )
                finish_write(digest, state, status)
            if status not in TRANSIENT or attempt + 1 == tries or delay > wait_budget:
                raise ToolError(message)
            wait_budget -= delay
            await asyncio.sleep(delay)


def decode_response(response: httpx.Response) -> Any:
    """Разобрать принятый HTTP-ответ; ошибки отдельных элементов сохраняются."""
    if not response.content:
        return {}
    mime = response.headers.get("content-type", "").partition(";")[0]
    if mime.startswith("image/") or mime in {
        "application/pdf",
        "application/octet-stream",
        "application/zip",
    }:
        return {"media_type": mime, "data_base64": base64.b64encode(response.content).decode()}
    try:
        return response.json()
    except ValueError:
        raise ToolError("Seller API вернул некорректный JSON.") from None


async def read_products(
    path: Literal["/v3/product/list", "/v3/product/info/list"],
    body: dict[str, Any],
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Выполнить запрос к кабинету из окружения и вернуть полный ответ."""
    data = await send_request("POST", path, credentials(), transport, read_only=True, json=body)
    if isinstance(data, dict):
        page = data.get("result") if path == "/v3/product/list" else data
        if isinstance(page, dict) and isinstance(page.get("items"), list):
            return data
    raise ToolError("Неожиданный формат списка товаров Seller API.")
