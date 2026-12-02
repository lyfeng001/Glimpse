#!/usr/bin/env python3
"""Glimpse skill MCP server — stdio.

Exposes three tools to Claude / Codex:
  skill_save(name, content, scope?, session?, id?)   create or update a skill
  skill_list()                                       list skills (no content)
  skill_get(id)                                      get one skill with content

Communicates with the Glimpse daemon via the agent UNIX socket so the data
stays in data/skills.json on the hub.  Launched by the agent at session start
when skills are configured; the socket path and session id are passed on the
command line:

    python3 hub/skill_server.py --sock /path/to/agent.sock --sid abc123
"""
import argparse
import json
import os
import socket as _socket
import sys
import time

VERSION = "0.1.0"
TOOLS = [
    {
        "name": "skill_save",
        "description": (
            "Save a reusable prompt snippet (skill) to the Glimpse skill library. "
            "Call this when the user asks to save something as a skill, or when you "
            "identify a prompt pattern worth reusing. If you are updating an existing "
            "skill, pass its id; otherwise omit id to create a new one. "
            "'scope' is 'global' (all sessions) or 'session' (this session only)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name":    {"type": "string",  "description": "Short human-readable name, max 80 chars"},
                "content": {"type": "string",  "description": "The full text that will be injected into a session"},
                "scope":   {"type": "string",  "enum": ["global", "session"], "default": "global",
                            "description": "global = visible in all sessions; session = this session only"},
                "id":      {"type": "string",  "description": "Skill id to update (omit to create new)"},
            },
            "required": ["name", "content"],
        },
    },
    {
        "name": "skill_list",
        "description": "List all skills in the library (names and metadata, no content).",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "skill_get",
        "description": "Get the full content of a specific skill by id.",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string", "description": "Skill id from skill_list"}},
            "required": ["id"],
        },
    },
]


class DaemonClient:
    def __init__(self, sock_path, sid):
        self.sock_path = sock_path
        self.sid = sid
        self._s = None
        self._f = None
        self._req = 0

    def _connect(self):
        if self._s is not None:
            return
        s = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        s.settimeout(10)
        s.connect(self.sock_path)
        self._s = s
        self._f = s.makefile("rb")
        self._send({"op": "hello", "client": "skill_mcp"})
        self._recv()  # consume hello reply

    def _send(self, obj):
        self._s.sendall((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))

    def _recv(self):
        while True:
            line = self._f.readline()
            if not line:
                raise EOFError("daemon closed")
            try:
                return json.loads(line.decode("utf-8", "replace"))
            except ValueError:
                continue

    def call(self, op, **kwargs):
        self._connect()
        self._req += 1
        req = self._req
        self._send({"op": op, "req": req, **kwargs})
        for _ in range(50):
            m = self._recv()
            if m.get("req") == req or m.get("t") in ("skill", "skill_ok", "error"):
                return m
        raise RuntimeError("no reply for op %s" % op)


_client: DaemonClient | None = None


def tool_skill_save(args, sid):
    name = str(args.get("name") or "").strip()
    content = str(args.get("content") or "").strip()
    scope = args.get("scope") or "global"
    skill_id = args.get("id")
    if not name:
        return {"error": "name is required"}
    if not content:
        return {"error": "content is required"}
    if scope not in ("global", "session"):
        scope = "global"
    if skill_id:
        m = _client.call("skill_update", id=skill_id, name=name, content=content, scope=scope,
                         session=sid if scope == "session" else None)
    else:
        m = _client.call("skill_add", name=name, content=content, scope=scope,
                         session=sid if scope == "session" else None,
                         visible_to=["claude", "codex"])
    if m.get("t") == "error":
        return {"error": m.get("msg", "failed")}
    return {"saved": True, "id": m.get("id"), "name": name, "scope": scope}


def tool_skill_list(args, sid):
    # skills come via the state broadcast; we request them from the daemon
    m = _client.call("skill_list_all")
    if m.get("t") == "error":
        # fall back: hub does not have skill_list_all yet, return empty
        return {"skills": []}
    skills = m.get("skills") or []
    return {"skills": [{"id": s["id"], "name": s["name"], "scope": s["scope"],
                        "session": s.get("session")} for s in skills]}


def tool_skill_get(args, sid):
    skill_id = str(args.get("id") or "").strip()
    if not skill_id:
        return {"error": "id is required"}
    m = _client.call("skill_get", id=skill_id)
    if m.get("t") == "error":
        return {"error": m.get("msg", "not found")}
    sk = m.get("skill") or {}
    return {"id": sk.get("id"), "name": sk.get("name"), "content": sk.get("content"),
            "scope": sk.get("scope")}


TOOL_FNS = {"skill_save": tool_skill_save, "skill_list": tool_skill_list, "skill_get": tool_skill_get}


def _reply(msg_id, result):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg_id, "result": result},
                                ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _err_reply(msg_id, code, message):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg_id,
                                 "error": {"code": code, "message": message}}) + "\n")
    sys.stdout.flush()


def run(sock_path, sid):
    global _client
    _client = DaemonClient(sock_path, sid)
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            req = json.loads(raw)
        except ValueError:
            continue
        method = req.get("method", "")
        msg_id = req.get("id")
        params = req.get("params") or {}
        if method == "initialize":
            _reply(msg_id, {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "glimpse-skills", "version": VERSION},
            })
        elif method == "notifications/initialized":
            pass
        elif method == "tools/list":
            _reply(msg_id, {"tools": TOOLS})
        elif method == "tools/call":
            name = params.get("name")
            fn = TOOL_FNS.get(name)
            if not fn:
                _err_reply(msg_id, -32601, "unknown tool %s" % name)
                continue
            try:
                result = fn(params.get("arguments") or {}, sid)
                _reply(msg_id, {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]})
            except Exception as e:
                _reply(msg_id, {"content": [{"type": "text", "text": json.dumps({"error": str(e)})}],
                                "isError": True})
        elif method == "ping":
            _reply(msg_id, {})


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--sock", default=os.environ.get("GLIMPSE_SOCK", ""))
    p.add_argument("--sid", default=os.environ.get("GLIMPSE_SID", ""))
    a = p.parse_args()
    if not a.sock:
        sys.exit("glimpse skill_server: --sock required")
    run(a.sock, a.sid)
