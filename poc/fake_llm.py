"""Zero-dependency OpenAI-compatible Fake LLM server for fast agent-loop testing.

Supports POST /v1/chat/completions (both JSON and SSE streaming) and GET /health.
Drives a deterministic 3-turn coding-agent loop:
  1. Call `sandbox_write` to create a Python script.
  2. Call `sandbox_run` to execute it.
  3. Return a final summary message containing the observed stdout.
"""

from __future__ import annotations

import argparse
import json
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


def _extract_last_tool_output(messages: list[dict[str, Any]]) -> str:
    for msg in reversed(messages):
        if msg.get("role") == "tool":
            content = msg.get("content", "")
            if isinstance(content, str):
                return content
            return json.dumps(content)
    return ""


def _build_next_step(messages: list[dict[str, Any]]) -> tuple[str | None, list[dict[str, Any]] | None]:
    tool_msgs = [m for m in messages if m.get("role") == "tool"]
    step = len(tool_msgs)

    if step == 0:
        return None, [
            {
                "id": f"call_{uuid.uuid4().hex[:8]}",
                "type": "function",
                "function": {
                    "name": "sandbox_write",
                    "arguments": json.dumps(
                        {
                            "path": "hello.py",
                            "content": "print('HELLO FROM SANDBOX')\n",
                        }
                    ),
                },
            }
        ]

    if step == 1:
        return None, [
            {
                "id": f"call_{uuid.uuid4().hex[:8]}",
                "type": "function",
                "function": {
                    "name": "sandbox_run",
                    "arguments": json.dumps({"command": "python hello.py"}),
                },
            }
        ]

    last_output = _extract_last_tool_output(messages).strip()
    return (
        f"Done! Created and executed `hello.py`. Output:\n{last_output}",
        None,
    )


def _chat_completion_json(
    model: str, content: str | None, tool_calls: list[dict[str, Any]] | None
) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    finish_reason = "stop"
    if tool_calls:
        message["tool_calls"] = tool_calls
        finish_reason = "tool_calls"

    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": finish_reason,
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
    }


def _stream_chunks(
    model: str, content: str | None, tool_calls: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    cid = f"chatcmpl-{uuid.uuid4().hex[:12]}"
    created = int(time.time())
    chunks: list[dict[str, Any]] = []

    if tool_calls:
        delta_calls = []
        for idx, tc in enumerate(tool_calls):
            delta_calls.append(
                {
                    "index": idx,
                    "id": tc["id"],
                    "type": "function",
                    "function": tc["function"],
                }
            )
        chunks.append(
            {
                "id": cid,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "delta": {"role": "assistant", "content": None, "tool_calls": delta_calls},
                        "finish_reason": None,
                    }
                ],
            }
        )
        chunks.append(
            {
                "id": cid,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
            }
        )
    else:
        chunks.append(
            {
                "id": cid,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "delta": {"role": "assistant", "content": content or ""},
                        "finish_reason": None,
                    }
                ],
            }
        )
        chunks.append(
            {
                "id": cid,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            }
        )
    return chunks


class FakeLLMHandler(BaseHTTPRequestHandler):
    quiet: bool = False
    delay_seconds: float = 0.0

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        if not self.quiet:
            print(f"[fake-llm] {format % args}")

    def do_GET(self) -> None:  # noqa: N802
        if self.path.rstrip("/") == "/health":
            self._send_json(200, {"status": "ok"})
            return
        if self.path.rstrip("/") == "/v1/models":
            self._send_json(
                200,
                {
                    "object": "list",
                    "data": [{"id": "fake-coder", "object": "model", "owned_by": "local"}],
                },
            )
            return
        self._send_json(404, {"error": f"Unknown path: {self.path}"})

    def do_POST(self) -> None:  # noqa: N802
        if not self.path.rstrip("/").endswith("/chat/completions"):
            self._send_json(404, {"error": f"Unsupported endpoint: {self.path}"})
            return

        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        payload = json.loads(raw.decode("utf-8"))

        model = payload.get("model", "fake-coder")
        messages = payload.get("messages", [])
        stream = bool(payload.get("stream", False))
        tool_count = len([m for m in messages if m.get("role") == "tool"])
        if not self.quiet:
            print(f"[fake-llm] POST {self.path} model={model} stream={stream} tool_turns={tool_count}")

        if self.delay_seconds > 0:
            time.sleep(self.delay_seconds)

        content, tool_calls = _build_next_step(messages)

        if stream:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            for chunk in _stream_chunks(model, content, tool_calls):
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode("utf-8"))
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            return

        self._send_json(200, _chat_completion_json(model, content, tool_calls))

    def _send_json(self, code: int, body: dict[str, Any]) -> None:
        data = json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def start_fake_llm_in_thread(
    host: str = "127.0.0.1",
    port: int = 0,
    quiet: bool = False,
    delay_seconds: float = 0.0,
) -> tuple[ThreadingHTTPServer, int]:
    class _Handler(FakeLLMHandler):
        pass

    _Handler.quiet = quiet
    _Handler.delay_seconds = delay_seconds
    server = ThreadingHTTPServer((host, port), _Handler)
    actual_port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, actual_port


def main() -> None:
    parser = argparse.ArgumentParser(description="Run zero-dependency OpenAI-compatible Fake LLM server.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    server = ThreadingHTTPServer((args.host, args.port), FakeLLMHandler)
    print(f"[fake-llm] Listening on http://{args.host}:{args.port}/v1")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[fake-llm] Shutting down.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
