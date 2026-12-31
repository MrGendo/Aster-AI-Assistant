"""测试使用临时目录、当前解释器和独立数据库，不读取本机模型配置。"""
import os
import sys
import tempfile

import pytest

_TMP = tempfile.TemporaryDirectory(prefix="aster-test-")
os.environ.update(ASTER_DATA_DIR=_TMP.name, ASTER_WORKER_PYTHON=sys.executable,
                  ASTER_MODEL_DISABLED="1", ASTER_MODEL_PROVIDER="anthropic", ASTER_ENABLE_SELF_IMPROVE="0",
                  ASTER_ENABLE_AUTO_INSTALL="0")
for key in list(os.environ):
    if key.startswith(("ANTHROPIC_", "ASTER_WORKER_PYTHON_")):
        del os.environ[key]


@pytest.fixture(autouse=True)
def isolated_db(monkeypatch, tmp_path):
    from aster import db
    from aster.integration import scaffold
    from aster.runtime import runner
    monkeypatch.setattr(runner, "DATA_DIR", tmp_path)
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(scaffold, "DRAFT_DIR", tmp_path / "drafts")


@pytest.fixture
def client():
    from fastapi.testclient import TestClient
    from aster.api.app import create_app
    with TestClient(create_app(), base_url="http://127.0.0.1") as local:
        yield local


@pytest.fixture
def database():
    from aster import db
    from aster.runtime import registry

    conn = db.connect()
    db.migrate(conn)
    registry.ensure_builtin(conn)
    try:
        yield conn
    finally:
        conn.close()
