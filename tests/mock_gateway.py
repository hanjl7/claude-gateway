"""A tiny Anthropic-compatible mock gateway for offline testing.

Implements just enough of /v1/models and /v1/messages (JSON + SSE) to exercise
routing, fallback, compaction and session bookkeeping without a real key.

Run standalone:  python3 tests/mock_gateway.py 8799
"""

from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REQUESTS: list[dict] = []

MODELS = ["claude-fable-5-2", "claude-sonnet-5-5", "claude-opus-5-5",
          "claude-haiku-5-5"]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):  # silence
        pass

    # -- helpers ---------------------------------------------------------
    def _json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _err(self, code: int, etype: str, msg: str) -> None:
        self._json(code, {"type": "error", "error": {"type": etype, "message": msg}})

    # -- GET -------------------------------------------------------------
    def do_GET(self):
        if self.path.rstrip("/") == "/v1/models":
            if not self.headers.get("x-api-key"):
                return self._err(401, "authentication_error", "missing key")
            return self._json(200, {"data": [{"id": m, "display_name": m} for m in MODELS]})
        if self.path == "/_requests":
            return self._json(200, {"requests": REQUESTS})
        self._err(404, "not_found_error", "no such path")

    # -- POST ------------------------------------------------------------
    def do_POST(self):
        if self.path.rstrip("/") != "/v1/messages":
            return self._err(404, "not_found_error", "no such path")
        length = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return self._err(400, "invalid_request_error", "bad json")

        auth = (self.headers.get("x-api-key") or "")
        bearer = (self.headers.get("authorization") or "").replace("Bearer ", "")
        if "test-key" not in (auth, bearer) and "test-key" not in bearer:
            return self._err(401, "authentication_error", "invalid credentials")

        model = payload.get("model", "")
        if model == "claude-missing-1":
            return self._err(404, "not_found_error", f"model: {model} not found")

        msgs = payload.get("messages", [])
        last = ""
        for m in reversed(msgs):
            if m.get("role") == "user":
                last = m.get("content") if isinstance(m.get("content"), str) else \
                    json.dumps(m.get("content"))
                break
        REQUESTS.append({
            "model": model,
            "stream": "event-stream" in (self.headers.get("accept") or ""),
            "system": bool(payload.get("system")),
            "thinking": payload.get("thinking"),
            "messages": len(msgs),
            "prompt_chars": len(last or ""),
        })

        text = f"MOCK[{model}] {last[:120]}"
        usage = {"input_tokens": max(1, len(last) // 4), "output_tokens": 12,
                 "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}

        if "event-stream" in (self.headers.get("accept") or ""):
            return self._sse(model, text, usage)
        return self._json(200, {
            "id": "msg_mock", "type": "message", "role": "assistant", "model": model,
            "content": [{"type": "text", "text": text}],
            "stop_reason": "end_turn", "usage": usage,
        })

    def _sse(self, model: str, text: str, usage: dict) -> None:
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("cache-control", "no-cache")
        self.send_header("connection", "close")
        self.end_headers()

        def ev(name: str, data: dict) -> None:
            self.wfile.write(f"event: {name}\ndata: {json.dumps(data)}\n\n".encode())
            self.wfile.flush()

        ev("message_start", {"type": "message_start", "message": {
            "id": "msg_mock", "role": "assistant", "model": model,
            "content": [], "usage": {"input_tokens": usage["input_tokens"],
                                     "output_tokens": 0}}})
        ev("content_block_start", {"type": "content_block_start", "index": 0,
                                   "content_block": {"type": "text", "text": ""}})
        for i in range(0, len(text), 24):
            ev("content_block_delta", {"type": "content_block_delta", "index": 0,
                                       "delta": {"type": "text_delta",
                                                 "text": text[i:i + 24]}})
        ev("content_block_stop", {"type": "content_block_stop", "index": 0})
        ev("message_delta", {"type": "message_delta",
                             "delta": {"stop_reason": "end_turn"},
                             "usage": {"output_tokens": usage["output_tokens"]}})
        ev("message_stop", {"type": "message_stop"})


def serve(port: int = 0) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8799
    s = serve(port)
    print(f"mock gateway on http://127.0.0.1:{s.server_address[1]}")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        s.shutdown()
