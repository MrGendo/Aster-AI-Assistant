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
    # 首次查询临时失败后必须恢复同一张任务卡，不能诱导重复执行。
    page.route("**/api/tasks/1", lambda route: route.fulfill(status=503, json={"detail": "暂时不可用"}), times=1)
    page.get_by_role("button", name="统计文本字数").click()
    page.get_by_role("button", name="发送", exact=True).click()
    page.get_by_text("已完成", exact=True).first.wait_for()
    with page.expect_download() as dl:
        page.get_by_role("button", name="下载产物").click()
    assert json.loads(dl.value.path().read_text())["chars"] == len("今天完成了两个任务。")
    page.reload()
    page.get_by_text("已完成", exact=True).first.wait_for()
    page.get_by_role("button", name="任务中心").click()
    page.locator(".select-all-row input").check()
    page.get_by_role("button", name="批量删除").wait_for()
    page.get_by_placeholder("关键词搜索目标/结果/错误").fill("不在当前结果的任务")
    page.get_by_role("button", name="搜索", exact=True).click()
    page.get_by_role("button", name="批量删除").wait_for(state="hidden")
    page.get_by_role("button", name="首页").click()
    page.get_by_role("button", name="详情").click()
    page.get_by_text("查看完整结果", exact=True).wait_for()
    assert not page.locator(".select-all-row").count()
    page.get_by_role("button", name="首页").click()
    box = page.get_by_label("任务或消息")
    box.fill("待办：核对本地回执")
    box.press("Enter")
    page.get_by_text("已记待办：核对本地回执", exact=True).wait_for()
    page.get_by_role("button", name="新对话").click()
    page.get_by_role("button", name="历史会话").click()
    page.locator(".conv-title").first.click()
    page.get_by_role("button", name="下载产物").wait_for()
    page.get_by_text("已记待办：核对本地回执", exact=True).wait_for()
    assert not page.get_by_role("button", name="追问").count()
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
    check_one_time(page, url)
    check_candidates(page, url)
    check_runtime(page, url)
    check_projects(page, url)
    check_history(page, url)
    assert not errors, errors


def check_one_time(page, url):
    # 领取后不能再次开启，过期的提醒也不能误标为已完成。
    row = {"kind": "alarm", "enabled": 0, "trigger_json": json.dumps({"type": "date", "run_at": 1})}
    page.route("**/api/schedules", lambda r: r.fulfill(json=[
        dict(row, id=1, last_run_at=2, goal="领取过的提醒"),
        dict(row, id=2, last_run_at=None, goal="过期提醒")]))
    page.get_by_role("button", name="定时", exact=True).click()
    page.get_by_text("已触发，请核对结果").wait_for()
    page.get_by_text("已过期", exact=True).wait_for()
    assert not page.get_by_role("button", name="启用", exact=True).count()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.unroute("**/api/schedules")


def check_candidates(page, url):
    # 只使用合成快照，不能在 CI 中发起仓库抓取、评分或模型调用。
    repo = "https://github.com/demo/example"
    row = {"id": 7, "repo_url": repo, "lifecycle": "compared", "recommendation": "test", "report_id": 8}
    report = {"id": 8, "candidate_id": 7, "reason": "可先试用", "confidence": 0.7,
              "dimensions_json": {"部署成本": "需核查"}, "evidence_json": {
                  "sources": [{"url": repo, "commit": "a" * 40, "test_files": 4, "languages": "Python",
                               "manifests": ["pyproject.toml"], "license_files": ["LICENSE"]}],
                  "missing": ["https://github.com/demo/missing"], "inferred": ["可能适用"]}}
    page.route("**/api/candidates", lambda r: r.fulfill(json=[row]) if r.request.method == "GET"
               else r.fulfill(status=422, json={"detail": "请使用公开仓库地址"}))
    page.route("**/api/candidates/7/report", lambda r: r.fulfill(json=report))
    page.goto(url)
    page.get_by_role("button", name="发现与评估").click()
    box = page.get_by_label("公开仓库地址")
    box.fill("bad")
    box.press("Enter")
    page.get_by_text("请使用公开仓库地址", exact=True).wait_for()
    assert box.input_value() == "bad"
    page.get_by_role("button", name="查看报告").click()
    assert not page.get_by_role("button", name="生成适配草稿").count()
    assert page.locator(".evaluation a").get_attribute("href") == repo + "/tree/" + "a" * 40
    page.get_by_text("测试相关文件 4 个，未运行测试").wait_for()
    page.get_by_text("模型判断 · 自评置信度 70%").click()
    page.get_by_text("未经核实 · 可能适用").wait_for()
    for width in (1280, 390):
        page.set_viewport_size({"width": width, "height": 800})
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.get_by_role("button", name="收起报告").click()
    assert not page.locator(".evaluation").count()
    page.unroute("**/api/candidates")
    page.unroute("**/api/candidates/7/report")


