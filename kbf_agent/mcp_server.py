"""MCP server (stdio) that gives Claude Code the agent's allowed actions as tools.

Claude Code starts this process; each tool call is passed to the running agent on this PC
over its local API, so the same allow-list and approval rules apply. Plain JSON-RPC, no
extra library.
"""
from __future__ import annotations

import json
import os
import sys

import requests

from .config import load_config

OTHER_PC_TOOL = {
    "name": "run_on_other_pc",
    "description": "Run one of these same actions on the other PC and get its result "
                   "(action 'get_status' shows the other PC).",
    "inputSchema": {"type": "object", "required": ["action"], "additionalProperties": False,
                    "properties": {"action": {"type": "string"},
                                   "args": {"type": "object", "description": "Arguments, {} if none"}}},
}


class Bridge:
    def __init__(self, config_path: str):
        cfg = load_config(config_path)
        host = "127.0.0.1" if cfg.listen_host in ("0.0.0.0", "") else cfg.listen_host
        self.url = f"http://{host}:{cfg.listen_port}"
        self.headers = {"X-KBF-Secret": cfg.shared_secret}
        self.has_peer = bool(cfg.peer_url)

    def call(self, path: str, body: dict, timeout: int = 1800):
        r = requests.post(self.url + path, json=body, headers=self.headers, timeout=timeout)
        r.raise_for_status()
        return r.json()["result"]

    def tools(self) -> list[dict]:
        defs = self.call("/action", {"action": "tool_defs", "args": {}}, timeout=30)
        tools = [{"name": d["name"], "description": d["description"], "inputSchema": d["input_schema"]}
                 for d in defs]
        if self.has_peer:
            tools.append(OTHER_PC_TOOL)
        return tools

    def run(self, name: str, args: dict) -> str:
        if name == "run_on_other_pc":
            return str(self.call("/action", {"action": "other_pc", "args": args}))
        return str(self.call("/action", {"action": name, "args": args}))


def handle(bridge: Bridge, msg: dict) -> dict | None:
    method, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if mid is None:  # notification: no answer
        return None
    try:
        if method == "initialize":
            result = {"protocolVersion": params.get("protocolVersion", "2025-06-18"),
                      "capabilities": {"tools": {}},
                      "serverInfo": {"name": "kbf", "version": "0.2"}}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": bridge.tools()}
        elif method == "tools/call":
            try:
                text, err = bridge.run(params.get("name", ""), params.get("arguments") or {}), False
            except Exception as e:  # report to the model instead of failing the protocol
                text, err = f"error: {e}", True
            result = {"content": [{"type": "text", "text": text}], "isError": err}
        else:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown method {method}"}}
    except Exception as e:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": str(e)}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def serve(config_path: str, stdin=None, stdout=None):
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    bridge = Bridge(config_path)
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        reply = handle(bridge, msg)
        if reply is not None:
            stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            stdout.flush()


if __name__ == "__main__":
    serve(os.environ.get("KBF_CONFIG", "config.yaml"))
