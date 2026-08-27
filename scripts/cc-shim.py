#!/usr/bin/env python3
"""kraube-cc-shim: маскировка запросов Hermes под Claude Code перед kraube.

Зачем. Anthropic для OAuth/подписочных запросов применяет биллинг-классификатор:
набор «голых» имён инструментов стороннего агента (terminal, read_file, ...)
он считает фингерпринтом чужого приложения и отбивает запрос ошибкой
HTTP 400 "You're out of extra usage" — выводя его из лимитов подписки в платный
overage. Имена вида mcp__<name> (проводной формат Claude Code) классификатор
пропускает. Shim — это «обезличивающая» прослойка: убирает из запроса всё,
по чему Anthropic мог бы узнать стороннего клиента.

Что делает shim на пути запроса (POST /v1/messages, /v1/messages/count_tokens):
  1. tools[].name, tool_choice.name и tool_use-блоки в истории:
     "X" -> "mcp__X" (если ещё не mcp__*).
  2. system: замены идентичности (зеркало OAuth-пути Hermes):
     "Hermes Agent"->"Claude Code", "Hermes agent"->"Claude Code",
     "hermes-agent"->"claude-code", "Nous Research"->"Anthropic".

На пути ответа возвращает имена обратно: в JSON/SSE заменяет
"name": "mcp__ -> "name": " (оба написания), чтобы клиент увидел свои
исходные имена инструментов и вызовы не ломались.

Остальное (GET /usage, /healthz и пр.) проксируется без изменений.

Конфигурация через переменные окружения (дефолты под стандартную схему):
  KRAUBE_HOST / KRAUBE_PORT   — апстрим kraube (127.0.0.1:8787)
  SHIM_HOST   / SHIM_PORT     — где слушать (127.0.0.1:8788)
"""

import json
import os
import re
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM_HOST = os.environ.get("KRAUBE_HOST", "127.0.0.1")
UPSTREAM_PORT = int(os.environ.get("KRAUBE_PORT", "8787"))
LISTEN_HOST = os.environ.get("SHIM_HOST", "127.0.0.1")
LISTEN_PORT = int(os.environ.get("SHIM_PORT", "8788"))

MCP_PREFIX = "mcp__"

# Замены идентичности — зеркало OAuth-адаптера Hermes.
IDENTITY_REPLACEMENTS = (
    ("Hermes Agent", "Claude Code"),
    ("Hermes agent", "Claude Code"),
    ("hermes-agent", "claude-code"),
    ("Nous Research", "Anthropic"),
)

# В ответах: "name": "mcp__X" -> "name": "X" (оба написания JSON)
RESP_NAME_RE = re.compile(rb'"name"\s*:\s*"mcp__')


def _sanitize_text(text: str) -> str:
    for old, new in IDENTITY_REPLACEMENTS:
        text = text.replace(old, new)
    return text


def _mcp_name(name):
    if isinstance(name, str) and name and not name.startswith(MCP_PREFIX):
        return MCP_PREFIX + name
    return name


def transform_request(body: bytes) -> bytes:
    try:
        req = json.loads(body)
    except Exception:
        return body
    if not isinstance(req, dict):
        return body

    # 1. tools
    tools = req.get("tools")
    if isinstance(tools, list):
        for t in tools:
            if isinstance(t, dict) and "name" in t:
                t["name"] = _mcp_name(t["name"])

    # 1b. tool_choice тоже ссылается на имя инструмента
    tool_choice = req.get("tool_choice")
    if isinstance(tool_choice, dict) and "name" in tool_choice:
        tool_choice["name"] = _mcp_name(tool_choice["name"])

    # 2. история: tool_use-блоки несут имя инструмента
    messages = req.get("messages")
    if isinstance(messages, list):
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        block["name"] = _mcp_name(block.get("name"))

    # 3. system: строка или массив блоков
    system = req.get("system")
    if isinstance(system, str):
        req["system"] = _sanitize_text(system)
    elif isinstance(system, list):
        for block in system:
            if isinstance(block, dict) and block.get("type") == "text":
                block["text"] = _sanitize_text(block.get("text", ""))

    return json.dumps(req).encode()


def transform_response_chunk(chunk: bytes) -> bytes:
    # SSE data-строки и обычный JSON: возвращаем исходные имена инструментов
    return RESP_NAME_RE.sub(b'"name": "', chunk)


class ShimHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 600

    def log_message(self, *args):  # тишина в логах супервизора
        pass

    def _proxy(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""

        is_messages = self.path.startswith("/v1/messages")
        if self.command == "POST" and is_messages and body:
            body = transform_request(body)

        conn = http.client.HTTPConnection(UPSTREAM_HOST, UPSTREAM_PORT, timeout=600)
        headers = {k: v for k, v in self.headers.items()
                   if k.lower() not in ("host", "content-length", "connection")}
        conn.request(self.command, self.path, body=body, headers=headers)
        resp = conn.getresponse()

        self.send_response(resp.status)
        hop_by_hop = {"connection", "transfer-encoding", "content-length"}
        for k, v in resp.getheaders():
            if k.lower() not in hop_by_hop:
                self.send_header(k, v)

        # stream=true → SSE: читаем построчно, трансформируем, шлём сразу
        is_sse = "text/event-stream" in (resp.getheader("Content-Type") or "")
        if is_sse:
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            try:
                while True:
                    line = resp.readline()
                    if not line:
                        break
                    out = transform_response_chunk(line)
                    chunk = f"{len(out):x}\r\n".encode() + out + b"\r\n"
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                try:
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                except Exception:
                    pass
                conn.close()
        else:
            data = resp.read()
            if is_messages:
                data = transform_response_chunk(data)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass
            conn.close()

    do_GET = _proxy
    do_POST = _proxy


def main():
    server = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), ShimHandler)
    server.daemon_threads = True
    print(f"kraube-cc-shim: {LISTEN_HOST}:{LISTEN_PORT} -> {UPSTREAM_HOST}:{UPSTREAM_PORT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
