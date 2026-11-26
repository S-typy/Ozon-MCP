"""Запуск сервера через stdio и диагностика установки."""

import argparse
import json

from ozonmcp import __version__
from ozonmcp.server import create_server, server_status


def main(argv: list[str] | None = None) -> int:
    """Разобрать аргументы и запустить выбранный режим."""
    parser = argparse.ArgumentParser(description="MCP-сервер для API продавца Ozon")
    parser.add_argument("--version", action="version", version=f"ozon-mcp {__version__}")
    parser.add_argument("--check", action="store_true", help="Проверить установку без запросов")
    args = parser.parse_args(argv)
    if args.check:
        print(json.dumps(server_status(), ensure_ascii=False))
        return 0
    create_server().run(transport="stdio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
