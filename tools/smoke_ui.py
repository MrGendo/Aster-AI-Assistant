"""构建后从空数据库验收浏览器。使用随机回环端口，默认只触发本机能力。"""
import json
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.request import urlopen

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]


def check(page, url):
    errors = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    page.set_default_timeout(12000)
    page.goto(url)
    page.get_by_role("button", name="统计文本字数").click()
    page.get_by_role("button", name="发送", exact=True).click()
    page.get_by_text("已完成", exact=True).first.wait_for()
    with page.expect_download() as dl:
        page.get_by_role("button", name="下载产物").click()
    assert json.loads(dl.value.path().read_text())["chars"] == len("今天完成了两个任务。")
    page.reload()
    page.get_by_text("已完成", exact=True).first.wait_for()
    box = page.get_by_label("任务或消息")
    box.fill("深度调研：测试人工确认")
    box.press("Enter")
    page.get_by_text("等待确认", exact=True).first.wait_for()
    page.get_by_role("button", name="取消", exact=True).click()
    page.get_by_text("已取消", exact=True).first.wait_for()
    box.fill("平台改进：增加周报导出能力")
    box.press("Enter")
    page.get_by_text("未修改代码或运行配置", exact=False).first.wait_for()
    page.get_by_role("button", name="成长与进化").click()
    page.get_by_text("待人工处理", exact=True).wait_for()
    assert not page.get_by_role("button", name="应用", exact=True).count()
    page.get_by_role("button", name="首页").click()
    for width in (1280, 390):
        page.set_viewport_size({"width": width, "height": 800})
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert not errors, errors


def check_switch(page, url):
    errors = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    page.set_default_timeout(12000)
    for width in (1280, 390):
        page.set_viewport_size({"width": width, "height": 800})
        page.goto(url)
        page.get_by_role("button", name="测试多步规划").click()
        assert page.get_by_label("任务或消息").input_value().startswith("规划执行：")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        page.get_by_role("button", name="设置", exact=True).click()
        page.get_by_role("button", name="切换至离线").click()
        page.get_by_role("button", name="启用 Codex 测试").wait_for()
        assert not page.request.get(url + "/api/system/status").json()["provider_ready"]
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        page.reload()
        page.get_by_role("button", name="设置", exact=True).click()
        page.get_by_role("button", name="启用 Codex 测试").click()
        page.get_by_role("button", name="切换至离线").wait_for()
        assert page.request.get(url + "/api/system/status").json()["provider_ready"]
    assert not errors, errors


def run(codex=False):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    with tempfile.TemporaryDirectory(prefix="aster-ui-") as temp:
        env = {"PATH": temp, "HOME": temp, "PYTHONUTF8": "1", "ASTER_PORT": str(port),
               "ASTER_DATA_DIR": str(Path(temp) / "data"), "ASTER_WORKER_PYTHON": sys.executable}
        if codex:
            # 替身只提供登录探测。若界面自动发起推理，测试必须失败。
            cli = Path(temp) / "codex"
            cli.write_text('#!/bin/sh\nif [ "$*" = "login status" ]; then\n'
                           '  echo "Logged in using ChatGPT"\n  exit 0\nfi\n'
                           ': > "$HOME/inference"\nexit 1\n')
            cli.chmod(0o700)
        else:
            env["ASTER_MODEL_DISABLED"] = "1"
        server = subprocess.Popen(
            [sys.executable, "server/run.py", "--provider", "codex" if codex else "disabled"],
            cwd=ROOT, env=env)
        try:
            for _ in range(100):
                try:
                    with urlopen(f"{url}/api/system/status", timeout=1) as response:
                        assert json.load(response)["provider_ready"] is codex
                    break
                except OSError:
                    time.sleep(0.1)
            else:
                raise RuntimeError("服务未就绪")
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch()
                (check_switch if codex else check)(browser.new_page(), url)
                browser.close()
            if codex:
                assert not (Path(temp) / "inference").exists()
                print("浏览器验收通过，已核对桌面和窄屏的测试示例、离线切换与恢复，未执行推理。")
            else:
                print("浏览器验收通过，已核对统计、下载、会话恢复、审批前取消、人工提案和窄屏布局。")
        finally:
            server.terminate()
            server.wait(timeout=10)


if __name__ == "__main__":
    run()
    run(codex=True)
