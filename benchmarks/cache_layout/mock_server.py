#!/usr/bin/env python3
"""
mock_server.py — stand-in for a vLLM OpenAI-compatible server, to check
the timing harnesses (backend.py, ttft_replay.py, agent_loop.py) before
spending GPU time. NOT a measurement of anything.

It simulates automatic prefix caching at character level: every prompt is
remembered, the longest prefix shared with any earlier prompt (floored to
64-character blocks) counts as cached, and the server sleeps
--us-per-char microseconds per UNCACHED character before the first token.
It streams one token per request plus a usage block with
prompt_tokens_details.cached_tokens (chars / 4), and implements
POST /reset_prefix_cache and GET /metrics like vLLM.

    python benchmarks/cache_layout/mock_server.py --port 8011 &
    python benchmarks/cache_layout/ttft_replay.py prompts.jsonl \\
        --base-url http://127.0.0.1:8011 --model mock
"""

import argparse
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BLOCK_CHARS = 64


class State:
    def __init__(self, us_per_char: float):
        self.prompts: list = []
        self.us_per_char = us_per_char
        self.queries = 0
        self.hits = 0
        self.lock = threading.Lock()

    def cached_chars(self, prompt: str) -> int:
        best = 0
        for p in self.prompts:
            best = max(best, len(os.path.commonprefix([p, prompt])))
        return best // BLOCK_CHARS * BLOCK_CHARS


def make_handler(state: State):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):  # quiet
            pass

        def _json(self, code: int, obj) -> None:
            data = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/metrics":
                body = (f"vllm:prefix_cache_queries_total {state.queries}\n"
                        f"vllm:prefix_cache_hits_total {state.hits}\n").encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self._json(404, {"error": "not found"})

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(n) or b"{}")
            if self.path == "/reset_prefix_cache":
                with state.lock:
                    state.prompts.clear()
                self._json(200, {})
                return
            if self.path == "/v1/completions":
                prompt, chat = req["prompt"], False
            elif self.path == "/v1/chat/completions":
                prompt = "".join(f"<{m['role']}>{m['content']}" for m in req["messages"])
                chat = True
            else:
                self._json(404, {"error": "not found"})
                return
            with state.lock:
                cached = state.cached_chars(prompt)
                state.prompts.append(prompt)
                state.queries += len(prompt) // 4
                state.hits += cached // 4
            time.sleep((len(prompt) - cached) * state.us_per_char / 1e6)

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            choice = {"index": 0, "delta": {"content": "ok"}} if chat \
                else {"index": 0, "text": "ok"}
            usage = {"prompt_tokens": len(prompt) // 4, "completion_tokens": 1,
                     "prompt_tokens_details": {"cached_tokens": cached // 4}}
            for chunk in ({"choices": [choice]}, {"choices": [], "usage": usage}):
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")

    return Handler


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--port", type=int, default=8011)
    ap.add_argument("--us-per-char", type=float, default=20.0,
                    help="simulated prefill cost per uncached character")
    args = ap.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(State(args.us_per_char)))
    server.serve_forever()


if __name__ == "__main__":
    main()
