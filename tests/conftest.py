"""Shared fixtures: an isolated SQLite file per test and a TestClient."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("BERTH_DB_PATH", str(tmp_path / "berth.sqlite3"))
    # Import lazily so the env var is read after monkeypatching.
    import importlib

    import app.main as main_module

    importlib.reload(main_module)
    from fastapi.testclient import TestClient

    with TestClient(main_module.app) as test_client:
        yield test_client


@pytest.fixture()
def service(tmp_path):
    from app.service import Service
    from app.store import Store

    store = Store(str(tmp_path / "unit.sqlite3"))
    svc = Service(store)
    svc.init()
    return svc
