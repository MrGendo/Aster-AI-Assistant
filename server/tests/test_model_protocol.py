"""使用本机 HTTP 端点验证 SDK、四轮规划流程、真实子进程和最终用量。"""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from aster.providers import router as provider


def test_model_protocol(client, monkeypatch):
    requests = []
    plan = {"steps": [
        {"capability": "text_stats", "input": {"text": "本地测试"}, "output_key": "chars"},
        {"capability": "llm_task", "input": {"text": "上游字符数 $1.chars"}, "output_key": "text"},
        {"capability": "llm_verify", "input": {"result": "$2.text"}, "verify": "符合统计结果"}
    ]}

    class Endpoint(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, body["model"], body["messages"][0]["content"]))
            answer = [json.dumps(plan), '{"issues":[]}', "统计结果为四个字符", '{"pass":true}'][len(requests) - 1]
            response = {"id": "msg_local", "type": "message", "role": "assistant", "model": body["model"],
                        "content": [{"type": "text", "text": answer}], "stop_reason": "end_turn",
                        "usage": {"input_tokens": 7, "output_tokens": 3}}
            data = json.dumps(response).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            monkeypatch.setenv("NO_PROXY", "127.0.0.1")
            monkeypatch.setenv("no_proxy", "127.0.0.1")
            monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
            monkeypatch.delenv("ASTER_MODEL_DISABLED")
            monkeypatch.setenv("ANTHROPIC_API_KEY", "local-test")
            monkeypatch.setenv("ANTHROPIC_BASE_URL", f"http://127.0.0.1:{server.server_port}")
            monkeypatch.setenv("ASTER_MODEL", "local-model")
            assert provider.available()
            result = client.post("/api/chat", json={"message": "规划执行：统计本地测试有多少字"}).json()
            task = client.get(f"/api/tasks/{result['id']}").json()
        finally:
            server.shutdown()
            thread.join()
    assert task["status"] == "completed", task["error"]
    assert task["tokens_used"] == 40 and len(requests) == 4
    assert requests[2] == ("/v1/messages", "local-model", "上游字符数 4")
    assert task["result_summary"] == "统计结果为四个字符"
