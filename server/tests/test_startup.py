"""在临时端口和临时项目中验证本地启动入口，不调用模型。"""
import http.client
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
HOST = "127.0.0.1"


def _env(tmp_path, port):
    return {"ASTER_MODEL_DISABLED": "1", "ASTER_PORT": str(port), "PYTHONUTF8": "1",
            "HOME": str(tmp_path), "PATH": os.defpath, "ASTER_DATA_DIR": str(tmp_path / "data")}


def _run(args, cwd, env):
    return subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, timeout=10, check=False)


@pytest.mark.parametrize("port", ["", "-1", "0", "1.5", "65536", "8_318"])
def test_invalid_port_exits_before_import(tmp_path, port):
    result = _run([sys.executable, ROOT / "server/run.py"], tmp_path, _env(tmp_path, port))
    assert result.returncode != 0 and "ASTER_PORT" in result.stderr
    assert "Traceback" not in result.stderr and not (tmp_path / "data").exists()


def test_port_conflict_keeps_original_listener_and_creates_no_data(tmp_path):
    with socket.create_server((HOST, 0)) as original:
        port = original.getsockname()[1]
        result = _run([sys.executable, ROOT / "server/run.py", "--provider", "codex"],
                      tmp_path, _env(tmp_path, port))
        assert result.returncode != 0 and "端口已被占用" in result.stderr
        assert str(port) in result.stderr and "Traceback" not in result.stderr
        assert not (tmp_path / "data").exists()
        with socket.create_connection((HOST, port), timeout=2):
            original.settimeout(2)
            original.accept()[0].close()


def test_command_defaults_without_opening_a_port(tmp_path):
    # 用只打印启动参数的替身核对双击时的默认选项，绝不占用固定端口。
    command = shutil.copy(ROOT / "Aster.command", tmp_path)
    python = tmp_path / ".venvs/codex-test/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text('#!/bin/sh\n[ "$1" = -c ] && exit 0\necho "$ASTER_PORT $*"\n')
    python.chmod(0o700)
    page = tmp_path / "web/dist/index.html"
    page.parent.mkdir(parents=True)
    page.write_text("Aster")
    env = _env(tmp_path, "")
    del env["ASTER_PORT"]
    result = _run([command], tmp_path, env)
    assert result.returncode == 0 and result.stdout.strip() == "8318 server/run.py --provider codex"


def test_command_checks_dependencies_and_serves_isolated_page(tmp_path):
    project = tmp_path / "临时 项目"
    project.mkdir()
    command = shutil.copy(ROOT / "Aster.command", project)
    with socket.socket() as sock:
        sock.bind((HOST, 0))
        port = sock.getsockname()[1]
    env = _env(tmp_path, port)
    result = _run([command], tmp_path, env)
    assert result.returncode != 0 and "requirements-dev.txt" in result.stderr
    # 使用当前测试解释器，避免依赖开发机上的虚拟环境目录。
    python = project / ".venvs/codex-test/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text('#!/bin/sh\nexec "$TEST_PYTHON" "$@"\n')
    python.chmod(0o700)
    env["TEST_PYTHON"] = sys.executable
    result = _run([command], tmp_path, env)
    assert result.returncode != 0 and "pnpm --dir web build" in result.stderr
    assert not (tmp_path / "data").exists()

    # 只在临时副本中启动，确保默认数据、前端页面和现有服务都与工作区隔离。
    shutil.copytree(ROOT / "server/aster", project / "server/aster", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(ROOT / "server/run.py", project / "server")
    # 外部 ASGI 服务器导入 run.app 不应经过命令行端口校验或自行监听。
    subprocess.run([sys.executable, "-c", "from run import app; assert callable(app)"],
                   cwd=project / "server", env=_env(tmp_path, "invalid"), check=True, timeout=10)
    page = project / "web/codex-test/dist/index.html"
    page.parent.mkdir(parents=True)
    page.write_text("Aster test")
    del env["ASTER_DATA_DIR"]
    with subprocess.Popen([command], cwd=tmp_path, env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True) as process:
        try:
            for _ in range(100):
                if process.poll() is not None:
                    pytest.fail(process.stdout.read())
                client = http.client.HTTPConnection(HOST, port, timeout=5)
                try:
                    client.request("GET", "/")
                    response = client.getresponse()
                    assert response.status == 200 and response.read() == b"Aster test"
                    break
                except ConnectionRefusedError:
                    time.sleep(0.05)
                finally:
                    client.close()
            else:
                pytest.fail("未能连接临时本地服务")
            db = project / "data/codex-test/aster.db"
            assert db.exists() and db.stat().st_mode & 0o077 == 0
            assert not (project / "data/aster.db").exists()
        finally:
            process.terminate()
            try:
                output, _ = process.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                raise
        assert f"http://{HOST}:{port}/" in output


def test_autonomy_launcher_keeps_separate_data_and_assets(tmp_path):
    project = tmp_path / "独立 运行"
    project.mkdir()
    command = shutil.copy(ROOT / "Aster-Autonomy.command", project)
    probe = project / "Aster.command"
    probe.write_text('#!/bin/sh\necho "$ASTER_TOOL_SANDBOX $ASTER_PORT $ASTER_DATA_DIR"\n')
    probe.chmod(0o700)
    env = _env(tmp_path, "")
    del env["ASTER_PORT"], env["ASTER_DATA_DIR"]
    result = _run([command], tmp_path, env)
    assert result.returncode and "autonomy/dist" in result.stderr
    page = project / "web/autonomy/dist/index.html"
    page.parent.mkdir(parents=True)
    page.write_text("Aster")
    result = _run([command], tmp_path, env)
    assert result.returncode == 0
    assert result.stdout.strip() == f"strict 8320 {project.resolve()}/data/autonomy"
