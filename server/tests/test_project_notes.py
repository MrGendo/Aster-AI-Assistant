"""只使用临时项目库和合成消息，直接核对发送给模型的上下文边界。"""
import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from aster.chat import service as chat
from aster.memory import projects
from aster.memory import service as memory
from aster.orchestrator import core
from aster.providers import router as provider


@pytest.fixture(autouse=True)
def isolated_notes(monkeypatch, tmp_path):
    monkeypatch.setattr(projects, "STORE", tmp_path / "memory" / "runtime")
    monkeypatch.setenv("ASTER_MODEL_PROVIDER", "codex")


@pytest.fixture
def requests(monkeypatch):
    sent = []

    def respond(messages, *, system):
        sent.append(json.dumps([messages, system], ensure_ascii=False))
        return "模拟回复"

    monkeypatch.setattr(provider, "available", lambda: True)
    monkeypatch.setattr(provider, "chat", respond)
    monkeypatch.setattr(core, "classify_with_usage", lambda goal: ("chat", 0))
    return sent


def project(client, name):
    result = client.post("/api/projects", json={"name": name})
    assert result.is_success
    return result.json()["id"]


def note(client, pid, content):
    result = client.post(f"/api/projects/{pid}/notes", json={"content": content})
    assert result.is_success
    return result.json()["id"]


def ask(client, message, **fields):
    result = client.post("/api/chat", json={"message": message, **fields})
    assert result.is_success and result.json()["type"] == "chat"
    return result.json()["conversation_id"]


def test_project_crud_and_cross_project_writes(client):
    assert client.get("/api/projects").json() == [] and not projects.STORE.exists()
    a, b = project(client, " 甲 "), project(client, "乙")
    assert client.post("/api/projects", json={"name": "甲"}).status_code == 409
    first = note(client, a, " 甲的样本 ")
    second = note(client, a, "公共措辞")
    note(client, b, "公共措辞")
    url = f"/api/projects/{a}/notes"
    other = f"/api/projects/{b}/notes"
    assert client.post(url, json={"content": "甲的样本"}).status_code == 409
    assert client.patch(f"{url}/{second}", json={"content": "甲的样本"}).status_code == 409
    assert client.patch(f"{other}/{first}", json={"content": "跨项目编辑"}).status_code == 404
    assert client.delete(f"{other}/{first}").status_code == 404
    assert [n["content"] for n in client.get(other).json()] == ["公共措辞"]
    assert {n["content"] for n in client.get(url).json()} == {"甲的样本", "公共措辞"}
    assert client.patch(f"{url}/{first}", json={"content": "新版"}).is_success
    assert client.delete(f"{url}/{second}").is_success
    assert [n["content"] for n in client.get(url).json()] == ["新版"]
    assert {p["id"]: p["count"] for p in client.get("/api/projects").json()} == {a: 1, b: 1}


def test_input_and_concurrent_last_slot(client):
    for name in (" ", "甲" * 61, True):
        assert client.post("/api/projects", json={"name": name}).status_code == 422
    pid = project(client, "限额测试")
    url = f"/api/projects/{pid}/notes"
    for content in (" ", "甲" * (projects.MAX_LENGTH + 1), None):
        assert client.post(url, json={"content": content}).status_code == 422
    for i in range(projects.MAX_NOTES - 1):
        note(client, pid, str(i))
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda text: client.post(url, json={"content": text}), ("甲", "乙")))
    assert sorted(r.status_code for r in results) == [200, 409]
    assert len(client.get(url).json()) == projects.MAX_NOTES
    assert client.post(url, json={"content": "超额"}).status_code == 409


def test_only_explicit_codex_chat_gets_current_project_notes(client, database, requests):
    a, b = project(client, "甲"), project(client, "乙")
    nid = note(client, a, "甲专属样本")
    note(client, b, "乙专属样本")
    memory.add(database, "background", "旧库背景样本", auto_activate=True)
    first = ask(client, "对话：第一次提问", project_id=a)
    assert "甲专属样本" in requests[-1] and "乙专属样本" not in requests[-1]
    assert "甲专属样本" not in client.get(f"/api/chat/{first}").text
    second = ask(client, "对话:另一会话", project_id=a)
    assert first != second and "甲专属样本" in requests[-1] and "第一次提问" not in requests[-1]
    assert client.get("/api/chat/latest").json()["project_id"] == a
    ask(client, "普通消息", project_id=a, conversation_id=first)
    assert "甲专属样本" not in requests[-1]
    ask(client, "对话：另一项目", project_id=b)
    assert "乙专属样本" in requests[-1] and "甲专属样本" not in requests[-1]
    ask(client, "对话：未选项目")
    assert "专属样本" not in requests[-1]
    assert client.delete(f"/api/projects/{a}/notes/{nid}").is_success
    ask(client, "对话：删除之后", project_id=a, conversation_id=second)
    assert "甲专属样本" not in requests[-1]
    assert all("旧库背景样本" not in call for call in requests)


