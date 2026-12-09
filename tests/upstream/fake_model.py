"""A scripted model service (OpenAI Responses API) for running real Freehand offline.

The reply depends on the latest user message:

* `RUN: <command>` -> a `bash` call running the command (description "Run the test command");
* after the command's result -> the message `DONE <first line of the output>`;
* anything else -> the message `OK`.

`GET .../models` lists `fake-a` and `fake-b`. Every request is logged as one JSON line (model, reasoning effort, the
latest user text), so a test can tell which model and effort Freehand asked for.

    python fake_model.py <freehand-home> <request-log>     # writes <freehand-home>/config.json, prints the URL
"""
from __future__ import annotations

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

MODELS = ("fake-a", "fake-b")
KEY_ENV = "FREEHAND_SMOKE_KEY"          # Freehand wants a key variable for a service of your own; any value will do


def user_text(item: dict[str, Any]) -> str:
    content = item.get("content")
    if isinstance(content, str):
        return content
    return "".join(str(p.get("text") or "") for p in content or [] if isinstance(p, dict))


def reply(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    last_user = max((i for i, it in enumerate(items) if it.get("role") == "user"), default=-1)
    results = [it for it in items[last_user + 1:] if it.get("type") == "function_call_output"]
    if results:
        output = str(results[-1].get("output") or "")
        return [message(f"DONE {output.strip().splitlines()[0] if output.strip() else ''}".strip())]
    said = user_text(items[last_user]) if last_user >= 0 else ""
    if "RUN:" in said:
        command = said.rsplit("RUN:", 1)[1].strip()
        return [{"type": "function_call", "id": "fc1", "call_id": f"c{time.monotonic_ns()}", "name": "bash",
                 "arguments": json.dumps({"command": command, "description": "Run the test command"})}]
    return [message("OK")]


def message(body: str) -> dict[str, Any]:
    return {"type": "message", "id": "m1", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": body, "annotations": []}]}


class Service:
    def __init__(self, log: Path) -> None:
        self.log = log
        self.count = 0
        self.lock = threading.Lock()
        service = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def do_GET(self) -> None:
                if self.path.rstrip("/").endswith("/models"):
                    self.send_json({"object": "list", "data": [{"id": m, "object": "model"} for m in MODELS]})
                else:
                    self.send_json({"error": {"message": "not found"}}, 404)

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                items = body.get("input") or []
                users = [it for it in items if it.get("role") == "user"]
                with service.lock:
                    service.count += 1
                    n = service.count
                    with service.log.open("a", encoding="utf-8") as f:
                        f.write(json.dumps({"n": n, "path": self.path, "model": body.get("model"),
                                            "effort": (body.get("reasoning") or {}).get("effort"),
                                            "user": user_text(users[-1])[-300:] if users else ""}) + "\n")
                out = reply(items)
                resp = {"id": f"r{n}", "object": "response", "status": "completed", "model": body.get("model"),
                        "output": out,
                        "usage": {"input_tokens": 1000, "input_tokens_details": {"cached_tokens": 0},
                                  "output_tokens": 10, "output_tokens_details": {"reasoning_tokens": 0},
                                  "total_tokens": 1010}}
                if not body.get("stream"):
                    self.send_json(resp)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                events: list[dict[str, Any]] = [
                    {"type": "response.created", "response": {**resp, "status": "in_progress", "output": []}}]
                for i, item in enumerate(out):
                    events.append({"type": "response.output_item.added", "output_index": i,
                                   "item": {**item, "status": "in_progress"}})
                    if item["type"] == "message":
                        events.append({"type": "response.output_text.delta", "output_index": i, "content_index": 0,
                                       "delta": item["content"][0]["text"]})
                    events.append({"type": "response.output_item.done", "output_index": i, "item": item})
                events.append({"type": "response.completed", "response": resp})
                for event in events:
                    self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())
                self.wfile.flush()

            def send_json(self, payload: dict[str, Any], status: int = 200) -> None:
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        threading.Thread(target=self.server.serve_forever, name="fake-model", daemon=True).start()

    def requests(self) -> list[dict[str, Any]]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def configure(self, freehand_home: Path) -> None:
        """Point Freehand at this service: the provider settings of <freehand-home>/config.json."""
        freehand_home.mkdir(parents=True, exist_ok=True)
        window = {"context_window": 200_000}          # Freehand knows no window for these names; usage needs one
        (freehand_home / "config.json").write_text(json.dumps(
            {"provider": "openai-responses", "api_base": self.url, "api_key_env": KEY_ENV, "model": MODELS[0],
             **window, "model_options": {m: window for m in MODELS}}))

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


if __name__ == "__main__":
    service = Service(Path(sys.argv[2]))
    service.configure(Path(sys.argv[1]))
    print(service.url, flush=True)
    while True:
        time.sleep(3600)
