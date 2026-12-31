"""只用合成消息与本地工具验证追问、回执和分类成本。"""
import pytest

from aster.chat import service
from aster.gateway import core as gateway
from aster.providers import router


def send(client, message, **options):
    return client.post("/api/chat", json={"message": message, **options}).json()


def test_selected_task_bypasses_classification_after_history_window(client, database, monkeypatch):
    first = send(client, "统计字数：山河入梦")
    cid = first["conversation_id"]
    for _ in range(6):
        service.record_pair(database, cid, "无关内容", "无关答案")
    assert "字符 4" not in str(service.history(database, cid))
    prompts = []
    monkeypatch.setattr(router, "available", lambda: True)
    monkeypatch.setattr(router, "chat", lambda messages, **kw: prompts.append(messages) or "4")
    answer = send(client, "刚才的字数是多少？", conversation_id=cid, followup_id=first["id"])
    assert answer["type"] == "chat" and answer["reply"] == "4"
    assert len(prompts) == 1 and len(prompts[0]) == 3
    assert "山河入梦" in prompts[0][0]["content"] and "字符 4" in prompts[0][1]["content"]
    assert "无关" not in str(prompts)
    assert len(client.get("/api/tasks").json()) == 1
    assert f"关于任务 #{first['id']}" in client.get("/api/chat/latest").json()["messages"][-2]["content"]


def test_reject_unrelated_unfinished_or_invalid_task(client, database, monkeypatch):
    first = send(client, "统计字数：甲")
    other = send(client, "统计字数：乙")
    monkeypatch.setattr(router, "available", lambda: pytest.fail("无效请求不能探测模型"))
    for tid in (True, None, "1", 0, 2**63, other["id"]):
        assert send(client, "请追问", conversation_id=first["conversation_id"], followup_id=tid)["type"] == "error"
    assert send(client, "追问", followup_id=first["id"])["type"] == "error"
    with database:
        database.execute("UPDATE tasks SET status='failed' WHERE id=?", (first["id"],))
    assert send(client, "追问", conversation_id=first["conversation_id"], followup_id=first["id"])["type"] == "error"


def test_local_receipts_survive_reload_and_stay_out_of_prompts(client, database, monkeypatch):
    cid = send(client, "待办：合成待办")["conversation_id"]
    for message in ("提醒我 30 分钟后查看合成提醒", "待办列表"):
        receipt = send(client, message, conversation_id=cid)
        assert receipt["type"] == "todo" and receipt["conversation_id"] == cid
    rows = client.get("/api/chat/latest").json()["messages"]
    assert [r["role"] for r in rows] == ["user", "assistant"] * 3
    assert "合成待办" in rows[-1]["content"] and "合成提醒" in rows[3]["content"]
    assert not service.history(database, cid)
    prompts = []
    monkeypatch.setattr(router, "available", lambda: True)
    monkeypatch.setattr(router, "chat", lambda messages, **kw: prompts.append(messages) or "好的")
    assert send(client, "对话：你好", conversation_id=cid)["reply"] == "好的"
    assert prompts == [[{"role": "user", "content": "你好"}]]


@pytest.mark.parametrize("path,key", [("/api/chat", "message"), ("/api/tasks", "goal")])
def test_classification_alone_can_reach_task_budget(client, database, monkeypatch, path, key):
    gateway.set_setting(database, "budget.max_tokens", "30")
    calls = []
    monkeypatch.setattr(router, "available", lambda: True)
    monkeypatch.setattr(router, "chat_with_usage", lambda *a, **k: calls.append(1) or ("planned", 30))
    tid = client.post(path, json={key: "请分解这个目标"}).json()["id"]
    task = client.get(f"/api/tasks/{tid}").json()
    assert task["tokens_used"] == 30 and "预算" in task["error"] and calls == [1]


def test_failed_chat_is_not_in_next_prompt(client, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("模型不可用")
    monkeypatch.setattr(router, "available", lambda: True)
    monkeypatch.setattr(router, "chat", fail)
    assert send(client, "对话：合成输入")["type"] == "error"
    assert client.get("/api/chat/latest").json()["messages"] == []
    assert not client.get("/api/conversations").json()


@pytest.mark.parametrize("stage", ["登录", "生成"])
def test_deleted_thread_does_not_send_or_restore_result(client, database, monkeypatch, stage):
    first = send(client, "统计字数：合成文本")
    cid = first["conversation_id"]
    calls = []

    def remove_thread():
        with database:
            database.execute("DELETE FROM messages WHERE conversation_id=?", (cid,))
            database.execute("DELETE FROM conversations WHERE id=?", (cid,))
        return True

    def answer(*args, **kwargs):
        calls.append(1)
        remove_thread()
        return "统计结果"

    monkeypatch.setattr(router, "available", remove_thread if stage == "登录" else lambda: True)
    monkeypatch.setattr(router, "chat", answer)
    response = send(client, "字数是多少", conversation_id=cid, followup_id=first["id"])
    assert response["type"] == "error" and "会话" in response["error"]
    assert len(calls) == int(stage == "生成")
    assert not client.get("/api/conversations").json()