def test_thread_binding_rejects_mismatch_before_model_and_clears_on_delete(client, database, requests):
    a, b = project(client, "甲"), project(client, "乙")
    cid = ask(client, "对话：你好", project_id=a)
    for wrong in (b, None, True, 2**63):
        result = client.post("/api/chat", json={"message": "对话：续问", "project_id": wrong,
                                                "conversation_id": cid})
        assert result.status_code == 409
    assert len(requests) == 1
    assert client.get(f"/api/chat/{cid}").json()["project_id"] == a
    assert client.delete(f"/api/conversations/{cid}").is_success
    assert projects.thread_project(database, cid) is None


def test_targeted_followup_uses_only_task_material(client, database, requests):
    pid = project(client, "追问")
    note(client, pid, "不应发送的项目笔记")
    cid = chat.get_or_create(database, None, pid)
    tid = core.create_task_with_intent(database, "合成任务", "text_stats", pid)
    with database:
        database.execute("UPDATE tasks SET status='completed',result_summary='合成结果' WHERE id=?", (tid,))
    chat.record_task(database, cid, "合成任务", tid)
    ask(client, "对话：核对结果", conversation_id=cid, project_id=pid, followup_id=tid)
    assert "合成结果" in requests[-1] and "不应发送的项目笔记" not in requests[-1]


def test_codex_and_ordinary_instance_do_not_share_notes_even_with_same_db(client, monkeypatch, requests):
    monkeypatch.setenv("ASTER_MODEL_PROVIDER", "anthropic")
    local = project(client, "重名项目")
    note(client, local, "普通实例样本")
    monkeypatch.setenv("ASTER_MODEL_PROVIDER", "codex")
    assert client.get("/api/projects").json() == []
    assert client.get(f"/api/projects/{local}/notes").status_code == 409
    assert client.post("/api/chat", json={"message": "对话：测试", "project_id": local}).status_code == 409
    assert not requests
    test = project(client, "重名项目")
    note(client, test, "测试实例样本")
    ask(client, "对话：测试", project_id=test)
    assert "测试实例样本" in requests[-1] and "普通实例样本" not in requests[-1]
    monkeypatch.setenv("ASTER_MODEL_PROVIDER", "anthropic")
    assert client.get(f"/api/projects/{test}/notes").status_code == 409
    assert [n["content"] for n in client.get(f"/api/projects/{local}/notes").json()] == ["普通实例样本"]


def test_symlinked_storage_does_not_write_outside_project(client, tmp_path):
    target = tmp_path / "unrelated"
    target.mkdir()
    projects.STORE.parent.mkdir()
    projects.STORE.symlink_to(target, target_is_directory=True)
    assert client.post("/api/projects", json={"name": "样本"}).status_code == 409
    assert not list(target.iterdir())


def test_planning_uses_explicit_project_and_never_proposes_network(client, monkeypatch):
    from aster.orchestrator import planner
    sent = []
    pid = project(client, "跨会话计划")
    note(client, pid, "合成笔记里的演示词")
    monkeypatch.setattr(provider, "public_config", lambda: {"ready": True})

    def plan(conn, goal, tid):
        sent.append(goal)
        # 即使计划器返回外部步骤，二次校验也应在真正运行任何工具之前拒绝。
        return [dict(seq=1, capability="repo_analysis", input={}, output_key="report", fallback=[])]

    monkeypatch.setattr(planner, "make_plan", plan)
    monkeypatch.setattr(planner, "review_plan", lambda conn, tid, goal, steps: steps)
    task = client.post("/api/chat", json={"project_id": pid, "message": "规划执行：根据笔记计算"}).json()
    detail = client.get(f"/api/tasks/{task['id']}").json()
    assert "合成笔记里的演示词" in sent[0] and "合成笔记里的演示词" not in detail["goal"]
    assert "未允许" in detail["error"] and not client.get("/api/audit").json()
