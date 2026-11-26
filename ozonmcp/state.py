"""Локальный журнал отправки и квоты общие для процессов одного пользователя."""

import hashlib
import json
import math
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

from mcp.server.mcpserver.exceptions import ToolError

DRAFT = ((2, 60), (50, 3600), (500, 86400))
# Число запросов и длина скользящего окна в секундах из снимка Seller API.
METHOD_LIMITS = {
    "/v1/analytics/data": ((1, 60),),
    "/v1/analytics/turnover/stocks": ((1, 60),),
    "/v1/warehouse/list": ((1, 60),),
    "/v1/barcode/add": ((20, 60),),
    "/v1/barcode/generate": ((20, 60),),
    "/v1/product/placement-zone/info": ((10, 1),),
    "/v1/report/discounted/create": ((1, 60),),
    "/v1/report/placement/by-products/create": ((5, 86400),),
    "/v1/report/placement/by-supplies/create": ((5, 86400),),
    "/v1/supply-order/timeslot/get": ((2, 1),),
    "/v1/supply-order/timeslot/update": ((300, 3600),),
    "/v2/products/stocks": ((80, 60),),
    "/v3/supply-order/get": ((1800, 3600),),
    "/v3/supply-order/list": ((1800, 3600),),
    "/v1/draft/direct/create": DRAFT,
    "/v1/draft/crossdock/create": DRAFT,
    "/v1/draft/multi-cluster/create": DRAFT,
    "/v2/draft/supply/create": DRAFT,
}


def fingerprint(*values) -> str:
    """Сохранить совместимость отпечатков с первой версией журнала."""
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


@contextmanager
def transaction():
    """Открыть приватную БД и атомарно проверить и изменить состояние."""
    folder = Path(os.getenv("OZON_MCP_DATA_DIR", str(Path.home() / ".local/share/ozon-mcp")))
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(folder / "writes.sqlite3")) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS attempts (digest TEXT PRIMARY KEY)")
        db.execute(
            "CREATE TABLE IF NOT EXISTS outcomes "
            "(digest TEXT PRIMARY KEY, state TEXT NOT NULL, http INTEGER)"
        )
        db.execute("CREATE TABLE IF NOT EXISTS slots (bucket TEXT, expires REAL)")
        db.execute("CREATE INDEX IF NOT EXISTS by_bucket ON slots(bucket, expires)")
        db.execute("CREATE INDEX IF NOT EXISTS by_expiry ON slots(expires)")
        db.execute("CREATE TABLE IF NOT EXISTS pauses (bucket TEXT PRIMARY KEY, until REAL)")
        yield db


def write_status(digest: str) -> dict:
    """Прочитать исход, включая записи старого формата и прерванные процессы."""
    with transaction() as db:
        row = db.execute(
            "SELECT coalesce(state,'unknown'), http FROM attempts "
            "LEFT JOIN outcomes USING(digest) WHERE digest=?",
            (digest,),
        ).fetchone()
    return {"state": row[0], "http_status": row[1]} if row else {"state": "absent"}


def finish_write(digest: str, state: str, http_status: int | None):
    """Сохранить результат обмена по HTTP без текста или данных запроса."""
    with transaction() as db:
        db.execute("INSERT OR REPLACE INTO outcomes VALUES (?,?,?)", (digest, state, http_status))


def pause(seller: str, path: str, seconds: float) -> None:
    """Продлить паузу Ozon для кабинета или товарного метода."""
    with transaction() as db:
        db.execute(
            "INSERT INTO pauses VALUES (?,?) ON CONFLICT(bucket) DO UPDATE "
            "SET until=max(until,excluded.until)",
            (fingerprint(seller, path), time.time() + seconds),
        )


def rules(seller: str, path: str, body: dict):
    """Построить набор окон для кабинета, маршрута и известных идентификаторов."""
    yield fingerprint(seller), 50, 1
    limits = METHOD_LIMITS.get(path, ())
    if path == "/v1/analytics/data" and os.getenv("OZON_ANALYTICS_PREMIUM") != "1":
        limits += ((50, 86400),)
    for n, window in limits:
        scope = "global" if path == "/v1/supply-order/timeslot/get" else seller
        yield fingerprint(scope, path, window), n, window
    if path in {"/v1/product/import/prices", "/v2/products/stocks"}:
        stocks = path == "/v2/products/stocks"
        for item in body.get("stocks" if stocks else "prices", []):
            key = "offer_id" if item.get("offer_id") else "product_id"
            if item.get(key):
                warehouse = item.get("warehouse_id") if stocks else None
                yield (
                    fingerprint(seller, path, key, str(item[key]), warehouse),
                    (1 if stocks else 10),
                    (30 if stocks else 3600),
                )


def admit(seller: str, path: str, body: dict, digest: str | None) -> float:
    """Занять все квоты и запись одной транзакцией либо вернуть время ожидания."""
    buckets = set(rules(seller, path, body))
    with transaction() as db:
        now = time.time()
        if digest and db.execute("SELECT 1 FROM attempts WHERE digest=?", (digest,)).fetchone():
            row = db.execute("SELECT state FROM outcomes WHERE digest=?", (digest,)).fetchone()
            raise ToolError(f"Запрос уже отправлялся. Исход: {row[0] if row else 'unknown'}.")
        db.execute("DELETE FROM slots WHERE expires<=?", (now,))
        db.execute("DELETE FROM pauses WHERE until<=?", (now,))
        until = db.execute(
            "SELECT max(until) FROM pauses WHERE bucket IN (?, ?)",
            (fingerprint(seller, ""), fingerprint(seller, path)),
        ).fetchone()[0]
        ready = until or now
        for bucket, n, _ in buckets:
            count, first = db.execute(
                "SELECT count(*),min(expires) FROM slots WHERE bucket=?", (bucket,)
            ).fetchone()
            if count >= n:
                ready = max(ready, first)
        if ready > now:
            return ready - now
        db.executemany(
            "INSERT INTO slots VALUES (?,?)",
            [(bucket, now + window) for bucket, _, window in buckets],
        )
        if digest:
            db.execute("INSERT INTO attempts VALUES (?)", (digest,))
        return 0


def wait_error(seconds: float) -> ToolError:
    """Сообщить срок паузы длиннее бюджета ожидания вызова MCP."""
    return ToolError(f"Достигнут лимит запросов. Повторите через {math.ceil(seconds)} с.")
