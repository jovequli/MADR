#!/usr/bin/env python3
"""Local stand-in for an LLM endpoint, for the offline tests of the API transports.

It answers the Anthropic Messages format (POST .../messages) and the OpenAI Chat Completions
format (POST .../chat/completions) like a model that follows the MADR output contracts
(fake_cli/_stub_common.answer), and writes one line per request to a log file. No network
call leaves the machine.

    stub_llm_server.py LOG_FILE        # prints the port it listens on, then serves until killed

STUB_LLM_FINISH (environment) replaces the finish reason of every reply, to test the refusal
of a reply that did not finish normally.
"""
import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "fake_cli"))
from _stub_common import answer  # noqa: E402

LOG = Path(sys.argv[1])
FINISH = os.environ.get("STUB_LLM_FINISH")


def text_of(content):
    if isinstance(content, str):
        return content
    return "".join(block.get("text", "") for block in content if isinstance(block, dict))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
        path = self.path.split("?")[0]
        headers = {name.lower() for name in self.headers}
        with LOG.open("a") as stream:
            stream.write(json.dumps({"path": path, "model": body.get("model"), "fields": sorted(body),
                                     "key_header": sorted(headers & {"authorization", "x-api-key"}),
                                     "other": {k: body[k] for k in body if k not in ("messages", "system", "model")}}) + "\n")
        if path.endswith("/messages"):
            reply = answer(text_of(body.get("system", "")), text_of(body["messages"][-1]["content"]))
            out = {"id": "msg_stub", "type": "message", "role": "assistant", "model": body.get("model"),
                   "content": [{"type": "text", "text": reply}], "stop_reason": FINISH or "end_turn",
                   "stop_sequence": None,
                   "usage": {"input_tokens": 200, "output_tokens": len(reply) // 4 + 5,
                             "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}}
        elif path.endswith("/chat/completions"):
            system = "".join(text_of(m["content"]) for m in body["messages"] if m["role"] == "system")
            user = text_of([m for m in body["messages"] if m["role"] == "user"][-1]["content"])
            reply = answer(system, user)
            completion = len(reply) // 4 + 5
            out = {"id": "chatcmpl-stub", "object": "chat.completion", "created": int(time.time()),
                   "model": body.get("model"),
                   "choices": [{"index": 0, "message": {"role": "assistant", "content": reply},
                                "finish_reason": FINISH or "stop"}],
                   "usage": {"prompt_tokens": 200, "completion_tokens": completion, "total_tokens": 200 + completion}}
        else:
            self.send_response(404)
            self.end_headers()
            return
        data = json.dumps(out).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    print(server.server_address[1], flush=True)
    server.serve_forever()
