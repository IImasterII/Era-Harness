"""Job-scoped compatibility boundary for DSH's separate user context turns."""
from __future__ import annotations

import json
import secrets
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx

from era import backends


def normalize_messages(messages: list[dict]) -> list[dict]:
    """Preserve tool calls, order and role boundaries. Never fold into system."""
    result = []
    for msg in messages:
        if (result and msg.get("role") == result[-1].get("role") == "user"
                and isinstance(msg.get("content"), str)
                and isinstance(result[-1].get("content"), str)):
            result[-1]["content"] += "\n\n" + msg["content"]
        else:
            result.append(dict(msg))
    return result


@contextmanager
def chonk_endpoint(cfg, model):
    """Only the local Mistral SDK client needs this adapter, never the verifier."""
    brain = cfg["brain"]
    if not backends.is_chonk(brain):
        yield cfg
        return
    port = backends.PROFILES["mistral"]["port"]
    upstream = f"http://127.0.0.1:{port}/v1/chat/completions"
    token = secrets.token_urlsafe(32)
    effort = backends.effort(brain.get("agent_reasoning_effort", "xhigh"))
    idle = max(1, int(cfg["agent"]["dsh_idle_s"]))

    class Handler(BaseHTTPRequestHandler):
        timeout = 12

        def log_message(self, *args):
            pass  # No headers, prompts or responses in the logs.

        def do_POST(self):
            if self.path != "/v1/chat/completions":
                return self.send_error(404)
            if not secrets.compare_digest(self.headers.get("Authorization", "").encode(),
                                          f"Bearer {token}".encode()):
                return self.send_error(403)
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 16 * 1024 * 1024:
                    return self.send_error(413)
                body = json.loads(self.rfile.read(length))
                if body.get("model") != model or not isinstance(body["messages"], list):
                    return self.send_error(400)
                body["messages"] = normalize_messages(body["messages"])
                body["reasoning_effort"] = effort
            except (ValueError, KeyError, TypeError, AttributeError):
                return self.send_error(400)
            started = False
            try:
                with httpx.stream("POST", upstream, json=body, timeout=idle,
                                  trust_env=False, follow_redirects=False) as response:
                    self.send_response(response.status_code)
                    self.send_header("Content-Type", response.headers.get("content-type", "application/json"))
                    self.end_headers()
                    started = True
                    for chunk in response.iter_bytes():
                        self.wfile.write(chunk)
                        self.wfile.flush()
            except (httpx.HTTPError, OSError):
                if not started:
                    self.send_error(502)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True)
        thread.start()
        try:
            yield {**cfg, "_chonk_local_token": token, "brain": {
                **brain, "base_url": f"http://127.0.0.1:{server.server_port}/v1"}}
        finally:
            server.shutdown()
            thread.join()