def check_runtime(page, url):
    # 只拦截本页的后台请求。真实队列、沙箱和模型保持关闭。
    status = {"enabled": False, "paused": False, "available": True, "items": [],
              "sandbox": {"enabled": True, "backend": "模拟环境", "available": True, "allowed": ["text_stats"]}}
    requests = []

    def queue(route):
        req = route.request
        if req.method == "PUT":
            status["enabled"] = req.post_data_json["enabled"]
        elif req.method == "POST":
            body = req.post_data_json
            requests.append(body)
            if len(requests) == 1:
                return route.abort()
            status["items"] = [dict(body, id=89, status="pending", attempts=0, tokens_used=0, done_steps=0,
                                    total_steps=1, expires_at=1800000000)]
            return route.fulfill(json={"id": 89})
        route.fulfill(json=status)

    def cancel(route):
        status["items"][0]["status"] = "cancelled"
        route.fulfill(json={"ok": True})

    metrics = {"days": 30, "total": 4, "terminal": 4, "completed": 2, "completion_rate": 0.5,
               "quality": {"reviewed": 1, "passed": 1, "unreviewed": 3, "pass_rate": 1},
               "duration": {"samples": 4, "avg_seconds": 1, "p95_seconds": 2}, "tokens_used": 3, "cost_usd": 0,
               "by_intent": [{"intent": "planned", "total": 4, "terminal": 4, "completed": 2, "completion_rate": 0.5}],
               "by_status": {"completed": 2, "failed": 2}}
    page.route("**/api/continuations", queue)
    page.route("**/api/tasks/89", lambda r: r.fulfill(json=status["items"][0]))
    page.route("**/api/tasks/89/cancel", cancel)
    page.route("**/api/evals/metrics?days=30", lambda r: r.fulfill(json=metrics))
    page.goto(url)
    page.get_by_role("button", name="运行中心").click()
    page.get_by_text("这段时间内还没有任务。").wait_for()
    assert page.locator(".measures dd").all_text_contents() == ["—"] * 3
    page.get_by_label("统计时间范围").select_option("30")
    page.get_by_text("评审覆盖率").wait_for()
    assert page.locator(".measures dd").all_text_contents() == ["50%", "25%", "100%"]
    page.get_by_text("按任务类型查看").click()
    page.get_by_text("planned", exact=True).wait_for()
    assert not requests
    page.get_by_role("button", name="启用后台续跑").click()
    page.get_by_label("任务类型", exact=True).select_option("planned")
    page.get_by_text("消耗额度", exact=False).wait_for()
    page.get_by_label("任务类型", exact=True).select_option("local")
    box = page.get_by_label("后台任务内容")
    box.fill("仅测试本地统计")
    submit = page.get_by_role("button", name="提交本地统计")
    submit.click()
    page.get_by_text("提交未确认", exact=False).wait_for()
    page.get_by_role("button", name="首页").click()
    page.get_by_role("button", name="运行中心").click()
    assert box.input_value() == "仅测试本地统计"
    submit.click()
    page.get_by_text("任务 #89 已提交。").wait_for()
    assert len(requests) == 2 and requests[0] == requests[1] and requests[0]["request_id"]
    assert requests[0]["kind"] == "local" and requests[0]["max_attempts"] == 3
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.get_by_role("button", name="关闭后台续跑").click()
    page.get_by_role("button", name="启用后台续跑").wait_for()
    page.get_by_role("button", name="取消", exact=True).click()
    page.get_by_text("已取消", exact=True).wait_for()
    page.get_by_role("button", name="查看详情").click()
    page.locator(".detail").get_by_text("仅测试本地统计").wait_for()
    for path in ("continuations", "tasks/89", "tasks/89/cancel", "evals/metrics?days=30"):
        page.unroute("**/api/" + path)


