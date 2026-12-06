"""Minimal chat client for Ollama (native API) and OpenRouter (OpenAI-compatible).

Stdlib only, so anyone cloning the repo can run it without installing packages.
Both backends are normalized to the same reply shape:

    {"content": str, "thinking": str, "tool_calls": [{"id", "name", "arguments"}]}
"""

import json
import os
import re
import time
import urllib.error
import urllib.request

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434")
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
NUM_CTX = int(os.environ.get("TT_NUM_CTX", "32768"))

THINK_TAG = re.compile(r"<think>(.*?)</think>", re.DOTALL)


def _post(url, payload, headers=None, timeout=900, retries=6):
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503) or attempt == retries:
                raise
            time.sleep(min(60, 2**attempt * 2))
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt == retries:
                raise
            time.sleep(min(60, 2**attempt * 2))


def _split_think_tags(content, thinking):
    """Some models inline reasoning as <think>...</think> in content."""
    found = THINK_TAG.findall(content or "")
    if found:
        thinking = "\n".join([thinking or "", *found]).strip()
        content = THINK_TAG.sub("", content).strip()
    return content or "", thinking or ""


class LLM:
    def __init__(self, backend, model, temperature=0.7):
        if backend not in ("ollama", "openrouter"):
            raise ValueError(f"unknown backend {backend!r}")
        self.backend = backend
        self.model = model
        self.temperature = temperature
        self.cost = 0.0  # USD, as reported by OpenRouter
        self.last_usage = {}

    def chat(self, messages, tools=None, think=True, max_tokens=None):
        if self.backend == "ollama":
            return self._ollama(messages, tools, think)
        return self._openrouter(messages, tools, think, max_tokens)

    def assistant_message(self, reply):
        """The message to append to history after a reply."""
        if self.backend == "ollama":
            return {
                "role": "assistant",
                "content": reply["content"],
                "tool_calls": [
                    {"function": {"name": c["name"], "arguments": c["arguments"]}}
                    for c in reply["tool_calls"]
                ],
            }
        return {
            "role": "assistant",
            "content": reply["content"],
            "tool_calls": [
                {
                    "id": c["id"],
                    "type": "function",
                    "function": {"name": c["name"], "arguments": json.dumps(c["arguments"])},
                }
                for c in reply["tool_calls"]
            ]
            or None,
        }

    def tool_message(self, call, output):
        if self.backend == "ollama":
            return {"role": "tool", "tool_name": call["name"], "content": output}
        return {"role": "tool", "tool_call_id": call["id"], "content": output}

    def _ollama(self, messages, tools, think):
        payload = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "think": think,
            # Ollama's default context is 2048 tokens and it truncates silently.
            "options": {"temperature": self.temperature, "num_ctx": NUM_CTX},
        }
        if tools:
            payload["tools"] = tools
        msg = _post(f"{OLLAMA_URL}/api/chat", payload)["message"]
        content, thinking = _split_think_tags(msg.get("content"), msg.get("thinking"))
        calls = [
            {
                "id": f"call_{i}",
                "name": c["function"]["name"],
                "arguments": c["function"].get("arguments") or {},
            }
            for i, c in enumerate(msg.get("tool_calls") or [])
        ]
        return {"content": content, "thinking": thinking, "tool_calls": calls}

    def _openrouter(self, messages, tools, think, max_tokens=None):
        key = os.environ.get("OPENROUTER_API_KEY") or os.environ.get("OPEN_ROUTER_KEY")
        if not key:
            raise RuntimeError("set OPENROUTER_API_KEY to use the openrouter backend")
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "reasoning": {"enabled": True} if think else {"enabled": False},
            "max_tokens": max_tokens
            or 16000,  # long transcripts + reasoning can exhaust smaller caps
            "usage": {"include": True},
        }
        if tools:
            payload["tools"] = tools
        data = _post(OPENROUTER_URL, payload, {"Authorization": f"Bearer {key}"})
        self.last_usage = data.get("usage") or {}
        self.cost += self.last_usage.get("cost") or 0.0
        msg = data["choices"][0]["message"]
        content, thinking = _split_think_tags(msg.get("content"), msg.get("reasoning"))
        calls = []
        for c in msg.get("tool_calls") or []:
            try:
                args = json.loads(c["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {"_unparsed": c["function"].get("arguments")}
            calls.append({"id": c["id"], "name": c["function"]["name"], "arguments": args})
        return {"content": content, "thinking": thinking, "tool_calls": calls}
