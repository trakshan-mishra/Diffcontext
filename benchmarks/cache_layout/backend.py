"""
backend.py — minimal client for an OpenAI-compatible vLLM server, with the
timings a prefix-caching measurement needs. Stdlib only.

Start the server with prefix caching on (the default in vLLM V1) and with
cached-token reporting, so each response says how much prefill was skipped:

    vllm serve mistralai/Devstral-Small-2507 \\
        --tokenizer-mode mistral --enable-prefix-caching \\
        --enable-prompt-tokens-details

    # to let the harness clear the cache between runs:
    VLLM_SERVER_DEV_MODE=1 vllm serve ...   # exposes POST /reset_prefix_cache

generate() streams the reply and records:
    ttft_s         time to the first generated text
    latency_s      time to the end of the stream
    prompt_tokens  from the usage block
    cached_tokens  usage.prompt_tokens_details.cached_tokens (None if the
                   server does not report it)
"""

import json
import time
import urllib.error
import urllib.request
from typing import Dict, Optional


class VLLMBackend:
    def __init__(self, base_url: str, model: str, api_key: str = "EMPTY",
                 api: str = "chat", timeout: float = 600.0):
        self.base = base_url.rstrip("/")
        if self.base.endswith("/v1"):
            self.base = self.base[:-3]
        self.model = model
        self.api_key = api_key
        self.api = api
        self.timeout = timeout

    def _request(self, path: str, body: Optional[dict] = None,
                 method: str = "POST") -> urllib.request.Request:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", f"Bearer {self.api_key}")
        return req

    def generate(self, system: str, user: str, max_tokens: int = 2048) -> Dict:
        """Chat request (system + user), or a raw completion of both joined."""
        if self.api != "chat":
            return self.generate_raw(system + "\n\n" + user, max_tokens)
        body = self._body(max_tokens)
        body["messages"] = [{"role": "system", "content": system},
                            {"role": "user", "content": user}]
        return self._stream("/v1/chat/completions", body, chat=True)

    def generate_raw(self, prompt: str, max_tokens: int = 2048) -> Dict:
        """Raw completion: the prompt is tokenized exactly as given."""
        body = self._body(max_tokens)
        body["prompt"] = prompt
        return self._stream("/v1/completions", body, chat=False)

    def _body(self, max_tokens: int) -> dict:
        return {"model": self.model, "max_tokens": max_tokens, "temperature": 0.0,
                "stream": True, "stream_options": {"include_usage": True}}

    def _stream(self, path: str, body: dict, chat: bool) -> Dict:
        t0 = time.perf_counter()
        ttft = None
        parts = []
        usage: dict = {}
        with urllib.request.urlopen(self._request(path, body), timeout=self.timeout) as resp:
            for raw in resp:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                chunk = json.loads(payload)
                if chunk.get("usage"):
                    usage = chunk["usage"]
                for ch in chunk.get("choices") or []:
                    text = (ch.get("delta") or {}).get("content") if chat else ch.get("text")
                    if text:
                        if ttft is None:
                            ttft = time.perf_counter() - t0
                        parts.append(text)
        latency = time.perf_counter() - t0
        details = usage.get("prompt_tokens_details") or {}
        return {
            "text": "".join(parts),
            "ttft_s": ttft if ttft is not None else latency,
            "latency_s": latency,
            "prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
            "cached_tokens": details.get("cached_tokens"),
        }

    def reset_prefix_cache(self) -> bool:
        """True if the server cleared its prefix cache (needs dev mode)."""
        try:
            with urllib.request.urlopen(self._request("/reset_prefix_cache", {}),
                                        timeout=60) as r:
                return 200 <= r.status < 300
        except (urllib.error.URLError, OSError):
            return False

    def prefix_cache_counters(self) -> Dict[str, float]:
        """vllm:prefix_cache_* counters from /metrics (names vary by version)."""
        out: Dict[str, float] = {}
        try:
            with urllib.request.urlopen(self._request("/metrics", method="GET"),
                                        timeout=30) as r:
                for line in r.read().decode().splitlines():
                    if line.startswith("vllm:prefix_cache") and not line.startswith("#"):
                        name, _, value = line.rpartition(" ")
                        key = name.split("{", 1)[0]
                        out[key] = out.get(key, 0.0) + float(value)
        except (urllib.error.URLError, OSError, ValueError):
            pass
        return out


class OracleBackend:
    """
    No model: replies with the next hunk of the task's gold patch, one per
    turn. Validates the agent-loop harness end to end (prompting, diff
    extraction, apply, tests, timing, report) without a GPU. Not a result.
    """

    def __init__(self):
        self.model = "oracle"
        self._hunks: list = []
        self._next = 0

    def start_task(self, hunk_patches: list) -> None:
        self._hunks, self._next = list(hunk_patches), 0

    def generate(self, system: str, user: str, max_tokens: int = 2048) -> Dict:
        if self._next < len(self._hunks):
            text = "```diff\n" + self._hunks[self._next] + "```\n"
            self._next += 1
        else:
            text = "DONE"
        return {"text": text, "ttft_s": 0.0, "latency_s": 0.0,
                "prompt_tokens": None, "completion_tokens": None,
                "cached_tokens": None}

    def reset_prefix_cache(self) -> bool:
        return True

    def prefix_cache_counters(self) -> Dict[str, float]:
        return {}