def check_projects(page, url):
    # 笔记与关联会话全部模拟，不在项目记忆库创建样例，不调用模型。
    project = {"id": 701, "name": "验收项目", "count": 0}
    notes = []

    def note_api(route):
        req = route.request
        if req.method == "GET":
            return route.fulfill(json=notes)
        notes.clear()
        if req.method != "DELETE":
            notes.append({"id": 1, "content": req.post_data_json["content"], "updated_at": 1700000000})
        project["count"] = len(notes)
        route.fulfill(json={"ok": True, "id": 1})

    page.route("**/api/projects", lambda r: r.fulfill(json=project if r.request.method == "POST" else [project]))
    page.route("**/api/projects/701/notes**", note_api)
    page.route("**/api/chat", lambda r: r.fulfill(json={"type": "chat", "conversation_id": 71, "reply": "已接收问题"}))
    page.goto(url)
    page.get_by_role("button", name="管理笔记").click()
    page.get_by_label("新项目名称").fill(project["name"])
    page.get_by_role("button", name="新建项目").click()
    note = page.get_by_label("项目笔记内容")
    note.fill("只保存到项目")
    page.get_by_role("button", name="保存笔记").click()
    page.get_by_text("只保存到项目", exact=True).wait_for()
    page.get_by_role("button", name="编辑", exact=True).click()
    note.fill("新项目约定")
    page.get_by_role("button", name="保存修改").click()
    page.get_by_text("新项目约定", exact=True).wait_for()
    page.get_by_role("button", name="用此项目新建对话").click()
    box = page.get_by_label("任务或消息")
    box.fill("有哪些约定？")
    page.get_by_role("button", name="询问项目").click()
    assert box.input_value() == "对话：有哪些约定？"
    with page.expect_request(url + "/api/chat") as request:
        box.press("Enter")
    assert request.value.post_data_json == {"message": "对话：有哪些约定？", "project_id": 701}
    page.get_by_text("已接收问题").wait_for()
    page.route("**/api/chat/latest", lambda r: r.fulfill(json={
        "conversation_id": 71, "project_id": 701, "messages": [{"role": "assistant", "content": "会话已恢复"}]}))
    page.reload()
    page.get_by_text("会话已恢复").wait_for()
    project_box = page.get_by_label("会话项目")
    assert project_box.is_disabled() and project_box.input_value() == "701"
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.get_by_role("button", name="新对话").click()
    assert project_box.is_enabled() and project_box.input_value() != "701"
    box.fill("独立会话")
    with page.expect_request(url + "/api/chat") as request:
        box.press("Enter")
    assert request.value.post_data_json == {"message": "独立会话"}
    page.get_by_role("button", name="管理笔记").click()
    page.get_by_label("管理的项目").select_option("701")
    page.once("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name="删除", exact=True).click()
    page.get_by_text("新项目约定", exact=True).wait_for(state="hidden")
    assert not notes
    for path in ("projects", "projects/701/notes**", "chat", "chat/latest"):
        page.unroute("**/api/" + path)


def check_history(page, url):
    # 合成历史覆盖早期任务、失败用量和步骤切换。追问只核对请求内容，不能触发推理。
    page.route("**/api/chat/latest", lambda r: r.fulfill(json={
        "conversation_id": 9, "messages": [{"role": "task", "id": i} for i in (61, 62, 63)]}))
    page.route("**/api/tasks/61", lambda r: r.fulfill(json={
        "id": 61, "status": "completed", "goal": "统计两段", "result_summary": "2 和 4"}))
    page.route("**/api/tasks/62", lambda r: r.fulfill(json={
        "id": 62, "status": "failed", "goal": "校验", "tokens_used": 123,
        "steps": [{"id": 81, "seq": 1, "step_desc": "文本统计", "status": "done"},
                  {"id": 82, "seq": 2, "step_desc": "独立评审", "status": "failed"}]}))
    page.route("**/api/tasks/63", lambda r: r.fulfill(status=404, json={"detail": "任务不存在"}))
    page.route("**/api/chat", lambda r: r.fulfill(json={"type": "chat", "conversation_id": 9, "reply": "相差 2"}))
    page.goto(url)
    page.get_by_text("任务已不可用", exact=True).wait_for()
    assert not page.locator(".task-bub").filter(has_text="任务已不可用").get_by_role("button").count()
    box = page.get_by_label("任务或消息")
    draft = "两段字数相差多少？"
    box.fill(draft)
    page.get_by_role("button", name="追问", exact=True).click()
    assert box.input_value() == draft
    page.get_by_role("button", name="取消追问").click()
    assert box.input_value() == draft
    page.get_by_role("button", name="追问", exact=True).click()
    with page.expect_request(url + "/api/chat") as request:
        box.press("Enter")
    assert request.value.post_data_json == {"conversation_id": 9, "message": draft, "followup_id": 61}
    page.get_by_text("相差 2", exact=True).wait_for()
    page.get_by_text("任务累计 123 token", exact=True).wait_for()
    page.get_by_role("button", name="详情").last.click()
    page.get_by_text("123 token", exact=True).wait_for()
    page.route("**/api/steps/81/io", lambda r: r.fulfill(json={"id": 81, "input": "第一步材料"}))
    pending = []
    page.route("**/api/steps/82/io", lambda r: pending.append(r))
    page.locator(".dag-head").click()
    page.locator(".dag-node").filter(has_text="文本统计").click()
    page.get_by_text("第一步材料", exact=True).wait_for()
    with page.expect_request(url + "/api/steps/82/io"):
        page.locator(".trace-step").last.click()
    page.get_by_text("正在读取输入输出…").wait_for()
    assert not page.get_by_text("第一步材料").count()
    pending[0].fulfill(json={"id": 82, "input": "第二步材料"})
    page.get_by_text("第二步材料", exact=True).wait_for()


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
                print("浏览器验收通过，已核对离线切换、提醒、评估、运行中心、项目记忆、追问及步骤详情，未执行推理。")
            else:
                print("浏览器验收通过，已核对统计、下载、自动重试、会话恢复、搜索与详情、审批前取消、人工提案和窄屏布局。")
        finally:
            server.terminate()
            server.wait(timeout=10)


if __name__ == "__main__":
    run()
    run(codex=True)
