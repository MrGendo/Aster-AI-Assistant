"""严格工具沙箱只访问合成样本、临时回环端口和随项目发布的计算工具。"""
import json
import socket
import subprocess
import sys
from pathlib import Path

import pytest
from aster.integration import scaffold
from aster.runtime import registry, runner, sandbox


@pytest.fixture(autouse=True)
def strict(monkeypatch):
    monkeypatch.setenv("ASTER_TOOL_SANDBOX", "strict")
    monkeypatch.setenv("ASTER_ENABLE_AUTO_INSTALL", "1")
    monkeypatch.setenv("ASTER_PRIVATE_SAMPLE", "fake")
    monkeypatch.setenv("ASTER_WORKER_PYTHON_TEXT_STATS", "/not/a/python")


def require_backend():
    state = sandbox.status()
    assert state["enabled"] and state["allowed"] == ["hot_news_digest", "text_stats"]
    if sys.platform == "darwin" and Path(sandbox._MAC).is_file():
        assert state["available"], state["reason"]
    if not state["available"]:
        pytest.skip(state["reason"])


def test_real_worker_isolates_files_network_and_environment(tmp_path):
    require_backend()
    work = tmp_path / '受限 工作区 "test"'
    work.mkdir()
    secret = tmp_path / "private"
    secret.write_text("synthetic")
    (work / "link").symlink_to(secret)
    script = tmp_path / "probe.py"
    script.write_text('''import json, os, socket, sys
from pathlib import Path
private, port = json.load(sys.stdin)
blocked = []
for label, action in [
    ("private", lambda: Path(private).read_text()),
    ("link", lambda: Path("link").read_text()),
    ("outside", lambda: Path("../outside").write_text("unexpected")),
    ("network", lambda: socket.create_connection(("127.0.0.1", port), timeout=1)),
]:
    try:
        action()
    except OSError:
        blocked.append(label)
Path("allowed").write_text("ok")
print(json.dumps([blocked, "ASTER_PRIVATE_SAMPLE" in os.environ,
                  Path.home() == Path.cwd() == Path(os.environ["TMPDIR"])]))
''')
    cmd, env = sandbox._command(script, work)
    assert set(env) == {"HOME", "TMPDIR", "ASTER_SANDBOX"}
    with socket.create_server(("127.0.0.1", 0)) as listener:
        result = subprocess.run(cmd, env=env, cwd=work, text=True, check=True, capture_output=True,
                                input=json.dumps([str(secret), listener.getsockname()[1]]), timeout=8)
    assert json.loads(result.stdout) == [["private", "link", "outside", "network"], False, True]
    assert (work / "allowed").read_text() == "ok" and not (tmp_path / "outside").exists()


def test_both_allowed_tools_finish_and_record_runs(database, monkeypatch, tmp_path):
    require_backend()
    work = tmp_path / "严格计算"
    work.mkdir()
    monkeypatch.setattr(runner, "SANDBOX_DIR", work)
    cap = registry.get_active(database, "text_stats")
    result = runner.run_capability(cap, None, None, {"text": "合成样本"})
    assert result.ok and result.output["chars"] == 4
    cap = registry.get_active(database, "hot_news_digest")
    result = runner.run_capability(cap, None, None, {"items": [{"title": "甲"}, {"title": "甲"}]})
    assert result.ok and result.output["removed_duplicates"] == 1
    assert database.execute("SELECT count(*) FROM tool_calls WHERE status='success'").fetchone()[0] == 2
    assert not list(work.iterdir()) and Path(result.output_path).is_file()


def test_strict_rejects_external_or_network_tools_before_start(database, monkeypatch):
    monkeypatch.setattr(runner, "_invoke", lambda *a: pytest.fail("不支持的能力被执行"))
    fake = dict(registry.get_active(database, "text_stats"))
    fake["source"] = "external"
    for cap in (fake, registry.get_active(database, "repo_analysis"), registry.get_active(database, "web_fetch")):
        result = runner.run_capability(cap, None, None, {})
        assert not result.ok and result.blocked and "严格工具沙箱" in result.error
    assert "严格工具沙箱" in scaffold.run_isolated_test(database, 1)["error"]
    with pytest.raises(ValueError, match="严格工具沙箱"):
        scaffold.activate(database, 1)
    assert database.execute("SELECT count(*) FROM runs").fetchone()[0] == 0


@pytest.mark.parametrize("mode", ["strict", "strcit", ""])
def test_unavailable_or_invalid_mode_never_falls_back(database, monkeypatch, mode):
    monkeypatch.setenv("ASTER_TOOL_SANDBOX", mode)
    monkeypatch.setattr(sandbox, "backend", lambda: "unsupported")
    monkeypatch.setattr(runner, "_invoke", lambda *a: pytest.fail("隔离失败后回落普通执行"))
    state = sandbox.status()
    assert state["enabled"] and not state["available"] and state["reason"]
    cap = registry.get_active(database, "text_stats")
    result = runner.run_capability(cap, None, None, {"text": "样本"})
    assert result.blocked and not result.ok and state["reason"] == result.error
    assert database.execute("SELECT finished_at FROM runs").fetchone()[0]


def test_available_requires_real_probe_and_caches_failures(monkeypatch):
    count = 0

    def fail(*a, **kwargs):
        nonlocal count
        count += 1
        raise PermissionError

    monkeypatch.setattr(sandbox, "backend", lambda: "bubblewrap")
    monkeypatch.setattr(sandbox, "_command", fail)
    monkeypatch.setattr(sandbox.time, "monotonic", lambda: 10)
    sandbox._probe.cache_clear()
    try:
        assert not sandbox.status()["available"]
        assert not sandbox.status()["available"]
        assert count == 1
    finally:
        sandbox._probe.cache_clear()


def test_linux_command_isolates_network_and_only_writes_workdir(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "backend", lambda: "bubblewrap")
    cmd, env = sandbox._command(tmp_path / "temporary.py", tmp_path)
    assert cmd[0] == "/usr/bin/bwrap" and "--unshare-all" in cmd and "--share-net" not in cmd
    assert "--clearenv" in cmd and "--remount-ro" in cmd
    assert cmd.count("--bind") == 1
    pos = cmd.index("--bind")
    assert cmd[pos + 1:pos + 3] == [str(tmp_path.resolve()), "/work"]
    assert all(value == str(tmp_path.resolve()) for value in env.values())


def test_disabled_is_explicit(monkeypatch):
    monkeypatch.delenv("ASTER_TOOL_SANDBOX")
    assert not sandbox.enabled()
    monkeypatch.setenv("ASTER_TOOL_SANDBOX", "off")
    assert not sandbox.enabled()
