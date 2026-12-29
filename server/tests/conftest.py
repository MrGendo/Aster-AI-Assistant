"""每次测试使用临时目录，禁用宿主密钥与外部模型。"""
import os
import sys
import tempfile

import pytest

_TMP = tempfile.mkdtemp(prefix="aster-test-")
os.environ["ASTER_DATA_DIR"] = os.path.join(_TMP, "data")
os.environ["ASTER_WORKER_PYTHON"] = sys.executable
os.environ["ASTER_MODEL_DISABLED"] = "1"


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    from aster import db
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "aster.db")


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


@pytest.fixture
def client():
    from fastapi.testclient import TestClient

    from aster.api.app import create_app
    with TestClient(create_app()) as test_client:
        yield test_client
