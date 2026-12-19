"""Stand-in model provider for the container scenarios (OpenAI-compatible)."""
import json, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
REPLY = "MOCK-LLM-OK"
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _json(self, code, obj):
        b = json.dumps(obj).encode(); self.send_response(code)
        self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b)))
        self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        self._json(200, {"object": "list", "data": [{"id": "mock-model", "object": "model"}]})
    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0); body = json.loads(self.rfile.read(n) or b"{}")
        open("/tmp/mock_requests.log", "a").write(json.dumps({"path": self.path, "auth": bool(self.headers.get("Authorization")), "model": body.get("model"), "n": len(body.get("messages") or [])}) + "\n")
        base = {"id": "chatcmpl-mock", "created": int(time.time()), "model": body.get("model", "mock-model")}
        if body.get("stream"):
            self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()
            for chunk in ({"role": "assistant", "content": REPLY}, {}):
                d = dict(base, object="chat.completion.chunk", choices=[{"index": 0, "delta": chunk, "finish_reason": None if chunk else "stop"}])
                self.wfile.write(f"data: {json.dumps(d)}\n\n".encode())
            d = dict(base, object="chat.completion.chunk", choices=[], usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2})
            self.wfile.write(f"data: {json.dumps(d)}\n\ndata: [DONE]\n\n".encode()); self.wfile.flush()
        else:
            self._json(200, dict(base, object="chat.completion", choices=[{"index": 0, "message": {"role": "assistant", "content": REPLY}, "finish_reason": "stop"}], usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}))
ThreadingHTTPServer(("0.0.0.0", 9099), H).serve_forever()
