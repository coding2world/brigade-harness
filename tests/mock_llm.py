"""本地 mock OpenAI 兼容服务器，仅用于端到端测试。"""
import json
from http.server import BaseHTTPRequestHandler, HTTPServer

PORT = 8766


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"data": [{"id": "mock"}]}).encode())

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")
        messages = body.get("messages", [])
        user_text = ""
        for m in messages:
            if m.get("role") == "user":
                user_text = str(m.get("content", ""))
        reply = f"[MOCK 响应] 已收到任务：{user_text[:60]}。这是测试模式的模拟输出，用于验证剧本执行链路。"
        response = {
            "id": "mock-chat",
            "object": "chat.completion",
            "model": body.get("model", "mock"),
            "choices": [{"index": 0, "message": {"role": "assistant", "content": reply}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
        }
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(response).encode())


if __name__ == "__main__":
    print(f"Mock LLM 运行在 http://127.0.0.1:{PORT}/v1")
    HTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
