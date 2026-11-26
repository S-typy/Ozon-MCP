"""Изолировать локальные квоты и журнал каждого теста от рабочей базы."""

import pytest


@pytest.fixture(autouse=True)
def isolated_data_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("OZON_MCP_DATA_DIR", str(tmp_path))
